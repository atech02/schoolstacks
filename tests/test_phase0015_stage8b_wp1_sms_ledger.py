"""
Phase 0015 — Stage 8B Foundation + WP1: Monthly SMS Credit Ledger & Atomic Enforcement Tests.

All provider HTTP interactions are strictly mocked — zero real SMS calls are made.
Covers all 26 required WP1 test scenarios plus isolated migration 0015 upgrade/downgrade validation.
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import requests
import sqlalchemy as sa

from app import create_app
from extensions import db
from models import (
    School,
    SMSCreditReservation,
    SMSMessage,
    SMSMonthlyUsage,
    SMSSettings,
    utc_now,
)
from services.sms_service import (
    build_school_scoped_sms_message_key,
    get_or_create_monthly_sms_usage,
    get_plan_sms_allowance,
    get_school_monthly_sms_summary,
    get_sms_period_key,
    mark_sms_reservation_held,
    mark_sms_reservation_uncertain,
    normalize_sms_idempotency_key,
    release_sms_reservation,
    reserve_sms_credits,
    reset_sms_caches,
    send_school_sms,
    settle_sms_reservation,
)


@pytest.fixture()
def wp1_env():
    reset_sms_caches()
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "WTF_CSRF_ENABLED": False,
            "SECRET_KEY": "wp1-test-secret",
            "RATELIMIT_ENABLED": False,
            "SMS_PROVIDER": "spindle",
            "SMS_ENABLED": True,
            "SMS_DRY_RUN": False,
            "SPINDLE_SMS_API_KEY": "mock_wp1_spindle_key",
            "SPINDLE_SMS_BASE_URL": "https://sms.spindlesoftware.com/api",
            "SPINDLE_SMS_SENDER_ID": "PVT",
            "SPINDLE_SMS_DAILY_SCHOOL_CREDIT_LIMIT": 0,
            "IS_PRODUCTION": False,
        }
    )
    with app.app_context():
        db.create_all()
        now = utc_now()
        s_free = School(
            name="Free Trial School",
            subdomain="wp1free",
            email="free@school.zm",
            plan="free",
            is_active=True,
            trial_ends_at=now + datetime.timedelta(days=10),
        )
        s_starter = School(
            name="Starter School",
            subdomain="wp1starter",
            email="starter@school.zm",
            plan="starter",
            is_active=True,
            subscription_ends_at=now + datetime.timedelta(days=30),
        )
        s_growth = School(
            name="Growth School",
            subdomain="wp1growth",
            email="growth@school.zm",
            plan="growth",
            is_active=True,
            subscription_ends_at=now + datetime.timedelta(days=30),
        )
        s_enterprise = School(
            name="Enterprise School",
            subdomain="wp1ent",
            email="ent@school.zm",
            plan="enterprise",
            is_active=True,
            subscription_ends_at=now + datetime.timedelta(days=30),
        )
        s_expired = School(
            name="Expired School",
            subdomain="wp1exp",
            email="exp@school.zm",
            plan="growth",
            is_active=True,
            trial_ends_at=now - datetime.timedelta(days=20),
            subscription_ends_at=now - datetime.timedelta(minutes=5),
        )
        db.session.add_all([s_free, s_starter, s_growth, s_enterprise, s_expired])
        db.session.flush()

        for sch in (s_free, s_starter, s_growth, s_enterprise, s_expired):
            db.session.add(
                SMSSettings(
                    school_id=sch.id,
                    is_enabled=True,
                    sender_id="PVT",
                    provider="spindle",
                )
            )
        db.session.commit()

        yield app, {
            "free_id": s_free.id,
            "starter_id": s_starter.id,
            "growth_id": s_growth.id,
            "enterprise_id": s_enterprise.id,
            "expired_id": s_expired.id,
        }
        db.session.remove()
        db.drop_all()
    reset_sms_caches()


def _mock_response(status_code: int, payload: dict):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


# ── 1–8. Allowance & Monthly Accounting ───────────────────────────────────────

def test_01_to_04_plan_allowances_balance_and_exact_boundary(wp1_env):
    app, ids = wp1_env
    with app.app_context():
        expected = {
            "free_id": Decimal("100.0000"),
            "starter_id": Decimal("500.0000"),
            "growth_id": Decimal("2000.0000"),
            "enterprise_id": Decimal("5000.0000"),
        }
        for key, allow in expected.items():
            usage = get_or_create_monthly_sms_usage(ids[key], period_key="2026-12")
            db.session.commit()
            assert Decimal(str(usage.allowance_credits)) == allow
            assert usage.available_credits == allow

        # Exact boundary: Free school has 100 credits -> reserving 100 succeeds, reserving 1 more fails
        ok_res = reserve_sms_credits(
            ids["free_id"], Decimal("100"), "boundary-ok-1", period_key="2026-12"
        )
        assert ok_res["ok"] is True
        assert ok_res["usage"].available_credits == Decimal("0.0000")

        over_res = reserve_sms_credits(
            ids["free_id"], Decimal("1"), "boundary-over-2", period_key="2026-12"
        )
        assert over_res["ok"] is False
        assert over_res["code"] == "MONTHLY_SMS_ALLOWANCE_EXCEEDED"


def test_05_inactive_subscription_cannot_consume_credits(wp1_env):
    app, ids = wp1_env
    with app.app_context():
        out = reserve_sms_credits(
            ids["expired_id"], Decimal("1"), "exp-key-1", period_key="2026-12"
        )
        assert out["ok"] is False
        assert out["code"] == "SUBSCRIPTION_INACTIVE"

        with patch("requests.post") as mock_post:
            rec = send_school_sms(
                school_id=ids["expired_id"],
                to_phone="0977112233",
                message="Should not send",
                idempotency_key="exp-send-1",
            )
            assert rec.status == "failed"
            assert "inactive or expired" in (rec.error_message or "").lower()
            assert mock_post.call_count == 0


def test_06_to_08_upgrade_downgrade_and_no_rollover(wp1_env):
    app, ids = wp1_env
    with app.app_context():
        school = db.session.get(School, ids["free_id"])
        # Consume 40 credits in 2026-12 on free (100 allowance -> 60 available)
        r = reserve_sms_credits(school.id, Decimal("40"), "upg-1", period_key="2026-12")
        settle_sms_reservation(school.id, r["reservation"].id, Decimal("40"))

        # Upgrade to starter (500) mid-month -> allowance rises immediately, consumed stays 40
        school.plan = "starter"
        school.subscription_ends_at = utc_now() + datetime.timedelta(days=30)
        db.session.commit()

        u_upg = get_or_create_monthly_sms_usage(school.id, period_key="2026-12", lock=True)
        db.session.commit()
        assert Decimal(str(u_upg.allowance_credits)) == Decimal("500.0000")
        assert Decimal(str(u_upg.consumed_credits)) == Decimal("40.0000")
        assert u_upg.available_credits == Decimal("460.0000")

        # Downgrade back to free mid-month -> current period keeps 500 allowance (no premature cut)
        school.plan = "free"
        db.session.commit()
        u_down_same = get_or_create_monthly_sms_usage(school.id, period_key="2026-12", lock=True)
        db.session.commit()
        assert Decimal(str(u_down_same.allowance_credits)) == Decimal("500.0000")

        # Next calendar month (2027-01): downgrade takes effect (100), and unused 460 do NOT roll over
        u_next = get_or_create_monthly_sms_usage(school.id, period_key="2027-01", lock=True)
        db.session.commit()
        assert Decimal(str(u_next.allowance_credits)) == Decimal("100.0000")
        assert Decimal(str(u_next.bonus_credits)) == Decimal("0.0000")
        assert Decimal(str(u_next.consumed_credits)) == Decimal("0.0000")
        assert u_next.available_credits == Decimal("100.0000")

        # School-local calendar month period key (Africa/Lusaka UTC+2: 2026-12-31 22:30 UTC -> 2027-01)
        boundary_utc = datetime.datetime(2026, 12, 31, 22, 30, tzinfo=datetime.timezone.utc)
        assert get_sms_period_key(school=school, now_utc=boundary_utc) == "2027-01"


# ── 9–17. Reservation, Settlement, Idempotency & State Transitions ────────────

def test_09_to_17_reservation_settlement_release_held_uncertain_and_transitions(wp1_env):
    app, ids = wp1_env
    sid = ids["starter_id"]  # 500 allowance
    with app.app_context():
        # 9–11. Reserve 3, settle actual 1.5 -> consumed=1.5, released=1.5, reserved=0
        r1 = reserve_sms_credits(sid, Decimal("3"), "tx-settle-1", period_key="2026-12")
        assert r1["ok"] is True
        assert Decimal(str(r1["usage"].reserved_credits)) == Decimal("3.0000")

        s1 = settle_sms_reservation(
            sid, r1["reservation"].id, Decimal("1.5"), provider_message_id="sp-msg-1"
        )
        assert s1.status == "settled"
        assert Decimal(str(s1.settled_credits)) == Decimal("1.5000")
        assert s1.provider_message_id == "sp-msg-1"
        summary = get_school_monthly_sms_summary(sid, period_key="2026-12")
        assert summary["reserved_credits"] == Decimal("0.0000")
        assert summary["consumed_credits"] == Decimal("1.5000")
        assert summary["released_credits"] == Decimal("1.5000")
        assert summary["available_credits"] == Decimal("498.5000")

        # 15 & 17. Duplicate settlement or invalid transition from settled is rejected
        with pytest.raises(ValueError, match="Invalid SMS credit reservation state transition"):
            settle_sms_reservation(sid, s1.id, Decimal("1.5"))
        with pytest.raises(ValueError, match="Invalid SMS credit reservation state transition"):
            release_sms_reservation(sid, s1.id)

        # 16. Duplicate idempotency key does not create second reservation or double-reserve
        dup = reserve_sms_credits(sid, Decimal("3"), "tx-settle-1", period_key="2026-12")
        assert dup["ok"] is True
        assert dup["duplicate"] is True
        assert dup["reservation"].id == s1.id
        assert get_school_monthly_sms_summary(sid, period_key="2026-12")["reserved_credits"] == Decimal("0.0000")

        # 12. Definitive failure releases full reservation
        r2 = reserve_sms_credits(sid, Decimal("2"), "tx-fail-2", period_key="2026-12")
        rel2 = release_sms_reservation(sid, r2["reservation"].id)
        assert rel2.status == "released"
        assert get_school_monthly_sms_summary(sid, period_key="2026-12")["reserved_credits"] == Decimal("0.0000")
        assert get_school_monthly_sms_summary(sid, period_key="2026-12")["consumed_credits"] == Decimal("1.5000")
        with pytest.raises(ValueError, match="Invalid SMS credit reservation state transition"):
            release_sms_reservation(sid, rel2.id)

        # 13. Held-for-review retains reserved credits
        r3 = reserve_sms_credits(sid, Decimal("4"), "tx-held-3", period_key="2026-12")
        held3 = mark_sms_reservation_held(sid, r3["reservation"].id, provider_message_id="sp-held-3")
        assert held3.status == "held_for_review"
        assert get_school_monthly_sms_summary(sid, period_key="2026-12")["reserved_credits"] == Decimal("4.0000")

        # 14. Uncertain outcome retains reserved credits
        r4 = reserve_sms_credits(sid, Decimal("5"), "tx-unc-4", period_key="2026-12")
        unc4 = mark_sms_reservation_uncertain(sid, r4["reservation"].id)
        assert unc4.status == "uncertain"
        assert get_school_monthly_sms_summary(sid, period_key="2026-12")["reserved_credits"] == Decimal("9.0000")


# ── 18–20. Daily Cap Interaction & No Double-Counting ─────────────────────────

def test_18_to_20_daily_cap_and_monthly_ledger_no_double_counting(wp1_env):
    app, ids = wp1_env
    app.config["SPINDLE_SMS_DAILY_SCHOOL_CREDIT_LIMIT"] = 2
    sid = ids["starter_id"]  # 500 monthly allowance, 2 daily velocity cap

    ok_resp = _mock_response(200, {"success": True, "credits_used": 2, "message_id": "sp-cap-1"})
    with app.app_context():
        with patch("requests.post", return_value=ok_resp) as mock_post:
            m1 = send_school_sms(
                school_id=sid,
                to_phone="0977112233",
                message="First live message",
                idempotency_key="cap-msg-1",
            )
            assert m1.status == "sent"
            assert m1.cost == 2.0

            # Second message blocked by daily cap (2), NOT monthly (498 left), with 0 extra provider calls
            m2 = send_school_sms(
                school_id=sid,
                to_phone="0977112233",
                message="Second live message",
                idempotency_key="cap-msg-2",
            )
            assert m2.status == "failed"
            assert "Daily school SMS credit limit" in (m2.error_message or "")
            assert mock_post.call_count == 1

        # Monthly ledger counts the first message exactly once (2.0000), not double-counted
        summary = get_school_monthly_sms_summary(sid)
        assert summary["consumed_credits"] == Decimal("2.0000")
        assert summary["reserved_credits"] == Decimal("0.0000")
        assert summary["available_credits"] == Decimal("498.0000")


# ── 21–23. Tenant Isolation ───────────────────────────────────────────────────

def test_21_to_23_tenant_isolation_for_reservations_and_usage(wp1_env):
    app, ids = wp1_env
    s1 = ids["free_id"]
    s2 = ids["starter_id"]
    with app.app_context():
        r1 = reserve_sms_credits(s1, Decimal("5"), "shared-key-xyz", period_key="2026-12")
        assert r1["ok"] is True

        # School 2 cannot settle or release School 1's reservation
        with pytest.raises(ValueError, match="not found for this school"):
            settle_sms_reservation(s2, r1["reservation"].id, Decimal("5"))
        with pytest.raises(ValueError, match="not found for this school"):
            release_sms_reservation(s2, r1["reservation"].id)

        # School 2 using the same idempotency_key creates its OWN isolated reservation (does not touch School 1)
        r2 = reserve_sms_credits(s2, Decimal("3"), "shared-key-xyz", period_key="2026-12")
        assert r2["ok"] is True
        assert r2["duplicate"] is False
        assert r2["reservation"].id != r1["reservation"].id
        assert r2["reservation"].school_id == s2

        # Monthly usage queries are strictly school-scoped
        sum1 = get_school_monthly_sms_summary(s1, period_key="2026-12")
        sum2 = get_school_monthly_sms_summary(s2, period_key="2026-12")
        assert sum1["reserved_credits"] == Decimal("5.0000")
        assert sum2["reserved_credits"] == Decimal("3.0000")


# ── 24–26. Failure Handling, Timeout Uncertain & Precision + Dry-Run ──────────

def test_24_to_26_timeout_uncertain_settlement_db_error_precision_and_dry_run(wp1_env):
    app, ids = wp1_env
    sid = ids["growth_id"]

    with app.app_context():
        # 24. Provider timeout keeps reservation in `uncertain` and retains reserved credits
        with patch("requests.post", side_effect=requests.exceptions.Timeout("read timed out")):
            m_timeout = send_school_sms(
                school_id=sid,
                to_phone="0977112233",
                message="Timeout message",
                idempotency_key="timeout-key-1",
            )
        assert m_timeout.status == "failed"
        res_unc = SMSCreditReservation.query.filter_by(
            school_id=sid, idempotency_key="timeout-key-1"
        ).first()
        assert res_unc is not None
        assert res_unc.status == "uncertain"
        assert get_school_monthly_sms_summary(sid)["reserved_credits"] == Decimal("1.0000")

        # Retrying the same uncertain idempotency key does NOT call Spindle again or double-reserve
        with patch("requests.post") as mock_retry_post:
            m_retry = send_school_sms(
                school_id=sid,
                to_phone="0977112233",
                message="Timeout message",
                idempotency_key="timeout-key-1",
            )
            assert mock_retry_post.call_count == 0
            assert m_retry.id == m_timeout.id

        # 26. Fractional provider credit precision is preserved without binary float drift
        frac_resp = _mock_response(200, {"success": True, "credits_used": "1.255", "message_id": "sp-frac-1"})
        with patch("requests.post", return_value=frac_resp):
            m_frac = send_school_sms(
                school_id=sid,
                to_phone="0977223344",
                message="A" * 200,  # 2 segments reserved, 1.255 actual charged
                idempotency_key="frac-key-1",
            )
        assert m_frac.status == "sent"
        res_frac = SMSCreditReservation.query.filter_by(
            school_id=sid, idempotency_key="frac-key-1"
        ).first()
        assert res_frac.status == "settled"
        assert Decimal(str(res_frac.settled_credits)) == Decimal("1.2550")
        summary = get_school_monthly_sms_summary(sid)
        assert summary["consumed_credits"] == Decimal("1.2550")
        assert summary["released_credits"] == Decimal("0.7450")

        # 25. DB settlement failure rolls back and raises (never silently returns success)
        ok_resp = _mock_response(200, {"success": True, "credits_used": 1, "message_id": "sp-dberr-1"})
        with patch("requests.post", return_value=ok_resp):
            with patch("services.sms_service.settle_sms_reservation", side_effect=RuntimeError("DB write lost")):
                with pytest.raises(RuntimeError, match="DB write lost"):
                    send_school_sms(
                        school_id=sid,
                        to_phone="0977334455",
                        message="Settlement failure test",
                        idempotency_key="dberr-key-1",
                    )
        # Reservation remains `reserved` (not falsely marked settled) and SMSMessage was rolled back
        res_err = SMSCreditReservation.query.filter_by(
            school_id=sid, idempotency_key="dberr-key-1"
        ).first()
        assert res_err is not None and res_err.status == "reserved"
        assert SMSMessage.query.filter_by(school_id=sid, idempotency_key="dberr-key-1").first() is None

        # Dry-run sends never consume real monthly credits or create reservations
        app.config["SMS_DRY_RUN"] = True
        before = get_school_monthly_sms_summary(sid)
        m_dry = send_school_sms(
            school_id=sid,
            to_phone="0977445566",
            message="Dry run check",
            idempotency_key="dry-key-1",
        )
        assert m_dry.status == "sent"
        assert m_dry["dry_run"] is True
        after = get_school_monthly_sms_summary(sid)
        assert after["consumed_credits"] == before["consumed_credits"]
        assert after["reserved_credits"] == before["reserved_credits"]
        assert SMSCreditReservation.query.filter_by(school_id=sid, idempotency_key="dry-key-1").first() is None


# ── Migration 0015 Isolated Upgrade / Downgrade Verification ──────────────────

def test_migration_0015_upgrade_and_downgrade_isolated_sqlite(tmp_path):
    """Verify migration 0015 creates ONLY WP1 tables cleanly and downgrades cleanly in an isolated SQLite DB."""
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mig_path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0015_phase0015_stage8b_sms_expiry_report_assets.py"
    )
    spec = importlib.util.spec_from_file_location("mig_0015", mig_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.revision == "0015_phase0015_stage8b_sms_expiry_report_assets"
    assert mod.down_revision == "0014_phase0014_boarding_staff"

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig0015.db'}")
    with engine.begin() as conn:
        # Minimal prerequisite parent tables for FK definitions
        conn.execute(sa.text("CREATE TABLE schools (id INTEGER PRIMARY KEY)"))
        conn.execute(sa.text("CREATE TABLE sms_messages (id INTEGER PRIMARY KEY)"))

        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()

        insp = sa.inspect(conn)
        tables = set(insp.get_table_names())
        assert "sms_monthly_usage" in tables
        assert "sms_credit_reservations" in tables
        # WP2 and WP3 tables must NOT be created in this task
        assert "subscription_expiry_warnings" not in tables
        assert "school_report_card_assets" not in tables

        # Idempotent re-run of upgrade() succeeds cleanly
        with Operations.context(ctx):
            mod.upgrade()

        # Downgrade drops both WP1 tables cleanly
        with Operations.context(ctx):
            mod.downgrade()

        insp_after = sa.inspect(conn)
        tables_after = set(insp_after.get_table_names())
        assert "sms_monthly_usage" not in tables_after
        assert "sms_credit_reservations" not in tables_after
    engine.dispose()


# ── WP1-F1, WP1-F2, WP1-F3, WP1-F4 Targeted Polish Regression Tests ──────────

def test_wp1_f1_cross_school_shared_idempotency_key_end_to_end(wp1_env):
    """WP1-F1: Two schools using the same caller-supplied idempotency_key both dispatch & settle cleanly."""
    app, ids = wp1_env
    s_a = ids["free_id"]
    s_b = ids["starter_id"]
    shared_key = "shared-request-001"

    ok_resp = _mock_response(200, {"success": True, "credits_used": 1, "message_id": "sp-shared-ok"})
    with app.app_context():
        with patch("requests.post", return_value=ok_resp) as mock_post:
            msg_a = send_school_sms(
                school_id=s_a,
                to_phone="0977111111",
                message="Hello from School A",
                idempotency_key=shared_key,
            )
            msg_b = send_school_sms(
                school_id=s_b,
                to_phone="0977222222",
                message="Hello from School B",
                idempotency_key=shared_key,
            )
            assert msg_a.status == "sent"
            assert msg_b.status == "sent"
            assert msg_a.id != msg_b.id
            assert mock_post.call_count == 2

            # Both reservations are settled independently with the caller's normalized key
            res_a = SMSCreditReservation.query.filter_by(school_id=s_a, idempotency_key=shared_key).first()
            res_b = SMSCreditReservation.query.filter_by(school_id=s_b, idempotency_key=shared_key).first()
            assert res_a is not None and res_a.status == "settled" and res_a.sms_message_id == msg_a.id
            assert res_b is not None and res_b.status == "settled" and res_b.sms_message_id == msg_b.id

            # Each school's ledger is updated independently
            assert get_school_monthly_sms_summary(s_a)["consumed_credits"] == Decimal("1.0000")
            assert get_school_monthly_sms_summary(s_b)["consumed_credits"] == Decimal("1.0000")

            # Repeating School A and School B does not dispatch or charge twice
            rep_a = send_school_sms(
                school_id=s_a,
                to_phone="0977111111",
                message="Hello from School A",
                idempotency_key=shared_key,
            )
            rep_b = send_school_sms(
                school_id=s_b,
                to_phone="0977222222",
                message="Hello from School B",
                idempotency_key=shared_key,
            )
            assert rep_a.id == msg_a.id
            assert rep_b.id == msg_b.id
            assert mock_post.call_count == 2
            assert get_school_monthly_sms_summary(s_a)["consumed_credits"] == Decimal("1.0000")
            assert get_school_monthly_sms_summary(s_b)["consumed_credits"] == Decimal("1.0000")


def test_wp1_f2_sticky_timeout_uncertainty_across_5xx_retry_vs_definitive_failure(wp1_env):
    """WP1-F2: Attempt 1 Timeout + Attempt 2 HTTP 500 stays uncertain; pure 500/400 releases credits."""
    app, ids = wp1_env
    sid = ids["growth_id"]
    resp_500 = _mock_response(500, {"error": "Internal provider error"})

    with app.app_context():
        # 1. Timeout on attempt 1, HTTP 500 on attempt 2 -> MUST stay `uncertain` and retain reserved credits
        with patch(
            "requests.post",
            side_effect=[requests.exceptions.Timeout("read timed out"), resp_500],
        ) as mock_post:
            msg_mixed = send_school_sms(
                school_id=sid,
                to_phone="0977112233",
                message="Timeout then 500",
                idempotency_key="sticky-uncertain-1",
            )
            assert mock_post.call_count == 2
            assert msg_mixed.status == "failed"

        res_mixed = SMSCreditReservation.query.filter_by(
            school_id=sid, idempotency_key="sticky-uncertain-1"
        ).first()
        assert res_mixed is not None
        assert res_mixed.status == "uncertain"
        assert get_school_monthly_sms_summary(sid)["reserved_credits"] == Decimal("1.0000")

        # 2. Definitive failure without any preceding timeout (HTTP 400) -> releases credits
        resp_400 = _mock_response(400, {"error": "Bad request"})
        with patch("requests.post", return_value=resp_400):
            msg_def = send_school_sms(
                school_id=sid,
                to_phone="0977112233",
                message="Definitive 400",
                idempotency_key="definitive-fail-1",
            )
            assert msg_def.status == "failed"

        res_def = SMSCreditReservation.query.filter_by(
            school_id=sid, idempotency_key="definitive-fail-1"
        ).first()
        assert res_def is not None
        assert res_def.status == "released"
        # Reserved credits still only 1.0000 from sticky-uncertain-1
        assert get_school_monthly_sms_summary(sid)["reserved_credits"] == Decimal("1.0000")


def test_wp1_f3_idempotency_key_normalization_whitespace_length_empty_and_cross_school(wp1_env):
    """WP1-F3: Consistent normalization for whitespace, >100-char keys, empty keys, and cross-school keys."""
    app, ids = wp1_env
    s_a = ids["free_id"]
    s_b = ids["starter_id"]

    # Unit checks on normalization helper
    assert normalize_sms_idempotency_key(None) is None
    assert normalize_sms_idempotency_key("   ") is None
    assert normalize_sms_idempotency_key("  key-abc  ") == "key-abc"

    long_a = "L" * 150 + "-alpha"
    long_b = "L" * 150 + "-beta"
    norm_a = normalize_sms_idempotency_key(long_a)
    norm_b = normalize_sms_idempotency_key(long_b)
    assert len(norm_a) == 100 and len(norm_b) == 100
    assert norm_a != norm_b  # deterministic hash prevents silent truncation collision
    assert len(build_school_scoped_sms_message_key(s_a, norm_a)) <= 100

    ok_resp = _mock_response(200, {"success": True, "credits_used": 1, "message_id": "sp-norm-1"})
    with app.app_context():
        # Empty key rejected by reserve_sms_credits directly
        with pytest.raises(ValueError, match="idempotency_key is required"):
            reserve_sms_credits(s_a, Decimal("1"), "   ")

        with patch("requests.post", return_value=ok_resp) as mock_post:
            # Whitespace-padded key and trimmed key deduplicate for the same school
            m1 = send_school_sms(
                school_id=s_a,
                to_phone="0977111111",
                message="Trim test",
                idempotency_key="  padded-key-01  ",
            )
            m2 = send_school_sms(
                school_id=s_a,
                to_phone="0977111111",
                message="Trim test",
                idempotency_key="padded-key-01",
            )
            assert m1.id == m2.id
            assert mock_post.call_count == 1

            # Same normalized padded key succeeds independently for School B
            m_b = send_school_sms(
                school_id=s_b,
                to_phone="0977222222",
                message="Trim test B",
                idempotency_key="  padded-key-01 ",
            )
            assert m_b.status == "sent"
            assert m_b.id != m1.id
            assert mock_post.call_count == 2

            # Over-length key (>100 chars) succeeds cleanly across both schools without DB truncation error
            ml_a = send_school_sms(
                school_id=s_a,
                to_phone="0977111111",
                message="Long key A",
                idempotency_key=long_a,
            )
            ml_b = send_school_sms(
                school_id=s_b,
                to_phone="0977222222",
                message="Long key B",
                idempotency_key=long_a,
            )
            assert ml_a.status == "sent" and ml_b.status == "sent"
            assert len(ml_a.idempotency_key) <= 100 and len(ml_b.idempotency_key) <= 100
            assert mock_post.call_count == 4


def test_wp1_f4_read_only_summary_reflects_upgrade_without_db_mutation(wp1_env):
    """WP1-F4: Summary reflects mid-month upgrade immediately without DB writes, preserves downgrade & expiry safety."""
    app, ids = wp1_env
    sid = ids["starter_id"]  # starts on starter (500)
    with app.app_context():
        # Create stored Starter usage row with 25 consumed and 5 reserved
        r1 = reserve_sms_credits(sid, Decimal("25"), "f4-consumed", period_key="2026-12")
        settle_sms_reservation(sid, r1["reservation"].id, Decimal("25"))
        r2 = reserve_sms_credits(sid, Decimal("5"), "f4-reserved", period_key="2026-12")
        assert r2["ok"] is True

        # Upgrade school to Growth (2,000) without sending another SMS
        school = db.session.get(School, sid)
        school.plan = "growth"
        db.session.commit()

        # Summary reports effective allowance 2,000 and available 1,970 WITHOUT mutating stored usage row
        summary = get_school_monthly_sms_summary(sid, period_key="2026-12")
        assert summary["subscription_active"] is True
        assert summary["allowance_credits"] == Decimal("2000.0000")
        assert summary["consumed_credits"] == Decimal("25.0000")
        assert summary["reserved_credits"] == Decimal("5.0000")
        assert summary["available_credits"] == Decimal("1970.0000")

        # Verify DB row was NOT mutated by read-only summary call
        stored_row = SMSMonthlyUsage.query.filter_by(school_id=sid, period_key="2026-12").first()
        assert Decimal(str(stored_row.allowance_credits)) == Decimal("500.0000")

        # Downgrade to Free mid-month does NOT reduce stored 500 allowance prematurely
        school.plan = "free"
        school.trial_ends_at = utc_now() + datetime.timedelta(days=10)
        db.session.commit()
        down_summary = get_school_monthly_sms_summary(sid, period_key="2026-12")
        assert down_summary["allowance_credits"] == Decimal("500.0000")
        assert down_summary["available_credits"] == Decimal("470.0000")

        # Expired school summary marks subscription_active=False and available_credits=0
        exp_summary = get_school_monthly_sms_summary(ids["expired_id"], period_key="2026-12")
        assert exp_summary["subscription_active"] is False
        assert exp_summary["available_credits"] == Decimal("0.0000")


# ── WP4-1, WP4-2, WP4-3 Targeted Regression Tests ────────────────────────────

def test_wp4_1_sticky_timeout_uncertainty_all_retry_outcomes(wp1_env):
    """WP4-1: Earlier timeout stays sticky across ALL subsequent failure codes and sets prior_timeout on recovery."""
    from services.sms_service import get_sms_client

    app, ids = wp1_env
    sid = ids["growth_id"]

    with app.app_context():
        client = get_sms_client()

        # 1. Timeout -> every non-success early-return branch MUST stay uncertain and NOT release credits
        post_timeout_failures = [
            ("to-500", _mock_response(500, {"error": "Server error"})),
            ("to-402", _mock_response(402, {"error": "Insufficient credits"})),
            ("to-429", _mock_response(429, {"error": "Rate limit"})),
            ("to-400", _mock_response(400, {"error": "Bad request"})),
            ("to-403", _mock_response(403, {"error": "Forbidden"})),
            ("to-422", _mock_response(422, {"reasons": ["blocked"]})),
            ("to-302", _mock_response(302, {})),
            ("to-200-false", _mock_response(200, {"success": False, "error": "Rejected"})),
            ("to-207-allfail", _mock_response(207, {"failed_contacts": ["260977112233"], "credits_used": 0})),
        ]
        expected_reserved = Decimal("0.0000")
        for key, second_resp in post_timeout_failures:
            with patch("requests.post", side_effect=[requests.exceptions.Timeout("timeout"), second_resp]):
                rec = send_school_sms(
                    school_id=sid,
                    to_phone="0977112233",
                    message=f"Case {key}",
                    idempotency_key=key,
                )
            assert rec.status in ("failed", "blocked")
            res = SMSCreditReservation.query.filter_by(school_id=sid, idempotency_key=key).first()
            assert res is not None and res.status == "uncertain", f"{key} must remain uncertain, got {res.status if res else None}"
            expected_reserved += Decimal("1.0000")

        # 2. Timeout -> Timeout stays uncertain
        with patch("requests.post", side_effect=[requests.exceptions.Timeout("t1"), requests.exceptions.Timeout("t2")]):
            send_school_sms(school_id=sid, to_phone="0977112233", message="Double timeout", idempotency_key="to-to")
        res_toto = SMSCreditReservation.query.filter_by(school_id=sid, idempotency_key="to-to").first()
        assert res_toto.status == "uncertain"
        expected_reserved += Decimal("1.0000")
        assert get_school_monthly_sms_summary(sid)["reserved_credits"] == expected_reserved

        # 3. Pure failures WITHOUT prior timeout (500->500, 402, 429) release credits cleanly
        with patch("requests.post", side_effect=[_mock_response(500, {"error": "e1"}), _mock_response(500, {"error": "e2"})]):
            send_school_sms(school_id=sid, to_phone="0977112233", message="500 twice", idempotency_key="pure-500")
        assert SMSCreditReservation.query.filter_by(school_id=sid, idempotency_key="pure-500").first().status == "released"

        with patch("requests.post", return_value=_mock_response(402, {"error": "No credits"})):
            send_school_sms(school_id=sid, to_phone="0977112233", message="Pure 402", idempotency_key="pure-402")
        assert SMSCreditReservation.query.filter_by(school_id=sid, idempotency_key="pure-402").first().status == "released"

        with patch("requests.post", return_value=_mock_response(429, {"error": "Rate limit"})):
            out_429 = client.send_batch(["0977112233"], "Pure 429")
            assert out_429["rate_limited"] is True and out_429["uncertain"] is False

        # 4. Retry-recovered successes (Timeout -> 200, 202, 207) preserve prior_timeout=True AND settle/hold cleanly
        with patch(
            "requests.post",
            side_effect=[requests.exceptions.Timeout("t1"), _mock_response(200, {"success": True, "credits_used": 1, "message_id": "m200"})],
        ):
            r200 = client.send_batch(["0977112233"], "Recover 200")
            assert r200["success"] is True and r200["status"] == "sent" and r200["prior_timeout"] is True

        with patch(
            "requests.post",
            side_effect=[requests.exceptions.Timeout("t1"), _mock_response(200, {"success": True, "credits_used": 1, "message_id": "m200-s"})],
        ):
            rec_200 = send_school_sms(school_id=sid, to_phone="0977112233", message="Settle 200", idempotency_key="rec-200")
            assert rec_200.status == "sent"
        assert SMSCreditReservation.query.filter_by(school_id=sid, idempotency_key="rec-200").first().status == "settled"

        with patch(
            "requests.post",
            side_effect=[requests.exceptions.Timeout("t1"), _mock_response(202, {"credits_used": 1, "message_id": "m202"})],
        ):
            r202 = client.send_batch(["0977112233"], "Recover 202")
            assert r202["success"] is True and r202["status"] == "held_for_review" and r202["prior_timeout"] is True

        with patch(
            "requests.post",
            side_effect=[requests.exceptions.Timeout("t1"), _mock_response(202, {"credits_used": 1, "message_id": "m202-s"})],
        ):
            rec_202 = send_school_sms(school_id=sid, to_phone="0977112233", message="Hold 202", idempotency_key="rec-202")
            assert rec_202.status == "held_for_review"
        assert SMSCreditReservation.query.filter_by(school_id=sid, idempotency_key="rec-202").first().status == "held_for_review"

        with patch(
            "requests.post",
            side_effect=[requests.exceptions.Timeout("t1"), _mock_response(207, {"failed_contacts": [], "credits_used": 1, "message_id": "m207"})],
        ):
            r207 = client.send_batch(["0977112233"], "Recover 207")
            assert r207["success"] is True and r207["partial"] is True and r207["prior_timeout"] is True and r207["uncertain"] is False


def test_wp4_3_single_boundary_idempotency_normalization_and_direct_call_safety(wp1_env):
    """WP4-3: send_school_sms normalizes once at entry; direct reserve_sms_credits retains full validation."""
    import services.sms_service as sms_mod

    app, ids = wp1_env
    sid = ids["starter_id"]
    ok_resp = _mock_response(200, {"success": True, "credits_used": 1, "message_id": "sp-wp43"})

    with app.app_context():
        real_norm = sms_mod.normalize_sms_idempotency_key
        with patch("services.sms_service.normalize_sms_idempotency_key", wraps=real_norm) as spy_norm:
            with patch("requests.post", return_value=ok_resp):
                msg = send_school_sms(
                    school_id=sid,
                    to_phone="0977112233",
                    message="Single norm check",
                    idempotency_key="  wp43-padded-key  ",
                )
                assert msg.status == "sent"
                # Normalized exactly ONCE at send_school_sms boundary (NOT redundantly inside reserve_sms_credits)
                assert spy_norm.call_count == 1

        res = SMSCreditReservation.query.filter_by(school_id=sid, idempotency_key="wp43-padded-key").first()
        assert res is not None and res.sms_message_id == msg.id
        assert msg.idempotency_key == build_school_scoped_sms_message_key(sid, "wp43-padded-key")

        # Direct caller passing is_normalized=True with unnormalized/oversized value is rejected
        with pytest.raises(ValueError, match="Pre-normalized idempotency_key"):
            reserve_sms_credits(sid, Decimal("1"), "  untrimmed  ", is_normalized=True)
        with pytest.raises(ValueError, match="Pre-normalized idempotency_key"):
            reserve_sms_credits(sid, Decimal("1"), "X" * 101, is_normalized=True)

        # Direct caller (default is_normalized=False) still normalizes and compacts safely
        long_key = "Z" * 140 + "-direct"
        direct_out = reserve_sms_credits(sid, Decimal("1"), f"  {long_key}  ")
        assert direct_out["ok"] is True
        assert direct_out["reservation"].idempotency_key == real_norm(long_key)


def test_wp4_2_admin_api_monthly_sms_summary_scoping_upgrades_and_readonly(wp1_env):
    """WP4-2: Admin API exposes read-only school-scoped monthly SMS summary reflecting upgrades immediately."""
    from werkzeug.security import generate_password_hash
    from models import User

    app, ids = wp1_env
    sid_starter = ids["starter_id"]
    sid_growth = ids["growth_id"]
    sid_expired = ids["expired_id"]

    with app.app_context():
        users = [
            User(school_id=sid_starter, username="adm_st", email="adm_st@t.zm", password_hash=generate_password_hash("Pass123!"), role="admin", is_verified=True),
            User(school_id=sid_starter, username="tch_st", email="tch_st@t.zm", password_hash=generate_password_hash("Pass123!"), role="teacher", is_verified=True),
            User(school_id=sid_starter, username="stu_st", email="stu_st@t.zm", password_hash=generate_password_hash("Pass123!"), role="student", is_verified=True),
            User(school_id=sid_starter, username="par_st", email="par_st@t.zm", password_hash=generate_password_hash("Pass123!"), role="parent", is_verified=True),
            User(school_id=None, username="sup_wp4", email="sup@t.zm", password_hash=generate_password_hash("Pass123!"), role="superadmin", is_verified=True),
        ]
        db.session.add_all(users)
        db.session.commit()

        # Seed 30 consumed + 10 reserved on Starter school
        r1 = reserve_sms_credits(sid_starter, Decimal("30"), "wp42-c1")
        settle_sms_reservation(sid_starter, r1["reservation"].id, Decimal("30"))
        reserve_sms_credits(sid_starter, Decimal("10"), "wp42-r1")

    def _login(client, uname, sub=None):
        body = {"username": uname, "password": "Pass123!"}
        if sub:
            body["school_subdomain"] = sub
        r = client.post("/api/auth/login", json=body)
        assert r.status_code == 200

    mock_bal = {"dry_run": True, "balance": 500, "provider_connected": False}
    mock_acct = {"low_balance": False, "sender_ids": [], "approved_sender_ids": [], "shared_sender": "PVT"}

    with patch("blueprints.api.get_sms_balance", return_value=mock_bal), patch(
        "blueprints.api.get_sms_account_info", return_value=mock_acct
    ):
        # Non-admin roles denied
        for uname in ("tch_st", "stu_st", "par_st"):
            c_no = app.test_client()
            _login(c_no, uname, "wp1starter")
            assert c_no.get("/api/admin/sms/balance").status_code == 403

        # Admin reads own active school summary; query param school_id cannot override tenant
        c_adm = app.test_client()
        _login(c_adm, "adm_st", "wp1starter")
        r_bal = c_adm.get(f"/api/admin/sms/balance?school_id={sid_growth}")
        assert r_bal.status_code == 200
        usage = r_bal.get_json()["monthly_sms_usage"]
        assert usage["plan"] == "starter"
        assert usage["subscription_active"] is True
        assert usage["allowance_credits"] == 500.0
        assert usage["consumed_credits"] == 30.0
        assert usage["reserved_credits"] == 10.0
        assert usage["available_credits"] == 460.0

    # Mid-month upgrade to Growth immediately reflects 2000 allowance WITHOUT DB mutation
        sch = db.session.get(School, sid_starter)
        sch.plan = "growth"
        db.session.commit()

        r_upg = c_adm.get("/api/admin/sms/balance")
        assert r_upg.status_code == 200
        usage_upg = r_upg.get_json()["monthly_sms_usage"]
        assert usage_upg["plan"] == "growth", f"Unexpected summary after upgrade: {usage_upg}"
        assert usage_upg["allowance_credits"] == 2000.0
        assert usage_upg["consumed_credits"] == 30.0
        assert usage_upg["reserved_credits"] == 10.0
        assert usage_upg["available_credits"] == 1960.0

        # Verify read-only: DB row allowance_credits was NOT mutated
        stored = SMSMonthlyUsage.query.filter_by(school_id=sid_starter).first()
        assert Decimal(str(stored.allowance_credits)) == Decimal("500.0000")

        # Superadmin without selected school gets None; WITH selected expired school gets subscription_active=False, available=0
        c_sup = app.test_client()
        _login(c_sup, "sup_wp4")
        assert c_sup.get("/api/admin/sms/balance").get_json()["monthly_sms_usage"] is None
        with c_sup.session_transaction() as sess:
            sess["selected_school_subdomain"] = "wp1exp"
        r_exp = c_sup.get("/api/admin/sms/balance")
        assert r_exp.status_code == 200
        exp_usage = r_exp.get_json()["monthly_sms_usage"]
        assert exp_usage["subscription_active"] is False
        assert exp_usage["available_credits"] == 0.0

