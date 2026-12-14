"""
tests/test_phase0011_stage1_2_legacy_payment_hardening.py

Phase 0011, Stage 1.2 — Legacy Manual Payment Route Hardening Test Suite.
Verifies that `POST /admin/pay-fees/<student_id>` is retired (`410 Gone`), cannot
create `Payment` records or alter student balances, preserves auth/CSRF/tenant
guards, and leaves the React SPA `POST /api/admin/manual-payment` and receipt
endpoints completely intact.
"""
import datetime

import pytest

from app import create_app
from extensions import db
from models import (
    ActivityLog,
    FeeStructure,
    Parent,
    ParentStudent,
    Payment,
    School,
    SchoolClass,
    Student,
    Teacher,
    Term,
    User,
)
from utils import calculate_balance


def _seed_stage1_2_world(app):
    with app.app_context():
        today = datetime.date.today()
        active_until = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(days=30)

        sch_a = School(
            name="Livingstone Heritage School",
            subdomain="livingstoneheritage",
            email="admin@lh.zm",
            currency="ZMW",
            plan="starter",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        sch_b = School(
            name="Solwezi Hills School",
            subdomain="solwezihills",
            email="admin@sh.zm",
            currency="ZMW",
            plan="starter",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        cls_a = SchoolClass(school_id=sch_a.id, name="Grade 8A")
        cls_b = SchoolClass(school_id=sch_b.id, name="Grade 8B")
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

        db.session.add(FeeStructure(
            school_id=sch_a.id,
            class_id=cls_a.id,
            term_id=term_a.id,
            amount=1000.00,
            name="Tuition Fee",
            category="Tuition",
        ))

        admin_a = User(school_id=sch_a.id, username="s12_admin_a", email="admin@lh.zm", role="admin", is_verified=True)
        admin_a.set_password("Pass1234!")
        teacher_a = User(school_id=sch_a.id, username="s12_teacher_a", email="tch@lh.zm", role="teacher", is_verified=True)
        teacher_a.set_password("Pass1234!")
        stu_a_u = User(school_id=sch_a.id, username="ADM-S12-A1", email="stu@lh.zm", role="student", is_verified=True)
        stu_a_u.set_password("Pass1234!")
        parent_a_u = User(school_id=sch_a.id, username="s12_parent_a", email="par@lh.zm", role="parent", is_verified=True)
        parent_a_u.set_password("Pass1234!")
        admin_b = User(school_id=sch_b.id, username="s12_admin_b", email="admin@sh.zm", role="admin", is_verified=True)
        admin_b.set_password("Pass1234!")

        db.session.add_all([admin_a, teacher_a, stu_a_u, parent_a_u, admin_b])
        db.session.flush()

        db.session.add(Teacher(
            school_id=sch_a.id,
            user_id=teacher_a.id,
            first_name="Chipo",
            last_name="Banda",
            staff_no="STF-S12-1",
            email="tch@lh.zm",
        ))
        parent_a = Parent(
            school_id=sch_a.id,
            user_id=parent_a_u.id,
            first_name="Agnes",
            last_name="Zulu",
            email="par@lh.zm",
            phone="0977555666",
        )
        db.session.add(parent_a)
        db.session.flush()

        stu_a = Student(
            school_id=sch_a.id,
            user_id=stu_a_u.id,
            first_name="Mapalo",
            last_name="Zulu",
            admission_no="ADM-S12-A1",
            class_id=cls_a.id,
            status="active",
        )
        stu_b = Student(
            school_id=sch_b.id,
            first_name="Kunda",
            last_name="Mwale",
            admission_no="ADM-S12-B1",
            class_id=cls_b.id,
            status="active",
        )
        db.session.add_all([stu_a, stu_b])
        db.session.flush()
        stu_a_u.student_id = stu_a.id

        db.session.add(ParentStudent(school_id=sch_a.id, parent_id=parent_a.id, student_id=stu_a.id))
        db.session.commit()

        return {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "term_a_id": term_a.id,
            "stu_a_id": stu_a.id,
            "stu_b_id": stu_b.id,
        }


@pytest.fixture
def s12_env(tmp_path):
    db_path = tmp_path / "phase0011_stage1_2.db"
    app = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SECRET_KEY": "test-secret-phase0011-s12",
            "RATELIMIT_ENABLED": False,
            "IS_PRODUCTION": False,
        }
    )
    ids = _seed_stage1_2_world(app)
    return app, app.test_client(), ids


def _login(client, username: str, password: str = "Pass1234!", csrf_token: str | None = None):
    headers = {"X-CSRFToken": csrf_token} if csrf_token else {}
    resp = client.post("/api/auth/login", json={"username": username, "password": password}, headers=headers)
    assert resp.status_code == 200, f"Login failed for {username}: {resp.get_json()}"
    return resp


def _logout(client, csrf_token: str | None = None):
    headers = {"X-CSRFToken": csrf_token} if csrf_token else {}
    client.post("/api/auth/logout", headers=headers)


def test_01_direct_post_to_legacy_route_cannot_bypass_hardened_workflow(s12_env):
    """Direct POSTs (normal, overpayment, excess-decimal) to /admin/pay-fees/<id> are all rejected."""
    _, client, ids = s12_env
    _login(client, "s12_admin_a")

    for amt, bref in [("250.00", "LEG-1"), ("5000.00", "LEG-OVER"), ("100.999", "LEG-3DEC")]:
        resp = client.post(
            f"/admin/pay-fees/{ids['stu_a_id']}",
            data={
                "term_id": ids["term_a_id"],
                "amount": amt,
                "bank_reference": bref,
                "payment_date": "2026-12-12",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 410


def test_02_disabled_legacy_post_returns_documented_410_gone_json_response(s12_env):
    """Disabled legacy POST returns HTTP 410 Gone with LEGACY_ENDPOINT_RETIRED and never redirects."""
    _, client, ids = s12_env
    _login(client, "s12_admin_a")

    resp = client.post(
        f"/admin/pay-fees/{ids['stu_a_id']}",
        data={
            "term_id": ids["term_a_id"],
            "amount": "200.00",
            "bank_reference": "LEG-410",
            "payment_date": "2026-12-12",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 410
    assert "Location" not in resp.headers
    body = resp.get_json()
    assert body["code"] == "LEGACY_ENDPOINT_RETIRED"
    assert "/api/admin/manual-payment" in body["error"]


def test_03_no_payment_record_created_by_rejected_legacy_request(s12_env):
    """Rejected legacy POST creates zero Payment rows and zero fee_payment_confirmed ActivityLogs."""
    app, client, ids = s12_env
    _login(client, "s12_admin_a")

    resp = client.post(
        f"/admin/pay-fees/{ids['stu_a_id']}",
        data={
            "term_id": ids["term_a_id"],
            "amount": "300.00",
            "bank_reference": "LEG-NOPAY",
            "payment_date": "2026-12-12",
        },
    )
    assert resp.status_code == 410

    with app.app_context():
        assert Payment.query.count() == 0
        assert ActivityLog.query.filter_by(event_type="fee_payment_confirmed").count() == 0


def test_04_no_student_balance_changed_by_rejected_legacy_request(s12_env):
    """Student balance remains untouched before and after a rejected legacy POST."""
    app, client, ids = s12_env
    with app.app_context():
        before = calculate_balance(ids["stu_a_id"], ids["term_a_id"], ids["school_a_id"])
        assert before == 1000.00

    _login(client, "s12_admin_a")
    resp = client.post(
        f"/admin/pay-fees/{ids['stu_a_id']}",
        data={
            "term_id": ids["term_a_id"],
            "amount": "450.00",
            "bank_reference": "LEG-NOBAL",
            "payment_date": "2026-12-12",
        },
    )
    assert resp.status_code == 410

    with app.app_context():
        after = calculate_balance(ids["stu_a_id"], ids["term_a_id"], ids["school_a_id"])
        assert after == 1000.00


def test_05_unauthorized_users_cannot_use_legacy_route(s12_env):
    """Unauthenticated, non-admin (teacher/student/parent), and cross-school admin callers are rejected."""
    app, client, ids = s12_env

    # Unauthenticated -> redirected to login (302)
    r_unauth = client.post(
        f"/admin/pay-fees/{ids['stu_a_id']}",
        data={"term_id": ids["term_a_id"], "amount": "100.00", "bank_reference": "LEG-U1", "payment_date": "2026-12-12"},
        follow_redirects=False,
    )
    assert r_unauth.status_code in (302, 401)

    # Same-school non-admins -> 403 Forbidden
    for non_admin in ("s12_teacher_a", "ADM-S12-A1", "s12_parent_a"):
        _login(client, non_admin)
        r_role = client.post(
            f"/admin/pay-fees/{ids['stu_a_id']}",
            data={"term_id": ids["term_a_id"], "amount": "100.00", "bank_reference": f"LEG-{non_admin}", "payment_date": "2026-12-12"},
        )
        assert r_role.status_code == 403
        _logout(client)

    # Cross-school Admin B targeting School A student -> 404 Not Found
    _login(client, "s12_admin_b")
    r_cross = client.post(
        f"/admin/pay-fees/{ids['stu_a_id']}",
        data={"term_id": ids["term_a_id"], "amount": "100.00", "bank_reference": "LEG-CROSS", "payment_date": "2026-12-12"},
    )
    assert r_cross.status_code == 404

    with app.app_context():
        assert Payment.query.count() == 0


def test_06_csrf_protection_remains_effective_on_browser_post(tmp_path):
    """With WTF_CSRF_ENABLED=True, un-tokenized POSTs fail with 400 while tokenized SPA manual payment succeeds."""
    db_path = tmp_path / "phase0011_stage1_2_csrf.db"
    app = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SECRET_KEY": "test-secret-phase0011-s12-csrf",
            "RATELIMIT_ENABLED": False,
            "IS_PRODUCTION": False,
        }
    )
    ids = _seed_stage1_2_world(app)
    client = app.test_client()

    boot1 = client.get("/api/bootstrap").get_json()
    csrf1 = boot1["csrf_token"]
    _login(client, "s12_admin_a", csrf_token=csrf1)
    csrf2 = client.get("/api/bootstrap").get_json()["csrf_token"]

    # Missing CSRF token on legacy POST -> 400 Bad Request
    r_leg_nocsrf = client.post(
        f"/admin/pay-fees/{ids['stu_a_id']}",
        data={"term_id": ids["term_a_id"], "amount": "100.00", "bank_reference": "CSRF-1", "payment_date": "2026-12-12"},
    )
    assert r_leg_nocsrf.status_code == 400

    # NOTE: The /api blueprint is CSRF-exempt by pre-existing design (blueprints/api.py: csrf.exempt(api)),
    # relying on session + same-origin + role checks. That policy is out of scope for Stage 1.2 and is
    # documented as a limitation rather than asserted here.

    with app.app_context():
        assert Payment.query.count() == 0  # un-tokenized legacy POST created nothing

    # Valid CSRF token on legacy POST -> reaches view and returns 410 Gone (zero payment created)
    r_leg_csrf = client.post(
        f"/admin/pay-fees/{ids['stu_a_id']}",
        data={
            "csrf_token": csrf2,
            "term_id": ids["term_a_id"],
            "amount": "100.00",
            "bank_reference": "CSRF-3",
            "payment_date": "2026-12-12",
        },
    )
    assert r_leg_csrf.status_code == 410

    # Valid CSRF token on SPA manual payment -> 201 Created
    r_api_csrf = client.post(
        "/api/admin/manual-payment",
        json={"student_id": ids["stu_a_id"], "term_id": ids["term_a_id"], "amount": "100.00", "bank_reference": "CSRF-4"},
        headers={"X-CSRFToken": csrf2},
    )
    assert r_api_csrf.status_code == 201


def test_07_current_react_spa_manual_payment_api_still_works(s12_env):
    """POST /api/admin/manual-payment records valid partial payments and enforces Stage 1.1 guards."""
    app, client, ids = s12_env
    _login(client, "s12_admin_a")

    r_ok = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a_id"],
            "term_id": ids["term_a_id"],
            "amount": "375.50",
            "bank_reference": "BNK-S12-SPA-01",
        },
    )
    assert r_ok.status_code == 201
    body = r_ok.get_json()
    assert body["reference"].startswith("RCT-")

    # Duplicate bank reference still rejected
    assert client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a_id"],
            "term_id": ids["term_a_id"],
            "amount": "100.00",
            "bank_reference": "BNK-S12-SPA-01",
        },
    ).status_code == 400

    # Overpayment above remaining K624.50 still rejected
    assert client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a_id"],
            "term_id": ids["term_a_id"],
            "amount": "624.51",
            "bank_reference": "BNK-S12-SPA-02",
        },
    ).status_code == 400

    with app.app_context():
        assert calculate_balance(ids["stu_a_id"], ids["term_a_id"], ids["school_a_id"]) == 624.50


def test_08_existing_legacy_get_and_receipt_routes_remain_functional(s12_env):
    """Legacy GET /admin/pay-fees/<id> isolation and both legacy + SPA receipt GET routes remain functional."""
    _, client, ids = s12_env
    _login(client, "s12_admin_a")

    # Legacy GET isolation check (matches tests/test_edumanage.py expectations)
    assert client.get(f"/admin/pay-fees/{ids['stu_a_id']}").status_code == 200
    assert client.get(f"/admin/pay-fees/{ids['stu_b_id']}").status_code == 404

    # Create payment via hardened SPA API
    r_pay = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a_id"],
            "term_id": ids["term_a_id"],
            "amount": "500.00",
            "bank_reference": "BNK-S12-RCPT-01",
        },
    )
    assert r_pay.status_code == 201
    pay_id = r_pay.get_json()["payment_id"]
    rcpt_ref = r_pay.get_json()["reference"]

    # Both legacy GET /admin/receipt/<id> and SPA GET /api/billing/receipt/<id> succeed
    r_leg_rcpt = client.get(f"/admin/receipt/{pay_id}")
    assert r_leg_rcpt.status_code == 200
    assert rcpt_ref.encode("utf-8") in r_leg_rcpt.data

    r_api_rcpt = client.get(f"/api/billing/receipt/{pay_id}")
    assert r_api_rcpt.status_code == 200
    assert r_api_rcpt.get_json()["reference"] == rcpt_ref
    assert r_api_rcpt.get_json()["remaining_balance"] == 500.00
