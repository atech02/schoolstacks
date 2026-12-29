"""
Stage 8C / WP-8C-1 — Production Readiness Diagnostics Tests.

Covers:
- Authorization: unauthenticated, superadmin, admin, teacher, student, parent, cross-origin,
  production HTTPS Origin enforcement, and ignoring client-supplied params.
- Diagnostic behavior: Lipila, Spindle SMS, Vercel Blob, Scheduler/Cron, Application Config,
  contradictory environments, schema-sync policy, and safe handling of unexpected errors.
- Security & side-effect guarantees: zero secret leakage in JSON or logs, zero external network
  calls, zero SMS reservations/ledger writes, zero payment/Blob/email/DB/scheduler side effects.
"""
import json
import logging
from types import SimpleNamespace

import pytest
import requests

import app as app_module
from extensions import db, mail
from models import ActivityLog, SMSCreditReservation, SMSMonthlyUsage, School, User
from services.readiness import (
    STATUS_ERROR,
    STATUS_NOT_CONFIGURED,
    STATUS_READY,
    STATUS_WARNING,
    evaluate_app_configuration_readiness,
    evaluate_lipila_readiness,
    evaluate_production_readiness,
    evaluate_scheduler_cron_readiness,
    evaluate_spindle_sms_readiness,
    evaluate_vercel_blob_readiness,
)


def _dummy_app(cfg: dict):
    return SimpleNamespace(config=cfg)


@pytest.fixture
def readiness_app(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERADMIN_EMAIL", raising=False)
    monkeypatch.delenv("SUPERADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    db_file = tmp_path / "wp8c1_readiness.db"
    app = app_module.create_app(
        {
            "APP_ENV": "development",
            "ENV": "development",
            "IS_PRODUCTION": False,
            "IS_STAGING": False,
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file.as_posix()}",
            "DATABASE_URL_SOURCE": "SQLITE_DEFAULT",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "SECRET_KEY": "WP8C1_ULTRA_SECRET_KEY_VALUE",
            "CRON_SECRET": "WP8C1_SUPER_SECRET_CRON_TOKEN",
            "LIPILA_ENV": "sandbox",
            "LIPILA_API_KEY": "WP8C1_SECRET_LIPILA_KEY",
            "LIPILA_WEBHOOK_SECRET": "WP8C1_SECRET_LIPILA_WEBHOOK",
            "LIPILA_CALLBACK_URL": "https://schoolstacks.example/billing/webhook/lipila",
            "LIPILA_SANDBOX_URL": "https://api.lipila.dev/api/v1",
            "LIPILA_LIVE_URL": "https://api.lipila.io/api/v1",
            "LIPILA_SIMULATOR_ENABLED": False,
            "SMS_PROVIDER": "spindle",
            "SMS_ENABLED": False,
            "SMS_DRY_RUN": True,
            "SPINDLE_SMS_API_KEY": "WP8C1_SECRET_SPINDLE_KEY",
            "SPINDLE_SMS_BASE_URL": "https://sms.spindlesoftware.com/api",
            "SPINDLE_SMS_SENDER_ID": "Spindle",
            "BLOB_READ_WRITE_TOKEN": "WP8C1_SECRET_BLOB_TOKEN",
            "BLOB_STORE_ID": "WP8C1_SECRET_BLOB_STORE_ID",
        }
    )

    with app.app_context():
        school = School(
            name="Readiness Test School",
            subdomain="readinessschool",
            email="school@readiness.example",
            is_active=True,
        )
        db.session.add(school)
        db.session.commit()

        users = [
            ("superadmin", "superadmin", None, "superadmin@readiness.example"),
            ("schooladmin", "admin", school.id, "admin@readiness.example"),
            ("teacher1", "teacher", school.id, "teacher@readiness.example"),
            ("student1", "student", school.id, "student@readiness.example"),
            ("parent1", "parent", school.id, "parent@readiness.example"),
        ]
        for username, role, sid, email in users:
            existing = User.query.filter_by(username=username, school_id=sid).first()
            if existing:
                existing.set_password("TestPass123!")
                continue
            u = User(
                school_id=sid,
                username=username,
                email=email,
                role=role,
                is_verified=True,
            )
            u.set_password("TestPass123!")
            db.session.add(u)
        db.session.commit()

        yield app

        db.session.remove()
        db.engine.dispose()


def _login_as(client, username: str, password: str = "TestPass123!"):
    return client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )


# ──────────────────────────────────────────────────────────────────────
# 1. Authorization, Origin & Client-Input Isolation
# ──────────────────────────────────────────────────────────────────────


def test_readiness_rejects_unauthenticated_request(readiness_app):
    client = readiness_app.test_client()
    resp = client.get("/api/superadmin/readiness")
    assert resp.status_code in (401, 302)


@pytest.mark.parametrize("username", ["schooladmin", "teacher1", "student1", "parent1"])
def test_readiness_rejects_non_superadmin_roles(readiness_app, username):
    client = readiness_app.test_client()
    login_resp = _login_as(client, username)
    assert login_resp.status_code == 200

    resp = client.get("/api/superadmin/readiness")
    assert resp.status_code == 403


def test_readiness_allows_superadmin_and_returns_all_five_categories(readiness_app):
    client = readiness_app.test_client()
    assert _login_as(client, "superadmin").status_code == 200

    resp = client.get("/api/superadmin/readiness")
    assert resp.status_code == 200
    assert "no-store" in resp.headers.get("Cache-Control", "")

    data = resp.get_json()
    assert data["overall_status"] in (STATUS_READY, STATUS_WARNING, STATUS_NOT_CONFIGURED, STATUS_ERROR)
    assert data["environment"] == "development"
    assert isinstance(data["evaluated_at"], str) and len(data["evaluated_at"]) > 10
    assert data["summary"]["total"] == 5

    ids = [c["id"] for c in data["categories"]]
    assert ids == ["lipila", "spindle_sms", "vercel_blob", "scheduler_cron", "app_config"]
    for cat in data["categories"]:
        assert cat["status"] in (STATUS_READY, STATUS_WARNING, STATUS_NOT_CONFIGURED, STATUS_ERROR)
        assert cat["name"]
        assert cat["explanation"]
        assert cat["remediation"]
        assert cat["evaluated_at"]


def test_readiness_rejects_cross_origin_and_http_origin_in_production(readiness_app):
    client = readiness_app.test_client()
    assert _login_as(client, "superadmin").status_code == 200

    # Cross-origin rejected
    bad_origin = client.get(
        "/api/superadmin/readiness",
        headers={"Origin": "https://attacker.example"},
    )
    assert bad_origin.status_code == 403

    # HTTP Origin rejected when IS_PRODUCTION=True
    readiness_app.config["IS_PRODUCTION"] = True
    readiness_app.config["APP_ENV"] = "production"
    http_origin = client.get(
        "/api/superadmin/readiness",
        headers={"Origin": "http://localhost"},
    )
    assert http_origin.status_code == 403


def test_readiness_ignores_client_supplied_env_or_tenant_params(readiness_app):
    client = readiness_app.test_client()
    assert _login_as(client, "superadmin").status_code == 200

    resp = client.get("/api/superadmin/readiness?app_env=production&school_id=999")
    assert resp.status_code == 200
    assert resp.get_json()["environment"] == "development"


# ──────────────────────────────────────────────────────────────────────
# 2. Diagnostic Category Unit Behavior
# ──────────────────────────────────────────────────────────────────────


def test_lipila_diagnostics_configured_and_missing():
    ready = evaluate_lipila_readiness(
        {
            "IS_PRODUCTION": True,
            "LIPILA_ENV": "production",
            "LIPILA_API_KEY": "live_key",
            "LIPILA_WEBHOOK_SECRET": "wh_sec",
            "LIPILA_CALLBACK_URL": "https://schoolstacks.example/billing/webhook/lipila",
            "LIPILA_LIVE_URL": "https://api.lipila.io/api/v1",
            "LIPILA_SIMULATOR_ENABLED": False,
            "LIPILA_CURRENCY": "ZMW",
        }
    )
    assert ready["status"] == STATUS_READY

    missing_live = evaluate_lipila_readiness(
        {
            "IS_PRODUCTION": True,
            "LIPILA_ENV": "production",
            "LIPILA_API_KEY": "",
            "LIPILA_WEBHOOK_SECRET": "",
            "LIPILA_LIVE_URL": "https://api.lipila.io/api/v1",
            "LIPILA_SIMULATOR_ENABLED": False,
        }
    )
    assert missing_live["status"] == STATUS_NOT_CONFIGURED

    missing_webhook = evaluate_lipila_readiness(
        {
            "IS_PRODUCTION": True,
            "LIPILA_ENV": "production",
            "LIPILA_API_KEY": "live_key",
            "LIPILA_WEBHOOK_SECRET": "",
            "LIPILA_LIVE_URL": "https://api.lipila.io/api/v1",
            "LIPILA_SIMULATOR_ENABLED": False,
        }
    )
    assert missing_webhook["status"] == STATUS_WARNING


def test_spindle_sms_diagnostics_live_disabled_dry_run_and_missing_key():
    base = {
        "SMS_PROVIDER": "spindle",
        "SPINDLE_SMS_BASE_URL": "https://sms.spindlesoftware.com/api",
        "SPINDLE_SMS_SENDER_ID": "Spindle",
    }

    live = evaluate_spindle_sms_readiness(
        {**base, "SMS_ENABLED": True, "SMS_DRY_RUN": False, "SPINDLE_SMS_API_KEY": "key"}
    )
    assert live["status"] == STATUS_READY
    assert live["details"]["mode"] == "live"

    disabled = evaluate_spindle_sms_readiness(
        {**base, "SMS_ENABLED": False, "SMS_DRY_RUN": True, "SPINDLE_SMS_API_KEY": ""}
    )
    assert disabled["status"] == STATUS_NOT_CONFIGURED
    assert disabled["details"]["mode"] == "disabled"

    dry_run = evaluate_spindle_sms_readiness(
        {**base, "SMS_ENABLED": True, "SMS_DRY_RUN": True, "SPINDLE_SMS_API_KEY": "key"}
    )
    assert dry_run["status"] == STATUS_WARNING
    assert dry_run["details"]["mode"] == "dry_run"

    missing_key = evaluate_spindle_sms_readiness(
        {**base, "SMS_ENABLED": True, "SMS_DRY_RUN": False, "SPINDLE_SMS_API_KEY": ""}
    )
    assert missing_key["status"] == STATUS_ERROR
    assert missing_key["details"]["mode"] == "misconfigured"


def test_vercel_blob_diagnostics_missing_token_and_missing_store_id():
    missing_token = evaluate_vercel_blob_readiness(
        {"BLOB_READ_WRITE_TOKEN": "", "BLOB_STORE_ID": "store_abc", "IS_STAGING": True}
    )
    assert missing_token["status"] == STATUS_WARNING
    assert "BLOB_READ_WRITE_TOKEN" in missing_token["explanation"]
    assert "store_abc" not in json.dumps(missing_token)

    missing_store = evaluate_vercel_blob_readiness(
        {"BLOB_READ_WRITE_TOKEN": "tok_xyz", "BLOB_STORE_ID": "", "IS_STAGING": True}
    )
    assert missing_store["status"] == STATUS_WARNING
    assert "BLOB_STORE_ID" in missing_store["explanation"]
    assert "tok_xyz" not in json.dumps(missing_store)

    both_missing = evaluate_vercel_blob_readiness(
        {"BLOB_READ_WRITE_TOKEN": "", "BLOB_STORE_ID": "", "IS_STAGING": False}
    )
    assert both_missing["status"] == STATUS_NOT_CONFIGURED


def test_scheduler_diagnostics_staging_testing_and_production():
    staging_disabled = evaluate_scheduler_cron_readiness(
        _dummy_app(
            {
                "APP_ENV": "staging",
                "IS_PRODUCTION": False,
                "IS_STAGING": True,
                "TESTING": False,
                "ENABLE_SCHEDULER": False,
                "CRON_SECRET": "sec",
            }
        )
    )
    assert staging_disabled["status"] == STATUS_READY
    assert staging_disabled["details"]["expected_to_run"] is False

    testing_disabled = evaluate_scheduler_cron_readiness(
        _dummy_app(
            {
                "APP_ENV": "development",
                "IS_PRODUCTION": False,
                "IS_STAGING": False,
                "TESTING": True,
                "ENABLE_SCHEDULER": True,
                "CRON_SECRET": "sec",
            }
        )
    )
    assert testing_disabled["status"] == STATUS_WARNING
    assert testing_disabled["details"]["expected_to_run"] is False

    prod_no_cron = evaluate_scheduler_cron_readiness(
        _dummy_app(
            {
                "APP_ENV": "production",
                "IS_PRODUCTION": True,
                "IS_STAGING": False,
                "TESTING": False,
                "ENABLE_SCHEDULER": True,
                "CRON_SECRET": "",
            }
        )
    )
    assert prod_no_cron["status"] == STATUS_WARNING

    prod_ready = evaluate_scheduler_cron_readiness(
        _dummy_app(
            {
                "APP_ENV": "production",
                "IS_PRODUCTION": True,
                "IS_STAGING": False,
                "TESTING": False,
                "ENABLE_SCHEDULER": True,
                "CRON_SECRET": "prod_cron_secret",
            }
        )
    )
    assert prod_ready["status"] == STATUS_READY
    assert prod_ready["details"]["expected_to_run"] is True


def test_app_config_diagnostics_contradictory_env_and_schema_sync_policy():
    contradictory = evaluate_app_configuration_readiness(
        _dummy_app(
            {
                "APP_ENV": "staging",
                "IS_PRODUCTION": True,
                "IS_STAGING": False,
                "TESTING": False,
                "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
                "SECRET_KEY": "custom-strong-secret",
            }
        )
    )
    assert contradictory["status"] == STATUS_ERROR
    assert contradictory["details"]["environment_consistent"] is False

    prod_safe = evaluate_app_configuration_readiness(
        _dummy_app(
            {
                "APP_ENV": "production",
                "IS_PRODUCTION": True,
                "IS_STAGING": False,
                "TESTING": False,
                "AUTO_SCHEMA_SYNC": True,
                "STAGING_ALLOW_AUTO_SCHEMA_SYNC": True,
                "DATABASE_URL_SOURCE": "DATABASE_URL",
                "SQLALCHEMY_DATABASE_URI": "postgresql+psycopg://u:p@host/db",
                "SECRET_KEY": "custom-strong-prod-secret",
                "SESSION_COOKIE_SECURE": True,
            }
        )
    )
    assert prod_safe["status"] == STATUS_READY
    assert prod_safe["details"]["auto_schema_sync_effective"] is False

    staging_opt_in = evaluate_app_configuration_readiness(
        _dummy_app(
            {
                "APP_ENV": "staging",
                "IS_PRODUCTION": False,
                "IS_STAGING": True,
                "TESTING": False,
                "STAGING_ALLOW_AUTO_SCHEMA_SYNC": True,
                "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
                "SQLALCHEMY_DATABASE_URI": "postgresql+psycopg://u:p@staging/db",
                "SECRET_KEY": "custom-strong-staging-secret",
            }
        )
    )
    assert staging_opt_in["status"] == STATUS_WARNING
    assert staging_opt_in["details"]["auto_schema_sync_effective"] is True


def test_unexpected_diagnostic_error_is_handled_safely_without_leaking_secrets(monkeypatch, caplog):
    import services.readiness as readiness_mod

    def _boom(_cfg, _ts=None):
        raise RuntimeError("RAW_SECRET_TOKEN_LEAK_DO_NOT_EXPOSE")

    monkeypatch.setattr(readiness_mod, "evaluate_lipila_readiness", _boom)

    app = _dummy_app(
        {
            "APP_ENV": "development",
            "IS_PRODUCTION": False,
            "IS_STAGING": False,
            "TESTING": True,
            "DATABASE_URL_SOURCE": "SQLITE_DEFAULT",
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SECRET_KEY": "custom-secret",
        }
    )

    with caplog.at_level(logging.ERROR, logger="services.readiness"):
        result = evaluate_production_readiness(app)

    assert result["overall_status"] == STATUS_ERROR
    lipila = next(c for c in result["categories"] if c["id"] == "lipila")
    assert lipila["status"] == STATUS_ERROR
    assert "RAW_SECRET_TOKEN_LEAK_DO_NOT_EXPOSE" not in json.dumps(result)
    assert "RAW_SECRET_TOKEN_LEAK_DO_NOT_EXPOSE" not in caplog.text


# ──────────────────────────────────────────────────────────────────────
# 3. Secret-Exposure & Zero-Side-Effect Guarantees
# ──────────────────────────────────────────────────────────────────────


def test_readiness_endpoint_leaks_no_secrets_makes_no_network_calls_and_no_db_writes(
    readiness_app, monkeypatch, caplog
):
    def _forbid_network(*args, **kwargs):
        raise AssertionError("Outbound network call is strictly forbidden during readiness diagnostics!")

    def _forbid_mail(*args, **kwargs):
        raise AssertionError("Email dispatch is strictly forbidden during readiness diagnostics!")

    monkeypatch.setattr(requests, "request", _forbid_network)
    monkeypatch.setattr(requests, "get", _forbid_network)
    monkeypatch.setattr(requests, "post", _forbid_network)
    monkeypatch.setattr(requests.Session, "request", _forbid_network)
    monkeypatch.setattr(mail, "send", _forbid_mail)

    client = readiness_app.test_client()
    assert _login_as(client, "superadmin").status_code == 200

    with readiness_app.app_context():
        before_logs = ActivityLog.query.count()
        before_reservations = SMSCreditReservation.query.count()
        before_usage = SMSMonthlyUsage.query.count()

    with caplog.at_level(logging.DEBUG):
        resp = client.get("/api/superadmin/readiness")

    assert resp.status_code == 200
    body_text = resp.get_data(as_text=True)

    forbidden_secrets = [
        "WP8C1_ULTRA_SECRET_KEY_VALUE",
        "WP8C1_SUPER_SECRET_CRON_TOKEN",
        "WP8C1_SECRET_LIPILA_KEY",
        "WP8C1_SECRET_LIPILA_WEBHOOK",
        "WP8C1_SECRET_SPINDLE_KEY",
        "WP8C1_SECRET_BLOB_TOKEN",
        "WP8C1_SECRET_BLOB_STORE_ID",
        "wp8c1_readiness.db",
    ]
    for secret in forbidden_secrets:
        assert secret not in body_text, f"Secret leaked in JSON response: {secret}"
        assert secret not in caplog.text, f"Secret leaked in logs: {secret}"

    with readiness_app.app_context():
        assert ActivityLog.query.count() == before_logs
        assert SMSCreditReservation.query.count() == before_reservations
        assert SMSMonthlyUsage.query.count() == before_usage


# ──────────────────────────────────────────────────────────────────────
# 4. WP-8C-1 Polish Regression Tests (A1, A2, A3)
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("valid_sender", ["A", "Spindle", "EduManage26"])
def test_wp8c1_a2_spindle_valid_sender_ids_pass_live_readiness(valid_sender):
    res = evaluate_spindle_sms_readiness(
        {
            "SMS_PROVIDER": "spindle",
            "SMS_ENABLED": True,
            "SMS_DRY_RUN": False,
            "SPINDLE_SMS_API_KEY": "valid_live_key",
            "SPINDLE_SMS_BASE_URL": "https://sms.spindlesoftware.com/api",
            "SPINDLE_SMS_SENDER_ID": valid_sender,
        }
    )
    assert res["status"] == STATUS_READY
    assert res["details"]["mode"] == "live"
    assert res["details"]["sender_id_configured"] is True
    assert res["details"]["sender_id_valid"] is True


@pytest.mark.parametrize(
    "invalid_sender",
    [
        "",
        "   ",
        "SchoolStacks",  # 12 chars (>11)
        "Edu Manage",    # space
        "Edu-Manage!",   # punctuation/symbols
    ],
)
def test_wp8c1_a2_spindle_invalid_or_missing_sender_ids_never_report_ready(invalid_sender):
    res = evaluate_spindle_sms_readiness(
        {
            "SMS_PROVIDER": "spindle",
            "SMS_ENABLED": True,
            "SMS_DRY_RUN": False,
            "SPINDLE_SMS_API_KEY": "valid_live_key",
            "SPINDLE_SMS_BASE_URL": "https://sms.spindlesoftware.com/api",
            "SPINDLE_SMS_SENDER_ID": invalid_sender,
        }
    )
    assert res["status"] == STATUS_ERROR
    assert res["details"]["mode"] == "misconfigured"
    assert res["details"]["sender_id_valid"] is False
    assert "SPINDLE_SMS_SENDER_ID" in res["remediation"]
    if invalid_sender.strip():
        assert invalid_sender.strip() not in json.dumps(res)


def test_wp8c1_a3_readiness_referer_and_origin_precedence(readiness_app):
    client = readiness_app.test_client()
    assert _login_as(client, "superadmin").status_code == 200

    # 1. Allowed Referer with no Origin -> 200
    ok_ref = client.get(
        "/api/superadmin/readiness",
        headers={"Referer": "http://localhost/superadmin/readiness"},
    )
    assert ok_ref.status_code == 200

    # 2. Disallowed cross-origin Referer with no Origin -> 403 (and never leaks Referer)
    bad_ref_url = "https://evil-referer.example/phish?token=SECRET_REF"
    bad_ref = client.get(
        "/api/superadmin/readiness",
        headers={"Referer": bad_ref_url},
    )
    assert bad_ref.status_code == 403
    assert bad_ref.get_json()["code"] == "REFERER_FORBIDDEN"
    assert "evil-referer.example" not in bad_ref.get_data(as_text=True)
    assert "SECRET_REF" not in bad_ref.get_data(as_text=True)

    # 3. Valid Origin with absent Referer -> 200
    ok_origin = client.get(
        "/api/superadmin/readiness",
        headers={"Origin": "http://localhost"},
    )
    assert ok_origin.status_code == 200

    # 4. Invalid Origin with valid Referer -> 403 (Origin takes precedence)
    conflict = client.get(
        "/api/superadmin/readiness",
        headers={
            "Origin": "https://attacker.example",
            "Referer": "http://localhost/superadmin/readiness",
        },
    )
    assert conflict.status_code == 403
    assert conflict.get_json()["code"] == "ORIGIN_FORBIDDEN"

    # 5. Both Origin and Referer absent -> 200
    both_absent = client.get("/api/superadmin/readiness")
    assert both_absent.status_code == 200

    # 6. HTTP Referer in production -> 403
    readiness_app.config["IS_PRODUCTION"] = True
    readiness_app.config["APP_ENV"] = "production"
    http_ref_prod = client.get(
        "/api/superadmin/readiness",
        headers={"Referer": "http://localhost/superadmin/readiness"},
    )
    assert http_ref_prod.status_code == 403
    assert http_ref_prod.get_json()["code"] == "REFERER_FORBIDDEN"


def test_wp8c1_a1_superadmin_portal_readiness_uses_supported_ui_props():
    import os

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    portal_path = os.path.join(repo_root, "frontend", "src", "pages", "SuperadminPortal.tsx")
    with open(portal_path, "r", encoding="utf-8") as f:
        src = f.read()

    marker = "PRODUCTION READINESS DIAGNOSTICS TAB (WP-8C-1)"
    assert marker in src
    section = src.split(marker, 1)[1].split("MODAL 1:", 1)[0]

    assert "onDismiss={() => setReadinessError(null)}" in section
    assert "onClose=" not in section
    assert 'description="Click Refresh Diagnostics' in section
    assert 'tone="' not in section
    assert 'variant="blue"' in section
    assert 'variant="mustard"' in section
    assert 'variant="default"' in section
