"""
tests/test_phase0011_stage1_payment_security.py

Phase 0011, Stage 1 — Payment Bug Fixes & Security Remediation Test Suite.
26 named tests covering live Lipila status reconciliation, hosted card checkout,
IDOR / transaction ownership, overpayment & zero-balance guards, webhook amount
validation, Decimal precision, parent notifications, and production sandbox guards.
"""
import datetime
import hashlib
import hmac
import json
from unittest.mock import patch

import pytest

from app import create_app
from extensions import db
from models import (
    FeeStructure,
    Notification,
    Parent,
    ParentStudent,
    Payment,
    School,
    SchoolClass,
    Student,
    Subscription,
    Teacher,
    Term,
    User,
)
from utils import calculate_balance


WEBHOOK_SECRET = "phase0011-stage1-webhook-secret"


def _sign_webhook(payload: dict, secret: str = WEBHOOK_SECRET):
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, {"Content-Type": "application/json", "X-Lipila-Signature": f"sha256={sig}"}


def _login(client, username: str, password: str = "Pass1234!"):
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"Login failed for {username}: {resp.get_json()}"
    return resp


def _logout(client):
    client.post("/api/auth/logout")


def _seed_world(app):
    with app.app_context():
        today = datetime.date.today()
        active_until = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(days=30)

        # ── School A ──
        sch_a = School(
            name="Lusaka Crest School",
            subdomain="lusakacrest",
            email="admin@lusakacrest.zm",
            phone="0977000111",
            currency="ZMW",
            plan="starter",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        db.session.add(sch_a)
        db.session.flush()

        cls_a = SchoolClass(school_id=sch_a.id, name="Grade 10A")
        cls_a_nofee = SchoolClass(school_id=sch_a.id, name="Grade 12 NoFee")
        term_a = Term(
            school_id=sch_a.id,
            name="Term 1 2026",
            start_date=today - datetime.timedelta(days=5),
            end_date=today + datetime.timedelta(days=80),
            is_active=True,
        )
        db.session.add_all([cls_a, cls_a_nofee, term_a])
        db.session.flush()

        fee_a = FeeStructure(
            school_id=sch_a.id,
            class_id=cls_a.id,
            term_id=term_a.id,
            amount=1000.00,
            name="Tuition Fee",
            category="Tuition",
        )
        db.session.add(fee_a)

        admin_a = User(school_id=sch_a.id, username="p11_admin_a", email="admin_a@lc.zm", role="admin", is_verified=True)
        admin_a.set_password("Pass1234!")

        teacher_a_u = User(school_id=sch_a.id, username="p11_teacher_a", email="teacher_a@lc.zm", role="teacher", is_verified=True)
        teacher_a_u.set_password("Pass1234!")

        stu_a1_u = User(school_id=sch_a.id, username="ADM-P11-01", email="stu1@lc.zm", role="student", is_verified=True)
        stu_a1_u.set_password("Pass1234!")

        stu_a2_u = User(school_id=sch_a.id, username="ADM-P11-02", email="stu2@lc.zm", role="student", is_verified=True)
        stu_a2_u.set_password("Pass1234!")

        stu_nofee_u = User(school_id=sch_a.id, username="ADM-P11-03", email="stu3@lc.zm", role="student", is_verified=True)
        stu_nofee_u.set_password("Pass1234!")

        parent_a1_u = User(school_id=sch_a.id, username="p11_parent_a1", email="parent1@lc.zm", role="parent", is_verified=True)
        parent_a1_u.set_password("Pass1234!")

        parent_legacy_u = User(school_id=sch_a.id, username="p11_parent_legacy", email="parent_leg@lc.zm", role="parent", is_verified=True)
        parent_legacy_u.set_password("Pass1234!")

        parent_unlinked_u = User(school_id=sch_a.id, username="p11_parent_other", email="parent_other@lc.zm", role="parent", is_verified=True)
        parent_unlinked_u.set_password("Pass1234!")

        db.session.add_all([
            admin_a, teacher_a_u, stu_a1_u, stu_a2_u, stu_nofee_u,
            parent_a1_u, parent_legacy_u, parent_unlinked_u,
        ])
        db.session.flush()

        teacher_a = Teacher(
            school_id=sch_a.id,
            user_id=teacher_a_u.id,
            first_name="Kelvin",
            last_name="Mwape",
            staff_no="STF-P11-01",
            email="teacher_a@lc.zm",
        )
        parent_a1 = Parent(
            school_id=sch_a.id,
            user_id=parent_a1_u.id,
            first_name="Grace",
            last_name="Phiri",
            email="parent1@lc.zm",
            phone="0977111222",
        )
        parent_legacy = Parent(
            school_id=sch_a.id,
            user_id=parent_legacy_u.id,
            first_name="John",
            last_name="Banda",
            email="parent_leg@lc.zm",
            phone="0966111222",
        )
        parent_unlinked = Parent(
            school_id=sch_a.id,
            user_id=parent_unlinked_u.id,
            first_name="Mary",
            last_name="Zulu",
            email="parent_other@lc.zm",
            phone="0955111222",
        )
        db.session.add_all([teacher_a, parent_a1, parent_legacy, parent_unlinked])
        db.session.flush()

        stu_a1 = Student(
            school_id=sch_a.id,
            user_id=stu_a1_u.id,
            first_name="Chanda",
            last_name="Phiri",
            admission_no="ADM-P11-01",
            class_id=cls_a.id,
            parent_id=parent_legacy.id,  # Legacy parent_id link
            status="active",
        )
        stu_a2 = Student(
            school_id=sch_a.id,
            user_id=stu_a2_u.id,
            first_name="Mwila",
            last_name="Mulenga",
            admission_no="ADM-P11-02",
            class_id=cls_a.id,
            status="active",
        )
        stu_nofee = Student(
            school_id=sch_a.id,
            user_id=stu_nofee_u.id,
            first_name="Tandiwe",
            last_name="Tembo",
            admission_no="ADM-P11-03",
            class_id=cls_a_nofee.id,
            status="active",
        )
        db.session.add_all([stu_a1, stu_a2, stu_nofee])
        db.session.flush()
        stu_a1_u.student_id = stu_a1.id
        stu_a2_u.student_id = stu_a2.id
        stu_nofee_u.student_id = stu_nofee.id

        # ParentStudent link for parent_a1 -> stu_a1
        db.session.add(ParentStudent(school_id=sch_a.id, parent_id=parent_a1.id, student_id=stu_a1.id))

        # ── School B ──
        sch_b = School(
            name="Ndola Ridge School",
            subdomain="ndolaridge",
            email="admin@ndolaridge.zm",
            currency="ZMW",
            plan="starter",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        db.session.add(sch_b)
        db.session.flush()

        admin_b = User(school_id=sch_b.id, username="p11_admin_b", email="admin_b@nr.zm", role="admin", is_verified=True)
        admin_b.set_password("Pass1234!")
        db.session.add(admin_b)

        db.session.commit()

        return {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "cls_a_id": cls_a.id,
            "term_a_id": term_a.id,
            "fee_a_id": fee_a.id,
            "stu_a1_id": stu_a1.id,
            "stu_a2_id": stu_a2.id,
            "stu_nofee_id": stu_nofee.id,
            "stu_a1_user_id": stu_a1_u.id,
            "parent_a1_user_id": parent_a1_u.id,
            "parent_legacy_user_id": parent_legacy_u.id,
        }


@pytest.fixture
def pay_env(tmp_path):
    db_path = tmp_path / "phase0011_stage1.db"
    app = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SECRET_KEY": "test-secret-phase0011",
            "RATELIMIT_ENABLED": False,
            "IS_PRODUCTION": False,
            "LIPILA_ENV": "sandbox",
            "LIPILA_SIMULATOR_ENABLED": True,
            "LIPILA_API_KEY": "test-api-key",
            "LIPILA_WEBHOOK_SECRET": WEBHOOK_SECRET,
        }
    )
    ids = _seed_world(app)
    return app, app.test_client(), ids


def _create_pending_fee_payment(app, ids, amount=400.0, ref="FEE-P11-001", student_key="stu_a1_id"):
    with app.app_context():
        p = Payment(
            school_id=ids["school_a_id"],
            student_id=ids[student_key],
            term_id=ids["term_a_id"],
            amount_paid=amount,
            currency="ZMW",
            lipila_reference_id=ref,
            payment_method="mobile_money",
            status="pending",
            is_sandbox_simulated=False,
        )
        db.session.add(p)
        db.session.commit()
        return p.id, ref


# ── 1-4: Live Lipila status reconciliation ────────────────────────

def test_01_live_momo_status_reconciliation_succeeds_with_matching_amount(pay_env):
    app, client, ids = pay_env
    app.config["LIPILA_SIMULATOR_ENABLED"] = False
    pay_id, ref = _create_pending_fee_payment(app, ids, amount=400.0, ref="FEE-LIVE-001")

    _login(client, "p11_parent_a1")
    with patch("services.lipila.requests.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b'{"status":"Successful"}'
        mock_get.return_value.json.return_value = {
            "referenceId": ref,
            "transactionId": "LPL-LIVE-TX-1",
            "status": "Successful",
            "amount": 400.0,
            "currency": "ZMW",
        }
        resp = client.get(f"/api/billing/status/{ref}")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["status"] == "completed"
        assert body["receipt_ref"] and body["receipt_ref"].startswith("RCT-")
        assert body["receipt_id"] == pay_id


def test_02_status_reconciliation_rejects_missing_remote_amount(pay_env):
    app, client, ids = pay_env
    app.config["LIPILA_SIMULATOR_ENABLED"] = False
    pay_id, ref = _create_pending_fee_payment(app, ids, amount=400.0, ref="FEE-LIVE-NOAMT")

    _login(client, "p11_parent_a1")
    with patch("services.lipila.requests.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b'{"status":"Successful"}'
        mock_get.return_value.json.return_value = {
            "referenceId": ref,
            "transactionId": "LPL-LIVE-TX-2",
            "status": "Successful",
            "currency": "ZMW",
        }
        resp = client.get(f"/api/billing/status/{ref}")
        assert resp.status_code == 200
        assert resp.get_json()["status"] == "pending"
        assert resp.get_json()["receipt_ref"] is None

    with app.app_context():
        assert db.session.get(Payment, pay_id).status == "pending"


def test_03_status_reconciliation_rejects_amount_mismatch(pay_env):
    app, client, ids = pay_env
    app.config["LIPILA_SIMULATOR_ENABLED"] = False
    pay_id, ref = _create_pending_fee_payment(app, ids, amount=400.0, ref="FEE-LIVE-BADAMT")

    _login(client, "p11_parent_a1")
    with patch("services.lipila.requests.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b'{"status":"Successful"}'
        mock_get.return_value.json.return_value = {
            "referenceId": ref,
            "transactionId": "LPL-LIVE-TX-3",
            "status": "Successful",
            "amount": 50.0,
            "currency": "ZMW",
        }
        resp = client.get(f"/api/billing/status/{ref}")
        assert resp.status_code == 200
        assert resp.get_json()["status"] == "pending"

    with app.app_context():
        assert db.session.get(Payment, pay_id).status == "pending"


def test_04_status_reconciliation_handles_pending_and_failed_states(pay_env):
    app, client, ids = pay_env
    app.config["LIPILA_SIMULATOR_ENABLED"] = False
    pay_id, ref = _create_pending_fee_payment(app, ids, amount=300.0, ref="FEE-LIVE-STATES")

    _login(client, "p11_parent_a1")
    with patch("services.lipila.requests.get") as mock_get:
        # Pending stays pending
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b'{"status":"Pending"}'
        mock_get.return_value.json.return_value = {"referenceId": ref, "status": "Pending", "amount": 300.0}
        r1 = client.get(f"/api/billing/status/{ref}")
        assert r1.status_code == 200
        assert r1.get_json()["status"] == "pending"

        # Failed transitions to failed and never generates receipt
        mock_get.return_value.json.return_value = {"referenceId": ref, "status": "Declined", "transactionId": "LPL-FAIL-1"}
        r2 = client.get(f"/api/billing/status/{ref}")
        assert r2.status_code == 200
        assert r2.get_json()["status"] == "failed"
        assert r2.get_json()["receipt_ref"] is None

    with app.app_context():
        assert db.session.get(Payment, pay_id).status == "failed"


# ── 5-6: Hosted Card checkout method signature ────────────────────

def test_05_card_checkout_calls_lipila_client_with_valid_arguments(pay_env):
    app, client, ids = pay_env
    app.config["LIPILA_SIMULATOR_ENABLED"] = False
    _login(client, "p11_parent_a1")

    with patch("services.lipila.requests.post") as mock_post:
        mock_post.return_value.status_code = 200
        mock_post.return_value.content = b'{"redirectUrl":"https://pay.lipila.dev/card/abc"}'
        mock_post.return_value.json.return_value = {
            "transactionId": "LPL-CARD-01",
            "status": "Pending",
            "redirectUrl": "https://pay.lipila.dev/card/abc",
        }
        resp = client.post(
            "/api/billing/checkout-fee",
            json={
                "student_id": ids["stu_a1_id"],
                "term_id": ids["term_a_id"],
                "amount": 250.0,
                "payment_method": "card",
                "phone_number": "0977111222",
            },
        )
        assert resp.status_code == 200, resp.get_json()
        body = resp.get_json()
        assert body["redirect_url"] == "https://pay.lipila.dev/card/abc"
        assert body["simulator"] is False
        sent_payload = mock_post.call_args.kwargs["json"]
        assert sent_payload["customerInfo"]["firstName"] == "Chanda"
        assert sent_payload["customerInfo"]["lastName"] == "Phiri"
        assert sent_payload["collectionRequest"]["amount"] == 250.0
        assert sent_payload["collectionRequest"]["currency"] == "ZMW"


def test_06_subscription_card_checkout_uses_correct_method_signature(pay_env):
    app, client, _ = pay_env
    app.config["LIPILA_SIMULATOR_ENABLED"] = False
    _login(client, "p11_admin_a")

    with patch("services.lipila.requests.post") as mock_post:
        mock_post.return_value.status_code = 200
        mock_post.return_value.content = b'{"redirectUrl":"https://pay.lipila.dev/sub/xyz"}'
        mock_post.return_value.json.return_value = {
            "transactionId": "LPL-SUB-CARD-01",
            "status": "Pending",
            "redirectUrl": "https://pay.lipila.dev/sub/xyz",
        }
        resp = client.post(
            "/api/billing/checkout-subscription",
            json={
                "plan": "growth",
                "cycle": "monthly",
                "payment_method": "card",
                "phone_number": "0977000111",
            },
        )
        assert resp.status_code == 200, resp.get_json()
        body = resp.get_json()
        assert body["redirect_url"] == "https://pay.lipila.dev/sub/xyz"
        assert body["simulator"] is False
        sent_payload = mock_post.call_args.kwargs["json"]
        assert sent_payload["customerInfo"]["firstName"] == "Lusaka Crest School"
        assert sent_payload["collectionRequest"]["currency"] == "ZMW"


# ── 7-13: Ownership, IDOR & Sandbox Authorization ─────────────────

def test_07_student_cannot_access_another_students_payment_status(pay_env):
    app, client, ids = pay_env
    _, ref = _create_pending_fee_payment(app, ids, amount=200.0, ref="FEE-IDOR-STU", student_key="stu_a1_id")

    _login(client, "ADM-P11-02")  # stu_a2 in same school
    resp = client.get(f"/api/billing/status/{ref}")
    assert resp.status_code == 404


def test_08_parent_cannot_access_unlinked_child_payment_status(pay_env):
    app, client, ids = pay_env
    _, ref = _create_pending_fee_payment(app, ids, amount=200.0, ref="FEE-IDOR-PAR", student_key="stu_a1_id")

    _login(client, "p11_parent_other")
    resp = client.get(f"/api/billing/status/{ref}")
    assert resp.status_code == 404


def test_09_parent_can_access_linked_child_payment_status(pay_env):
    app, client, ids = pay_env
    _, ref = _create_pending_fee_payment(app, ids, amount=200.0, ref="FEE-LINKED-PAR", student_key="stu_a1_id")

    # ParentStudent link
    _login(client, "p11_parent_a1")
    r1 = client.get(f"/api/billing/status/{ref}")
    assert r1.status_code == 200
    assert r1.get_json()["reference_id"] == ref
    _logout(client)

    # Legacy Student.parent_id link
    _login(client, "p11_parent_legacy")
    r2 = client.get(f"/api/billing/status/{ref}")
    assert r2.status_code == 200
    assert r2.get_json()["reference_id"] == ref


def test_10_teacher_cannot_access_student_payment_records(pay_env):
    app, client, ids = pay_env
    _, ref = _create_pending_fee_payment(app, ids, amount=200.0, ref="FEE-IDOR-TCH", student_key="stu_a1_id")

    _login(client, "p11_teacher_a")
    assert client.get(f"/api/billing/status/{ref}").status_code == 404
    assert client.post(f"/api/billing/sandbox/{ref}", json={"action": "approve"}).status_code == 404


def test_11_admin_cannot_access_another_schools_payment(pay_env):
    app, client, ids = pay_env
    _, ref = _create_pending_fee_payment(app, ids, amount=200.0, ref="FEE-CROSS-SCH", student_key="stu_a1_id")

    _login(client, "p11_admin_b")  # Admin of School B
    assert client.get(f"/api/billing/status/{ref}").status_code == 404
    assert client.post(f"/api/billing/sandbox/{ref}", json={"action": "approve"}).status_code == 404


def test_12_unauthorized_sandbox_approval_and_decline_rejected(pay_env):
    app, client, ids = pay_env
    pay_id, ref = _create_pending_fee_payment(app, ids, amount=200.0, ref="FEE-SBOX-IDOR", student_key="stu_a1_id")

    for bad_user in ("ADM-P11-02", "p11_parent_other", "p11_teacher_a", "p11_admin_b"):
        _login(client, bad_user)
        assert client.post(f"/api/billing/sandbox/{ref}", json={"action": "approve"}).status_code == 404
        assert client.post(f"/api/billing/sandbox/{ref}", json={"action": "decline"}).status_code == 404
        _logout(client)

    with app.app_context():
        assert db.session.get(Payment, pay_id).status == "pending"


def test_13_authorized_sandbox_behavior_remains_functional_outside_production(pay_env):
    app, client, ids = pay_env
    _login(client, "p11_parent_a1")

    r_init = client.post(
        "/api/billing/checkout-fee",
        json={
            "student_id": ids["stu_a1_id"],
            "term_id": ids["term_a_id"],
            "amount": 250.0,
            "payment_method": "mobile_money",
            "phone_number": "0977111222",
        },
    )
    assert r_init.status_code == 200
    body = r_init.get_json()
    assert body["simulator"] is True
    ref = body["reference_id"]

    r_approve = client.post(f"/api/billing/sandbox/{ref}", json={"action": "approve"})
    assert r_approve.status_code == 200
    assert r_approve.get_json()["status"] == "completed"
    assert r_approve.get_json()["receipt_ref"].startswith("RCT-")


# ── 14-18: Overpayment & zero-balance protections ─────────────────

def test_14_online_checkout_rejects_zero_outstanding_balance(pay_env):
    _, client, ids = pay_env
    _login(client, "ADM-P11-03")  # Class has no fee configured -> balance == 0.0

    resp = client.post(
        "/api/billing/checkout-fee",
        json={
            "student_id": ids["stu_nofee_id"],
            "term_id": ids["term_a_id"],
            "amount": 100.0,
            "payment_method": "mobile_money",
            "phone_number": "0977111222",
        },
    )
    assert resp.status_code == 400
    assert "no outstanding" in resp.get_json()["error"].lower()


def test_15_online_checkout_rejects_amount_exceeding_balance(pay_env):
    _, client, ids = pay_env
    _login(client, "p11_parent_a1")

    resp = client.post(
        "/api/billing/checkout-fee",
        json={
            "student_id": ids["stu_a1_id"],
            "term_id": ids["term_a_id"],
            "amount": 1500.0,  # Balance is 1000.0
            "payment_method": "mobile_money",
            "phone_number": "0977111222",
        },
    )
    assert resp.status_code == 400
    assert "exceed" in resp.get_json()["error"].lower()


def test_16_online_checkout_permits_legitimate_partial_payment(pay_env):
    _, client, ids = pay_env
    _login(client, "p11_parent_a1")

    resp = client.post(
        "/api/billing/checkout-fee",
        json={
            "student_id": ids["stu_a1_id"],
            "term_id": ids["term_a_id"],
            "amount": 350.50,
            "payment_method": "mobile_money",
            "phone_number": "0977111222",
        },
    )
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "pending"


def test_17_manual_payment_rejects_zero_negative_and_excessive_amounts(pay_env):
    _, client, ids = pay_env
    _login(client, "p11_admin_a")

    for bad_amt, bref in [(0, "BNK-ZERO"), (-50, "BNK-NEG"), (1000.01, "BNK-OVER")]:
        r = client.post(
            "/api/admin/manual-payment",
            json={
                "student_id": ids["stu_a1_id"],
                "term_id": ids["term_a_id"],
                "amount": bad_amt,
                "bank_reference": bref,
            },
        )
        assert r.status_code == 400

    # Student with zero balance rejected
    r_zero_bal = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_nofee_id"],
            "term_id": ids["term_a_id"],
            "amount": 50.0,
            "bank_reference": "BNK-NOFEE",
        },
    )
    assert r_zero_bal.status_code == 400


def test_18_manual_payment_permits_legitimate_partial_payment(pay_env):
    app, client, ids = pay_env
    _login(client, "p11_admin_a")

    r = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a1_id"],
            "term_id": ids["term_a_id"],
            "amount": 400.25,
            "bank_reference": "BNK-PARTIAL-01",
        },
    )
    assert r.status_code == 201
    assert r.get_json()["reference"].startswith("RCT-")

    with app.app_context():
        assert calculate_balance(ids["stu_a1_id"], ids["term_a_id"], ids["school_a_id"]) == 599.75


# ── 19-22: Webhook amount validation & idempotency ────────────────

def test_19_webhook_settlement_rejects_missing_payment_amount(pay_env):
    app, client, ids = pay_env
    pay_id, ref = _create_pending_fee_payment(app, ids, amount=300.0, ref="FEE-WH-NOAMT")

    raw, hdrs = _sign_webhook({"referenceId": ref, "transactionId": "TX-NOAMT", "status": "Successful", "currency": "ZMW"})
    resp = client.post("/billing/webhook/lipila", data=raw, headers=hdrs)
    assert resp.status_code == 400
    assert "missing" in resp.get_json()["error"].lower()

    with app.app_context():
        assert db.session.get(Payment, pay_id).status == "pending"


def test_20_webhook_settlement_rejects_mismatched_amount(pay_env):
    app, client, ids = pay_env
    pay_id, ref = _create_pending_fee_payment(app, ids, amount=300.0, ref="FEE-WH-BADAMT")

    raw, hdrs = _sign_webhook({"referenceId": ref, "transactionId": "TX-BADAMT", "status": "Successful", "amount": 299.0, "currency": "ZMW"})
    resp = client.post("/billing/webhook/lipila", data=raw, headers=hdrs)
    assert resp.status_code == 400
    assert "mismatch" in resp.get_json()["error"].lower()

    with app.app_context():
        assert db.session.get(Payment, pay_id).status == "pending"


def test_21_valid_webhook_settlement_remains_functional(pay_env):
    app, client, ids = pay_env
    pay_id, ref = _create_pending_fee_payment(app, ids, amount=300.0, ref="FEE-WH-OK")

    raw, hdrs = _sign_webhook({"referenceId": ref, "transactionId": "TX-OK-1", "status": "Successful", "amount": 300.0, "currency": "ZMW"})
    resp = client.post("/billing/webhook/lipila", data=raw, headers=hdrs)
    assert resp.status_code == 200
    assert resp.get_json()["settledStatus"] == "completed"

    with app.app_context():
        p = db.session.get(Payment, pay_id)
        assert p.status == "completed"
        assert p.reference.startswith("RCT-")
        assert calculate_balance(ids["stu_a1_id"], ids["term_a_id"], ids["school_a_id"]) == 700.0


def test_22_repeated_webhook_callbacks_do_not_create_duplicate_settlements(pay_env):
    app, client, ids = pay_env
    pay_id, ref = _create_pending_fee_payment(app, ids, amount=300.0, ref="FEE-WH-REPLAY")

    raw, hdrs = _sign_webhook({"referenceId": ref, "transactionId": "TX-REP-1", "status": "Successful", "amount": 300.0, "currency": "ZMW"})
    r1 = client.post("/billing/webhook/lipila", data=raw, headers=hdrs)
    assert r1.status_code == 200
    r2 = client.post("/billing/webhook/lipila", data=raw, headers=hdrs)
    assert r2.status_code == 200
    assert r2.get_json()["status"] == "already_processed"

    with app.app_context():
        assert Payment.query.filter_by(lipila_reference_id=ref).count() == 1
        assert calculate_balance(ids["stu_a1_id"], ids["term_a_id"], ids["school_a_id"]) == 700.0


# ── 23: Decimal balance precision ─────────────────────────────────

def test_23_balance_calculations_handle_decimal_amounts_accurately(pay_env):
    app, _, ids = pay_env
    with app.app_context():
        fee = db.session.get(FeeStructure, ids["fee_a_id"])
        fee.amount = 100.30
        # Classic binary float trap: 0.10 + 0.20 + 33.33 + 33.33 + 33.34 == 100.30
        for idx, amt in enumerate([0.10, 0.20, 33.33, 33.33, 33.34], start=1):
            db.session.add(
                Payment(
                    school_id=ids["school_a_id"],
                    student_id=ids["stu_a1_id"],
                    term_id=ids["term_a_id"],
                    amount_paid=amt,
                    currency="ZMW",
                    reference=f"RCT-DEC-{idx}",
                    payment_method="manual",
                    status="completed",
                )
            )
        db.session.commit()
        assert calculate_balance(ids["stu_a1_id"], ids["term_a_id"], ids["school_a_id"]) == 0.0


# ── 24-25: Parent & student notifications + replay deduplication ──

def test_24_parent_notification_issued_after_successful_settlement(pay_env):
    app, client, ids = pay_env
    _, ref = _create_pending_fee_payment(app, ids, amount=200.0, ref="FEE-NOTIF-OK")

    raw, hdrs = _sign_webhook({"referenceId": ref, "transactionId": "TX-N-1", "status": "Successful", "amount": 200.0, "currency": "ZMW"})
    assert client.post("/billing/webhook/lipila", data=raw, headers=hdrs).status_code == 200

    with app.app_context():
        # Student notified
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["stu_a1_user_id"], type="fee").count() == 1
        # ParentStudent-linked parent notified
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["parent_a1_user_id"], type="fee").count() == 1
        # Legacy Student.parent_id parent notified
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["parent_legacy_user_id"], type="fee").count() == 1


def test_25_webhook_replay_does_not_create_duplicate_parent_notifications(pay_env):
    app, client, ids = pay_env
    _, ref = _create_pending_fee_payment(app, ids, amount=200.0, ref="FEE-NOTIF-DUP")

    raw, hdrs = _sign_webhook({"referenceId": ref, "transactionId": "TX-N-2", "status": "Successful", "amount": 200.0, "currency": "ZMW"})
    assert client.post("/billing/webhook/lipila", data=raw, headers=hdrs).status_code == 200
    assert client.post("/billing/webhook/lipila", data=raw, headers=hdrs).status_code == 200

    with app.app_context():
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["parent_a1_user_id"], type="fee").count() == 1
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["parent_legacy_user_id"], type="fee").count() == 1


# ── 26: Production sandbox restrictions ───────────────────────────

def test_26_existing_sandbox_production_restrictions_remain_effective(pay_env):
    app, client, ids = pay_env
    _, ref = _create_pending_fee_payment(app, ids, amount=200.0, ref="FEE-PROD-LOCK")

    app.config["IS_PRODUCTION"] = True
    _login(client, "p11_parent_a1")
    resp = client.post(f"/api/billing/sandbox/{ref}", json={"action": "approve"})
    assert resp.status_code == 403
    assert "production" in resp.get_json()["error"].lower()
