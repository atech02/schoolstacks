"""
Original Stage 8D / Step 2 — Local Security Remediation Tests.

Covers:
- ACT-L1: Lipila authenticated HTTP redirect protection (allow_redirects=False, 301/302/303/307/308
  rejected on MoMo, Card, and check-status; no credential forwarding; normal 200 & timeout preserved).
- ACT-L2: Dedicated Lipila webhook secret (valid HMAC-SHA256, invalid/missing signature, missing/
  placeholder prod secret, no API-key fallback, x-api-key header alone rejected).
- ACT-L3: Production callback HTTPS enforcement (valid HTTPS, HTTP rejected, missing rejected,
  malformed/localhost/embedded-credentials rejected on both MoMo & Card; sandbox HTTP preserved).
- ACT-S1: SMS cron failure isolation (dict failure response without AttributeError, rate-limit
  break, per-school exception + rollback isolation, subsequent school processed, safe logging,
  accurate aggregate reporting, CRON_SECRET auth preserved).
"""
import hashlib
import hmac
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

import app as app_module
import blueprints.api as api_mod
from extensions import db
from models import SMSSettings, School
from services.lipila import LipilaClient, LipilaError, validate_lipila_callback_url


def _lipila_client(cfg_overrides: dict) -> LipilaClient:
    base = {
        "IS_PRODUCTION": True,
        "LIPILA_ENV": "production",
        "LIPILA_API_KEY": "live_lipila_api_key_secret_xyz",
        "LIPILA_WEBHOOK_SECRET": "dedicated_live_webhook_secret_987654",
        "LIPILA_LIVE_URL": "https://api.lipila.io/api/v1",
        "LIPILA_SANDBOX_URL": "https://api.lipila.dev/api/v1",
        "LIPILA_CALLBACK_URL": "https://schoolstacks.vercel.app/billing/webhook/lipila",
        "LIPILA_CURRENCY": "ZMW",
        "LIPILA_SIMULATOR_ENABLED": False,
    }
    base.update(cfg_overrides)
    return LipilaClient(app=SimpleNamespace(config=base))


def _mock_resp(status_code: int, payload: dict | None = None):
    r = MagicMock()
    r.status_code = status_code
    r.content = b"{}" if payload is not None else b""
    r.json.return_value = payload or {}
    return r


# ──────────────────────────────────────────────────────────────────────
# ACT-L1: Lipila Authenticated HTTP Redirect Protection
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("redirect_code", [301, 302, 303, 307, 308])
def test_act_l1_lipila_blocks_redirects_on_momo_card_and_status_check(monkeypatch, redirect_code):
    client = _lipila_client({})
    calls = []

    def _fake_post(url, **kwargs):
        calls.append(("POST", url, kwargs))
        return _mock_resp(redirect_code, {})

    def _fake_get(url, **kwargs):
        calls.append(("GET", url, kwargs))
        return _mock_resp(redirect_code, {})

    monkeypatch.setattr(requests, "post", _fake_post)
    monkeypatch.setattr(requests, "get", _fake_get)

    with pytest.raises(LipilaError, match="redirect"):
        client.initiate_mobile_money_collection(
            reference_id="LPL-MOMO-1",
            amount=500.0,
            phone_number="0977112233",
            narration="Starter Plan",
            callback_url="https://schoolstacks.vercel.app/billing/webhook/lipila",
        )

    with pytest.raises(LipilaError, match="redirect"):
        client.initiate_card_collection(
            reference_id="LPL-CARD-1",
            amount=500.0,
            customer_info={"first_name": "Alpha", "last_name": "Admin", "phone_number": "0977112233"},
            narration="Starter Plan",
            back_url="https://schoolstacks.vercel.app/billing/status/LPL-CARD-1",
            callback_url="https://schoolstacks.vercel.app/billing/webhook/lipila",
        )

    with pytest.raises(LipilaError, match="redirect"):
        client.check_transaction_status("LPL-STATUS-1")

    assert len(calls) == 3
    for _, _, kwargs in calls:
        assert kwargs.get("allow_redirects") is False


def test_act_l1_lipila_normal_200_and_timeout_handling_preserved(monkeypatch):
    client = _lipila_client({})

    monkeypatch.setattr(
        requests,
        "post",
        lambda url, **kwargs: (
            _mock_resp(200, {"transactionId": "TX-100", "status": "pending", "message": "Prompt sent"})
            if kwargs.get("allow_redirects") is False
            else _mock_resp(500, {})
        ),
    )
    res = client.initiate_mobile_money_collection(
        reference_id="LPL-OK-1",
        amount=500.0,
        phone_number="0977112233",
        narration="Starter Plan",
        callback_url="https://schoolstacks.vercel.app/billing/webhook/lipila",
    )
    assert res["transaction_id"] == "TX-100"
    assert res["status"] == "pending"

    def _timeout(*args, **kwargs):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(requests, "get", _timeout)
    with pytest.raises(LipilaError, match="timed out"):
        client.check_transaction_status("LPL-TO-1")


# ──────────────────────────────────────────────────────────────────────
# ACT-L2: Dedicated Lipila Webhook Secret
# ──────────────────────────────────────────────────────────────────────


def test_act_l2_webhook_verification_requires_dedicated_non_placeholder_secret():
    body = b'{"referenceId":"LPL-1","status":"successful","amount":500.00,"currency":"ZMW"}'
    wh_secret = "dedicated_live_webhook_secret_987654"
    api_key = "live_lipila_api_key_secret_xyz"

    client = _lipila_client({"LIPILA_WEBHOOK_SECRET": wh_secret, "LIPILA_API_KEY": api_key})

    valid_sig = hmac.new(wh_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    assert client.verify_webhook_request(body, {"X-Lipila-Signature": valid_sig}) is True
    assert client.verify_webhook_request(body, {"X-Lipila-Signature": f"sha256={valid_sig}"}) is True

    # Invalid & missing signature rejected
    assert client.verify_webhook_request(body, {"X-Lipila-Signature": "deadbeef"}) is False
    assert client.verify_webhook_request(body, {}) is False

    # x-api-key header alone MUST be rejected (even if matching API key or webhook secret)
    assert client.verify_webhook_request(body, {"x-api-key": api_key}) is False
    assert client.verify_webhook_request(body, {"x-api-key": wh_secret}) is False

    # Signature computed with API key instead of webhook secret MUST be rejected
    api_key_sig = hmac.new(api_key.encode("utf-8"), body, hashlib.sha256).hexdigest()
    assert client.verify_webhook_request(body, {"X-Lipila-Signature": api_key_sig}) is False

    # Missing production webhook secret MUST fail closed (no fallback to LIPILA_API_KEY!)
    client_no_wh = _lipila_client({"LIPILA_WEBHOOK_SECRET": "", "LIPILA_API_KEY": api_key})
    assert client_no_wh.verify_webhook_request(body, {"X-Lipila-Signature": api_key_sig}) is False
    assert client_no_wh.verify_webhook_request(body, {"x-api-key": api_key}) is False
    assert client_no_wh.verify_webhook_request(body, {}) is False

    # Placeholder production webhook secret MUST fail closed
    for placeholder in ("your_lipila_webhook_signature_secret", "replace_with_secret"):
        c_ph = _lipila_client({"LIPILA_WEBHOOK_SECRET": placeholder, "LIPILA_API_KEY": api_key})
        ph_sig = hmac.new(placeholder.encode("utf-8"), body, hashlib.sha256).hexdigest()
        assert c_ph.verify_webhook_request(body, {"X-Lipila-Signature": ph_sig}) is False
        assert c_ph.verify_webhook_request(body, {"X-Webhook-Secret": placeholder}) is False

    # Non-production sandbox simulator without webhook secret remains compatible
    sim_client = _lipila_client(
        {
            "IS_PRODUCTION": False,
            "LIPILA_ENV": "sandbox",
            "LIPILA_API_KEY": "",
            "LIPILA_WEBHOOK_SECRET": "",
            "LIPILA_SIMULATOR_ENABLED": True,
        }
    )
    assert sim_client.verify_webhook_request(body, {}) is True


# ──────────────────────────────────────────────────────────────────────
# ACT-L3: Production Callback HTTPS Enforcement
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad_callback",
    [
        "",
        "   ",
        "http://schoolstacks.vercel.app/billing/webhook/lipila",
        "https://localhost/billing/webhook/lipila",
        "https://127.0.0.1/billing/webhook/lipila",
        "https://user:secretpass@schoolstacks.vercel.app/billing/webhook/lipila",
        "not-a-valid-url",
        "https:///missing-host",
        "https://schoolstacks.vercel.app/billing\n/evil",
    ],
)
def test_act_l3_production_rejects_invalid_callbacks_on_momo_and_card(monkeypatch, bad_callback):
    client = _lipila_client({})

    def _should_not_call(*args, **kwargs):
        raise AssertionError("HTTP call must not execute when callback URL is invalid!")

    monkeypatch.setattr(requests, "post", _should_not_call)

    with pytest.raises(LipilaError) as exc_momo:
        client.initiate_mobile_money_collection(
            reference_id="LPL-CB-1",
            amount=500.0,
            phone_number="0977112233",
            narration="Starter Plan",
            callback_url=bad_callback,
        )
    assert "secretpass" not in str(exc_momo.value)

    with pytest.raises(LipilaError) as exc_card:
        client.initiate_card_collection(
            reference_id="LPL-CB-2",
            amount=500.0,
            customer_info={"first_name": "Alpha", "last_name": "Admin", "phone_number": "0977112233"},
            narration="Starter Plan",
            back_url="https://schoolstacks.vercel.app/billing/status/LPL-CB-2",
            callback_url=bad_callback,
        )
    assert "secretpass" not in str(exc_card.value)


def test_act_l3_valid_https_prod_and_http_sandbox_callbacks_accepted():
    assert (
        validate_lipila_callback_url(
            "https://schoolstacks.vercel.app/billing/webhook/lipila", require_https=True
        )
        == "https://schoolstacks.vercel.app/billing/webhook/lipila"
    )
    assert (
        validate_lipila_callback_url(
            "http://localhost:5000/billing/webhook/lipila", require_https=False
        )
        == "http://localhost:5000/billing/webhook/lipila"
    )


# ──────────────────────────────────────────────────────────────────────
# ACT-S1: SMS Cron Failure Isolation & Safe Dict Handling
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def cron_app(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERADMIN_EMAIL", raising=False)
    monkeypatch.delenv("SUPERADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    db_file = tmp_path / "stage8d_cron.db"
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
            "SECRET_KEY": "stage8d-cron-secret",
            "CRON_SECRET": "test-cron-secret-8d",
            "SMS_ENABLED": False,
            "SMS_DRY_RUN": True,
        }
    )

    with app.app_context():
        s1 = School(name="Alpha Growth", subdomain="alphagrowth", email="a@alpha.example", plan="growth", is_active=True)
        s2 = School(name="Beta Enterprise", subdomain="betaent", email="b@beta.example", plan="enterprise", is_active=True)
        db.session.add_all([s1, s2])
        db.session.commit()

        db.session.add_all([
            SMSSettings(school_id=s1.id, sms_enabled=True, fee_reminders_enabled=True, absenteeism_alerts_enabled=False),
            SMSSettings(school_id=s2.id, sms_enabled=True, fee_reminders_enabled=True, absenteeism_alerts_enabled=False),
        ])
        db.session.commit()
        app._test_school_ids = (s1.id, s2.id)

    yield app

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def test_act_s1_cron_auth_and_dict_failure_without_attribute_error(cron_app, monkeypatch):
    client = cron_app.test_client()

    # Unauthorized cron request rejected
    assert client.post("/api/cron/daily-sms-tasks").status_code in (401, 403)
    assert client.post("/api/cron/daily-sms-tasks", headers={"Authorization": "Bearer wrong"}).status_code in (401, 403)

    s1_id, s2_id = cron_app._test_school_ids
    monkeypatch.setattr(
        api_mod,
        "_get_due_fee_reminders",
        lambda sid, filter_due_only=True: [
            {"phone": "+260977000111", "message": "Fee due", "parent_name": "Parent 1"},
            {"phone": "+260977000222", "message": "Fee due", "parent_name": "Parent 2"},
        ],
    )

    sent_calls = []

    def _fake_send(**kwargs):
        sent_calls.append(kwargs["school_id"])
        if kwargs["school_id"] == s1_id:
            # Return a plain dict with rate limit error (previously raised AttributeError on res.error_message!)
            return {"success": False, "error": "HTTP 429 rate limit exceeded"}
        return {"success": True, "error": None}

    monkeypatch.setattr(api_mod, "send_school_sms", _fake_send)

    resp = client.post(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer test-cron-secret-8d"},
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "completed"
    assert body["schools_processed"] == 2
    assert body["schools_succeeded"] == 2
    assert body["schools_failed"] == 0

    by_id = {row["school_id"]: row for row in body["summary"]}
    # School 1 broke on HTTP 429 after 1st call; School 2 sent both reminders
    assert by_id[s1_id]["fee_reminders_sent"] == 0
    assert by_id[s2_id]["fee_reminders_sent"] == 2
    assert sent_calls.count(s1_id) == 1
    assert sent_calls.count(s2_id) == 2


def test_act_s1_cron_isolates_per_school_exception_rolls_back_and_continues(cron_app, monkeypatch, caplog):
    s1_id, s2_id = cron_app._test_school_ids
    client = cron_app.test_client()

    def _reminders(sid, filter_due_only=True):
        if sid == s1_id:
            raise RuntimeError("DB_FAILURE_SECRET_PHONE_+260977999888")
        return [{"phone": "+260977000333", "message": "Reminder", "parent_name": "Parent B"}]

    monkeypatch.setattr(api_mod, "_get_due_fee_reminders", _reminders)
    monkeypatch.setattr(api_mod, "send_school_sms", lambda **kwargs: {"success": True})

    rollback_count = []
    orig_rollback = db.session.rollback

    def _spy_rollback():
        rollback_count.append(True)
        return orig_rollback()

    monkeypatch.setattr(db.session, "rollback", _spy_rollback)

    with caplog.at_level(logging.ERROR):
        resp = client.post(
            "/api/cron/daily-sms-tasks",
            headers={"Authorization": "Bearer test-cron-secret-8d"},
        )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "completed_with_errors"
    assert body["schools_processed"] == 2
    assert body["schools_succeeded"] == 1
    assert body["schools_failed"] == 1

    by_id = {row["school_id"]: row for row in body["summary"]}
    assert by_id[s1_id]["status"] == "failed"
    assert by_id[s2_id]["status"] == "completed"
    assert by_id[s2_id]["fee_reminders_sent"] == 1
    assert len(rollback_count) >= 1
    # Sensitive exception text must NOT appear in logs or response
    assert "+260977999888" not in caplog.text
    assert "+260977999888" not in resp.get_data(as_text=True)


# ──────────────────────────────────────────────────────────────────────
# Stage 8D Step 2 Polish — Targeted Regression Tests for All 7 Findings
# ──────────────────────────────────────────────────────────────────────


def test_act_l2_f1_rejects_static_x_webhook_secret_and_supports_hmac_headers():
    body = b'{"referenceId":"LPL-200","status":"successful","amount":500.00,"currency":"ZMW"}'
    wh_secret = "dedicated_live_webhook_secret_987654"
    client = _lipila_client({"LIPILA_WEBHOOK_SECRET": wh_secret})

    valid_sig = hmac.new(wh_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    # Supported HMAC headers (case-insensitive, with or without sha256= prefix)
    assert client.verify_webhook_request(body, {"X-Lipila-Signature": valid_sig}) is True
    assert client.verify_webhook_request(body, {"x-lipila-signature": f"sha256={valid_sig}"}) is True
    assert client.verify_webhook_request(body, {"X-Webhook-Signature": valid_sig}) is True
    assert client.verify_webhook_request(body, {"x-webhook-signature": f"sha256={valid_sig}"}) is True

    # Tampered body MUST fail even with previously valid signature
    tampered_body = b'{"referenceId":"LPL-200","status":"successful","amount":9999.00,"currency":"ZMW"}'
    assert client.verify_webhook_request(tampered_body, {"X-Lipila-Signature": valid_sig}) is False

    # Static body-unbound X-Webhook-Secret MUST be rejected (ACT-L2-F1)
    assert client.verify_webhook_request(body, {"X-Webhook-Secret": wh_secret}) is False
    assert client.verify_webhook_request(body, {"x-webhook-secret": wh_secret}) is False


@pytest.mark.parametrize(
    "api_key,wh_secret",
    [
        (None, None),
        ("", ""),
        ("   ", "   "),
        (None, "your_lipila_webhook_signature_secret"),
        ("live_key", None),
        ("live_key", "   "),
        ("live_key", "placeholder_secret"),
    ],
)
def test_act_l2_f2_handles_none_empty_whitespace_and_placeholder_config(api_key, wh_secret):
    body = b'{"referenceId":"LPL-NONE","status":"successful","amount":100.00}'
    cfg = {
        "IS_PRODUCTION": True,
        "LIPILA_ENV": None,
        "LIPILA_API_KEY": api_key,
        "LIPILA_WEBHOOK_SECRET": wh_secret,
        "LIPILA_CURRENCY": None,
        "LIPILA_LIVE_URL": None,
        "LIPILA_SANDBOX_URL": None,
        "LIPILA_SIMULATOR_ENABLED": False,
    }
    # Must never raise AttributeError on None config values
    client = LipilaClient(app=SimpleNamespace(config=cfg))
    assert client.verify_webhook_request(body, {}) is False
    if wh_secret and str(wh_secret).strip():
        sig = hmac.new(str(wh_secret).strip().encode("utf-8"), body, hashlib.sha256).hexdigest()
        assert client.verify_webhook_request(body, {"X-Lipila-Signature": sig}) is False


@pytest.mark.parametrize(
    "wh_secret,expected_ready",
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("your_lipila_webhook_signature_secret", False),
        ("replace_with_live_webhook_secret", False),
        ("changeme_webhook", False),
        ("placeholder_wh_key", False),
        ("example_webhook_key", False),
        ("dedicated_live_webhook_secret_987654", True),
    ],
)
def test_act_l2_f3_readiness_agrees_with_webhook_verification(wh_secret, expected_ready):
    from services.readiness import STATUS_READY, STATUS_WARNING, evaluate_lipila_readiness

    cfg = {
        "IS_PRODUCTION": True,
        "LIPILA_ENV": "production",
        "LIPILA_API_KEY": "live_lipila_api_key_secret_xyz",
        "LIPILA_WEBHOOK_SECRET": wh_secret,
        "LIPILA_CALLBACK_URL": "https://schoolstacks.vercel.app/billing/webhook/lipila",
        "LIPILA_LIVE_URL": "https://api.lipila.io/api/v1",
        "LIPILA_SIMULATOR_ENABLED": False,
        "LIPILA_CURRENCY": "ZMW",
    }
    readiness = evaluate_lipila_readiness(cfg)
    client = LipilaClient(app=SimpleNamespace(config=cfg))
    body = b'{"referenceId":"LPL-RDY","status":"successful","amount":100.00}'
    sig = (
        hmac.new(str(wh_secret).strip().encode("utf-8"), body, hashlib.sha256).hexdigest()
        if wh_secret and str(wh_secret).strip()
        else ""
    )
    verified = client.verify_webhook_request(body, {"X-Lipila-Signature": sig} if sig else {})

    if expected_ready:
        assert readiness["status"] == STATUS_READY
        assert readiness["details"]["webhook_secret_configured"] is True
        assert verified is True
    else:
        assert readiness["status"] == STATUS_WARNING
        assert readiness["details"]["webhook_secret_configured"] is False
        assert verified is False


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://127.0.0.1/billing/webhook/lipila",
        "https://127.0.0.2/billing/webhook/lipila",
        "https://[::1]/billing/webhook/lipila",
        "https://localhost/billing/webhook/lipila",
        "https://localhost./billing/webhook/lipila",
        "https://api.localhost/billing/webhook/lipila",
        "https://10.0.0.1/billing/webhook/lipila",
        "https://172.16.0.5/billing/webhook/lipila",
        "https://192.168.1.10/billing/webhook/lipila",
        "https://169.254.169.254/latest/meta-data/",
        "https://[fc00::1]/billing/webhook/lipila",
        "https://[fd12:3456:789a::1]/billing/webhook/lipila",
        "https://[fe80::1]/billing/webhook/lipila",
        "https://[fe80::1%25eth0]/billing/webhook/lipila",
        "https://[::ffff:127.0.0.1]/billing/webhook/lipila",
        "https://[::ffff:169.254.169.254]/billing/webhook/lipila",
        "https://0.0.0.0/billing/webhook/lipila",
        "https://[::]/billing/webhook/lipila",
        "https://240.0.0.1/billing/webhook/lipila",
        "https://224.0.0.1/billing/webhook/lipila",
        "https://[ff02::1]/billing/webhook/lipila",
        "https://service.local/billing/webhook/lipila",
        "https://service.local./billing/webhook/lipila",
        "https://db.internal/billing/webhook/lipila",
        "https://db.internal./billing/webhook/lipila",
        "https://intranet/billing/webhook/lipila",
        "https://schoolstacks.vercel.app\\billing/webhook/lipila",
        "https://user:pass@schoolstacks.vercel.app/billing/webhook/lipila",
        "https://.../billing/webhook/lipila",
    ],
)
def test_act_l3_f2_rejects_private_reserved_metadata_and_malformed_prod_callbacks(bad_url):
    with pytest.raises(LipilaError):
        validate_lipila_callback_url(bad_url, require_https=True)


@pytest.mark.parametrize(
    "good_url",
    [
        "https://schoolstacks.vercel.app/billing/webhook/lipila",
        "https://schoolstacks.vercel.app./billing/webhook/lipila",
        "https://8.8.8.8/billing/webhook/lipila",
    ],
)
def test_act_l3_f2_accepts_valid_public_https_callbacks(good_url):
    assert validate_lipila_callback_url(good_url, require_https=True) == good_url


def test_act_l3_f1_api_checkout_routes_enforce_explicit_prod_callback_and_ignore_host_header(tmp_path, monkeypatch):
    from datetime import date
    from models import FeeStructure, SchoolClass, Student, Term, User

    monkeypatch.delenv("SUPERADMIN_EMAIL", raising=False)
    monkeypatch.delenv("SUPERADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    db_file = tmp_path / "stage8d_api_checkout.db"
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
            "SECRET_KEY": "stage8d-checkout-secret",
            "LIPILA_ENV": "production",
            "LIPILA_API_KEY": "live_lipila_api_key_secret_xyz",
            "LIPILA_WEBHOOK_SECRET": "dedicated_live_webhook_secret_987654",
            "LIPILA_LIVE_URL": "https://api.lipila.io/api/v1",
            "LIPILA_CALLBACK_URL": "",
            "LIPILA_SIMULATOR_ENABLED": False,
            "SESSION_COOKIE_SECURE": False,
        }
    )
    # Switch runtime config to production after SQLite test schema initialization
    app.config["IS_PRODUCTION"] = True

    with app.app_context():
        school = School(
            name="Prod Academy",
            subdomain="prodacad",
            email="admin@prod.example",
            plan="starter",
            is_active=True,
            is_email_verified=True,
        )
        db.session.add(school)
        db.session.commit()

        admin = User(
            school_id=school.id,
            username="prodadmin",
            email="admin@prod.example",
            role="admin",
            is_verified=True,
        )
        admin.set_password("StrongPass123!")
        cls = SchoolClass(school_id=school.id, name="Grade 10")
        term = Term(
            school_id=school.id,
            name="Term 1",
            start_date=date(2026, 1, 10),
            end_date=date(2026, 4, 10),
            is_active=True,
        )
        db.session.add_all([admin, cls, term])
        db.session.commit()

        stu = Student(
            school_id=school.id,
            admission_no="ADM-8D-1",
            first_name="Chanda",
            last_name="Banda",
            class_id=cls.id,
            status="active",
        )
        fee = FeeStructure(school_id=school.id, class_id=cls.id, term_id=term.id, amount=1000.0)
        db.session.add_all([stu, fee])
        db.session.commit()
        admin_id, school_id, stu_id, term_id = admin.id, school.id, stu.id, term.id

    client = app.test_client()
    login_resp = client.post(
        "/api/auth/login",
        json={"username": "prodadmin", "password": "StrongPass123!"},
        base_url="https://evil.attacker.example",
    )
    assert login_resp.status_code == 200, login_resp.get_json()

    outbound_calls = []

    def _spy_post(url, **kwargs):
        outbound_calls.append((url, kwargs))
        return _mock_resp(200, {"transactionId": "TX-API-1", "status": "pending"})

    monkeypatch.setattr(requests, "post", _spy_post)

    # 1. Missing / empty / HTTP callback URL in production MUST fail closed with ZERO outbound calls
    for bad_cb in (None, "", "   ", "http://schoolstacks.vercel.app/billing/webhook/lipila"):
        app.config["LIPILA_CALLBACK_URL"] = bad_cb
        r_sub = client.post(
            "/api/billing/checkout-subscription",
            json={"plan": "growth", "cycle": "monthly", "payment_method": "mobile_money", "phone_number": "0977112233"},
            base_url="https://evil.attacker.example",
        )
        assert r_sub.status_code == 400
        assert "live_lipila_api_key_secret_xyz" not in r_sub.get_data(as_text=True)

        r_fee = client.post(
            "/api/billing/checkout-fee",
            json={"student_id": stu_id, "term_id": term_id, "amount": 250.0, "payment_method": "mobile_money", "phone_number": "0977112233"},
            base_url="https://evil.attacker.example",
        )
        assert r_fee.status_code == 400
        assert "live_lipila_api_key_secret_xyz" not in r_fee.get_data(as_text=True)

    assert len(outbound_calls) == 0

    # 2. Valid explicit HTTPS callback URL MUST be used even if Host header is spoofed
    explicit_cb = "https://schoolstacks.vercel.app/billing/webhook/lipila"
    app.config["LIPILA_CALLBACK_URL"] = explicit_cb

    r_sub_ok = client.post(
        "/api/billing/checkout-subscription",
        json={"plan": "growth", "cycle": "monthly", "payment_method": "mobile_money", "phone_number": "0977112233"},
        base_url="https://evil.attacker.example",
    )
    assert r_sub_ok.status_code == 200

    r_fee_ok = client.post(
        "/api/billing/checkout-fee",
        json={"student_id": stu_id, "term_id": term_id, "amount": 250.0, "payment_method": "mobile_money", "phone_number": "0977112233"},
        base_url="https://evil.attacker.example",
    )
    assert r_fee_ok.status_code == 200
    assert len(outbound_calls) == 2
    for _, kwargs in outbound_calls:
        assert kwargs["headers"]["callbackUrl"] == explicit_cb
        assert "evil.attacker.example" not in kwargs["headers"]["callbackUrl"]
        assert kwargs.get("allow_redirects") is False


def test_act_s1_f1_cron_isolates_subscription_active_and_sms_settings_failures(cron_app, monkeypatch, caplog):
    s1_id, s2_id = cron_app._test_school_ids
    client = cron_app.test_client()

    monkeypatch.setattr(
        api_mod,
        "_get_due_fee_reminders",
        lambda sid, filter_due_only=True: [
            {"phone": "+260977000333", "message": "Reminder", "parent_name": "Parent B"}
        ],
    )
    monkeypatch.setattr(api_mod, "send_school_sms", lambda **kwargs: {"success": True, "status": "sent"})

    # Part A: Failure inside School.subscription_active() for School 1
    orig_sub_active = School.subscription_active

    def _boom_sub_active(self):
        if self.id == s1_id:
            raise RuntimeError("SUBSCRIPTION_QUERY_SECRET_+260977555444")
        return orig_sub_active(self)

    monkeypatch.setattr(School, "subscription_active", _boom_sub_active)

    with caplog.at_level(logging.ERROR):
        resp_a = client.post(
            "/api/cron/daily-sms-tasks",
            headers={"Authorization": "Bearer test-cron-secret-8d"},
        )
    assert resp_a.status_code == 200
    body_a = resp_a.get_json()
    assert body_a["status"] == "completed_with_errors"
    assert body_a["schools_succeeded"] == 1
    assert body_a["schools_failed"] == 1
    by_id_a = {r["school_id"]: r for r in body_a["summary"]}
    assert by_id_a[s1_id]["status"] == "failed"
    assert by_id_a[s2_id]["status"] == "completed"
    assert by_id_a[s2_id]["fee_reminders_sent"] == 1
    assert "+260977555444" not in caplog.text

    # Restore subscription_active and test Part B: Failure inside SMSSettings query for School 1
    monkeypatch.setattr(School, "subscription_active", orig_sub_active)
    real_sms_settings = SMSSettings

    class _FailingSettingsQuery:
        def filter_by(self, **kw):
            if kw.get("school_id") == s1_id:
                raise RuntimeError("SETTINGS_DB_ERR_SECRET_TOKEN_XYZ")
            return real_sms_settings.query.filter_by(**kw)

    monkeypatch.setattr(api_mod, "SMSSettings", SimpleNamespace(query=_FailingSettingsQuery()))

    resp_b = client.post(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer test-cron-secret-8d"},
    )
    assert resp_b.status_code == 200
    body_b = resp_b.get_json()
    assert body_b["status"] == "completed_with_errors"
    assert body_b["schools_succeeded"] == 1
    assert body_b["schools_failed"] == 1
    by_id_b = {r["school_id"]: r for r in body_b["summary"]}
    assert by_id_b[s1_id]["status"] == "failed"
    assert by_id_b[s2_id]["status"] == "completed"
    assert by_id_b[s2_id]["fee_reminders_sent"] == 1
    assert "SETTINGS_DB_ERR_SECRET_TOKEN_XYZ" not in resp_b.get_data(as_text=True)


def test_act_s1_f2_held_for_review_classified_and_counted_separately(cron_app, monkeypatch):
    from models import SMSMessage

    # Unit checks on _extract_cron_sms_outcome across all 5 categories
    assert api_mod._extract_cron_sms_outcome({"success": True, "status": "delivered"})[0] == "delivered"
    assert api_mod._extract_cron_sms_outcome({"success": True, "status": "sent"})[0] == "accepted"
    assert api_mod._extract_cron_sms_outcome({"success": True, "status": "held_for_review", "held_for_review": True})[0] == "held_for_review"
    assert api_mod._extract_cron_sms_outcome({"success": False, "status": "failed", "uncertain": True})[0] == "uncertain"
    assert api_mod._extract_cron_sms_outcome({"success": False, "status": "failed", "error": "HTTP 400"})[0] == "failed"
    assert api_mod._extract_cron_sms_outcome(None)[0] == "failed"

    msg_held = SMSMessage(status="held_for_review", error_message=None)
    msg_sent = SMSMessage(status="sent", error_message=None)
    assert api_mod._extract_cron_sms_outcome(msg_held)[0] == "held_for_review"
    assert api_mod._extract_cron_sms_outcome(msg_sent)[0] == "accepted"

    # End-to-end cron aggregation: Spindle 202 held_for_review counted separately from sent
    s1_id, s2_id = cron_app._test_school_ids
    client = cron_app.test_client()
    monkeypatch.setattr(
        api_mod,
        "_get_due_fee_reminders",
        lambda sid, filter_due_only=True: [
            {"phone": "+260977000111", "message": "Fee due 1", "parent_name": "Parent 1"},
            {"phone": "+260977000222", "message": "Fee due 2", "parent_name": "Parent 2"},
        ],
    )

    def _fake_send(**kwargs):
        if kwargs["school_id"] == s1_id and kwargs["recipient_phone"] == "+260977000111":
            return SMSMessage(status="held_for_review", error_message=None)
        if kwargs["school_id"] == s1_id:
            return SMSMessage(status="sent", error_message=None)
        return {"success": True, "status": "held_for_review", "held_for_review": True}

    monkeypatch.setattr(api_mod, "send_school_sms", _fake_send)

    resp = client.post(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer test-cron-secret-8d"},
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "completed"
    assert body["total_held_for_review"] == 3
    by_id = {r["school_id"]: r for r in body["summary"]}
    assert by_id[s1_id]["fee_reminders_sent"] == 1
    assert by_id[s1_id]["fee_reminders_held_for_review"] == 1
    assert by_id[s2_id]["fee_reminders_sent"] == 0
    assert by_id[s2_id]["fee_reminders_held_for_review"] == 2
