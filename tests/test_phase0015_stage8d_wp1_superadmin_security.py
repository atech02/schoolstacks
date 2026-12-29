"""
Stage 8D / WP-8D-1 — Legacy Superadmin API CSRF, Origin/Referer & Row-Lock Hardening Tests.

Covers:
- POST security on /api/superadmin/schools/<id>/status, /toggle, and /plan:
  CSRF required/invalid, valid Origin, invalid Origin, Origin precedence over Referer,
  Referer fallback when Origin absent, production HTTPS enforcement, non-superadmin &
  unauthenticated rejection.
- GET security on /api/superadmin/overview, /api/superadmin/schools/<id>, /api/superadmin/activity:
  valid/invalid Origin, Referer fallback, Origin precedence, production HTTPS enforcement,
  non-superadmin & unauthenticated rejection, Cache-Control: no-store header.
- Mutation integrity:
  SELECT ... FOR UPDATE row-lock invocation spy on School mutations, paid-plan payment-integrity
  enforcement, atomic ActivityLog persistence, and full transaction rollback on failure.

Note: SQLite tests verify SQLAlchemy with_for_update() invocation and single-transaction rollback
atomicity; PostgreSQL multi-worker row-lock contention requires isolated Neon staging verification.
"""
from datetime import timedelta
import pytest

import app as app_module
import blueprints.api as api_mod
from extensions import db
from models import ActivityLog, School, Subscription, User, utc_now


@pytest.fixture
def sa_sec_app(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERADMIN_EMAIL", raising=False)
    monkeypatch.delenv("SUPERADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    db_file = tmp_path / "wp8d1_superadmin_sec.db"
    app = app_module.create_app(
        {
            "APP_ENV": "development",
            "ENV": "development",
            "IS_PRODUCTION": False,
            "IS_STAGING": False,
            "TESTING": True,
            "WTF_CSRF_ENABLED": True,
            "SESSION_COOKIE_SECURE": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file.as_posix()}",
            "DATABASE_URL_SOURCE": "SQLITE_DEFAULT",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "SECRET_KEY": "wp8d1-test-secret-key",
        }
    )

    with app.app_context():
        school = School(
            name="Security Audit Academy",
            subdomain="secaudit",
            email="contact@secaudit.example",
            plan="free",
            is_active=True,
        )
        db.session.add(school)
        db.session.commit()

        users = [
            ("superadmin", "superadmin", None, "superadmin@wp8d1.example"),
            ("admin1", "admin", school.id, "admin@secaudit.example"),
            ("teacher1", "teacher", school.id, "teacher@secaudit.example"),
            ("student1", "student", school.id, "student@secaudit.example"),
            ("parent1", "parent", school.id, "parent@secaudit.example"),
        ]
        for username, role, sid, email in users:
            existing = User.query.filter_by(username=username, school_id=sid).first()
            if existing:
                existing.set_password("SecPass123!")
                continue
            u = User(
                school_id=sid,
                username=username,
                email=email,
                role=role,
                is_verified=True,
            )
            u.set_password("SecPass123!")
            db.session.add(u)
        db.session.commit()

        app._test_school_id = school.id

    yield app

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _login_and_csrf(client, username: str) -> str:
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": "SecPass123!"},
    )
    assert resp.status_code == 200
    boot = client.get("/api/bootstrap")
    assert boot.status_code == 200
    return boot.get_json()["csrf_token"]


# ──────────────────────────────────────────────────────────────────────
# 1. POST Endpoint Security (/status, /toggle, /plan)
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("suffix,payload", [
    ("status", {"action": "suspend", "reason": "Audit check"}),
    ("toggle", {"action": "suspend", "reason": "Audit check"}),
    ("plan", {"plan": "free", "reason": "Audit check"}),
])
def test_legacy_superadmin_post_csrf_origin_referer_and_prod_https(sa_sec_app, suffix, payload):
    sid = sa_sec_app._test_school_id
    url = f"/api/superadmin/schools/{sid}/{suffix}"

    # Unauthenticated rejected
    anon = sa_sec_app.test_client()
    assert anon.post(url, json=payload).status_code in (401, 302)

    # Non-superadmin roles rejected (403)
    for role_user in ("admin1", "teacher1", "student1", "parent1"):
        c = sa_sec_app.test_client()
        csrf = _login_and_csrf(c, role_user)
        assert c.post(url, json=payload, headers={"X-CSRFToken": csrf}).status_code == 403

    # Superadmin security checks
    client = sa_sec_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    # Missing CSRF -> 403 CSRF_REQUIRED
    no_csrf = client.post(url, json=payload)
    assert no_csrf.status_code == 403
    assert no_csrf.get_json()["code"] == "CSRF_REQUIRED"

    # Invalid CSRF -> 403 CSRF_INVALID
    bad_csrf = client.post(url, json=payload, headers={"X-CSRFToken": "bad-token"})
    assert bad_csrf.status_code == 403
    assert bad_csrf.get_json()["code"] == "CSRF_INVALID"

    # Invalid Origin -> 403 CSRF_ORIGIN_MISMATCH
    bad_orig = client.post(
        url,
        json=payload,
        headers={"X-CSRFToken": csrf, "Origin": "https://evil.example"},
    )
    assert bad_orig.status_code == 403
    assert bad_orig.get_json()["code"] == "CSRF_ORIGIN_MISMATCH"

    # Origin precedence: invalid Origin + valid Referer -> 403 CSRF_ORIGIN_MISMATCH
    orig_prec = client.post(
        url,
        json=payload,
        headers={
            "X-CSRFToken": csrf,
            "Origin": "https://evil.example",
            "Referer": "http://localhost/superadmin/schools",
        },
    )
    assert orig_prec.status_code == 403
    assert orig_prec.get_json()["code"] == "CSRF_ORIGIN_MISMATCH"

    # Invalid Referer when Origin absent -> 403 CSRF_ORIGIN_MISMATCH
    bad_ref = client.post(
        url,
        json=payload,
        headers={"X-CSRFToken": csrf, "Referer": "https://evil.example/page"},
    )
    assert bad_ref.status_code == 403
    assert bad_ref.get_json()["code"] == "CSRF_ORIGIN_MISMATCH"

    # Production HTTPS enforcement
    sa_sec_app.config["IS_PRODUCTION"] = True
    sa_sec_app.config["APP_ENV"] = "production"
    prod_orig = client.post(
        url,
        json=payload,
        headers={"X-CSRFToken": csrf, "Origin": "http://localhost"},
    )
    assert prod_orig.status_code == 403
    assert prod_orig.get_json()["code"] == "CSRF_ORIGIN_MISMATCH"
    prod_ref = client.post(
        url,
        json=payload,
        headers={"X-CSRFToken": csrf, "Referer": "http://localhost/superadmin"},
    )
    assert prod_ref.status_code == 403
    assert prod_ref.get_json()["code"] == "CSRF_ORIGIN_MISMATCH"
    sa_sec_app.config["IS_PRODUCTION"] = False
    sa_sec_app.config["APP_ENV"] = "development"

    # Valid CSRF + valid Origin -> 200
    ok_origin = client.post(
        url,
        json=payload,
        headers={"X-CSRFToken": csrf, "Origin": "http://localhost"},
    )
    assert ok_origin.status_code == 200
    assert "no-store" in ok_origin.headers.get("Cache-Control", "")

    # Valid CSRF + valid Referer (no Origin) -> 200
    ok_ref = client.post(
        url,
        json=payload,
        headers={"X-CSRFToken": csrf, "Referer": "http://localhost/superadmin"},
    )
    assert ok_ref.status_code == 200


# ──────────────────────────────────────────────────────────────────────
# 2. GET Endpoint Security (/overview, /schools/<id>, /activity)
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path_tpl", [
    "/api/superadmin/overview",
    "/api/superadmin/schools/{sid}",
    "/api/superadmin/activity",
])
def test_legacy_superadmin_get_origin_referer_prod_https_and_cache_control(sa_sec_app, path_tpl):
    sid = sa_sec_app._test_school_id
    url = path_tpl.format(sid=sid)

    # Unauthenticated rejected
    assert sa_sec_app.test_client().get(url).status_code in (401, 302)

    # Non-superadmin rejected
    for role_user in ("admin1", "teacher1", "student1", "parent1"):
        c = sa_sec_app.test_client()
        _login_and_csrf(c, role_user)
        assert c.get(url).status_code == 403

    client = sa_sec_app.test_client()
    _login_and_csrf(client, "superadmin")

    # Invalid Origin -> 403
    assert client.get(url, headers={"Origin": "https://attacker.example"}).status_code == 403

    # Origin precedence: invalid Origin + valid Referer -> 403
    assert (
        client.get(
            url,
            headers={
                "Origin": "https://attacker.example",
                "Referer": "http://localhost/superadmin",
            },
        ).status_code
        == 403
    )

    # Invalid Referer when Origin absent -> 403
    assert client.get(url, headers={"Referer": "https://attacker.example/x"}).status_code == 403

    # Valid Origin -> 200 + Cache-Control: no-store
    ok_origin = client.get(url, headers={"Origin": "http://localhost"})
    assert ok_origin.status_code == 200
    assert "no-store" in ok_origin.headers.get("Cache-Control", "")

    # Valid Referer fallback -> 200 + Cache-Control: no-store
    ok_ref = client.get(url, headers={"Referer": "http://localhost/superadmin"})
    assert ok_ref.status_code == 200
    assert "no-store" in ok_ref.headers.get("Cache-Control", "")

    # Production HTTPS enforcement
    sa_sec_app.config["IS_PRODUCTION"] = True
    sa_sec_app.config["APP_ENV"] = "production"
    assert client.get(url, headers={"Origin": "http://localhost"}).status_code == 403
    assert client.get(url, headers={"Referer": "http://localhost/superadmin"}).status_code == 403
    sa_sec_app.config["IS_PRODUCTION"] = False
    sa_sec_app.config["APP_ENV"] = "development"


# ──────────────────────────────────────────────────────────────────────
# 3. Row Locking, Payment Integrity & Atomic ActivityLog Rollback
# ──────────────────────────────────────────────────────────────────────


def test_status_and_plan_mutations_acquire_row_lock_and_enforce_payment_integrity(sa_sec_app, monkeypatch):
    from sqlalchemy.orm import Query

    sid = sa_sec_app._test_school_id
    client = sa_sec_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    for_update_calls = []
    orig_with_for_update = Query.with_for_update

    def _spy_with_for_update(self, *args, **kwargs):
        for_update_calls.append(True)
        return orig_with_for_update(self, *args, **kwargs)

    monkeypatch.setattr(Query, "with_for_update", _spy_with_for_update)

    # 1. Status mutation acquires row lock and writes ActivityLog
    resp_susp = client.post(
        f"/api/superadmin/schools/{sid}/status",
        json={"action": "suspend", "reason": "WP8D1 row lock test"},
        headers={"X-CSRFToken": csrf},
    )
    assert resp_susp.status_code == 200
    assert len(for_update_calls) >= 1

    # 2. Unpaid paid-plan upgrade blocked (400) while row lock still acquired
    prev_locks = len(for_update_calls)
    unpaid = client.post(
        f"/api/superadmin/schools/{sid}/plan",
        json={"plan": "growth", "reason": "Unpaid attempt"},
        headers={"X-CSRFToken": csrf},
    )
    assert unpaid.status_code == 400
    assert len(for_update_calls) > prev_locks
    with sa_sec_app.app_context():
        assert db.session.get(School, sid).plan == "free"

    # 3. Verified paid subscription allows plan sync + atomic ActivityLog
    with sa_sec_app.app_context():
        sub = Subscription(
            school_id=sid,
            plan="growth",
            billing_cycle="monthly",
            amount=1500.0,
            currency="ZMW",
            status="active",
            period_start=utc_now(),
            period_end=utc_now() + timedelta(days=30),
        )
        db.session.add(sub)
        db.session.commit()

    paid_ok = client.post(
        f"/api/superadmin/schools/{sid}/plan",
        json={"plan": "growth", "reason": "Verified payment sync"},
        headers={"X-CSRFToken": csrf},
    )
    assert paid_ok.status_code == 200
    with sa_sec_app.app_context():
        assert db.session.get(School, sid).plan == "growth"
        assert ActivityLog.query.filter_by(event_type="subscription_plan_changed", school_id=sid).count() == 1


def test_failed_status_or_plan_mutation_rolls_back_atomically(sa_sec_app, monkeypatch):
    sid = sa_sec_app._test_school_id
    client = sa_sec_app.test_client()
    csrf = _login_and_csrf(client, "superadmin")

    with sa_sec_app.app_context():
        sub = Subscription(
            school_id=sid,
            plan="starter",
            billing_cycle="monthly",
            amount=500.0,
            currency="ZMW",
            status="active",
            period_start=utc_now(),
            period_end=utc_now() + timedelta(days=30),
        )
        db.session.add(sub)
        db.session.commit()

    def _boom_audit(*args, **kwargs):
        raise RuntimeError("Simulated ActivityLog write error")

    monkeypatch.setattr(api_mod, "record_activity", _boom_audit)

    # Status mutation failure rolls back school.is_active
    r_status = client.post(
        f"/api/superadmin/schools/{sid}/status",
        json={"action": "suspend", "reason": "Rollback test"},
        headers={"X-CSRFToken": csrf},
    )
    assert r_status.status_code == 500

    # Plan mutation failure rolls back school.plan
    r_plan = client.post(
        f"/api/superadmin/schools/{sid}/plan",
        json={"plan": "starter", "reason": "Rollback test"},
        headers={"X-CSRFToken": csrf},
    )
    assert r_plan.status_code == 500

    with sa_sec_app.app_context():
        s = db.session.get(School, sid)
        assert s.is_active is True
        assert s.plan == "free"
        assert ActivityLog.query.filter_by(event_type="school_suspended", school_id=sid).count() == 0
        assert ActivityLog.query.filter_by(event_type="subscription_plan_changed", school_id=sid).count() == 0
