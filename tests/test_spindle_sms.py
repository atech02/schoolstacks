"""
Comprehensive test suite for Spindle SMS REST API Integration.

All provider HTTP calls are strictly mocked — zero real SMS messages are ever sent.

Covers:
- X-API-Key authentication header & base URL normalization (no /api/api or /v1/v1)
- Missing API key -> dry-run fallback; dry-run never invokes requests.post
- Balance parsing (GET /v1/balance -> Credits) & Account info (GET /v1/account)
- Sender ID validation & POST /v1/sender-id
- Single and batch sending (200, 202 held_for_review, 207 partial, 400, 402, 403, 422 blocked, 429 rate limit, 5xx retry)
- GSM-7 vs Unicode segmentation & 918-character max length enforcement
- Idempotency (sent & held_for_review deduplicated; failed/disabled/blocked retried in-place)
- Credit tracking in SMSMessage.cost & delivered_at=NULL for Spindle 200 responses
- Multi-tenant isolation & preservation of historical provider="easysendsms" records
- Fee reminders, absenteeism alerts, and cron security regressions
"""
import datetime
from unittest.mock import MagicMock, patch
import pytest
import requests

from app import create_app
from extensions import db
from models import (
    School,
    User,
    Student,
    Parent,
    ParentStudent,
    SchoolClass,
    Term,
    FeeStructure,
    Payment,
    SMSSettings,
    SMSMessage,
    Attendance,
    utc_now,
)
from services.sms_service import (
    SpindleSMSClient,
    get_sms_client,
    get_sms_balance,
    get_sms_account_info,
    normalise_phone_number,
    phone_lookup_variants,
    render_sms_template,
    normalize_spindle_base_url,
    estimate_sms_segments,
    validate_sender_id,
    send_school_sms,
    send_fees_reminder,
    send_absence_alert,
    reset_sms_caches,
)


@pytest.fixture
def app(tmp_path):
    reset_sms_caches()
    db_path = tmp_path / "test_spindle_sms.db"
    application = create_app({
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
        "SECRET_KEY": "spindle-test-secret",
        "SMS_PROVIDER": "spindle",
        "SMS_ENABLED": True,
        "SMS_DRY_RUN": False,
        "SPINDLE_SMS_API_KEY": "mock_spindle_api_key_xyz",
        "SPINDLE_SMS_BASE_URL": "https://sms.spindlesoftware.com/api",
        "SPINDLE_SMS_SENDER_ID": "PVT",
        "CRON_SECRET": "spindle-cron-secret",
        "RATELIMIT_ENABLED": False,
        "IS_PRODUCTION": False,
    })
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        db.drop_all()
    reset_sms_caches()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def setup_env(app):
    with app.app_context():
        future_sub = utc_now() + datetime.timedelta(days=365)
        school1 = School(
            name="Chalo Trust School",
            subdomain="chalotrust",
            email="admin@chalotrust.zm",
            plan="enterprise",
            is_active=True,
            subscription_ends_at=future_sub,
        )
        school2 = School(
            name="Kabulonga Boys",
            subdomain="kabulonga",
            email="admin@kabulonga.zm",
            plan="enterprise",
            is_active=True,
            subscription_ends_at=future_sub,
        )
        db.session.add_all([school1, school2])
        db.session.commit()

        admin1 = User(
            school_id=school1.id,
            username="chalo_admin",
            email="admin@chalotrust.zm",
            role="admin",
            is_verified=True,
        )
        admin1.set_password("AdminPass123!")
        db.session.add(admin1)

        cls1 = SchoolClass(school_id=school1.id, name="Grade 10A", capacity=40)
        db.session.add(cls1)
        db.session.commit()

        parent = Parent(
            school_id=school1.id,
            first_name="Charity",
            last_name="Phiri",
            phone="0977112233",
            email="charity@example.com",
        )
        db.session.add(parent)
        db.session.commit()

        student = Student(
            school_id=school1.id,
            first_name="Chipo",
            last_name="Phiri",
            admission_no="CHL-001",
            class_id=cls1.id,
            parent_id=parent.id,
            phone="0977112233",
            gender="Female",
            dob=datetime.date(2010, 1, 1),
            status="active",
        )
        db.session.add(student)
        db.session.commit()

        db.session.add(ParentStudent(school_id=school1.id, parent_id=parent.id, student_id=student.id))
        db.session.add(
            SMSSettings(
                school_id=school1.id,
                is_enabled=True,
                sender_id="ChaloTrust",
                fee_reminders_enabled=True,
                absenteeism_alerts_enabled=True,
                provider="spindle",
            )
        )
        db.session.commit()

        return {
            "school1_id": school1.id,
            "school2_id": school2.id,
            "admin1_id": admin1.id,
            "class_id": cls1.id,
            "parent_id": parent.id,
            "student_id": student.id,
        }


def _login(client, username, password, subdomain="chalotrust"):
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": password, "subdomain": subdomain},
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)


# ── 1. Base URL Normalization, Auth Header, Segmentation & Sender Validation ──

def test_base_url_normalization():
    assert normalize_spindle_base_url("https://sms.spindlesoftware.com/api") == "https://sms.spindlesoftware.com/api"
    assert normalize_spindle_base_url("https://sms.spindlesoftware.com/api/") == "https://sms.spindlesoftware.com/api"
    assert normalize_spindle_base_url("https://sms.spindlesoftware.com/api/v1") == "https://sms.spindlesoftware.com/api"
    assert normalize_spindle_base_url("https://sms.spindlesoftware.com/api/api/") == "https://sms.spindlesoftware.com/api"
    assert normalize_spindle_base_url("https://sms.spindlesoftware.com") == "https://sms.spindlesoftware.com/api"


def test_gsm_unicode_segmentation_and_918_char_limit(app):
    gsm1 = estimate_sms_segments("A" * 160)
    assert gsm1["is_unicode"] is False
    assert gsm1["segments"] == 1
    assert gsm1["exceeds_limit"] is False

    gsm2 = estimate_sms_segments("A" * 161)
    assert gsm2["segments"] == 2

    uni1 = estimate_sms_segments("Hello 😊")
    assert uni1["is_unicode"] is True
    assert uni1["segments"] == 1

    uni2 = estimate_sms_segments("😊" * 71)
    assert uni2["segments"] == 2

    too_long = estimate_sms_segments("A" * 919)
    assert too_long["exceeds_limit"] is True

    with app.app_context():
        c = get_sms_client()
        with patch("requests.post", side_effect=AssertionError("Must not POST oversized message")):
            res = c.send_single("0977112233", "A" * 919)
        assert res["success"] is False
        assert res["status"] == "failed"
        assert "918" in res["error"]


def test_sender_id_validation_and_request(app):
    assert validate_sender_id("PVT")[0] is True
    assert validate_sender_id("ChaloTrust")[0] is True
    assert validate_sender_id("Bad Sender")[0] is False
    assert validate_sender_id("TooLongSender123")[0] is False
    assert validate_sender_id("Bad-Name!")[0] is False

    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.json.return_value = {"status": "pending", "message": "Submitted for review"}

    with app.app_context():
        c = get_sms_client()
        with patch("requests.post", return_value=mock_resp) as mock_post:
            res = c.request_sender_id("ChaloTrust")
        assert res["success"] is True
        assert mock_post.call_args.kwargs["headers"]["X-API-Key"] == "mock_spindle_api_key_xyz"
        assert mock_post.call_args.args[0] == "https://sms.spindlesoftware.com/api/v1/sender-id"


# ── 2. Missing API Key & Dry-Run Guarantees ───────────────────────────────────

def test_missing_api_key_and_dry_run_never_send(app, setup_env, monkeypatch):
    monkeypatch.delenv("SPINDLE_SMS_API_KEY", raising=False)
    with app.app_context():
        # Missing API key forces dry-run
        app.config["SPINDLE_SMS_API_KEY"] = ""
        c = get_sms_client()
        assert c.dry_run is True
        with patch("requests.post", side_effect=AssertionError("Must never call requests.post in dry-run!")):
            res = c.send_single("0977112233", "Dry run check")
        assert res["success"] is True
        assert res["dry_run"] is True
        assert res["status"] == "sent"
        assert res["credits_used"] == 0.0
        assert res["message_id"].startswith("sim_spindle_")


# ── 3. Balance & Account Endpoints (Read-Only) ────────────────────────────────

def test_balance_and_account_info_parsing(app):
    bal_resp = MagicMock()
    bal_resp.status_code = 200
    bal_resp.json.return_value = {"success": True, "sms_balance": 1250}

    acct_resp = MagicMock()
    acct_resp.status_code = 200
    acct_resp.json.return_value = {
        "success": True,
        "name": "SchoolStacks",
        "sms_balance": 1250,
        "low_balance": True,
        "sender_ids": [
            {"sender_id": "ChaloTrust", "status": "approved"},
            {"sender_id": "PendingOne", "status": "pending"},
        ],
        "shared_sender": {"sender_id": "PVT", "daily_recipients": 200, "used_today": 14},
    }

    with app.app_context():
        with patch("requests.get", side_effect=[bal_resp, acct_resp]) as mock_get:
            bal = get_sms_balance(force_refresh=True)
            acct = get_sms_account_info(force_refresh=True)

        assert bal["success"] is True
        assert bal["balance"] == 1250.0
        assert bal["currency"] == "Credits"
        assert bal["provider"] == "Spindle SMS"
        assert bal["provider_connected"] is True

        assert acct["low_balance"] is True
        assert acct["approved_sender_ids"] == ["ChaloTrust"]
        assert acct["shared_sender"]["sender_id"] == "PVT"

        # Verify X-API-Key header used on both calls
        for call in mock_get.call_args_list:
            assert call.kwargs["headers"]["X-API-Key"] == "mock_spindle_api_key_xyz"


# ── 4. All Spindle HTTP Response Codes (200, 202, 207, 400, 402, 403, 422, 429, 5xx) ──

def test_http_200_accepted_sets_sent_and_null_delivered_at(app, setup_env):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "success": True,
        "message": "SMS queued for delivery.",
        "credits_used": 2,
        "balance_remaining": 998,
        "provider_response": {},
    }
    with app.app_context():
        with patch("requests.post", return_value=mock_resp) as mock_post:
            rec = send_school_sms(
                school_id=setup_env["school1_id"],
                to_phone="0977112233",
                message="Term 1 results ready.",
                category="general",
            )
        assert mock_post.call_count == 1
        assert mock_post.call_args.kwargs["headers"]["X-API-Key"] == "mock_spindle_api_key_xyz"
        assert mock_post.call_args.kwargs["json"]["contacts"] == ["260977112233"]
        assert rec.provider == "spindle"
        assert rec.status == "sent"
        assert rec.delivered_at is None  # 200 is network acceptance, NOT handset delivery
        assert rec.cost == 2.0


def test_http_202_held_for_review_never_retried_and_idempotent(app, setup_env):
    mock_resp = MagicMock()
    mock_resp.status_code = 202
    mock_resp.json.return_value = {
        "status": "held",
        "message": "Held for safety review",
        "credits_used": 1,
    }
    with app.app_context():
        with patch("requests.post", return_value=mock_resp) as mock_post:
            r1 = send_school_sms(
                school_id=setup_env["school1_id"],
                to_phone="0977112233",
                message="Urgent fee notice",
                idempotency_key="spindle-held-001",
            )
            # Duplicate call with same idempotency key must NOT re-send
            r2 = send_school_sms(
                school_id=setup_env["school1_id"],
                to_phone="0977112233",
                message="Urgent fee notice",
                idempotency_key="spindle-held-001",
            )
        assert mock_post.call_count == 1  # Never retried on 202 and deduplicated on repeat
        assert r1.status == "held_for_review"
        assert r1.delivered_at is None
        assert r2.id == r1.id


def test_http_207_partial_success_separates_accepted_and_failed(app):
    mock_resp = MagicMock()
    mock_resp.status_code = 207
    mock_resp.json.return_value = {
        "partial": True,
        "credits_used": 1,
        "failed_contacts": ["260966000000"],
        "message": "1 contact failed",
    }
    with app.app_context():
        c = get_sms_client()
        with patch("requests.post", return_value=mock_resp):
            res = c.send_batch(["0977112233", "0966000000"], "Batch notice")
        assert res["partial"] is True
        assert res["accepted_contacts"] == ["260977112233"]
        assert res["failed_contacts"] == ["260966000000"]
        assert res["credits_used"] == 1.0


@pytest.mark.parametrize(
    "status_code,body,expected_status",
    [
        (400, {"message": "Bad request"}, "failed"),
        (402, {"message": "Insufficient credits"}, "failed"),
        (403, {"message": "Sender ID not approved"}, "failed"),
        (422, {"reasons": ["Suspicious URL"]}, "blocked"),
        (429, {"message": "Rate limit exceeded"}, "failed"),
    ],
)
def test_non_retryable_error_responses(app, setup_env, status_code, body, expected_status):
    mock_resp = MagicMock()
    mock_resp.status_code = status_code
    mock_resp.json.return_value = body

    with app.app_context():
        with patch("requests.post", return_value=mock_resp) as mock_post:
            rec = send_school_sms(
                school_id=setup_env["school1_id"],
                to_phone="0977112233",
                message="Test error status",
            )
        assert mock_post.call_count == 1  # Must NOT blindly retry 400/402/403/422/429
        assert rec.status == expected_status
        assert rec.cost == 0.0
        assert rec.delivered_at is None
        assert rec.error_message


def test_http_5xx_retries_once_then_fails_and_idempotency_recovers(app, setup_env):
    fail_resp = MagicMock()
    fail_resp.status_code = 503
    fail_resp.json.return_value = {"message": "Upstream unavailable"}

    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"success": True, "credits_used": 1, "balance_remaining": 99}

    with app.app_context():
        key = "spindle-5xx-retry-key"
        with patch("requests.post", return_value=fail_resp) as mock_post:
            r1 = send_school_sms(
                school_id=setup_env["school1_id"],
                to_phone="0977112233",
                message="Retryable notice",
                idempotency_key=key,
            )
        assert mock_post.call_count == 2  # initial + 1 retry
        assert r1.status == "failed"

        # Subsequent retry with same idempotency_key updates in-place without IntegrityError
        with patch("requests.post", return_value=ok_resp):
            r2 = send_school_sms(
                school_id=setup_env["school1_id"],
                to_phone="0977112233",
                message="Retryable notice",
                idempotency_key=key,
            )
        assert r2.id == r1.id
        assert r2.status == "sent"
        assert r2.retry_count == 1
        assert r2.cost == 1.0


# ── 5. Multi-Tenant Isolation, Historical EasySendSMS Records & Regressions ───

def test_multitenant_history_and_historical_easysendsms_preservation(client, setup_env):
    with client.application.app_context():
        # Historical EasySendSMS message in School 1
        db.session.add(
            SMSMessage(
                school_id=setup_env["school1_id"],
                recipient_phone="260977112233",
                message_body="Legacy EasySendSMS message",
                category="general",
                provider="easysendsms",
                status="delivered",
                delivered_at=utc_now(),
                cost=0.035,
            )
        )
        # New Spindle message in School 1
        db.session.add(
            SMSMessage(
                school_id=setup_env["school1_id"],
                recipient_phone="260977112233",
                message_body="New Spindle message",
                category="test",
                provider="spindle",
                status="sent",
                cost=1.0,
            )
        )
        # School 2 secret message (must NEVER appear in School 1 history)
        db.session.add(
            SMSMessage(
                school_id=setup_env["school2_id"],
                recipient_phone="260978888888",
                message_body="School 2 confidential",
                category="general",
                provider="spindle",
                status="sent",
                cost=1.0,
            )
        )
        db.session.commit()

    _login(client, "chalo_admin", "AdminPass123!")
    resp = client.get("/api/admin/sms/history")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["metrics"]["currency"] == "Credits"
    assert data["metrics"]["supports_dlr"] is False
    providers = {m["provider"] for m in data["messages"]}
    assert "easysendsms" in providers
    assert "spindle" in providers
    assert not any(m["recipient_phone"] == "260978888888" for m in data["messages"])


def test_fee_reminders_absenteeism_and_cron_security_regressions(client, setup_env):
    client.application.config["SMS_DRY_RUN"] = True
    with client.application.app_context():
        term = Term(
            school_id=setup_env["school1_id"],
            name="Term 1 2026",
            start_date=datetime.date.today(),
            end_date=datetime.date.today() + datetime.timedelta(days=90),
            is_active=True,
        )
        db.session.add(term)
        db.session.flush()
        db.session.add(
            FeeStructure(
                school_id=setup_env["school1_id"],
                class_id=setup_env["class_id"],
                term_id=term.id,
                amount=1500.0,
            )
        )
        db.session.add(
            Payment(
                school_id=setup_env["school1_id"],
                student_id=setup_env["student_id"],
                term_id=term.id,
                amount_paid=500.0,
                status="completed",
                payment_date=datetime.date.today(),
            )
        )
        # Seed 3 consecutive weekday absences
        today = datetime.date.today()
        d = today
        added = 0
        while added < 3:
            if d.weekday() < 5:
                db.session.add(
                    Attendance(
                        school_id=setup_env["school1_id"],
                        student_id=setup_env["student_id"],
                        class_id=setup_env["class_id"],
                        date=d,
                        status="Absent",
                    )
                )
                added += 1
            d -= datetime.timedelta(days=1)
        db.session.commit()

    _login(client, "chalo_admin", "AdminPass123!")

    # Fee reminders preview & run (dry-run)
    prev = client.get("/api/admin/sms/fee-reminders/preview")
    assert prev.status_code == 200
    assert prev.get_json()["count"] >= 1

    run_fee = client.post("/api/admin/sms/fee-reminders/run")
    assert run_fee.status_code == 200
    assert run_fee.get_json()["sent_count"] >= 1

    # Absenteeism preview & run (dry-run)
    abs_prev = client.get("/api/admin/sms/absenteeism/preview")
    assert abs_prev.status_code == 200
    assert abs_prev.get_json()["count"] >= 1

    abs_run = client.post("/api/admin/sms/absenteeism/run")
    assert abs_run.status_code == 200
    assert abs_run.get_json()["sent_count"] >= 1

    # Cron security: missing header -> 401; valid Bearer -> 200
    assert client.get("/api/cron/daily-sms-tasks").status_code == 401
    cron_ok = client.get(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer spindle-cron-secret"},
    )
    assert cron_ok.status_code == 200
    assert cron_ok.get_json()["status"] == "completed"


# ── 6. WP-SMS-DEDUP: Cooldown Normalization Across +260 & 260 Formats ─────────

def test_cooldown_deduplication_both_phone_formats_and_cron(client, setup_env):
    """Cooldown suppresses duplicates whether prior SMS stored +260... (legacy) or 260... (Spindle), including repeated cron runs."""
    client.application.config["SMS_DRY_RUN"] = True
    variants = phone_lookup_variants("0977112233")
    assert "260977112233" in variants
    assert "+260977112233" in variants

    with client.application.app_context():
        term = Term(
            school_id=setup_env["school1_id"],
            name="Term 2 2026",
            start_date=datetime.date.today(),
            end_date=datetime.date.today() + datetime.timedelta(days=90),
            is_active=True,
        )
        db.session.add(term)
        db.session.flush()
        db.session.add(
            FeeStructure(
                school_id=setup_env["school1_id"],
                class_id=setup_env["class_id"],
                term_id=term.id,
                amount=1200.0,
            )
        )
        today = datetime.date.today()
        d = today
        added = 0
        while added < 3:
            if d.weekday() < 5:
                db.session.add(
                    Attendance(
                        school_id=setup_env["school1_id"],
                        student_id=setup_env["student_id"],
                        class_id=setup_env["class_id"],
                        date=d,
                        status="Absent",
                    )
                )
                added += 1
            d -= datetime.timedelta(days=1)
        db.session.commit()

    _login(client, "chalo_admin", "AdminPass123!")

    # 1. First fee reminder run sends 1 (stored as "260977112233")
    r1 = client.post("/api/admin/sms/fee-reminders/run")
    assert r1.status_code == 200
    assert r1.get_json()["sent_count"] == 1

    # 2. Immediate second fee reminder run sends 0 (cooldown matches "260977112233")
    r2 = client.post("/api/admin/sms/fee-reminders/run")
    assert r2.status_code == 200
    assert r2.get_json()["sent_count"] == 0

    # 3. Replace with legacy EasySendSMS record using "+260977112233" -> still suppressed!
    with client.application.app_context():
        SMSMessage.query.filter_by(school_id=setup_env["school1_id"], category="fee_reminder").delete()
        db.session.add(
            SMSMessage(
                school_id=setup_env["school1_id"],
                recipient_phone="+260977112233",
                message_body="Legacy reminder",
                category="fee_reminder",
                provider="easysendsms",
                status="delivered",
                delivered_at=utc_now(),
            )
        )
        db.session.commit()

    r3 = client.post("/api/admin/sms/fee-reminders/run")
    assert r3.status_code == 200
    assert r3.get_json()["sent_count"] == 0

    # 4. Absenteeism run sends once, second run & cron repeat send 0
    a1 = client.post("/api/admin/sms/absenteeism/run")
    assert a1.status_code == 200
    assert a1.get_json()["sent_count"] == 1

    a2 = client.post("/api/admin/sms/absenteeism/run")
    assert a2.status_code == 200
    assert a2.get_json()["sent_count"] == 0

    cron_repeat = client.get(
        "/api/cron/daily-sms-tasks",
        headers={"Authorization": "Bearer spindle-cron-secret"},
    )
    assert cron_repeat.status_code == 200
    s1_summary = next(x for x in cron_repeat.get_json()["summary"] if x["school_id"] == setup_env["school1_id"])
    assert s1_summary["fee_reminders_sent"] == 0
    assert s1_summary["absenteeism_sent"] == 0


# ── 7. WP-SMS-TEMPLATE: Safe Placeholder Substitution ─────────────────────────

def test_safe_sms_template_substitution(client, setup_env):
    """Safe template renderer handles valid, unknown, empty, malformed, attribute-style, and missing placeholders without errors."""
    # Valid placeholders (including :.2f)
    out = render_sms_template(
        "Hi from {school_name}: {student_name} owes ZMW {balance:.2f} due {due_date}.",
        {"school_name": "Chalo", "student_name": "Chipo", "balance": 1250.5, "due_date": "2026-09-01"},
    )
    assert out == "Hi from Chalo: Chipo owes ZMW 1250.50 due 2026-09-01."

    # Unknown placeholder stays literal
    assert "{unknown_var}" in render_sms_template("Hello {student_name} {unknown_var}", {"student_name": "Chipo"})

    # Empty template falls back to default
    assert render_sms_template("   ", {"student_name": "Chipo"}, default_template="Default {student_name}") == "Default Chipo"

    # Malformed braces do not raise ValueError
    assert render_sms_template("Hello {unclosed and } {student_name}", {"student_name": "Chipo"}) == "Hello {unclosed and } Chipo"

    # Attribute-style placeholders are NEVER evaluated
    attr_out = render_sms_template(
        "Leak test: {school_name.__class__} {balance.__class__.__mro__}",
        {"school_name": "Chalo", "balance": 100},
    )
    assert "str" not in attr_out
    assert "{school_name.__class__}" in attr_out

    # Missing/None values handled safely
    assert render_sms_template("Bal {balance:.2f} {student_name}", {"balance": None, "student_name": None}) == "Bal 0.00 "

    # End-to-end preview with attribute-style & malformed template in DB returns 200
    with client.application.app_context():
        settings = SMSSettings.query.filter_by(school_id=setup_env["school1_id"]).first()
        settings.fee_reminder_template = "Pay {balance:.2f} {school_name.__class__} {bad_key} {unclosed"
        settings.absenteeism_template = "Absent {days} {student_name.__class__} {unknown}"
        term = Term(
            school_id=setup_env["school1_id"],
            name="Term 3 2026",
            start_date=datetime.date.today(),
            end_date=datetime.date.today() + datetime.timedelta(days=60),
            is_active=True,
        )
        db.session.add(term)
        db.session.flush()
        db.session.add(FeeStructure(school_id=setup_env["school1_id"], class_id=setup_env["class_id"], term_id=term.id, amount=500.0))
        db.session.commit()

    _login(client, "chalo_admin", "AdminPass123!")
    fp = client.get("/api/admin/sms/fee-reminders/preview")
    assert fp.status_code == 200
    assert "{school_name.__class__}" in fp.get_json()["reminders"][0]["message"]


# ── 8. WP-SMS-LIMIT: Send-Test Rate Limit & Per-School Daily Credit Cap ───────

def test_send_test_rate_limit_and_daily_school_credit_cap(tmp_path):
    """POST /api/admin/sms/send-test enforces 10/minute rate limit and SPINDLE_SMS_DAILY_SCHOOL_CREDIT_LIMIT caps live sends."""
    reset_sms_caches()
    db_path = tmp_path / "test_spindle_limit.db"
    limited_app = create_app({
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
        "SECRET_KEY": "spindle-limit-secret",
        "SMS_PROVIDER": "spindle",
        "SMS_ENABLED": True,
        "SMS_DRY_RUN": True,
        "SPINDLE_SMS_API_KEY": "mock_key",
        "SPINDLE_SMS_DAILY_SCHOOL_CREDIT_LIMIT": 2,
        "RATELIMIT_ENABLED": True,
        "RATELIMIT_STORAGE_URI": "memory://",
        "IS_PRODUCTION": False,
    })
    with limited_app.app_context():
        db.create_all()
        school = School(
            name="Limit School",
            subdomain="limitschool",
            email="admin@limitschool.zm",
            plan="enterprise",
            is_active=True,
            subscription_ends_at=utc_now() + datetime.timedelta(days=365),
        )
        db.session.add(school)
        db.session.flush()
        admin = User(school_id=school.id, username="limit_admin", email="admin@limitschool.zm", role="admin", is_verified=True)
        admin.set_password("AdminPass123!")
        db.session.add(admin)
        db.session.add(SMSSettings(school_id=school.id, is_enabled=True, sender_id="PVT", provider="spindle"))
        db.session.commit()
        school_id = school.id

    with limited_app.test_client() as lclient:
        _login(lclient, "limit_admin", "AdminPass123!", subdomain="limitschool")
        statuses = []
        for i in range(11):
            r = lclient.post(
                "/api/admin/sms/send-test",
                json={"phone_number": "0977112233", "message": f"Test {i}"},
            )
            statuses.append(r.status_code)
        assert all(code == 200 for code in statuses[:10])
        assert statuses[10] == 429

    # Test per-school daily credit cap in live mode (mocked requests.post)
    limited_app.config["SMS_DRY_RUN"] = False
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"success": True, "credits_used": 2, "balance_remaining": 98}

    with limited_app.app_context():
        with patch("requests.post", return_value=ok_resp) as mock_post:
            first = send_school_sms(school_id=school_id, to_phone="0977112233", message="First live SMS")
            assert first.status == "sent"
            assert first.cost == 2.0

            # Second SMS exceeds daily limit of 2 credits -> rejected before calling requests.post
            second = send_school_sms(school_id=school_id, to_phone="0977112233", message="Exceeds cap")
            assert second.status == "failed"
            assert "Daily school SMS credit limit" in (second.error_message or "")
            assert mock_post.call_count == 1


# ── 9. WP-SMS-CLEANUP: Dry-Run Reporting Consistency & Timeout Retry ──────────

def test_dry_run_reporting_consistency_and_timeout_retry(app, setup_env, monkeypatch):
    """SMSMessage['dry_run'] matches SpindleSMSClient.dry_run when API key missing/SMS disabled, and Timeout retries once."""
    monkeypatch.delenv("SPINDLE_SMS_API_KEY", raising=False)
    with app.app_context():
        msg = SMSMessage(
            school_id=setup_env["school1_id"],
            recipient_phone="260977112233",
            message_body="Check dry_run",
            category="test",
            provider="spindle",
            status="sent",
        )
        # Missing API key -> dry_run True even if SMS_DRY_RUN=False
        app.config["SMS_DRY_RUN"] = False
        app.config["SMS_ENABLED"] = True
        app.config["SPINDLE_SMS_API_KEY"] = ""
        assert msg["dry_run"] is True
        assert get_sms_client().dry_run is True

        # SMS disabled -> dry_run True
        app.config["SPINDLE_SMS_API_KEY"] = "mock_spindle_api_key_xyz"
        app.config["SMS_ENABLED"] = False
        assert msg["dry_run"] is True

        # Simulated provider_message_id -> always dry_run True
        app.config["SMS_ENABLED"] = True
        msg.provider_message_id = "sim_spindle_abc123"
        assert msg["dry_run"] is True

        # Timeout retries once then logs failed cleanly
        with patch("requests.post", side_effect=requests.exceptions.Timeout("read timed out")) as mock_post:
            rec = send_school_sms(
                school_id=setup_env["school1_id"],
                to_phone="0977112233",
                message="Timeout test",
            )
        assert mock_post.call_count == 2
        assert rec.status == "failed"
        assert "timed out" in (rec.error_message or "").lower()


# ── 10. Auth Hardening: HTTP 401/403 Diagnostics, Redirect Safety & Redaction ─

def test_account_and_balance_http_401_403_and_no_key_leak(app):
    """HTTP 401 and 403 on /v1/balance and /v1/account return http_status, preserve provider message, and redact any echoed API key."""
    secret_dummy = "mock_spindle_api_key_xyz"

    for status_code, msg in [
        (401, f"Unauthorized for key {secret_dummy}"),
        (403, f"Forbidden account for {secret_dummy}"),
    ]:
        mock_resp = MagicMock()
        mock_resp.status_code = status_code
        mock_resp.json.return_value = {"error": msg}

        with app.app_context():
            with patch("requests.get", return_value=mock_resp) as mock_get:
                bal = get_sms_balance(force_refresh=True)
                acct = get_sms_account_info(force_refresh=True)

            assert bal["success"] is False
            assert bal["provider_connected"] is False
            assert bal["http_status"] == status_code
            assert f"HTTP {status_code}" in bal["error"]
            assert secret_dummy not in bal["error"]
            assert "[REDACTED]" in bal["error"]

            assert acct["success"] is False
            assert acct["provider_connected"] is False
            assert acct["http_status"] == status_code
            assert f"HTTP {status_code}" in acct["error"]
            assert secret_dummy not in acct["error"]
            assert "[REDACTED]" in acct["error"]

            # Confirm allow_redirects=False was passed on every authenticated GET
            for call in mock_get.call_args_list:
                assert call.kwargs.get("allow_redirects") is False


def test_account_balance_and_send_block_redirects(app, setup_env):
    """Authenticated Spindle GET and POST requests pass allow_redirects=False and reject 3xx redirects cleanly."""
    redir_resp = MagicMock()
    redir_resp.status_code = 302
    redir_resp.headers = {"Location": "https://evil.example.com/steal"}
    redir_resp.json.side_effect = ValueError("No JSON body")

    with app.app_context():
        with patch("requests.get", return_value=redir_resp) as mock_get:
            bal = get_sms_balance(force_refresh=True)
            acct = get_sms_account_info(force_refresh=True)

        assert bal["success"] is False
        assert bal["http_status"] == 302
        assert bal["redirect_blocked"] is True
        assert bal["provider_connected"] is False

        assert acct["success"] is False
        assert acct["http_status"] == 302
        assert acct["redirect_blocked"] is True
        assert acct["provider_connected"] is False

        for call in mock_get.call_args_list:
            assert call.kwargs.get("allow_redirects") is False

        with patch("requests.post", return_value=redir_resp) as mock_post:
            rec = send_school_sms(
                school_id=setup_env["school1_id"],
                to_phone="0977112233",
                message="Redirect safety check",
            )
        assert mock_post.call_count == 1  # Never retried on redirect
        assert mock_post.call_args.kwargs.get("allow_redirects") is False
        assert rec.status == "failed"
        assert "redirect" in (rec.error_message or "").lower()


# ── 11. Final Security Fixes: request_sender_id() & send_batch() Sanitization ─

def test_request_sender_id_redirects_401_403_and_redaction(app):
    """request_sender_id() enforces allow_redirects=False, rejects 3xx, includes http_status on 401/403, and redacts echoed API key."""
    secret_dummy = "mock_spindle_api_key_xyz"

    # 1. Redirect blocked
    redir_resp = MagicMock()
    redir_resp.status_code = 307
    redir_resp.headers = {"Location": "https://other.example.com/steal"}

    with app.app_context():
        c = get_sms_client()
        with patch("requests.post", return_value=redir_resp) as mock_post:
            res_redir = c.request_sender_id("EduManage")
        assert mock_post.call_args.kwargs.get("allow_redirects") is False
        assert res_redir["success"] is False
        assert res_redir["http_status"] == 307
        assert res_redir["redirect_blocked"] is True

        # 2. HTTP 401 and 403 include http_status and redact echoed API key
        for code in (401, 403):
            err_resp = MagicMock()
            err_resp.status_code = code
            err_resp.json.return_value = {"error": f"Rejected token {secret_dummy}"}
            with patch("requests.post", return_value=err_resp) as mock_post:
                res_err = c.request_sender_id("EduManage")
            assert mock_post.call_args.kwargs.get("allow_redirects") is False
            assert res_err["success"] is False
            assert res_err["http_status"] == code
            assert secret_dummy not in res_err["error"]
            assert "[REDACTED]" in res_err["error"]

        # 3. Successful 201 still works and passes allow_redirects=False
        ok_resp = MagicMock()
        ok_resp.status_code = 201
        ok_resp.json.return_value = {"status": "pending", "message": "Submitted"}
        with patch("requests.post", return_value=ok_resp) as mock_post:
            res_ok = c.request_sender_id("EduManage")
        assert mock_post.call_args.kwargs.get("allow_redirects") is False
        assert res_ok["success"] is True
        assert res_ok["http_status"] == 201


def test_send_batch_error_sanitization_and_safe_exception_logging(app, caplog):
    """send_batch() sanitizes provider error text on 400/422/500 and logs only exception class name on RequestException."""
    secret_dummy = "mock_spindle_api_key_xyz"

    with app.app_context():
        c = get_sms_client()

        for status_code, body in [
            (400, {"message": f"Invalid payload for {secret_dummy}"}),
            (422, {"reasons": [f"Blocked content for {secret_dummy}"]}),
            (500, {"message": f"Internal error using {secret_dummy}"}),
        ]:
            err_resp = MagicMock()
            err_resp.status_code = status_code
            err_resp.json.return_value = body
            with patch("requests.post", return_value=err_resp):
                res = c.send_batch(["0977112233"], "Sanitization test", max_retries=0)
            assert res["success"] is False
            assert secret_dummy not in (res.get("error") or "")
            assert "[REDACTED]" in (res.get("error") or "")

        # RequestException logging must NOT expose raw exception payload/contents
        sensitive_exc_text = f"Connection failed with header X-API-Key={secret_dummy}"
        caplog.clear()
        with caplog.at_level("WARNING", logger="services.sms_service"):
            with patch(
                "requests.post",
                side_effect=requests.exceptions.ConnectionError(sensitive_exc_text),
            ):
                res_exc = c.send_batch(["0977112233"], "Exception logging test", max_retries=0)

        assert res_exc["success"] is False
        assert "ConnectionError" in res_exc["error"]
        assert secret_dummy not in res_exc["error"]
        assert any("ConnectionError" in rec.getMessage() for rec in caplog.records)
        assert all(secret_dummy not in rec.getMessage() for rec in caplog.records)
        assert all("X-API-Key=" not in rec.getMessage() for rec in caplog.records)



