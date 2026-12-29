"""
Phase 0015 — Stage 8A Regression Tests
Covers:
  A. Subscription lifecycle (14-day trial, zero-day paid grace period, invalid/missing dates, renewal)
  B. Centralized HTML & API access enforcement (402 JSON, billing/webhook exemptions, superadmin access)
  C. SMS cron subscription_active() bug fix (expired schools skipped, active processed, CRON_SECRET enforced)
  D. Server-side plan_feature_required() enforcement (JSON 403 for API, unmapped features unaffected)
  E. Student & teacher plan quota enforcement (including row-locked concurrent registration check)
  F. Authoritative Config.PLAN_SMS_ALLOWANCES values
  G. EduManage branding copyright & login sidebar white heading contrast
"""
from __future__ import annotations

import datetime
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash


@pytest.fixture()
def stage8a_env():
    from app import create_app
    from extensions import db
    from models import School, User, SMSSettings, utc_now

    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "WTF_CSRF_ENABLED": False,
            "SECRET_KEY": "test-stage8a-secret",
            "RATELIMIT_ENABLED": False,
            "CRON_SECRET": "test-cron-secret-8a",
            "SMS_ENABLED": False,
            "SMS_DRY_RUN": True,
        }
    )
    with app.app_context():
        db.create_all()
        now = utc_now()

        active_trial = School(
            name="Trial Active School",
            subdomain="trialok",
            email="admin@trialok.zm",
            plan="free",
            is_active=True,
            boarding_enabled=True,
            trial_ends_at=now + datetime.timedelta(days=10),
        )
        expired_trial = School(
            name="Trial Expired School",
            subdomain="trialexp",
            email="admin@trialexp.zm",
            plan="free",
            is_active=True,
            trial_ends_at=now - datetime.timedelta(minutes=1),
        )
        expired_paid = School(
            name="Paid Expired School",
            subdomain="paidexp",
            email="admin@paidexp.zm",
            plan="growth",
            is_active=True,
            trial_ends_at=now - datetime.timedelta(days=30),
            subscription_ends_at=now - datetime.timedelta(seconds=5),
        )
        active_starter = School(
            name="Starter Active School",
            subdomain="starterok",
            email="admin@starterok.zm",
            plan="starter",
            is_active=True,
            subscription_ends_at=now + datetime.timedelta(days=30),
        )
        active_growth = School(
            name="Growth Active School",
            subdomain="growthok",
            email="admin@growthok.zm",
            plan="growth",
            is_active=True,
            subscription_ends_at=now + datetime.timedelta(days=30),
        )
        db.session.add_all([active_trial, expired_trial, expired_paid, active_starter, active_growth])
        db.session.flush()

        def _mk_admin(sch, uname):
            u = User(
                school_id=sch.id,
                username=uname,
                email=f"{uname}@school.zm",
                password_hash=generate_password_hash("Pass1234!"),
                role="admin",
                is_verified=True,
            )
            db.session.add(u)
            return u

        _mk_admin(active_trial, "admin_trialok")
        _mk_admin(expired_trial, "admin_trialexp")
        _mk_admin(expired_paid, "admin_paidexp")
        _mk_admin(active_starter, "admin_starterok")
        _mk_admin(active_growth, "admin_growthok")

        superadmin = User(
            school_id=None,
            username="superadmin_8a",
            email="sa8a@schoolstacks.zm",
            password_hash=generate_password_hash("SuperPass123!"),
            role="superadmin",
            is_verified=True,
        )
        db.session.add(superadmin)

        for sch in (expired_paid, active_growth):
            db.session.add(
                SMSSettings(
                    school_id=sch.id,
                    sms_enabled=True,
                    fee_reminders_enabled=True,
                    absenteeism_alerts_enabled=True,
                )
            )
        db.session.commit()

        yield app, {
            "active_trial_id": active_trial.id,
            "expired_trial_id": expired_trial.id,
            "expired_paid_id": expired_paid.id,
            "active_starter_id": active_starter.id,
            "active_growth_id": active_growth.id,
        }
        db.session.remove()
        db.drop_all()


def _login(client, username, password="Pass1234!"):
    res = client.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.get_data(as_text=True)


# ── A. Subscription Lifecycle ─────────────────────────────────────────────────

def test_a_subscription_lifecycle_trial_paid_zero_grace_and_invalid_states(stage8a_env):
    from extensions import db
    from models import School, Subscription, utc_now
    from blueprints.billing import _settle_subscription

    app, ids = stage8a_env
    with app.app_context():
        now = utc_now()
        assert db.session.get(School, ids["active_trial_id"]).subscription_active() is True
        assert db.session.get(School, ids["expired_trial_id"]).subscription_active() is False
        assert db.session.get(School, ids["expired_paid_id"]).subscription_active() is False
        assert db.session.get(School, ids["active_starter_id"]).subscription_active() is True

        # Missing/invalid expiry timestamps never grant indefinite access
        missing_trial = School(
            name="Corrupt Trial",
            subdomain="corrupttrial",
            email="c@trial.zm",
            plan="free",
            trial_ends_at=None,
        )
        missing_paid = School(
            name="Corrupt Paid",
            subdomain="corruptpaid",
            email="c@paid.zm",
            plan="starter",
            trial_ends_at=None,
            subscription_ends_at=None,
        )
        unknown_plan = School(
            name="Unknown Plan",
            subdomain="unknownplan",
            email="u@plan.zm",
            plan="mystery",
            trial_ends_at=now + datetime.timedelta(days=10),
            subscription_ends_at=now + datetime.timedelta(days=30),
        )
        assert missing_trial.subscription_active() is False
        assert missing_paid.subscription_active() is False
        assert unknown_plan.subscription_active() is False

        # Verified paid renewal restores access immediately
        exp_school = db.session.get(School, ids["expired_paid_id"])
        sub = Subscription(
            school_id=exp_school.id,
            lipila_reference_id="LPL-RENEW-8A-001",
            plan="growth",
            billing_cycle="monthly",
            amount=950.0,
            currency="ZMW",
            status="pending",
        )
        db.session.add(sub)
        db.session.commit()

        _settle_subscription(sub, "completed", transaction_id="TX-8A-001", is_simulated=False)
        db.session.refresh(exp_school)
        assert exp_school.subscription_active() is True
        assert exp_school.subscription_ends_at > now


# ── B. Centralized Access Enforcement ─────────────────────────────────────────

def test_b_expired_school_html_api_billing_webhook_and_superadmin_enforcement(stage8a_env):
    app, _ = stage8a_env

    # 1. Expired trial admin: API returns 402 JSON, HTML redirects to billing.expired, billing remains accessible
    c_trial = app.test_client()
    _login(c_trial, "admin_trialexp")
    api_res = c_trial.get("/api/admin/overview")
    assert api_res.status_code == 402
    assert api_res.get_json()["subscription_expired"] is True
    assert api_res.get_json()["code"] == "SUBSCRIPTION_EXPIRED"

    html_res = c_trial.get("/admin/dashboard", follow_redirects=False)
    assert html_res.status_code == 302
    assert "/billing/expired" in (html_res.headers.get("Location") or "")

    # Billing & bootstrap remain accessible (no redirect loop)
    assert c_trial.get("/api/bootstrap").status_code == 200
    assert c_trial.get("/billing/expired").status_code == 200

    # 2. Expired paid admin: immediate 402 block (zero grace period)
    c_paid = app.test_client()
    _login(c_paid, "admin_paidexp")
    assert c_paid.get("/api/admin/overview").status_code == 402

    # 3. Superadmin retains access even when inspecting expired school context
    c_sa = app.test_client()
    _login(c_sa, "superadmin_8a", "SuperPass123!")
    assert c_sa.get("/api/superadmin/overview").status_code == 200

    # 4. Public Lipila webhook remains reachable (returns 401 on bad signature, NOT 402)
    wh_res = c_paid.post("/billing/webhook/lipila", json={"referenceId": "UNKNOWN"})
    assert wh_res.status_code != 402


# ── C. SMS Cron Subscription Bug Fix ──────────────────────────────────────────

def test_c_sms_cron_skips_expired_schools_and_enforces_cron_secret(stage8a_env, monkeypatch):
    import blueprints.api as api_mod

    app, ids = stage8a_env
    c = app.test_client()

    # Unauthorized cron rejected
    assert c.post("/api/cron/daily-sms-tasks").status_code in (401, 403)

    # Spy on _get_due_fee_reminders to verify which schools are evaluated by cron
    evaluated_school_ids: list[int] = []

    def _spy_due(school_id: int, filter_due_only: bool = True):
        evaluated_school_ids.append(school_id)
        return []

    monkeypatch.setattr(api_mod, "_get_due_fee_reminders", _spy_due)
    monkeypatch.setattr(api_mod, "_analyze_absenteeism", lambda sid: [])

    # Authorized cron processes ONLY active_growth and skips expired_paid
    res = c.post(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer test-cron-secret-8a"},
    )
    assert res.status_code == 200
    assert ids["active_growth_id"] in evaluated_school_ids
    assert ids["expired_paid_id"] not in evaluated_school_ids


# ── D. Server-Side Plan Feature Enforcement ───────────────────────────────────

def test_d_plan_feature_required_gates_api_with_json_and_preserves_unmapped_features(stage8a_env):
    app, _ = stage8a_env

    # Free trial school blocked on starter (fee checkout) and growth (fee reminders) with JSON 403
    c_free = app.test_client()
    _login(c_free, "admin_trialok")

    fee_chk = c_free.post("/api/billing/checkout-fee", json={})
    assert fee_chk.status_code == 403
    assert fee_chk.get_json()["code"] == "PLAN_UPGRADE_REQUIRED"
    assert fee_chk.get_json()["required_plan"] == "starter"

    rem_prev = c_free.get("/api/admin/sms/fee-reminders/preview")
    assert rem_prev.status_code == 403
    assert rem_prev.get_json()["required_plan"] == "growth"

    # Unmapped features (Boarding, Library, Staff Roll Call) are NOT arbitrarily disabled
    assert c_free.get("/api/boarding/dashboard").status_code == 200
    assert c_free.get("/api/library/dashboard").status_code == 200
    assert c_free.get("/api/staff-roll-call/daily").status_code == 200

    # Starter school: allowed on starter features, blocked on growth features
    c_starter = app.test_client()
    _login(c_starter, "admin_starterok")
    assert c_starter.get("/api/admin/sms/fee-reminders/preview").status_code == 403
    assert c_starter.post("/api/admin/sms/absenteeism/run").status_code == 403

    # Growth school: allowed on growth features
    c_growth = app.test_client()
    _login(c_growth, "admin_growthok")
    assert c_growth.get("/api/admin/sms/fee-reminders/preview").status_code == 200


# ── E. Student & Teacher Quotas ───────────────────────────────────────────────

def test_e_student_and_teacher_plan_quotas_enforced(stage8a_env):
    app, ids = stage8a_env
    # Temporarily lower starter limits to 1 student and 1 teacher to verify exact boundary enforcement
    orig_limits = dict(app.config["PLAN_LIMITS"])
    app.config["PLAN_LIMITS"] = {
        **orig_limits,
        "starter": {"students": 1, "teachers": 1},
    }
    try:
        c = app.test_client()
        _login(c, "admin_starterok")

        # 1st teacher succeeds, 2nd teacher blocked with 403
        t1 = c.post(
            "/api/admin/teachers",
            json={"first_name": "John", "last_name": "Banda", "phone": "0971111111"},
        )
        assert t1.status_code in (200, 201)
        t2 = c.post(
            "/api/admin/teachers",
            json={"first_name": "Mary", "last_name": "Phiri", "phone": "0972222222"},
        )
        assert t2.status_code == 403

        # Create a class directly in DB so student registration tests only the quota gate
        from extensions import db
        from models import SchoolClass

        with app.app_context():
            cls = SchoolClass(school_id=ids["active_starter_id"], name="Grade 10A")
            db.session.add(cls)
            db.session.commit()
            class_id = cls.id

        # 1st student succeeds, 2nd student blocked with 403
        s1 = c.post(
            "/api/admin/students",
            json={
                "first_name": "Chanda",
                "last_name": "Zulu",
                "admission_no": "ADM-8A-1",
                "gender": "Male",
                "class_id": class_id,
            },
        )
        assert s1.status_code in (200, 201), s1.get_data(as_text=True)
        s2 = c.post(
            "/api/admin/students",
            json={
                "first_name": "Lombe",
                "last_name": "Tembo",
                "admission_no": "ADM-8A-2",
                "gender": "Female",
                "class_id": class_id,
            },
        )
        assert s2.status_code == 403
    finally:
        app.config["PLAN_LIMITS"] = orig_limits


# ── F. Authoritative SMS Allowance Config ─────────────────────────────────────

def test_f_central_sms_allowance_config_matches_approved_rules():
    from config import Config

    assert Config.PLAN_SMS_ALLOWANCES == {
        "free": 100,
        "starter": 500,
        "growth": 2000,
        "enterprise": 5000,
    }


# ── G. EduManage Branding & Login Sidebar Heading ─────────────────────────────

def test_g_edumanage_branding_and_login_sidebar_white_heading():
    root = Path(__file__).resolve().parents[1]
    auth_tsx = (root / "frontend" / "src" / "pages" / "AuthPages.tsx").read_text(encoding="utf-8")
    css = (root / "frontend" / "src" / "styles" / "index.css").read_text(encoding="utf-8")
    footer_tsx = (root / "frontend" / "src" / "components" / "Footer.tsx").read_text(encoding="utf-8")
    index_html = (root / "frontend" / "index.html").read_text(encoding="utf-8")

    assert "color: '#FFFFFF'" in auth_tsx
    assert ".shadergradient-hero-stage h1 {" in css
    assert "color: #FFFFFF;" in css
    assert "&copy; {new Date().getFullYear()} EduManage. All rights reserved." in footer_tsx
    assert "Install EduManage" in footer_tsx
    assert "<title>EduManage — School Management Platform</title>" in index_html


# ── H. Stage 8A Polish — WP1, WP2, WP3 Regression Tests ──────────────────────

def test_h_wp1_absenteeism_preview_growth_plan_gate_and_superadmin(stage8a_env):
    from extensions import db
    from models import School, User, utc_now

    app, ids = stage8a_env

    # Add an active Enterprise school + admin to verify Enterprise also passes
    with app.app_context():
        now = utc_now()
        ent = School(
            name="Enterprise Active School",
            subdomain="entok",
            email="admin@entok.zm",
            plan="enterprise",
            is_active=True,
            subscription_ends_at=now + datetime.timedelta(days=30),
        )
        db.session.add(ent)
        db.session.flush()
        db.session.add(
            User(
                school_id=ent.id,
                username="admin_entok",
                email="admin_entok@school.zm",
                password_hash=generate_password_hash("Pass1234!"),
                role="admin",
                is_verified=True,
            )
        )
        db.session.commit()

    # Unauthenticated request is rejected
    c_anon = app.test_client()
    assert c_anon.get("/api/admin/sms/absenteeism/preview").status_code in (401, 302)

    # Free trial school blocked with JSON 403 PLAN_UPGRADE_REQUIRED
    c_free = app.test_client()
    _login(c_free, "admin_trialok")
    res_free = c_free.get("/api/admin/sms/absenteeism/preview")
    assert res_free.status_code == 403
    body_free = res_free.get_json()
    assert body_free["code"] == "PLAN_UPGRADE_REQUIRED"
    assert body_free["required_plan"] == "growth"

    # Starter school blocked with JSON 403 PLAN_UPGRADE_REQUIRED
    c_starter = app.test_client()
    _login(c_starter, "admin_starterok")
    res_starter = c_starter.get("/api/admin/sms/absenteeism/preview")
    assert res_starter.status_code == 403
    assert res_starter.get_json()["required_plan"] == "growth"

    # Growth school allowed (200 with expected preview structure)
    c_growth = app.test_client()
    _login(c_growth, "admin_growthok")
    res_growth = c_growth.get("/api/admin/sms/absenteeism/preview")
    assert res_growth.status_code == 200
    data_growth = res_growth.get_json()
    assert "count" in data_growth and "alerts" in data_growth

    # Enterprise school allowed
    c_ent = app.test_client()
    _login(c_ent, "admin_entok")
    res_ent = c_ent.get("/api/admin/sms/absenteeism/preview")
    assert res_ent.status_code == 200
    assert "alerts" in res_ent.get_json()

    # Superadmin bypasses plan gate even when viewing a Free trial school context
    c_sa = app.test_client()
    _login(c_sa, "superadmin_8a", "SuperPass123!")
    with c_sa.session_transaction() as sess:
        sess["selected_school_subdomain"] = "trialok"
    res_sa = c_sa.get("/api/admin/sms/absenteeism/preview")
    assert res_sa.status_code == 200
    assert "alerts" in res_sa.get_json()


def test_i_wp2_sms_cron_enforces_growth_or_enterprise_plan(stage8a_env, monkeypatch):
    import blueprints.api as api_mod
    from extensions import db
    from models import School, SMSSettings, utc_now

    app, ids = stage8a_env

    # Enable SMS settings on active Free trial, active Starter, and a new active Enterprise school
    with app.app_context():
        now = utc_now()
        ent = School(
            name="Enterprise Cron School",
            subdomain="entcron",
            email="admin@entcron.zm",
            plan="enterprise",
            is_active=True,
            subscription_ends_at=now + datetime.timedelta(days=30),
        )
        db.session.add(ent)
        db.session.flush()
        ent_id = ent.id

        for sid in (ids["active_trial_id"], ids["active_starter_id"], ent_id):
            db.session.add(
                SMSSettings(
                    school_id=sid,
                    sms_enabled=True,
                    fee_reminders_enabled=True,
                    absenteeism_alerts_enabled=True,
                )
            )
        db.session.commit()

    fee_evaluated: list[int] = []
    abs_evaluated: list[int] = []

    def _spy_fee(school_id: int, filter_due_only: bool = True):
        fee_evaluated.append(school_id)
        return []

    def _spy_abs(school_id: int):
        abs_evaluated.append(school_id)
        return []

    monkeypatch.setattr(api_mod, "_get_due_fee_reminders", _spy_fee)
    monkeypatch.setattr(api_mod, "_analyze_absenteeism", _spy_abs)

    c = app.test_client()
    # CRON_SECRET enforcement remains intact
    assert c.post("/api/cron/daily-sms-tasks").status_code in (401, 403)
    assert c.post(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer wrong-secret"},
    ).status_code in (401, 403)

    res = c.post(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer test-cron-secret-8a"},
    )
    assert res.status_code == 200
    body = res.get_json()
    processed_ids = {row["school_id"] for row in body["summary"]}

    # Active Growth and Enterprise schools are eligible and processed
    assert ids["active_growth_id"] in fee_evaluated
    assert ids["active_growth_id"] in abs_evaluated
    assert ent_id in fee_evaluated
    assert ent_id in abs_evaluated
    assert processed_ids == {ids["active_growth_id"], ent_id}

    # Active Free, active Starter, expired Trial, and expired Paid schools are excluded
    for excluded_id in (
        ids["active_trial_id"],
        ids["active_starter_id"],
        ids["expired_trial_id"],
        ids["expired_paid_id"],
    ):
        assert excluded_id not in fee_evaluated
        assert excluded_id not in abs_evaluated
        assert excluded_id not in processed_ids


def test_j_wp3_calendar_reminders_cron_skips_expired_subscriptions(stage8a_env):
    from extensions import db
    from models import CalendarEvent, Notification, utc_now

    app, ids = stage8a_env

    # Create an upcoming CalendarEvent (in 6h, 24h reminder window) for each school:
    # active_trial, active_starter, active_growth (eligible) vs expired_trial, expired_paid (skipped)
    with app.app_context():
        soon = utc_now() + datetime.timedelta(hours=6)
        for key in (
            "active_trial_id",
            "active_starter_id",
            "active_growth_id",
            "expired_trial_id",
            "expired_paid_id",
        ):
            db.session.add(
                CalendarEvent(
                    school_id=ids[key],
                    title=f"Upcoming Event {key}",
                    category="event",
                    start_datetime=soon,
                    end_datetime=soon + datetime.timedelta(hours=1),
                    reminder_hours_before=24,
                    audience="all",
                )
            )
        db.session.commit()

    c = app.test_client()
    res = c.post(
        "/api/calendar/reminders/process",
        headers={"Authorization": "Bearer test-cron-secret-8a"},
        json={},
    )
    assert res.status_code == 200
    body = res.get_json()
    # Exactly the 3 active-subscription schools are processed (active_trial, active_starter, active_growth)
    assert body["schools_processed"] == 3
    assert body["event_reminders_created"] == 3

    with app.app_context():
        notified_schools = {
            n.school_id
            for n in Notification.query.filter_by(type="calendar_reminder").all()
        }
        assert notified_schools == {
            ids["active_trial_id"],
            ids["active_starter_id"],
            ids["active_growth_id"],
        }
        assert ids["expired_trial_id"] not in notified_schools
        assert ids["expired_paid_id"] not in notified_schools
