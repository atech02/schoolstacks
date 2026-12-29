"""
Phase 0015 — Stage 8B WP2: Subscription Expiry Warnings Test Suite.

All email sends are strictly mocked — zero real emails or SMS are ever sent.
SQLite tests explicitly enable `PRAGMA foreign_keys=ON` for composite FK enforcement checks.
PostgreSQL row-level concurrency verification remains pending separate staging authorization.
"""
from __future__ import annotations

import datetime
import importlib.util
from pathlib import Path
import smtplib
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    Notification,
    SMSCreditReservation,
    School,
    SubscriptionExpiryWarning,
    SubscriptionExpiryWarningDelivery,
    SubscriptionExpiryWarningEmailDispatch,
    User,
    utc_now,
)
from services.subscription_warnings import (
    build_subscription_period_end_key,
    evaluate_school_expiry_warning,
    normalize_admin_email,
    process_subscription_expiry_warnings,
    reconcile_email_dispatch,
    reconcile_stale_sending_dispatches,
)


@pytest.fixture()
def wp2_app():
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "WTF_CSRF_ENABLED": False,
            "SECRET_KEY": "wp2-test-secret",
            "RATELIMIT_ENABLED": False,
            "CRON_SECRET": "wp2-cron-secret-xyz",
            "MAIL_USERNAME": "noreply@edumanage.zm",
            "MAIL_DEFAULT_SENDER": "noreply@edumanage.zm",
            "SMS_ENABLED": False,
            "SMS_DRY_RUN": True,
        }
    )
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        try:
            db.session.execute(sa.text("PRAGMA foreign_keys=OFF"))
            db.session.commit()
        except Exception:
            db.session.rollback()
        db.drop_all()


def _mk_school(
    name: str,
    subdomain: str,
    *,
    plan: str = "starter",
    is_active: bool = True,
    school_email: str = "office@school.zm",
    trial_ends_at=None,
    subscription_ends_at=None,
) -> School:
    s = School(
        name=name,
        subdomain=subdomain,
        email=school_email,
        plan=plan,
        is_active=is_active,
        trial_ends_at=trial_ends_at,
        subscription_ends_at=subscription_ends_at,
    )
    db.session.add(s)
    db.session.flush()
    return s


def _mk_user(
    school_id: int,
    username: str,
    *,
    role: str = "admin",
    email: str | None = None,
    is_verified: bool = True,
) -> User:
    u = User(
        school_id=school_id,
        username=username,
        email=email,
        role=role,
        password_hash=generate_password_hash("Pass1234!"),
        is_verified=is_verified,
    )
    db.session.add(u)
    db.session.flush()
    return u


# ── 1. Full-Precision Expiry Period Key & Email Normalization ─────────────────

def test_period_end_key_full_precision_utc_and_offset_equivalence():
    dt_utc_a = datetime.datetime(2027, 1, 5, 14, 22, 10, 123456, tzinfo=datetime.timezone.utc)
    dt_utc_b = datetime.datetime(2027, 1, 5, 14, 22, 10, 654321, tzinfo=datetime.timezone.utc)
    dt_cat_a = datetime.datetime(
        2027, 1, 5, 16, 22, 10, 123456, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
    )
    dt_naive_a = datetime.datetime(2027, 1, 5, 14, 22, 10, 123456)

    key_a = build_subscription_period_end_key(dt_utc_a)
    key_b = build_subscription_period_end_key(dt_utc_b)
    assert key_a == "2027-01-05T14:22:10.123456Z"
    assert key_b == "2027-01-05T14:22:10.654321Z"
    assert key_a != key_b  # distinct microseconds within same second do NOT collide
    assert build_subscription_period_end_key(dt_cat_a) == key_a  # different offset, same instant
    assert build_subscription_period_end_key(dt_naive_a) == key_a  # naive UTC convention

    with pytest.raises(ValueError):
        build_subscription_period_end_key(None)

    assert normalize_admin_email("  Admin@School.ZM ") == "admin@school.zm"
    assert normalize_admin_email("") is None
    assert normalize_admin_email("   ") is None
    assert normalize_admin_email("not-an-email") is None
    assert normalize_admin_email("a b@school.zm") is None


# ── 2. Expiry Windows, Catch-Up, Expired/Inactive Exclusion & Renewals ────────

def test_expiry_windows_paid_7d_trial_3d_catchup_expired_missing_and_renewal(wp2_app):
    now = utc_now()
    with wp2_app.app_context():
        s_paid_7d = _mk_school("Paid 7d", "p7d", plan="starter", subscription_ends_at=now + datetime.timedelta(days=6, hours=23))
        s_paid_6d = _mk_school("Paid 6d", "p6d", plan="growth", subscription_ends_at=now + datetime.timedelta(days=6))
        s_paid_8d = _mk_school("Paid 8d", "p8d", plan="starter", subscription_ends_at=now + datetime.timedelta(days=8))
        s_paid_exp = _mk_school("Paid Exp", "pexp", plan="starter", subscription_ends_at=now - datetime.timedelta(seconds=5))
        s_paid_none = _mk_school("Paid None", "pnone", plan="starter", subscription_ends_at=None)
        s_trial_3d = _mk_school("Trial 3d", "t3d", plan="free", trial_ends_at=now + datetime.timedelta(days=2, hours=23))
        s_trial_2d = _mk_school("Trial 2d", "t2d", plan="free", trial_ends_at=now + datetime.timedelta(days=2))
        s_trial_4d = _mk_school("Trial 4d", "t4d", plan="free", trial_ends_at=now + datetime.timedelta(days=4))
        s_trial_exp = _mk_school("Trial Exp", "texp", plan="free", trial_ends_at=now - datetime.timedelta(minutes=1))
        s_inactive = _mk_school("Inactive", "inact", plan="starter", is_active=False, subscription_ends_at=now + datetime.timedelta(days=5))

        for s in (s_paid_7d, s_paid_6d, s_paid_8d, s_paid_exp, s_paid_none, s_trial_3d, s_trial_2d, s_trial_4d, s_trial_exp, s_inactive):
            _mk_user(s.id, f"adm_{s.subdomain}", email=f"adm@{s.subdomain}.zm")
        db.session.commit()

        assert evaluate_school_expiry_warning(s_paid_8d, now_utc=now) is None
        assert evaluate_school_expiry_warning(s_paid_exp, now_utc=now) is None
        assert evaluate_school_expiry_warning(s_paid_none, now_utc=now) is None
        assert evaluate_school_expiry_warning(s_trial_4d, now_utc=now) is None
        assert evaluate_school_expiry_warning(s_trial_exp, now_utc=now) is None
        assert evaluate_school_expiry_warning(s_inactive, now_utc=now) is None

        with patch("services.subscription_warnings.mail.send") as mock_mail:
            res = process_subscription_expiry_warnings(now_utc=now)
            assert res["schools_warned"] == 4  # p7d, p6d, t3d, t2d
            assert res["in_app_sent"] == 4
            assert res["emails_sent"] == 4
            assert mock_mail.call_count == 4

            # Second run produces zero duplicate notifications or emails
            res2 = process_subscription_expiry_warnings(now_utc=now)
            assert res2["in_app_sent"] == 0
            assert res2["emails_sent"] == 0
            assert mock_mail.call_count == 4

            # Renewal to a new expiry timestamp (and next cycle's 7d window) permits a new warning
            new_exp = now + datetime.timedelta(days=36)
            s_paid_7d.subscription_ends_at = new_exp
            db.session.commit()
            future_now = new_exp - datetime.timedelta(days=5)
            res3 = process_subscription_expiry_warnings(now_utc=future_now)
            assert res3["emails_sent"] == 1
            assert res3["in_app_sent"] == 1
            assert SubscriptionExpiryWarning.query.filter_by(school_id=s_paid_7d.id, warning_type="paid_7d").count() == 2

        # Zero SMS credits touched
        assert SMSCreditReservation.query.count() == 0


# ── 3. Shared Email Deduplication, No school.email Fallback, Demotion & Deletion

def test_shared_email_dedup_no_school_email_fallback_demotion_and_deletion(wp2_app):
    now = utc_now()
    with wp2_app.app_context():
        sch = _mk_school(
            "Shared Admin School",
            "sharedadm",
            plan="growth",
            school_email="general-office@school.zm",
            subscription_ends_at=now + datetime.timedelta(days=5),
        )
        # Two admins sharing same email (different case/whitespace), one unverified admin with distinct email,
        # one admin with NO usable email, plus a teacher who must NEVER receive warnings.
        a1 = _mk_user(sch.id, "adm1", email="  Ops@School.ZM ")
        a2 = _mk_user(sch.id, "adm2", email="ops@school.zm")
        a3 = _mk_user(sch.id, "adm3_unverified", email="finance@school.zm", is_verified=False)
        a4 = _mk_user(sch.id, "adm4_noemail", email="   ")
        t1 = _mk_user(sch.id, "teacher1", role="teacher", email="teacher@school.zm")
        db.session.commit()

        sent_recipients = []

        def _capture_mail(msg):
            sent_recipients.extend(msg.recipients)

        with patch("services.subscription_warnings.mail.send", side_effect=_capture_mail) as mock_mail:
            res = process_subscription_expiry_warnings(now_utc=now)

        # 4 admins get 1 in-app notification each (including unverified a3); teacher gets 0
        assert res["in_app_sent"] == 4
        assert Notification.query.filter_by(school_id=sch.id, user_id=t1.id).count() == 0
        for a in (a1, a2, a3, a4):
            assert Notification.query.filter_by(school_id=sch.id, user_id=a.id, type="subscription_expiry_warning").count() == 1

        # Shared email ops@school.zm sent ONCE, finance@school.zm sent ONCE; general-office@school.zm NEVER used
        assert sorted(sent_recipients) == ["finance@school.zm", "ops@school.zm"]
        assert mock_mail.call_count == 2
        assert "general-office@school.zm" not in sent_recipients

        warning = SubscriptionExpiryWarning.query.filter_by(school_id=sch.id).first()
        dispatches = SubscriptionExpiryWarningEmailDispatch.query.filter_by(warning_id=warning.id).all()
        assert len(dispatches) == 2

        # Both a1 and a2 have independent email delivery rows pointing to the SAME dispatch
        d_a1 = SubscriptionExpiryWarningDelivery.query.filter_by(warning_id=warning.id, user_id=a1.id, channel="email").first()
        d_a2 = SubscriptionExpiryWarningDelivery.query.filter_by(warning_id=warning.id, user_id=a2.id, channel="email").first()
        d_a4 = SubscriptionExpiryWarningDelivery.query.filter_by(warning_id=warning.id, user_id=a4.id, channel="email").first()
        assert d_a1.email_dispatch_id == d_a2.email_dispatch_id
        assert d_a1.delivery_status == "sent" and d_a2.delivery_status == "sent"
        assert d_a4.email_dispatch_id is None and d_a4.delivery_status == "skipped_no_recipient"

        # Deleting a1 (after clearing unrelated pre-existing Notification FK) preserves historical delivery record via ON DELETE SET NULL
        Notification.query.filter_by(user_id=a1.id).delete()
        db.session.commit()
        db.session.execute(sa.text("PRAGMA foreign_keys=ON"))
        db.session.delete(a1)
        db.session.commit()
        preserved = db.session.get(SubscriptionExpiryWarningDelivery, d_a1.id)
        assert preserved is not None
        assert preserved.user_id is None
        assert preserved.recipient_username == "adm1"
        assert preserved.delivery_status == "sent"


def test_demoted_admin_with_shared_email_still_delivers_for_remaining_eligible_admin(wp2_app):
    now = utc_now()
    with wp2_app.app_context():
        sch = _mk_school("Demote School", "demotesch", plan="starter", subscription_ends_at=now + datetime.timedelta(days=4))
        a1 = _mk_user(sch.id, "adm_a", email="shared@demote.zm")
        a2 = _mk_user(sch.id, "adm_b", email="shared@demote.zm")
        db.session.commit()

        # First run fails definitively -> dispatch becomes `failed`
        with patch("services.subscription_warnings.mail.send", side_effect=smtplib.SMTPDataError(550, b"Rejected")):
            r1 = process_subscription_expiry_warnings(now_utc=now)
        assert r1["in_app_sent"] == 2
        assert r1["emails_failed"] == 1

        # Demote a1 to teacher; a2 remains an eligible admin sharing shared@demote.zm
        a1.role = "teacher"
        db.session.commit()

        with patch("services.subscription_warnings.mail.send") as mock_retry:
            r2 = process_subscription_expiry_warnings(now_utc=now)
        assert r2["in_app_sent"] == 0  # in-app NOT duplicated
        assert r2["emails_sent"] == 1  # shared dispatch retried & succeeded for a2
        assert mock_retry.call_count == 1


# ── 4. SMTP State Machine: Retries, Uncertain Timeout, Stale Claim & Unconfigured

def test_smtp_state_machine_retry_uncertain_stale_claim_and_unconfigured(wp2_app):
    now = utc_now()
    with wp2_app.app_context():
        sch = _mk_school("SMTP School", "smtpsch", plan="starter", subscription_ends_at=now + datetime.timedelta(days=5))
        _mk_user(sch.id, "adm_fail", email="fail@smtpsch.zm")
        _mk_user(sch.id, "adm_timeout", email="timeout@smtpsch.zm")
        db.session.commit()

        def _selective_smtp(msg):
            if "fail@" in msg.recipients[0]:
                raise smtplib.SMTPRecipientsRefused({"fail@smtpsch.zm": (550, b"No such user")})
            raise TimeoutError("SMTP socket timed out")

        with patch("services.subscription_warnings.mail.send", side_effect=_selective_smtp):
            r1 = process_subscription_expiry_warnings(now_utc=now)
        assert r1["emails_failed"] == 1
        assert r1["emails_uncertain"] == 1
        assert r1["in_app_sent"] == 2

        d_fail = SubscriptionExpiryWarningEmailDispatch.query.filter_by(normalized_email="fail@smtpsch.zm").first()
        d_unc = SubscriptionExpiryWarningEmailDispatch.query.filter_by(normalized_email="timeout@smtpsch.zm").first()
        assert d_fail.delivery_status == "failed" and d_fail.attempt_count == 1
        assert d_unc.delivery_status == "uncertain" and d_unc.attempt_count == 1

        # Second run retries ONLY `failed`, NEVER `uncertain`, and NEVER duplicates in-app notifications
        called_emails = []
        with patch("services.subscription_warnings.mail.send", side_effect=lambda m: called_emails.extend(m.recipients)):
            r2 = process_subscription_expiry_warnings(now_utc=now)
        assert called_emails == ["fail@smtpsch.zm"]
        assert r2["emails_sent"] == 1
        assert r2["in_app_sent"] == 0

        # Manual reconciliation of `uncertain` -> `failed` allows explicit retry
        reconcile_email_dispatch(sch.id, d_unc.id, "failed")
        called_emails.clear()
        with patch("services.subscription_warnings.mail.send", side_effect=lambda m: called_emails.extend(m.recipients)):
            r3 = process_subscription_expiry_warnings(now_utc=now)
        assert called_emails == ["timeout@smtpsch.zm"]
        assert r3["emails_sent"] == 1

        # Stale `sending` claim (>15 minutes old) transitions to `uncertain` and is NOT auto-retried
        sch2 = _mk_school("Stale School", "stalesch", plan="free", trial_ends_at=now + datetime.timedelta(days=2))
        a_stale = _mk_user(sch2.id, "adm_stale", email="stale@stalesch.zm")
        db.session.commit()
        w2 = SubscriptionExpiryWarning(
            school_id=sch2.id,
            period_end_key=build_subscription_period_end_key(sch2.trial_ends_at),
            warning_type="trial_3d",
            plan_at_warning="free",
        )
        db.session.add(w2)
        db.session.flush()
        stale_disp = SubscriptionExpiryWarningEmailDispatch(
            warning_id=w2.id,
            school_id=sch2.id,
            normalized_email="stale@stalesch.zm",
            delivery_status="sending",
            attempt_count=1,
            claimed_at=now - datetime.timedelta(minutes=20),
        )
        db.session.add(stale_disp)
        db.session.flush()
        db.session.add(
            SubscriptionExpiryWarningDelivery(
                warning_id=w2.id,
                school_id=sch2.id,
                user_id=a_stale.id,
                recipient_username=a_stale.username,
                channel="email",
                email_dispatch_id=stale_disp.id,
                recipient_email="stale@stalesch.zm",
                delivery_status="sending",
                attempt_count=1,
                claimed_at=now - datetime.timedelta(minutes=20),
            )
        )
        db.session.commit()

        count_reconciled = reconcile_stale_sending_dispatches(now_utc=now)
        assert count_reconciled == 1
        db.session.refresh(stale_disp)
        assert stale_disp.delivery_status == "uncertain"

        # Unconfigured SMTP records `skipped_unconfigured` and never calls mail.send
        wp2_app.config["MAIL_USERNAME"] = ""
        sch3 = _mk_school("NoSMTP School", "nosmtp", plan="free", trial_ends_at=now + datetime.timedelta(days=2))
        _mk_user(sch3.id, "adm_nosmtp", email="adm@nosmtp.zm")
        db.session.commit()
        with patch("services.subscription_warnings.mail.send") as mock_unconf:
            process_subscription_expiry_warnings(now_utc=now)
            assert mock_unconf.call_count == 0
        d_unconf = SubscriptionExpiryWarningEmailDispatch.query.filter_by(normalized_email="adm@nosmtp.zm").first()
        assert d_unconf is not None and d_unconf.delivery_status == "skipped_unconfigured"


# ── 5. DB-Level Composite FK & CHECK Constraint Enforcement (PRAGMA foreign_keys=ON)

def test_db_tenant_composite_fk_unique_and_check_constraints(wp2_app):
    now = utc_now()
    with wp2_app.app_context():
        db.session.execute(sa.text("PRAGMA foreign_keys=ON"))
        s1 = _mk_school("Tenant A", "tenanta", plan="starter", subscription_ends_at=now + datetime.timedelta(days=5))
        s2 = _mk_school("Tenant B", "tenantb", plan="starter", subscription_ends_at=now + datetime.timedelta(days=5))
        u1 = _mk_user(s1.id, "adm_a", email="a@tenanta.zm")
        db.session.commit()

        key1 = build_subscription_period_end_key(s1.subscription_ends_at)
        w1 = SubscriptionExpiryWarning(school_id=s1.id, period_end_key=key1, warning_type="paid_7d", plan_at_warning="starter")
        db.session.add(w1)
        db.session.commit()

        # Duplicate warning identity rejected
        with pytest.raises(IntegrityError):
            db.session.add(SubscriptionExpiryWarning(school_id=s1.id, period_end_key=key1, warning_type="paid_7d", plan_at_warning="starter"))
            db.session.commit()
        db.session.rollback()

        # Mismatched school_id on email dispatch rejected by composite FK
        with pytest.raises(IntegrityError):
            db.session.add(
                SubscriptionExpiryWarningEmailDispatch(
                    warning_id=w1.id,
                    school_id=s2.id,  # WRONG SCHOOL!
                    normalized_email="x@tenantb.zm",
                    delivery_status="pending",
                )
            )
            db.session.commit()
        db.session.rollback()

        # Valid dispatch succeeds; duplicate (warning_id, normalized_email) rejected
        disp1 = SubscriptionExpiryWarningEmailDispatch(
            warning_id=w1.id, school_id=s1.id, normalized_email="a@tenanta.zm", delivery_status="pending"
        )
        db.session.add(disp1)
        db.session.commit()

        with pytest.raises(IntegrityError):
            db.session.add(
                SubscriptionExpiryWarningEmailDispatch(
                    warning_id=w1.id, school_id=s1.id, normalized_email="a@tenanta.zm", delivery_status="pending"
                )
            )
            db.session.commit()
        db.session.rollback()

        # Mismatched school_id on delivery rejected by composite FK
        with pytest.raises(IntegrityError):
            db.session.add(
                SubscriptionExpiryWarningDelivery(
                    warning_id=w1.id,
                    school_id=s2.id,  # WRONG SCHOOL!
                    user_id=u1.id,
                    channel="in_app",
                    delivery_status="pending",
                )
            )
            db.session.commit()
        db.session.rollback()

        # Invalid channel/dispatch combination: in_app referencing email_dispatch_id rejected by CHECK
        with pytest.raises(IntegrityError):
            db.session.add(
                SubscriptionExpiryWarningDelivery(
                    warning_id=w1.id,
                    school_id=s1.id,
                    user_id=u1.id,
                    channel="in_app",
                    email_dispatch_id=disp1.id,  # INVALID for in_app!
                    delivery_status="pending",
                )
            )
            db.session.commit()
        db.session.rollback()

        # Invalid channel/dispatch combination: email without dispatch and status='sent' rejected by CHECK
        with pytest.raises(IntegrityError):
            db.session.add(
                SubscriptionExpiryWarningDelivery(
                    warning_id=w1.id,
                    school_id=s1.id,
                    user_id=u1.id,
                    channel="email",
                    email_dispatch_id=None,
                    delivery_status="sent",  # INVALID without dispatch!
                )
            )
            db.session.commit()
        db.session.rollback()


# ── 6. Cron Endpoint Auth & Migration 0016 Isolated Upgrade/Downgrade ─────────

def test_cron_endpoint_auth_and_execution(wp2_app):
    now = utc_now()
    with wp2_app.app_context():
        sch = _mk_school("Cron School", "cronsch", plan="free", trial_ends_at=now + datetime.timedelta(days=2))
        _mk_user(sch.id, "adm_cron", email="cron@cronsch.zm")
        db.session.commit()

    client = wp2_app.test_client()
    # Missing or invalid CRON_SECRET rejected
    assert client.post("/api/cron/subscription-expiry-warnings").status_code == 401
    assert client.post(
        "/api/cron/subscription-expiry-warnings",
        headers={"Authorization": "Bearer wrong-token"},
    ).status_code == 401

    with patch("services.subscription_warnings.mail.send") as mock_mail:
        resp = client.post(
            "/api/cron/subscription-expiry-warnings",
            headers={"Authorization": "Bearer wp2-cron-secret-xyz"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["status"] == "completed"
        assert body["schools_warned"] == 1
        assert body["in_app_sent"] == 1
        assert body["emails_sent"] == 1
        assert mock_mail.call_count == 1


def test_migration_0016_upgrade_and_downgrade_isolated_sqlite(tmp_path):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mig_path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0016_phase0015_stage8b_wp2_subscription_expiry_warnings.py"
    )
    spec = importlib.util.spec_from_file_location("mig_0016", mig_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.revision == "0016_phase0015_stage8b_wp2_subscription_expiry_warnings"
    assert mod.down_revision == "0015_phase0015_stage8b_sms_expiry_report_assets"

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig0016.db'}")
    with engine.begin() as conn:
        conn.execute(sa.text("PRAGMA foreign_keys=ON"))
        conn.execute(sa.text("CREATE TABLE schools (id INTEGER PRIMARY KEY)"))
        conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))

        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()

        insp = sa.inspect(conn)
        tables = set(insp.get_table_names())
        assert "subscription_expiry_warnings" in tables
        assert "subscription_expiry_warning_email_dispatches" in tables
        assert "subscription_expiry_warning_deliveries" in tables

        # Idempotent re-run succeeds
        with Operations.context(ctx):
            mod.upgrade()

        # Downgrade drops ONLY WP2 tables
        with Operations.context(ctx):
            mod.downgrade()

        tables_after = set(sa.inspect(conn).get_table_names())
        assert "subscription_expiry_warnings" not in tables_after
        assert "subscription_expiry_warning_email_dispatches" not in tables_after
        assert "subscription_expiry_warning_deliveries" not in tables_after
        assert "schools" in tables_after and "users" in tables_after
    engine.dispose()


# ── 7. WP2-A1, WP2-A2, WP2-A3 Targeted Polish Regression Tests ───────────────

def test_wp2_a1_html_escaping_in_warning_email_and_plain_text_preserved(wp2_app):
    from services.subscription_warnings import _build_warning_copy

    now = utc_now()
    with wp2_app.app_context():
        # School name with HTML tags, ampersand, and quotes + billing URL with HTML-sensitive characters
        wp2_app.config["BASE_DOMAIN"] = 'schoolstacks.zm/x" onclick="alert(1)&a=1'
        sch = _mk_school(
            'St. Mary\'s <script>alert("xss")</script> & "Friends" Academy',
            "stmarys",
            plan="starter",
            subscription_ends_at=now + datetime.timedelta(days=5),
        )
        db.session.commit()
        elig = evaluate_school_expiry_warning(sch, now_utc=now)
        in_app_msg, subject, text_body, html_body = _build_warning_copy(sch, elig)

        # Raw script tag and unescaped attribute quotes must NOT appear in HTML
        assert "<script>" not in html_body
        assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_body
        assert "&amp; &quot;Friends&quot; Academy" in html_body
        assert '" onclick="alert(1)' not in html_body
        assert "&quot; onclick=&quot;alert(1)&amp;a=1" in html_body

        # Plain text remains readable and unescaped
        assert 'St. Mary\'s <script>alert("xss")</script> & "Friends" Academy' in text_body

        # Normal school name & URL render cleanly
        wp2_app.config["BASE_DOMAIN"] = "schoolstacks.vercel.app"
        sch_ok = _mk_school("Lusaka High", "lusakahigh", plan="growth", subscription_ends_at=now + datetime.timedelta(days=4))
        db.session.commit()
        _, _, txt_ok, html_ok = _build_warning_copy(sch_ok, evaluate_school_expiry_warning(sch_ok, now_utc=now))
        assert "<strong>Lusaka High</strong>" in html_ok
        assert 'href="https://schoolstacks.vercel.app/s/lusakahigh/billing"' in html_ok
        assert "Lusaka High" in txt_ok


def test_wp2_a2_per_school_failure_isolation_rollback_and_safe_logging(wp2_app, caplog):
    import logging
    import services.subscription_warnings as sw_mod

    now = utc_now()
    with wp2_app.app_context():
        s1 = _mk_school("Failing School", "failsch", plan="starter", subscription_ends_at=now + datetime.timedelta(days=5))
        s2 = _mk_school("Healthy School", "healthysch", plan="starter", subscription_ends_at=now + datetime.timedelta(days=5))
        _mk_user(s1.id, "adm_s1", email="a@failsch.zm")
        a2 = _mk_user(s2.id, "adm_s2", email="a@healthysch.zm")
        db.session.commit()
        s1_id, s2_id, a2_id = s1.id, s2.id, a2.id

        real_tx1 = sw_mod._tx1_get_or_create_warning

        def _boom_on_s1(school_id, *args, **kwargs):
            if school_id == s1_id:
                raise RuntimeError("SUPER_SECRET_DB_PASSWORD_LEAK_CHECK")
            return real_tx1(school_id, *args, **kwargs)

        with caplog.at_level(logging.ERROR, logger="services.subscription_warnings"):
            with patch.object(sw_mod, "_tx1_get_or_create_warning", side_effect=_boom_on_s1):
                with patch("services.subscription_warnings.mail.send") as mock_mail:
                    res = process_subscription_expiry_warnings(now_utc=now)

        assert res["status"] == "completed"
        assert res["schools_failed"] == 1
        assert res["schools_warned"] == 1
        assert res["in_app_sent"] == 1
        assert res["emails_sent"] == 1
        assert mock_mail.call_count == 1

        # Healthy school 2 persisted cleanly despite school 1's rollback
        assert SubscriptionExpiryWarning.query.filter_by(school_id=s1_id).count() == 0
        assert SubscriptionExpiryWarning.query.filter_by(school_id=s2_id).count() == 1
        assert Notification.query.filter_by(school_id=s2_id, user_id=a2_id).count() == 1

        # Safe log contains school_id & exception type, NEVER the raw secret exception message
        log_text = " ".join(r.getMessage() for r in caplog.records)
        assert f"school_id={s1_id}" in log_text
        assert "RuntimeError" in log_text
        assert "SUPER_SECRET_DB_PASSWORD_LEAK_CHECK" not in log_text


def test_wp2_a3_manual_reconciliation_one_time_retry_at_attempt_cap(wp2_app):
    from services.subscription_warnings import MANUAL_RETRY_AUTH_MARKER

    now = utc_now()
    with wp2_app.app_context():
        sch = _mk_school("Cap School", "capsch", plan="starter", subscription_ends_at=now + datetime.timedelta(days=5))
        adm = _mk_user(sch.id, "adm_cap", email="cap@capsch.zm")
        db.session.commit()

        # 2 definitive failures (attempts 1 & 2), then 3rd attempt times out -> `uncertain` at attempt_count=3
        with patch("services.subscription_warnings.mail.send", side_effect=smtplib.SMTPDataError(550, b"Rejected")):
            process_subscription_expiry_warnings(now_utc=now)
            process_subscription_expiry_warnings(now_utc=now)
        with patch("services.subscription_warnings.mail.send", side_effect=TimeoutError("timeout")):
            process_subscription_expiry_warnings(now_utc=now)

        disp = SubscriptionExpiryWarningEmailDispatch.query.filter_by(normalized_email="cap@capsch.zm").first()
        assert disp.delivery_status == "uncertain"
        assert disp.attempt_count == 3

        # Uncertain is NEVER auto-retried
        with patch("services.subscription_warnings.mail.send") as mock_skip:
            process_subscription_expiry_warnings(now_utc=now)
            assert mock_skip.call_count == 0

        # Manual reconciliation to `failed` preserves attempt_count=3 and grants ONE manual retry authorization
        reconcile_email_dispatch(sch.id, disp.id, "failed", authorize_retry=True)
        db.session.refresh(disp)
        assert disp.delivery_status == "failed"
        assert disp.attempt_count == 3  # original attempt history preserved (NOT decremented)
        assert disp.last_error.startswith(MANUAL_RETRY_AUTH_MARKER)

        # Next cron run consumes authorization atomically -> attempt_count becomes 4; suppose it fails definitively again
        with patch("services.subscription_warnings.mail.send", side_effect=smtplib.SMTPDataError(550, b"Rejected again")) as mock_one:
            r_manual = process_subscription_expiry_warnings(now_utc=now)
            assert mock_one.call_count == 1
            assert r_manual["emails_failed"] == 1
        db.session.refresh(disp)
        assert disp.attempt_count == 4
        assert disp.delivery_status == "failed"
        assert not (disp.last_error or "").startswith(MANUAL_RETRY_AUTH_MARKER)

        # A second automatic retry is REJECTED because authorization was consumed
        with patch("services.subscription_warnings.mail.send") as mock_blocked:
            process_subscription_expiry_warnings(now_utc=now)
            assert mock_blocked.call_count == 0

        # If a new manual reconciliation occurs after another uncertain outcome and succeeds -> `sent`, cannot be reset
        disp.delivery_status = "uncertain"
        db.session.commit()
        reconcile_email_dispatch(sch.id, disp.id, "failed", authorize_retry=True)
        with patch("services.subscription_warnings.mail.send") as mock_ok:
            r_ok = process_subscription_expiry_warnings(now_utc=now)
            assert mock_ok.call_count == 1
            assert r_ok["emails_sent"] == 1
        db.session.refresh(disp)
        assert disp.delivery_status == "sent"
        assert disp.attempt_count == 5

        # Sent dispatch cannot be manually reconciled or resent
        with pytest.raises(ValueError, match="Only 'uncertain' dispatches"):
            reconcile_email_dispatch(sch.id, disp.id, "failed")
        with patch("services.subscription_warnings.mail.send") as mock_never:
            process_subscription_expiry_warnings(now_utc=now)
            assert mock_never.call_count == 0
