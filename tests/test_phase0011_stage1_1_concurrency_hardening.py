"""
tests/test_phase0011_stage1_1_concurrency_hardening.py

Phase 0011, Stage 1.1 — Payment Concurrency, Atomic Settlement, Superadmin
Authorization, State-Transition & ZMW Decimal Precision Hardening Suite.
"""
import datetime
import hashlib
import hmac
import json
import logging
import threading
from unittest.mock import patch

import pytest

from app import create_app
from blueprints.billing import _authorize_student_fee_access
from extensions import db
from models import (
    ActivityLog,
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
from utils import amounts_match_zmw, calculate_balance, parse_zmw_amount


WEBHOOK_SECRET = "phase0011-stage1-1-webhook-secret"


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


def _seed_stage1_1_world(app):
    with app.app_context():
        if db.engine.dialect.name == "sqlite":
            db.session.execute(db.text("PRAGMA journal_mode=WAL"))
            db.session.commit()

        today = datetime.date.today()
        active_until = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(days=30)

        # Platform Superadmin (school_id = None, role = 'superadmin')
        superadmin = User(
            school_id=None,
            username="p11_superadmin",
            email="superadmin@schoolstacks.zm",
            role="superadmin",
            is_verified=True,
        )
        superadmin.set_password("Pass1234!")
        db.session.add(superadmin)

        # ── School A ──
        sch_a = School(
            name="Kabwe Central Academy",
            subdomain="kabwecentral",
            email="admin@kabwecentral.zm",
            phone="0977100200",
            currency="ZMW",
            plan="starter",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        # ── School B ──
        sch_b = School(
            name="Kitwe Premier School",
            subdomain="kitwepremier",
            email="admin@kitwepremier.zm",
            phone="0966100200",
            currency="ZMW",
            plan="starter",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        cls_a = SchoolClass(school_id=sch_a.id, name="Grade 9A")
        cls_b = SchoolClass(school_id=sch_b.id, name="Grade 9B")
        term_a = Term(
            school_id=sch_a.id,
            name="Term 1 2026",
            start_date=today - datetime.timedelta(days=5),
            end_date=today + datetime.timedelta(days=80),
            is_active=True,
        )
        term_b = Term(
            school_id=sch_b.id,
            name="Term 1 2026",
            start_date=today - datetime.timedelta(days=5),
            end_date=today + datetime.timedelta(days=80),
            is_active=True,
        )
        db.session.add_all([cls_a, cls_b, term_a, term_b])
        db.session.flush()

        db.session.add_all([
            FeeStructure(school_id=sch_a.id, class_id=cls_a.id, term_id=term_a.id, amount=1000.00, name="Tuition", category="Tuition"),
            FeeStructure(school_id=sch_b.id, class_id=cls_b.id, term_id=term_b.id, amount=1000.00, name="Tuition", category="Tuition"),
        ])

        admin_a = User(school_id=sch_a.id, username="s11_admin_a", email="admin@kca.zm", role="admin", is_verified=True)
        admin_a.set_password("Pass1234!")
        teacher_a_u = User(school_id=sch_a.id, username="s11_teacher_a", email="tch@kca.zm", role="teacher", is_verified=True)
        teacher_a_u.set_password("Pass1234!")
        stu_a_u = User(school_id=sch_a.id, username="ADM-S11-A1", email="stua1@kca.zm", role="student", is_verified=True)
        stu_a_u.set_password("Pass1234!")
        parent_a_u = User(school_id=sch_a.id, username="s11_parent_a", email="para@kca.zm", role="parent", is_verified=True)
        parent_a_u.set_password("Pass1234!")

        admin_b = User(school_id=sch_b.id, username="s11_admin_b", email="admin@kps.zm", role="admin", is_verified=True)
        admin_b.set_password("Pass1234!")
        stu_b_u = User(school_id=sch_b.id, username="ADM-S11-B1", email="stub1@kps.zm", role="student", is_verified=True)
        stu_b_u.set_password("Pass1234!")
        parent_b_u = User(school_id=sch_b.id, username="s11_parent_b", email="parb@kps.zm", role="parent", is_verified=True)
        parent_b_u.set_password("Pass1234!")

        db.session.add_all([admin_a, teacher_a_u, stu_a_u, parent_a_u, admin_b, stu_b_u, parent_b_u])
        db.session.flush()

        db.session.add(Teacher(
            school_id=sch_a.id,
            user_id=teacher_a_u.id,
            first_name="Mutale",
            last_name="Chanda",
            staff_no="STF-S11-1",
            email="tch@kca.zm",
        ))
        parent_a = Parent(school_id=sch_a.id, user_id=parent_a_u.id, first_name="Ruth", last_name="Mumba", email="para@kca.zm", phone="0977111333")
        parent_b = Parent(school_id=sch_b.id, user_id=parent_b_u.id, first_name="Peter", last_name="Daka", email="parb@kps.zm", phone="0966111333")
        db.session.add_all([parent_a, parent_b])
        db.session.flush()

        stu_a = Student(school_id=sch_a.id, user_id=stu_a_u.id, first_name="Bwalya", last_name="Mumba", admission_no="ADM-S11-A1", class_id=cls_a.id, status="active")
        stu_b = Student(school_id=sch_b.id, user_id=stu_b_u.id, first_name="Lombe", last_name="Daka", admission_no="ADM-S11-B1", class_id=cls_b.id, status="active")
        db.session.add_all([stu_a, stu_b])
        db.session.flush()
        stu_a_u.student_id = stu_a.id
        stu_b_u.student_id = stu_b.id

        db.session.add_all([
            ParentStudent(school_id=sch_a.id, parent_id=parent_a.id, student_id=stu_a.id),
            ParentStudent(school_id=sch_b.id, parent_id=parent_b.id, student_id=stu_b.id),
        ])
        db.session.commit()

        return {
            "superadmin_id": superadmin.id,
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "term_a_id": term_a.id,
            "term_b_id": term_b.id,
            "stu_a_id": stu_a.id,
            "stu_b_id": stu_b.id,
            "stu_a_user_id": stu_a_u.id,
            "parent_a_user_id": parent_a_u.id,
        }


@pytest.fixture
def s11_env(tmp_path):
    db_path = tmp_path / "phase0011_stage1_1.db"
    app = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SQLALCHEMY_ENGINE_OPTIONS": {
                "connect_args": {"timeout": 30, "check_same_thread": False},
            },
            "SECRET_KEY": "test-secret-phase0011-s11",
            "RATELIMIT_ENABLED": False,
            "IS_PRODUCTION": False,
            "LIPILA_ENV": "sandbox",
            "LIPILA_SIMULATOR_ENABLED": True,
            "LIPILA_API_KEY": "test-api-key",
            "LIPILA_WEBHOOK_SECRET": WEBHOOK_SECRET,
        }
    )
    ids = _seed_stage1_1_world(app)
    return app, app.test_client(), ids


def _new_pending_payment(app, ids, amount=400.00, ref="FEE-S11-001", status="pending"):
    with app.app_context():
        p = Payment(
            school_id=ids["school_a_id"],
            student_id=ids["stu_a_id"],
            term_id=ids["term_a_id"],
            amount_paid=amount,
            currency="ZMW",
            lipila_reference_id=ref,
            payment_method="mobile_money",
            status=status,
            is_sandbox_simulated=False,
        )
        db.session.add(p)
        db.session.commit()
        return p.id, ref


def test_01_two_simultaneous_webhook_deliveries_settle_once(s11_env):
    """Two simultaneous webhook deliveries synchronize at a barrier and settle the payment strictly once."""
    app, _, ids = s11_env
    pay_id, ref = _new_pending_payment(app, ids, amount=350.00, ref="FEE-SIMUL-WH-01")
    raw, hdrs = _sign_webhook({"referenceId": ref, "transactionId": "TX-SIMUL-1", "status": "Successful", "amount": "350.00", "currency": "ZMW"})

    barrier = threading.Barrier(2)
    results = []
    errors = []

    def _worker():
        try:
            c = app.test_client()
            barrier.wait(timeout=10)
            resp = c.post("/billing/webhook/lipila", data=raw, headers=hdrs)
            results.append((resp.status_code, resp.get_json()))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert not errors, f"Concurrent webhook worker errors: {errors}"
    assert len(results) == 2
    assert all(code == 200 for code, _ in results)
    statuses = sorted(body.get("status") for _, body in results)
    assert statuses == ["already_processed", "ok"]

    with app.app_context():
        p = db.session.get(Payment, pay_id)
        assert p.status == "completed"
        assert p.reference and p.reference.startswith("RCT-")
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["stu_a_user_id"], type="fee").count() == 1
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["parent_a_user_id"], type="fee").count() == 1
        assert ActivityLog.query.filter_by(school_id=ids["school_a_id"], event_type="fee_payment_confirmed").count() == 1
        assert calculate_balance(ids["stu_a_id"], ids["term_a_id"], ids["school_a_id"]) == 650.00


def test_02_status_reconciliation_racing_with_webhook_mid_http_call(s11_env):
    """
    While status polling is waiting on the outbound Lipila HTTP request:
      1) No DB lock is held (a concurrent webhook arrives and commits cleanly).
      2) When the HTTP poll returns, status reconciliation re-reads & locks the row,
         preserves the webhook's receipt reference, and produces zero duplicate notifications/logs.
    """
    app, client, ids = s11_env
    app.config["LIPILA_SIMULATOR_ENABLED"] = False
    pay_id, ref = _new_pending_payment(app, ids, amount=425.50, ref="FEE-RACE-POLL-WH")

    _login(client, "s11_parent_a")
    webhook_receipt_holder = {}

    def _interleaved_lipila_get(*args, **kwargs):
        # Deliver and commit the webhook WHILE api_billing_status is waiting on Lipila HTTP!
        wh_client = app.test_client()
        raw, hdrs = _sign_webhook({
            "referenceId": ref,
            "transactionId": "TX-WH-FIRST",
            "status": "Successful",
            "amount": "425.50",
            "currency": "ZMW",
        })
        wh_resp = wh_client.post("/billing/webhook/lipila", data=raw, headers=hdrs)
        assert wh_resp.status_code == 200
        with app.app_context():
            webhook_receipt_holder["receipt"] = db.session.get(Payment, pay_id).reference

        class FakeLipilaResp:
            status_code = 200
            content = b'{"status":"Successful"}'

            @staticmethod
            def json():
                return {
                    "referenceId": ref,
                    "transactionId": "TX-POLL-SECOND",
                    "status": "Successful",
                    "amount": "425.50",
                    "currency": "ZMW",
                }

        return FakeLipilaResp()

    with patch("services.lipila.requests.get", side_effect=_interleaved_lipila_get):
        poll_resp = client.get(f"/api/billing/status/{ref}")
        assert poll_resp.status_code == 200
        body = poll_resp.get_json()
        assert body["status"] == "completed"
        assert body["receipt_ref"] == webhook_receipt_holder["receipt"]

    with app.app_context():
        p = db.session.get(Payment, pay_id)
        assert p.reference == webhook_receipt_holder["receipt"]
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["stu_a_user_id"], type="fee").count() == 1
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["parent_a_user_id"], type="fee").count() == 1
        assert ActivityLog.query.filter_by(school_id=ids["school_a_id"], event_type="fee_payment_confirmed").count() == 1


def test_03_receipt_reference_remains_immutable_after_settlement(s11_env):
    """Once settled, neither repeated webhooks, late failed webhooks, nor status polls alter the receipt reference."""
    app, client, ids = s11_env
    app.config["LIPILA_SIMULATOR_ENABLED"] = False
    pay_id, ref = _new_pending_payment(app, ids, amount=200.00, ref="FEE-IMMUT-RCT")

    raw_ok, hdrs_ok = _sign_webhook({"referenceId": ref, "transactionId": "TX-IMM-1", "status": "Successful", "amount": "200.00", "currency": "ZMW"})
    assert client.post("/billing/webhook/lipila", data=raw_ok, headers=hdrs_ok).status_code == 200

    with app.app_context():
        original_receipt = db.session.get(Payment, pay_id).reference
        assert original_receipt and original_receipt.startswith("RCT-")

    # Replay completed webhook
    assert client.post("/billing/webhook/lipila", data=raw_ok, headers=hdrs_ok).status_code == 200

    # Late contradictory failed webhook cannot downgrade or clear receipt
    raw_fail, hdrs_fail = _sign_webhook({"referenceId": ref, "transactionId": "TX-IMM-1", "status": "Failed", "amount": "200.00", "currency": "ZMW"})
    r_fail = client.post("/billing/webhook/lipila", data=raw_fail, headers=hdrs_fail)
    assert r_fail.status_code == 200
    assert r_fail.get_json()["status"] == "already_processed"

    _login(client, "s11_parent_a")
    assert client.get(f"/api/billing/status/{ref}").get_json()["receipt_ref"] == original_receipt

    with app.app_context():
        p = db.session.get(Payment, pay_id)
        assert p.status == "completed"
        assert p.reference == original_receipt


def test_04_completion_notifications_and_activity_log_not_duplicated(s11_env):
    """Repeated webhook deliveries and status polls produce strictly one notification per recipient and one ActivityLog."""
    app, client, ids = s11_env
    app.config["LIPILA_SIMULATOR_ENABLED"] = False
    _, ref = _new_pending_payment(app, ids, amount=150.00, ref="FEE-NODUP-LOG")

    raw_ok, hdrs_ok = _sign_webhook({"referenceId": ref, "transactionId": "TX-ND-1", "status": "Successful", "amount": "150.00", "currency": "ZMW"})
    for _ in range(3):
        assert client.post("/billing/webhook/lipila", data=raw_ok, headers=hdrs_ok).status_code == 200

    _login(client, "s11_parent_a")
    assert client.get(f"/api/billing/status/{ref}").status_code == 200

    with app.app_context():
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["stu_a_user_id"], type="fee").count() == 1
        assert Notification.query.filter_by(school_id=ids["school_a_id"], user_id=ids["parent_a_user_id"], type="fee").count() == 1
        assert ActivityLog.query.filter_by(school_id=ids["school_a_id"], event_type="fee_payment_confirmed").count() == 1


def test_05_two_simultaneous_manual_payments_against_same_student_balance(s11_env):
    """Two concurrent K600 manual payments against a K1,000 balance: only one succeeds, preventing collective overpayment."""
    app, _, ids = s11_env
    barrier = threading.Barrier(2)
    codes = []
    errors = []

    def _manual_worker(idx: int):
        try:
            c = app.test_client()
            _login(c, "s11_admin_a")
            barrier.wait(timeout=10)
            r = c.post(
                "/api/admin/manual-payment",
                json={
                    "student_id": ids["stu_a_id"],
                    "term_id": ids["term_a_id"],
                    "amount": "600.00",
                    "bank_reference": f"BNK-CONC-BAL-{idx}",
                },
            )
            codes.append(r.status_code)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_manual_worker, args=(1,))
    t2 = threading.Thread(target=_manual_worker, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert not errors, f"Concurrent manual payment errors: {errors}"
    assert sorted(codes) == [201, 400]

    with app.app_context():
        assert Payment.query.filter_by(school_id=ids["school_a_id"], student_id=ids["stu_a_id"]).count() == 1
        assert calculate_balance(ids["stu_a_id"], ids["term_a_id"], ids["school_a_id"]) == 400.00


def test_06_duplicate_bank_references_submitted_concurrently_within_one_school(s11_env):
    """Two concurrent manual payments with identical bank_reference in the same school: only one is accepted."""
    app, _, ids = s11_env
    barrier = threading.Barrier(2)
    codes = []
    errors = []

    def _dup_bref_worker():
        try:
            c = app.test_client()
            _login(c, "s11_admin_a")
            barrier.wait(timeout=10)
            r = c.post(
                "/api/admin/manual-payment",
                json={
                    "student_id": ids["stu_a_id"],
                    "term_id": ids["term_a_id"],
                    "amount": "200.00",
                    "bank_reference": "BNK-DUP-SAME-SCH",
                },
            )
            codes.append(r.status_code)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_dup_bref_worker)
    t2 = threading.Thread(target=_dup_bref_worker)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert not errors, f"Concurrent bank_reference errors: {errors}"
    assert sorted(codes) == [201, 400]

    with app.app_context():
        assert Payment.query.filter_by(school_id=ids["school_a_id"], bank_reference="BNK-DUP-SAME-SCH").count() == 1


def test_07_same_bank_reference_allowed_in_different_school(s11_env):
    """Bank reference uniqueness is tenant-scoped: School B may record a bank reference already used in School A."""
    _, client, ids = s11_env

    _login(client, "s11_admin_a")
    r_a = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a_id"],
            "term_id": ids["term_a_id"],
            "amount": "250.00",
            "bank_reference": "SHARED-BANK-SLIP-77",
        },
    )
    assert r_a.status_code == 201
    _logout(client)

    _login(client, "s11_admin_b")
    r_b = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_b_id"],
            "term_id": ids["term_b_id"],
            "amount": "250.00",
            "bank_reference": "SHARED-BANK-SLIP-77",
        },
    )
    assert r_b.status_code == 201


def test_08_superadmin_receipt_access_with_null_school_id(s11_env):
    """Superadmin (school_id=None) can view completed payment receipts without hitting a 403 school_id error."""
    _, client, ids = s11_env

    _login(client, "s11_admin_a")
    r_pay = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a_id"],
            "term_id": ids["term_a_id"],
            "amount": "300.00",
            "bank_reference": "BNK-SA-RCPT-1",
        },
    )
    assert r_pay.status_code == 201
    payment_id = r_pay.get_json()["payment_id"]
    receipt_ref = r_pay.get_json()["reference"]
    _logout(client)

    _login(client, "p11_superadmin")
    r_rcpt = client.get(f"/api/billing/receipt/{payment_id}")
    assert r_rcpt.status_code == 200, r_rcpt.get_json()
    body = r_rcpt.get_json()
    assert body["reference"] == receipt_ref
    assert body["remaining_balance"] == 700.00


def test_09_superadmin_student_fee_authorization_and_status_access(s11_env):
    """Superadmin passes _authorize_student_fee_access and /api/billing/status/<ref> despite school_id=None."""
    app, client, ids = s11_env
    _, ref = _new_pending_payment(app, ids, amount=180.00, ref="FEE-SA-STATUS-1")

    _login(client, "p11_superadmin")
    r_st = client.get(f"/api/billing/status/{ref}")
    assert r_st.status_code == 200
    assert r_st.get_json()["reference_id"] == ref

    # Legacy Jinja fee-checkout GET uses _authorize_student_fee_access directly
    r_fc = client.get(f"/billing/fee-checkout/{ids['stu_a_id']}/{ids['term_a_id']}")
    assert r_fc.status_code == 200


def test_10_cross_school_admin_student_parent_and_subscription_idor_denied(s11_env):
    """Cross-school admins, students, and parents cannot view receipts, statuses, or checkouts; same-school non-admins cannot access subscriptions."""
    app, client, ids = s11_env

    # Create completed payment and pending subscription in School A
    _login(client, "s11_admin_a")
    r_pay = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a_id"],
            "term_id": ids["term_a_id"],
            "amount": "200.00",
            "bank_reference": "BNK-ISO-10",
        },
    )
    assert r_pay.status_code == 201
    pay_id = r_pay.get_json()["payment_id"]
    _logout(client)

    _, fee_ref = _new_pending_payment(app, ids, amount=100.00, ref="FEE-ISO-10")
    with app.app_context():
        sub = Subscription(
            school_id=ids["school_a_id"],
            lipila_reference_id="SUB-ISO-10",
            payment_method="mobile_money",
            plan="growth",
            billing_cycle="monthly",
            amount=950.00,
            currency="ZMW",
            status="pending",
        )
        db.session.add(sub)
        db.session.commit()

    # Cross-school Admin B, Student B, Parent B denied on School A receipt, status, and fee checkout
    for cross_user in ("s11_admin_b", "ADM-S11-B1", "s11_parent_b"):
        _login(client, cross_user)
        assert client.get(f"/api/billing/receipt/{pay_id}").status_code == 404
        assert client.get(f"/api/billing/status/{fee_ref}").status_code == 404
        assert client.get("/api/billing/status/SUB-ISO-10").status_code == 404
        assert client.post(
            "/api/billing/checkout-fee",
            json={
                "student_id": ids["stu_a_id"],
                "term_id": ids["term_a_id"],
                "amount": "50.00",
                "payment_method": "mobile_money",
                "phone_number": "0977111333",
            },
        ).status_code == 404
        _logout(client)

    # Same-school Teacher, Student, and Parent denied on School A subscription status & sandbox
    for non_admin in ("s11_teacher_a", "ADM-S11-A1", "s11_parent_a"):
        _login(client, non_admin)
        assert client.get("/api/billing/status/SUB-ISO-10").status_code == 404
        assert client.post("/api/billing/sandbox/SUB-ISO-10", json={"action": "approve"}).status_code == 404
        _logout(client)

    # Same-school Teacher denied on receipt
    _login(client, "s11_teacher_a")
    assert client.get(f"/api/billing/receipt/{pay_id}").status_code == 403


def test_11_sandbox_cannot_modify_completed_or_failed_payment(s11_env):
    """Sandbox simulator rejects attempts to approve a failed payment or decline a completed payment."""
    app, client, ids = s11_env
    failed_id, failed_ref = _new_pending_payment(app, ids, amount=120.00, ref="FEE-SBOX-FAILED", status="failed")
    comp_id, comp_ref = _new_pending_payment(app, ids, amount=120.00, ref="FEE-SBOX-COMP", status="pending")

    _login(client, "s11_parent_a")
    # Approve pending -> completed
    r_ok = client.post(f"/api/billing/sandbox/{comp_ref}", json={"action": "approve"})
    assert r_ok.status_code == 200
    orig_rcpt = r_ok.get_json()["receipt_ref"]

    # Cannot decline or re-approve an already completed payment
    assert client.post(f"/api/billing/sandbox/{comp_ref}", json={"action": "decline"}).status_code == 400
    assert client.post(f"/api/billing/sandbox/{comp_ref}", json={"action": "approve"}).status_code == 400

    # Cannot approve an already failed payment
    r_fail_to_ok = client.post(f"/api/billing/sandbox/{failed_ref}", json={"action": "approve"})
    assert r_fail_to_ok.status_code == 400

    with app.app_context():
        p_comp = db.session.get(Payment, comp_id)
        assert p_comp.status == "completed"
        assert p_comp.reference == orig_rcpt
        p_fail = db.session.get(Payment, failed_id)
        assert p_fail.status == "failed"
        assert p_fail.reference is None


def test_12_unexpected_failed_to_completed_transition_is_guarded_and_logged(s11_env, caplog):
    """A late completed webhook for an already-failed payment is blocked (409), logged, audited, and leaves status='failed'."""
    app, client, ids = s11_env
    pay_id, ref = _new_pending_payment(app, ids, amount=220.00, ref="FEE-FAIL-GUARD-1", status="failed")

    raw, hdrs = _sign_webhook({
        "referenceId": ref,
        "transactionId": "TX-LATE-WIN",
        "status": "Successful",
        "amount": "220.00",
        "currency": "ZMW",
    })
    with caplog.at_level(logging.WARNING):
        resp = client.post("/billing/webhook/lipila", data=raw, headers=hdrs)

    assert resp.status_code == 409
    assert resp.get_json()["status"] == "transition_blocked"
    assert any("Guarded unexpected failed->completed transition" in rec.message for rec in caplog.records)

    with app.app_context():
        p = db.session.get(Payment, pay_id)
        assert p.status == "failed"
        assert p.reference is None
        assert ActivityLog.query.filter_by(
            school_id=ids["school_a_id"],
            event_type="fee_payment_transition_blocked",
        ).count() == 1
        assert Notification.query.filter_by(school_id=ids["school_a_id"], type="fee").count() == 0


def test_13_zmw_two_decimal_precision_and_one_ngwee_boundaries(s11_env):
    """ZMW monetary validation enforces <= 2 decimal places (no silent rounding) and exact 0.01 ZMW matching."""
    app, client, ids = s11_env

    # Unit checks on helpers
    assert str(parse_zmw_amount("100")) == "100.00"
    assert str(parse_zmw_amount("100.05")) == "100.05"
    for invalid_val in [None, "", "abc", True, False, "-0.01", "0", "0.00", "100.001", "100.999", "399.995", "NaN", "Infinity"]:
        with pytest.raises(ValueError):
            parse_zmw_amount(invalid_val)

    assert amounts_match_zmw("400.00", 400.0) is True
    assert amounts_match_zmw("399.99", 400.0) is False  # 1-ngwee underpayment rejected
    assert amounts_match_zmw("400.01", 400.0) is False  # 1-ngwee overpayment rejected
    assert amounts_match_zmw("399.995", 400.0) is False  # Sub-ngwee excess precision rejected

    # API checks: reject >2 decimal places on online checkout & manual payment (no silent rounding!)
    _login(client, "s11_parent_a")
    r_chk = client.post(
        "/api/billing/checkout-fee",
        json={
            "student_id": ids["stu_a_id"],
            "term_id": ids["term_a_id"],
            "amount": "100.125",
            "payment_method": "mobile_money",
            "phone_number": "0977111333",
        },
    )
    assert r_chk.status_code == 400
    assert "two decimal" in r_chk.get_json()["error"].lower()
    _logout(client)

    _login(client, "s11_admin_a")
    r_man = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a_id"],
            "term_id": ids["term_a_id"],
            "amount": "100.999",
            "bank_reference": "BNK-3DEC",
        },
    )
    assert r_man.status_code == 400
    assert "two decimal" in r_man.get_json()["error"].lower()

    # Exact 1-ngwee boundary payments succeed: 999.99 then 0.01 -> 0.00 balance, and a further 0.01 is rejected
    assert client.post(
        "/api/admin/manual-payment",
        json={"student_id": ids["stu_a_id"], "term_id": ids["term_a_id"], "amount": "999.99", "bank_reference": "BNK-99999"},
    ).status_code == 201

    with app.app_context():
        assert calculate_balance(ids["stu_a_id"], ids["term_a_id"], ids["school_a_id"]) == 0.01

    # 0.02 rejected when 0.01 remains (1-ngwee boundary!)
    assert client.post(
        "/api/admin/manual-payment",
        json={"student_id": ids["stu_a_id"], "term_id": ids["term_a_id"], "amount": "0.02", "bank_reference": "BNK-002"},
    ).status_code == 400

    # Exact 0.01 clears balance to 0.00
    assert client.post(
        "/api/admin/manual-payment",
        json={"student_id": ids["stu_a_id"], "term_id": ids["term_a_id"], "amount": "0.01", "bank_reference": "BNK-001"},
    ).status_code == 201

    with app.app_context():
        assert calculate_balance(ids["stu_a_id"], ids["term_a_id"], ids["school_a_id"]) == 0.00

    # Webhook rejects 1-ngwee discrepancy (199.99 vs 200.00) and sub-ngwee 199.995
    _, wh_ref = _new_pending_payment(app, ids, amount=200.00, ref="FEE-NGWEE-WH")
    for bad_wh_amt in ("199.99", "200.01", "199.995"):
        raw_bad, hdrs_bad = _sign_webhook({
            "referenceId": wh_ref,
            "transactionId": "TX-NGWEE",
            "status": "Successful",
            "amount": bad_wh_amt,
            "currency": "ZMW",
        })
        assert client.post("/billing/webhook/lipila", data=raw_bad, headers=hdrs_bad).status_code == 400
