"""
Phase 3.2 Cron Security Regression Tests for `/api/cron/daily-sms-tasks`.

Verifies fail-closed authentication, constant-time secret comparison,
malformed header rejection, secret non-exposure, and zero SMS execution
on every rejected request.
"""
from datetime import timedelta
import hmac
import logging
import pytest
from app import create_app
from extensions import db
from models import School, SMSSettings, utc_now


@pytest.fixture
def cron_app(monkeypatch):
    monkeypatch.delenv("CRON_SECRET", raising=False)
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "WTF_CSRF_ENABLED": False,
        "CRON_SECRET": "",
    })
    with app.app_context():
        school = School(
            name="Cron Test Academy",
            subdomain="crontest",
            email="admin@crontest.edu",
            plan="growth",
            subscription_ends_at=utc_now() + timedelta(days=30),
            is_active=True,
        )
        db.session.add(school)
        db.session.flush()
        settings = SMSSettings(
            school_id=school.id,
            sms_enabled=True,
            fee_reminders_enabled=True,
            absenteeism_alerts_enabled=True,
            sender_id="CronSchool",
        )
        db.session.add(settings)
        db.session.commit()
    yield app


@pytest.fixture
def sms_spies(monkeypatch):
    calls = {"fee_reminders": 0, "absenteeism": 0, "send_sms": 0}

    def fake_fee_reminders(school_id, filter_due_only=False):
        calls["fee_reminders"] += 1
        return [{
            "phone": "260977000111",
            "message": "Fee reminder",
            "parent_name": "Test Parent",
            "balance": 500.0,
        }]

    def fake_absenteeism(school_id):
        calls["absenteeism"] += 1
        return []

    def fake_send_sms(**kwargs):
        calls["send_sms"] += 1
        return {"success": True}

    monkeypatch.setattr("blueprints.api._get_due_fee_reminders", fake_fee_reminders)
    monkeypatch.setattr("blueprints.api._analyze_absenteeism", fake_absenteeism)
    monkeypatch.setattr("blueprints.api.send_school_sms", fake_send_sms)
    return calls


def test_cron_fails_closed_when_secret_missing(cron_app, sms_spies, monkeypatch):
    monkeypatch.delenv("CRON_SECRET", raising=False)
    cron_app.config.pop("CRON_SECRET", None)
    client = cron_app.test_client()

    for method in ("get", "post"):
        resp = getattr(client, method)("/api/cron/daily-sms-tasks")
        assert resp.status_code == 503
        assert "status" not in (resp.get_json() or {})

    assert sms_spies == {"fee_reminders": 0, "absenteeism": 0, "send_sms": 0}


@pytest.mark.parametrize("empty_secret", ["", "   ", "\t\n"])
def test_cron_fails_closed_when_secret_empty(cron_app, sms_spies, monkeypatch, empty_secret):
    monkeypatch.setenv("CRON_SECRET", empty_secret)
    cron_app.config["CRON_SECRET"] = empty_secret
    client = cron_app.test_client()

    resp = client.get(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer anything"},
    )
    assert resp.status_code == 503
    assert sms_spies == {"fee_reminders": 0, "absenteeism": 0, "send_sms": 0}


def test_cron_rejects_missing_authorization_header(cron_app, sms_spies):
    cron_app.config["CRON_SECRET"] = "super-secret-cron-token-xyz"
    client = cron_app.test_client()

    for method in ("get", "post"):
        resp = getattr(client, method)("/api/cron/daily-sms-tasks")
        assert resp.status_code == 401
        assert "super-secret-cron-token-xyz" not in resp.get_data(as_text=True)

    assert sms_spies == {"fee_reminders": 0, "absenteeism": 0, "send_sms": 0}


def test_cron_rejects_incorrect_secret(cron_app, sms_spies):
    secret = "super-secret-cron-token-xyz"
    cron_app.config["CRON_SECRET"] = secret
    client = cron_app.test_client()

    resp = client.get(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer wrong-secret-token"},
    )
    assert resp.status_code == 401
    assert secret not in resp.get_data(as_text=True)
    assert sms_spies == {"fee_reminders": 0, "absenteeism": 0, "send_sms": 0}


@pytest.mark.parametrize(
    "bad_header",
    [
        "",
        "   ",
        "Bearer",
        "Bearer ",
        "Bearer    ",
        "Basic super-secret-cron-token-xyz",
        "bearer super-secret-cron-token-xyz",
        "super-secret-cron-token-xyz",
        "Bearer super-secret-cron-token-xyz extra",
    ],
)
def test_cron_rejects_malformed_authorization_headers(cron_app, sms_spies, bad_header):
    secret = "super-secret-cron-token-xyz"
    cron_app.config["CRON_SECRET"] = secret
    client = cron_app.test_client()

    resp = client.get(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": bad_header},
    )
    assert resp.status_code == 401
    assert secret not in resp.get_data(as_text=True)
    assert sms_spies == {"fee_reminders": 0, "absenteeism": 0, "send_sms": 0}


def test_cron_rejects_query_param_secret(cron_app, sms_spies):
    """Query-parameter secrets leak into access logs and must not authenticate cron."""
    secret = "super-secret-cron-token-xyz"
    cron_app.config["CRON_SECRET"] = secret
    client = cron_app.test_client()

    resp = client.get(f"/api/cron/daily-sms-tasks?key={secret}")
    assert resp.status_code == 401
    assert secret not in resp.get_data(as_text=True)
    assert sms_spies == {"fee_reminders": 0, "absenteeism": 0, "send_sms": 0}


def test_cron_accepts_valid_bearer_secret_and_uses_constant_time_compare(
    cron_app, sms_spies, monkeypatch, caplog
):
    secret = "super-secret-cron-token-xyz"
    cron_app.config["CRON_SECRET"] = secret
    client = cron_app.test_client()

    compare_calls = []
    real_compare = hmac.compare_digest

    def spy_compare(a, b):
        compare_calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr("blueprints.api.hmac.compare_digest", spy_compare)

    with caplog.at_level(logging.DEBUG):
        resp_get = client.get(
            "/api/cron/daily-sms-tasks",
            headers={"Authorization": f"Bearer {secret}"},
        )
        resp_post = client.post(
            "/api/cron/daily-sms-tasks",
            headers={"Authorization": f"Bearer {secret}"},
        )

    assert resp_get.status_code == 200
    assert resp_get.get_json()["status"] == "completed"
    assert resp_post.status_code == 200
    assert resp_post.get_json()["status"] == "completed"
    assert len(compare_calls) == 2
    assert sms_spies["fee_reminders"] == 2
    assert sms_spies["absenteeism"] == 2
    assert sms_spies["send_sms"] == 2
    assert secret not in resp_get.get_data(as_text=True)
    assert secret not in resp_post.get_data(as_text=True)
    assert secret not in caplog.text
