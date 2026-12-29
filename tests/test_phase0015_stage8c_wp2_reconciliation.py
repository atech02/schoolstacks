"""
Stage 8C / WP-8C-2 — Superadmin Reconciliation API/UI Tests.

Covers:
- Authentication, superadmin authorization, CSRF enforcement, Origin/Referer precedence,
  and production HTTPS origin enforcement.
- Strict tenant isolation: (school_id, record_id) scoping, cross-school 404 without leakage,
  linked-record ownership verification.
- SMS credit reservation state machine: settle, release, invalid/mismatched reason codes,
  duplicate-reconciliation rejection (409), zero SMS/network calls.
- Subscription-expiry warning email dispatch state machine: mark_sent, mark_failed,
  invalid/mismatched reason codes, duplicate-reconciliation rejection (409), zero SMTP calls,
  admin-only recipient preservation.
- Single-transaction atomicity & ActivityLog rollback verification.
- Simulator safety & frontend supported UI prop verification.

Note: Local tests execute on isolated SQLite, which validates query syntax and transaction
atomicity but cannot prove PostgreSQL multi-worker SELECT ... FOR UPDATE row-lock concurrency.
"""
from decimal import Decimal
import json
import os
import pytest
import requests

import app as app_module
from extensions import db, mail
from models import (
    ActivityLog,
    SMSCreditReservation,
    SMSMonthlyUsage,
    School,
    SubscriptionExpiryWarning,
    SubscriptionExpiryWarningDelivery,
    SubscriptionExpiryWarningEmailDispatch,
    User,
)
import services.reconciliation as recon_mod


@pytest.fixture
def recon_app(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERADMIN_EMAIL", raising=False)
    monkeypatch.delenv("SUPERADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    db_file = tmp_path / "wp8c2_reconciliation.db"
    app = app_module.create_app(
        {
            "APP_ENV": "development",
            "ENV": "development",
            "IS_PRODUCTION": False,
            "IS_STAGING": False,
            "TESTING": True,
            "WTF_CSRF_ENABLED": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file.as_posix()}",
            "DATABASE_URL_SOURCE": "SQLITE_DEFAULT",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "SECRET_KEY": "wp8c2-test-secret-key",
            "SMS_ENABLED": False,
            "SMS_DRY_RUN": True,
        }
    )

    with app.app_context():
        school_a = School(
            name="Alpha Academy",
            subdomain="alphaacademy",
            email="general@alpha.example",
            is_active=True,
        )
        school_b = School(
            name="Beta College",
            subdomain="betacollege",
            email="general@beta.example",
            is_active=True,
        )
        db.session.add_all([school_a, school_b])
        db.session.commit()

        users = [
            ("superadmin", "superadmin", None, "superadmin@recon.example"),
            ("admin_a", "admin", school_a.id, "principal.a@alpha.example"),
            ("teacher_a", "teacher", school_a.id, "teacher.a@alpha.example"),
            ("student_a", "student", school_a.id, "student.a@alpha.example"),
            ("parent_a", "parent", school_a.id, "parent.a@alpha.example"),
            ("admin_b", "admin", school_b.id, "principal.b@beta.example"),
        ]
        user_map = {}
        for username, role, sid, email in users:
            existing = User.query.filter_by(username=username, school_id=sid).first()
            if existing:
                existing.set_password("ReconPass123!")
                user_map[username] = existing
                continue
            u = User(
                school_id=sid,
                username=username,
                email=email,
                role=role,
                is_verified=True,
            )
            u.set_password("ReconPass123!")
            db.session.add(u)
            db.session.flush()
            user_map[username] = u
        db.session.commit()

        # Seed School A SMS monthly usage + 2 uncertain reservations + 1 reserved
        usage_a = SMSMonthlyUsage(
            school_id=school_a.id,
            period_key="2026-12",
            plan_at_snapshot="starter",
            allowance_credits=Decimal("500.0000"),
            bonus_credits=Decimal("0.0000"),
            consumed_credits=Decimal("10.0000"),
            reserved_credits=Decimal("9.0000"),
            released_credits=Decimal("0.0000"),
        )
        db.session.add(usage_a)
        db.session.flush()

        res_uncertain_settle = SMSCreditReservation(
            school_id=school_a.id,
            usage_id=usage_a.id,
            idempotency_key="recon-sms-settle-1",
            reserved_credits=Decimal("3.0000"),
            settled_credits=Decimal("0.0000"),
            status="uncertain",
        )
        res_uncertain_release = SMSCreditReservation(
            school_id=school_a.id,
            usage_id=usage_a.id,
            idempotency_key="recon-sms-release-2",
            reserved_credits=Decimal("4.0000"),
            settled_credits=Decimal("0.0000"),
            status="uncertain",
        )
        res_active_reserved = SMSCreditReservation(
            school_id=school_a.id,
            usage_id=usage_a.id,
            idempotency_key="recon-sms-reserved-3",
            reserved_credits=Decimal("2.0000"),
            settled_credits=Decimal("0.0000"),
            status="reserved",
        )
        db.session.add_all([res_uncertain_settle, res_uncertain_release, res_active_reserved])

        # Seed School A expiry warnings + uncertain & pending email dispatches
        warn_a1 = SubscriptionExpiryWarning(
            school_id=school_a.id,
            period_end_key="2027-01-05T00:00:00.000000Z",
            warning_type="paid_7d",
            plan_at_warning="starter",
        )
        warn_a2 = SubscriptionExpiryWarning(
            school_id=school_a.id,
            period_end_key="2027-01-12T00:00:00.000000Z",
            warning_type="trial_3d",
            plan_at_warning="free",
        )
        db.session.add_all([warn_a1, warn_a2])
        db.session.flush()

        disp_uncertain_sent = SubscriptionExpiryWarningEmailDispatch(
            warning_id=warn_a1.id,
            school_id=school_a.id,
            normalized_email="principal.a@alpha.example",
            delivery_status="uncertain",
            attempt_count=2,
            last_error="SMTP timeout after DATA",
        )
        disp_uncertain_fail = SubscriptionExpiryWarningEmailDispatch(
            warning_id=warn_a2.id,
            school_id=school_a.id,
            normalized_email="principal.a@alpha.example",
            delivery_status="uncertain",
            attempt_count=3,
            last_error="Stale sending claim exceeded TTL",
        )
        disp_pending = SubscriptionExpiryWarningEmailDispatch(
            warning_id=warn_a1.id,
            school_id=school_a.id,
            normalized_email="deputy.a@alpha.example",
            delivery_status="pending",
            attempt_count=0,
        )
        db.session.add_all([disp_uncertain_sent, disp_uncertain_fail, disp_pending])
        db.session.flush()

        deliv_1 = SubscriptionExpiryWarningDelivery(
            warning_id=warn_a1.id,
            school_id=school_a.id,
            user_id=user_map["admin_a"].id,
            recipient_username="admin_a",
            channel="email",
            email_dispatch_id=disp_uncertain_sent.id,
            recipient_email="principal.a@alpha.example",
            delivery_status="uncertain",
            attempt_count=2,
        )
        deliv_2 = SubscriptionExpiryWarningDelivery(
            warning_id=warn_a2.id,
            school_id=school_a.id,
            user_id=user_map["admin_a"].id,
            recipient_username="admin_a",
            channel="email",
            email_dispatch_id=disp_uncertain_fail.id,
            recipient_email="principal.a@alpha.example",
            delivery_status="uncertain",
            attempt_count=3,
        )
        db.session.add_all([deliv_1, deliv_2])
        db.session.commit()

        app._test_ids = {
            "school_a_id": school_a.id,
            "school_b_id": school_b.id,
            "usage_a_id": usage_a.id,
            "res_settle_id": res_uncertain_settle.id,
            "res_release_id": res_uncertain_release.id,
            "res_reserved_id": res_active_reserved.id,
            "disp_sent_id": disp_uncertain_sent.id,
            "disp_fail_id": disp_uncertain_fail.id,
            "disp_pending_id": disp_pending.id,
        }

        yield app

        db.session.remove()
        db.engine.dispose()


def _login_and_csrf(client, username: str) -> str:
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": "ReconPass123!"},
    )
    assert resp.status_code == 200
    boot = client.get("/api/bootstrap")
    assert boot.status_code == 200
    return boot.get_json()["csrf_token"]


# ──────────────────────────────────────────────────────────────────────
# 1. Authentication, Authorization, CSRF & Origin/Referer Security
# ──────────────────────────────────────────────────────────────────────


def test_reconciliation_endpoints_reject_unauthenticated_and_non_superadmin(recon_app):
    ids = recon_app._test_ids
    client = recon_app.test_client()

    # Unauthenticated
    assert client.get("/api/superadmin/reconciliation/sms-reservations").status_code in (401, 302)
    assert client.get("/api/superadmin/reconciliation/email-dispatches").status_code in (401, 302)
    assert client.post(f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}").status_code in (401, 302)
    assert client.post(f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_sent_id']}").status_code in (401, 302)

    # Non-superadmin roles
    for role_user in ("admin_a", "teacher_a", "student_a", "parent_a"):
        c = recon_app.test_client()
        csrf = _login_and_csrf(c, role_user)
        assert c.get("/api/superadmin/reconciliation/sms-reservations").status_code == 403
        assert c.get("/api/superadmin/reconciliation/email-dispatches").status_code == 403
        assert (
            c.post(
                f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
                json={"school_id": ids["school_a_id"], "action": "settle", "reason_code": "provider_confirmed_sent"},
                headers={"X-CSRFToken": csrf},
            ).status_code
            == 403
        )
        assert (
            c.post(
                f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_sent_id']}",
                json={"school_id": ids["school_a_id"], "action": "mark_sent", "reason_code": "smtp_provider_confirmed_delivery"},
                headers={"X-CSRFToken": csrf},
            ).status_code
            == 403
        )


def test_reconciliation_enforces_csrf_origin_referer_and_prod_https(recon_app):
    ids = recon_app._test_ids
    client = recon_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")
    url = f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}"
    payload = {
        "school_id": ids["school_a_id"],
        "action": "settle",
        "reason_code": "provider_confirmed_sent",
    }

    # Missing CSRF rejected
    no_csrf = client.post(url, json=payload)
    assert no_csrf.status_code == 403
    assert no_csrf.get_json()["code"] == "CSRF_REQUIRED"

    # Invalid CSRF rejected
    bad_csrf = client.post(url, json=payload, headers={"X-CSRFToken": "invalid-token"})
    assert bad_csrf.status_code == 403
    assert bad_csrf.get_json()["code"] == "CSRF_INVALID"

    # Invalid Origin with valid Referer -> rejected (Origin takes precedence)
    origin_prec = client.post(
        url,
        json=payload,
        headers={
            "X-CSRFToken": csrf,
            "Origin": "https://evil.example",
            "Referer": "http://localhost/superadmin/reconciliation",
        },
    )
    assert origin_prec.status_code == 403

    # Disallowed Referer when Origin absent -> rejected
    bad_ref = client.post(
        url,
        json=payload,
        headers={"X-CSRFToken": csrf, "Referer": "https://evil.example/page"},
    )
    assert bad_ref.status_code == 403

    # GET cross-origin Referer rejected; valid Referer accepted
    assert (
        client.get(
            "/api/superadmin/reconciliation/sms-reservations",
            headers={"Referer": "https://evil.example/p"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/superadmin/reconciliation/sms-reservations",
            headers={"Referer": "http://localhost/superadmin/reconciliation"},
        ).status_code
        == 200
    )

    # Production HTTP Origin & Referer rejected
    recon_app.config["IS_PRODUCTION"] = True
    recon_app.config["APP_ENV"] = "production"
    assert (
        client.post(
            url,
            json=payload,
            headers={"X-CSRFToken": csrf, "Origin": "http://localhost"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/superadmin/reconciliation/email-dispatches",
            headers={"Referer": "http://localhost/superadmin/reconciliation"},
        ).status_code
        == 403
    )
    recon_app.config["IS_PRODUCTION"] = False
    recon_app.config["APP_ENV"] = "development"


# ──────────────────────────────────────────────────────────────────────
# 2. Tenant Isolation & Cross-School Rejection
# ──────────────────────────────────────────────────────────────────────


def test_reconciliation_enforces_strict_school_scoping_and_hides_cross_school_records(recon_app):
    ids = recon_app._test_ids
    client = recon_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    # Omitted school_id -> 400
    missing_school = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
        json={"action": "settle", "reason_code": "provider_confirmed_sent"},
        headers={"X-CSRFToken": csrf},
    )
    assert missing_school.status_code == 400
    assert missing_school.get_json()["code"] == "SCHOOL_ID_REQUIRED"

    # Cross-school SMS reservation ID -> 404, record unchanged
    cross_sms = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
        json={
            "school_id": ids["school_b_id"],
            "action": "settle",
            "reason_code": "provider_confirmed_sent",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert cross_sms.status_code == 404
    assert cross_sms.get_json()["code"] == "RESERVATION_NOT_FOUND"

    # Cross-school email dispatch ID -> 404, record unchanged
    cross_email = client.post(
        f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_sent_id']}",
        json={
            "school_id": ids["school_b_id"],
            "action": "mark_sent",
            "reason_code": "smtp_provider_confirmed_delivery",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert cross_email.status_code == 404
    assert cross_email.get_json()["code"] == "DISPATCH_NOT_FOUND"

    # Verify School A records are still untouched
    with recon_app.app_context():
        assert db.session.get(SMSCreditReservation, ids["res_settle_id"]).status == "uncertain"
        assert db.session.get(SubscriptionExpiryWarningEmailDispatch, ids["disp_sent_id"]).delivery_status == "uncertain"


# ──────────────────────────────────────────────────────────────────────
# 3. SMS Reservation State Machine, Idempotency & Zero Outbound SMS
# ──────────────────────────────────────────────────────────────────────


def test_sms_reconciliation_settle_release_validation_and_duplicate_protection(recon_app, monkeypatch):
    def _forbid_network(*args, **kwargs):
        raise AssertionError("No outbound SMS/network call may occur during reconciliation!")

    monkeypatch.setattr(requests, "request", _forbid_network)
    monkeypatch.setattr(requests, "post", _forbid_network)

    ids = recon_app._test_ids
    client = recon_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    # Listing returns only uncertain reservations (2 items, not the 'reserved' one)
    listing = client.get(f"/api/superadmin/reconciliation/sms-reservations?school_id={ids['school_a_id']}")
    assert listing.status_code == 200
    listed_ids = {item["id"] for item in listing.get_json()["items"]}
    assert listed_ids == {ids["res_settle_id"], ids["res_release_id"]}

    # Invalid action / missing reason / mismatched reason rejected (400)
    assert (
        client.post(
            f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
            json={"school_id": ids["school_a_id"], "action": "delete", "reason_code": "provider_confirmed_sent"},
            headers={"X-CSRFToken": csrf},
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
            json={"school_id": ids["school_a_id"], "action": "settle", "reason_code": "provider_confirmed_not_sent"},
            headers={"X-CSRFToken": csrf},
        ).status_code
        == 400
    )

    # Non-uncertain ('reserved') rejected with 409
    assert (
        client.post(
            f"/api/superadmin/reconciliation/sms-reservations/{ids['res_reserved_id']}",
            json={"school_id": ids["school_a_id"], "action": "settle", "reason_code": "provider_confirmed_sent"},
            headers={"X-CSRFToken": csrf},
        ).status_code
        == 409
    )

    # Settle uncertain reservation #1 (3.0 credits)
    settle_resp = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
        json={
            "school_id": ids["school_a_id"],
            "action": "settle",
            "reason_code": "provider_confirmed_sent",
            "note": "Verified in Spindle dashboard",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert settle_resp.status_code == 200
    assert settle_resp.get_json()["previous_state"] == "uncertain"
    assert settle_resp.get_json()["resulting_state"] == "settled"

    # Duplicate settle rejected (409 ALREADY_RECONCILED) with zero duplicate credit/audit effect
    with recon_app.app_context():
        logs_before = ActivityLog.query.filter_by(event_type="sms_reservation_reconciled").count()
        usage_before = db.session.get(SMSMonthlyUsage, ids["usage_a_id"])
        assert usage_before.consumed_credits == Decimal("13.0000")
        assert usage_before.reserved_credits == Decimal("6.0000")

    dup_settle = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
        json={"school_id": ids["school_a_id"], "action": "settle", "reason_code": "provider_confirmed_sent"},
        headers={"X-CSRFToken": csrf},
    )
    assert dup_settle.status_code == 409
    assert dup_settle.get_json()["code"] == "ALREADY_RECONCILED"

    # Release uncertain reservation #2 (4.0 credits)
    release_resp = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_release_id']}",
        json={
            "school_id": ids["school_a_id"],
            "action": "release",
            "reason_code": "provider_timeout_no_record",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert release_resp.status_code == 200
    assert release_resp.get_json()["resulting_state"] == "released"

    # Duplicate release rejected (409)
    dup_release = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_release_id']}",
        json={"school_id": ids["school_a_id"], "action": "release", "reason_code": "provider_timeout_no_record"},
        headers={"X-CSRFToken": csrf},
    )
    assert dup_release.status_code == 409

    with recon_app.app_context():
        usage_after = db.session.get(SMSMonthlyUsage, ids["usage_a_id"])
        assert usage_after.consumed_credits == Decimal("13.0000")
        assert usage_after.reserved_credits == Decimal("2.0000")
        assert usage_after.released_credits == Decimal("4.0000")
        assert ActivityLog.query.filter_by(event_type="sms_reservation_reconciled").count() == logs_before + 1


# ──────────────────────────────────────────────────────────────────────
# 4. Email Dispatch State Machine & Zero Resend / SMTP Calls
# ──────────────────────────────────────────────────────────────────────


def test_email_dispatch_reconciliation_mark_sent_mark_failed_and_no_smtp(recon_app, monkeypatch):
    def _forbid_mail(*args, **kwargs):
        raise AssertionError("No SMTP/email resend may occur during reconciliation!")

    monkeypatch.setattr(mail, "send", _forbid_mail)

    ids = recon_app._test_ids
    client = recon_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    # Listing returns only uncertain dispatches (2 items, not 'pending') and masks email
    listing = client.get(f"/api/superadmin/reconciliation/email-dispatches?school_id={ids['school_a_id']}")
    assert listing.status_code == 200
    items = listing.get_json()["items"]
    assert {i["id"] for i in items} == {ids["disp_sent_id"], ids["disp_fail_id"]}
    for item in items:
        assert "general@alpha.example" not in json.dumps(item)
        assert "principal.a@alpha.example" not in json.dumps(item)
        assert "***" in item["recipient_masked"]

    # Non-uncertain ('pending') rejected with 409
    assert (
        client.post(
            f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_pending_id']}",
            json={
                "school_id": ids["school_a_id"],
                "action": "mark_sent",
                "reason_code": "smtp_provider_confirmed_delivery",
            },
            headers={"X-CSRFToken": csrf},
        ).status_code
        == 409
    )

    # Unsupported action ('resend') rejected with 400
    assert (
        client.post(
            f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_sent_id']}",
            json={
                "school_id": ids["school_a_id"],
                "action": "resend",
                "reason_code": "smtp_provider_confirmed_delivery",
            },
            headers={"X-CSRFToken": csrf},
        ).status_code
        == 400
    )

    # Mark sent with confirmed delivery reason
    sent_resp = client.post(
        f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_sent_id']}",
        json={
            "school_id": ids["school_a_id"],
            "action": "mark_sent",
            "reason_code": "smtp_provider_confirmed_delivery",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert sent_resp.status_code == 200
    assert sent_resp.get_json()["resulting_state"] == "sent"

    # Repeat rejected (409 ALREADY_RECONCILED)
    assert (
        client.post(
            f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_sent_id']}",
            json={
                "school_id": ids["school_a_id"],
                "action": "mark_sent",
                "reason_code": "smtp_provider_confirmed_delivery",
            },
            headers={"X-CSRFToken": csrf},
        ).status_code
        == 409
    )

    # Mark failed (attempt_count=3 >= MAX_EMAIL_ATTEMPTS -> authorizes 1-time retry without sending now)
    fail_resp = client.post(
        f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_fail_id']}",
        json={
            "school_id": ids["school_a_id"],
            "action": "mark_failed",
            "reason_code": "stale_claim_verified_unsent",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert fail_resp.status_code == 200
    assert fail_resp.get_json()["resulting_state"] == "failed"

    with recon_app.app_context():
        logs = ActivityLog.query.filter_by(event_type="expiry_warning_email_reconciled").all()
        assert len(logs) == 2
        for log in logs:
            meta = json.loads(log.metadata_json)
            assert meta["school_id"] == ids["school_a_id"]
            assert meta["previous_state"] == "uncertain"
            assert meta["resulting_state"] in ("sent", "failed")
            assert "principal.a@alpha.example" not in log.metadata_json


# ──────────────────────────────────────────────────────────────────────
# 5. Atomic Transaction Rollback (Audit Failure Rolls Back State Mutation)
# ──────────────────────────────────────────────────────────────────────


def test_audit_log_failure_rolls_back_sms_and_email_reconciliation_atomically(recon_app, monkeypatch):
    ids = recon_app._test_ids
    client = recon_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    def _boom_audit(*args, **kwargs):
        raise RuntimeError("Simulated ActivityLog write failure")

    monkeypatch.setattr(recon_mod, "record_activity", _boom_audit)

    sms_fail = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
        json={
            "school_id": ids["school_a_id"],
            "action": "settle",
            "reason_code": "provider_confirmed_sent",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert sms_fail.status_code == 500

    email_fail = client.post(
        f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_sent_id']}",
        json={
            "school_id": ids["school_a_id"],
            "action": "mark_sent",
            "reason_code": "smtp_provider_confirmed_delivery",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert email_fail.status_code == 500

    # Both records and credit usage MUST be completely rolled back
    with recon_app.app_context():
        assert db.session.get(SMSCreditReservation, ids["res_settle_id"]).status == "uncertain"
        assert db.session.get(SMSMonthlyUsage, ids["usage_a_id"]).consumed_credits == Decimal("10.0000")
        assert db.session.get(SMSMonthlyUsage, ids["usage_a_id"]).reserved_credits == Decimal("9.0000")
        assert db.session.get(SubscriptionExpiryWarningEmailDispatch, ids["disp_sent_id"]).delivery_status == "uncertain"
        assert ActivityLog.query.filter_by(event_type="sms_reservation_reconciled").count() == 0
        assert ActivityLog.query.filter_by(event_type="expiry_warning_email_reconciled").count() == 0


# ──────────────────────────────────────────────────────────────────────
# 6. Simulator Safety & Frontend Supported UI Props
# ──────────────────────────────────────────────────────────────────────


def test_no_production_reconciliation_simulator_and_frontend_props_safe(recon_app):
    # No reconciliation simulator route exists
    client = recon_app.test_client()
    assert client.post("/api/superadmin/reconciliation/simulate").status_code == 404

    # Frontend reconciliation section uses supported UI props & never provides a resend button
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    portal_path = os.path.join(repo_root, "frontend", "src", "pages", "SuperadminPortal.tsx")
    with open(portal_path, "r", encoding="utf-8") as f:
        src = f.read()

    marker = "RECONCILIATION QUEUE TAB (WP-8C-2)"
    assert marker in src
    section = src.split(marker, 1)[1].split("MODAL 1:", 1)[0]
    assert "onDismiss={() => setReconMessage(null)}" in section
    assert "onDismiss={() => setReconError(null)}" in section
    assert "description=" in section
    assert 'tone="' not in section
    assert "Resend Email" not in section


# ──────────────────────────────────────────────────────────────────────
# 7. WP-8C-2 Targeted Polish Regression Tests (A1 & A2)
# ──────────────────────────────────────────────────────────────────────


def test_wp8c2_a1_internal_exception_text_never_leaked_in_response_or_logs(
    recon_app, monkeypatch, caplog
):
    import logging

    ids = recon_app._test_ids
    client = recon_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    sms_secret_msg = "SENSITIVE_INTERNAL_SMS_VALUE_ERR_9911"
    email_secret_msg = "SENSITIVE_INTERNAL_EMAIL_VALUE_ERR_9922"
    runtime_secret_msg = "SENSITIVE_RUNTIME_DB_ERR_9933"

    def _boom_sms_val(*args, **kwargs):
        raise ValueError(sms_secret_msg)

    def _boom_email_val(*args, **kwargs):
        raise ValueError(email_secret_msg)

    monkeypatch.setattr(recon_mod, "settle_sms_reservation", _boom_sms_val)
    monkeypatch.setattr(recon_mod, "reconcile_email_dispatch", _boom_email_val)

    with caplog.at_level(logging.WARNING, logger="services.reconciliation"):
        sms_resp = client.post(
            f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
            json={
                "school_id": ids["school_a_id"],
                "action": "settle",
                "reason_code": "provider_confirmed_sent",
            },
            headers={"X-CSRFToken": csrf},
        )
        email_resp = client.post(
            f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_sent_id']}",
            json={
                "school_id": ids["school_a_id"],
                "action": "mark_sent",
                "reason_code": "smtp_provider_confirmed_delivery",
            },
            headers={"X-CSRFToken": csrf},
        )

    assert sms_resp.status_code == 409
    assert sms_resp.get_json()["code"] == "INVALID_TRANSITION"
    assert sms_secret_msg not in sms_resp.get_data(as_text=True)
    assert sms_secret_msg not in caplog.text

    assert email_resp.status_code == 409
    assert email_resp.get_json()["code"] == "INVALID_TRANSITION"
    assert email_secret_msg not in email_resp.get_data(as_text=True)
    assert email_secret_msg not in caplog.text

    # Also verify unexpected RuntimeError never leaks raw message to response or logs
    def _boom_runtime(*args, **kwargs):
        raise RuntimeError(runtime_secret_msg)

    monkeypatch.setattr(recon_mod, "settle_sms_reservation", _boom_runtime)
    with caplog.at_level(logging.ERROR, logger="services.reconciliation"):
        rt_resp = client.post(
            f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
            json={
                "school_id": ids["school_a_id"],
                "action": "settle",
                "reason_code": "provider_confirmed_sent",
            },
            headers={"X-CSRFToken": csrf},
        )
    assert rt_resp.status_code == 500
    assert rt_resp.get_json()["code"] == "RECONCILIATION_FAILED"
    assert runtime_secret_msg not in rt_resp.get_data(as_text=True)
    assert runtime_secret_msg not in caplog.text

    # Verify rollback: zero state changes, zero ActivityLog records
    with recon_app.app_context():
        assert db.session.get(SMSCreditReservation, ids["res_settle_id"]).status == "uncertain"
        assert db.session.get(SubscriptionExpiryWarningEmailDispatch, ids["disp_sent_id"]).delivery_status == "uncertain"
        assert ActivityLog.query.filter_by(event_type="sms_reservation_reconciled").count() == 0
        assert ActivityLog.query.filter_by(event_type="expiry_warning_email_reconciled").count() == 0


def test_wp8c2_a2_pagination_bounds_clamped_safely(recon_app):
    client = recon_app.test_client()
    _login_and_csrf(client, "superadmin")

    for endpoint in (
        "/api/superadmin/reconciliation/sms-reservations",
        "/api/superadmin/reconciliation/email-dispatches",
    ):
        resp_high = client.get(f"{endpoint}?page=0&per_page=999")
        assert resp_high.status_code == 200
        body = resp_high.get_json()
        assert body["pagination"]["page"] == 1
        assert body["pagination"]["per_page"] == 50
        assert isinstance(body["items"], list)

        resp_neg = client.get(f"{endpoint}?page=-5&per_page=-10")
        assert resp_neg.status_code == 200
        body_neg = resp_neg.get_json()
        assert body_neg["pagination"]["page"] == 1
        assert body_neg["pagination"]["per_page"] == 1


def test_wp8c2_a2_note_length_limit_and_control_char_sanitization(recon_app):
    ids = recon_app._test_ids
    client = recon_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    # Note > 240 chars rejected (400 NOTE_TOO_LONG), no state change or audit log
    long_note = "A" * 241
    resp_long = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
        json={
            "school_id": ids["school_a_id"],
            "action": "settle",
            "reason_code": "provider_confirmed_sent",
            "note": long_note,
        },
        headers={"X-CSRFToken": csrf},
    )
    assert resp_long.status_code == 400
    assert resp_long.get_json()["code"] == "NOTE_TOO_LONG"
    with recon_app.app_context():
        assert db.session.get(SMSCreditReservation, ids["res_settle_id"]).status == "uncertain"
        assert ActivityLog.query.filter_by(event_type="sms_reservation_reconciled").count() == 0

    # Note with control chars is sanitized and stored cleanly in ActivityLog metadata
    dirty_note = "Verified\x00\x07\n\r\t in provider\x1f portal"
    resp_ok = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
        json={
            "school_id": ids["school_a_id"],
            "action": "settle",
            "reason_code": "provider_confirmed_sent",
            "note": dirty_note,
        },
        headers={"X-CSRFToken": csrf},
    )
    assert resp_ok.status_code == 200
    with recon_app.app_context():
        log = ActivityLog.query.filter_by(event_type="sms_reservation_reconciled").first()
        assert log is not None
        meta = json.loads(log.metadata_json)
        stored_note = meta["note"]
        assert "\x00" not in stored_note
        assert "\x07" not in stored_note
        assert "\n" not in stored_note
        assert "\r" not in stored_note
        assert "\x1f" not in stored_note
        assert "Verified" in stored_note and "portal" in stored_note


def test_wp8c2_a2_linked_record_cross_school_mismatch_rejected(recon_app):
    from models import SMSMessage

    ids = recon_app._test_ids
    client = recon_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    # Attach a School B SMSMessage to School A's uncertain reservation
    with recon_app.app_context():
        beta_msg = SMSMessage(
            school_id=ids["school_b_id"],
            recipient_phone="+260977000001",
            message_body="Beta private message",
            category="announcement",
            provider="spindle",
            status="uncertain",
        )
        db.session.add(beta_msg)
        db.session.flush()
        res_a = db.session.get(SMSCreditReservation, ids["res_settle_id"])
        res_a.sms_message_id = beta_msg.id
        db.session.commit()

    resp = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
        json={
            "school_id": ids["school_a_id"],
            "action": "settle",
            "reason_code": "provider_confirmed_sent",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert resp.status_code == 404
    assert resp.get_json()["code"] == "LINKED_RECORD_MISMATCH"
    assert "Beta" not in resp.get_data(as_text=True)

    with recon_app.app_context():
        assert db.session.get(SMSCreditReservation, ids["res_settle_id"]).status == "uncertain"
        assert db.session.get(SMSMonthlyUsage, ids["usage_a_id"]).consumed_credits == Decimal("10.0000")
        assert ActivityLog.query.filter_by(event_type="sms_reservation_reconciled").count() == 0


@pytest.mark.parametrize("bad_school_id", ["abc", True, False, -1, 0])
def test_wp8c2_a2_malformed_school_id_rejected(recon_app, bad_school_id):
    ids = recon_app._test_ids
    client = recon_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    sms_resp = client.post(
        f"/api/superadmin/reconciliation/sms-reservations/{ids['res_settle_id']}",
        json={
            "school_id": bad_school_id,
            "action": "settle",
            "reason_code": "provider_confirmed_sent",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert sms_resp.status_code == 400
    assert sms_resp.get_json()["code"] in ("SCHOOL_ID_REQUIRED", "INVALID_SCHOOL_ID")

    email_resp = client.post(
        f"/api/superadmin/reconciliation/email-dispatches/{ids['disp_sent_id']}",
        json={
            "school_id": bad_school_id,
            "action": "mark_sent",
            "reason_code": "smtp_provider_confirmed_delivery",
        },
        headers={"X-CSRFToken": csrf},
    )
    assert email_resp.status_code == 400
    assert email_resp.get_json()["code"] in ("SCHOOL_ID_REQUIRED", "INVALID_SCHOOL_ID")

    with recon_app.app_context():
        assert db.session.get(SMSCreditReservation, ids["res_settle_id"]).status == "uncertain"
        assert db.session.get(SubscriptionExpiryWarningEmailDispatch, ids["disp_sent_id"]).delivery_status == "uncertain"
