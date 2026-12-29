"""
Phase 0015 — Stage 7 (WP-7-1 & WP-7-2)
Isolated unit and integration tests for:
  - WP-7-1: Shared CSV formula-injection sanitization across Library, Boarding, and Staff Roll Call CSV exports.
  - WP-7-2: Config.IS_PRODUCTION automatic detection of Vercel Production (VERCEL_ENV=production) and derived security settings.
"""
from __future__ import annotations

import csv
import datetime
import importlib
import io
from decimal import Decimal

import pytest
from werkzeug.security import generate_password_hash

from utils import sanitize_csv_cell


# ══════════════════════════════════════════════════════════════════════════════
#  WP-7-1: UNIT TESTS FOR sanitize_csv_cell()
# ══════════════════════════════════════════════════════════════════════════════

def test_wp7_1_sanitize_csv_cell_unit_cases():
    # None & empty
    assert sanitize_csv_cell(None) == ""
    assert sanitize_csv_cell("") == ""

    # Ordinary text unchanged
    assert sanitize_csv_cell("Biology Grade 10") == "Biology Grade 10"
    assert sanitize_csv_cell("Zambezi Boys Hostel") == "Zambezi Boys Hostel"

    # Legitimate numeric values (positive, zero, negative) preserved
    assert sanitize_csv_cell(0) == "0"
    assert sanitize_csv_cell(42) == "42"
    assert sanitize_csv_cell(3.14) == "3.14"
    assert sanitize_csv_cell(-12) == "-12"
    assert sanitize_csv_cell(-45.5) == "-45.5"
    assert sanitize_csv_cell(Decimal("99.50")) == "99.50"
    assert sanitize_csv_cell(Decimal("-3.25")) == "-3.25"
    assert sanitize_csv_cell("-15.50") == "-15.50"

    # Dates formatted cleanly
    assert sanitize_csv_cell(datetime.date(2026, 3, 15)) == "2026-03-15"
    assert sanitize_csv_cell(datetime.datetime(2026, 3, 15, 9, 30)) == "2026-03-15"

    # Direct formula prefixes (=, +, -, @, TAB, CR)
    assert sanitize_csv_cell("=SUM(A1:A10)") == "'=SUM(A1:A10)"
    assert sanitize_csv_cell("+cmd|' /C calc'!A0") == "'+cmd|' /C calc'!A0"
    assert sanitize_csv_cell("-2+3+cmd|' /C calc'!A0") == "'-2+3+cmd|' /C calc'!A0"
    assert sanitize_csv_cell("-SUM(A1:A2)") == "'-SUM(A1:A2)"
    assert sanitize_csv_cell("@SUM(1+1)") == "'@SUM(1+1)"
    assert sanitize_csv_cell("\t=1+1") == "'\t=1+1"
    assert sanitize_csv_cell("\r=1+1") == "'\r=1+1"

    # Leading spaces and multiple control characters before formula prefixes
    assert sanitize_csv_cell("   =1+1") == "'   =1+1"
    assert sanitize_csv_cell("  +HYPERLINK(\"http://evil\")") == "'  +HYPERLINK(\"http://evil\")"
    assert sanitize_csv_cell("\x00\x01\n  @SUM(1,2)") == "'\x00\x01\n  @SUM(1,2)"
    assert sanitize_csv_cell("\x0b\x0c -cmd|' /C calc'!A0") == "'\x0b\x0c -cmd|' /C calc'!A0"


# ══════════════════════════════════════════════════════════════════════════════
#  WP-7-1: END-TO-END ISOLATED CSV EXPORT TESTS (LIBRARY, BOARDING, STAFF ROLL CALL)
# ══════════════════════════════════════════════════════════════════════════════

@pytest.fixture()
def stage7_csv_env():
    from app import create_app
    from extensions import db
    from models import School, User

    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "WTF_CSRF_ENABLED": False,
            "SECRET_KEY": "test-stage7-csv-secret",
            "RATELIMIT_ENABLED": False,
        }
    )
    with app.app_context():
        db.create_all()
        school = School(
            name="Stage 7 Academy",
            subdomain="stage7",
            email="admin@stage7.zm",
            is_active=True,
            boarding_enabled=True,
            plan="enterprise",
            subscription_ends_at=datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            + datetime.timedelta(days=365),
        )
        db.session.add(school)
        db.session.flush()

        admin_user = User(
            school_id=school.id,
            username="stage7_admin",
            email="stage7_admin@school.zm",
            password_hash=generate_password_hash("AdminPass123!"),
            role="admin",
            is_verified=True,
        )
        db.session.add(admin_user)
        db.session.commit()

        client = app.test_client()
        login_res = client.post(
            "/api/auth/login",
            json={"username": "stage7_admin", "password": "AdminPass123!"},
        )
        assert login_res.status_code == 200
        yield app, client, school.id
        db.session.remove()
        db.drop_all()


def test_wp7_1_library_boarding_and_staff_roll_call_csv_exports(stage7_csv_env):
    _, client, _ = stage7_csv_env

    # 1. Library CSV export: formula book title neutralized, ordinary book & headers preserved
    assert client.post(
        "/api/library/books",
        json={"title": "=cmd|' /C calc'!A0", "authors": ["+Evil Author"]},
    ).status_code == 201
    assert client.post(
        "/api/library/books",
        json={"title": "Biology Grade 10", "authors": ["M. Phiri"]},
    ).status_code == 201

    lib_resp = client.get("/api/library/reports/catalogue?format=csv")
    assert lib_resp.status_code == 200
    assert "text/csv" in lib_resp.content_type
    lib_rows = list(csv.reader(io.StringIO(lib_resp.get_data(as_text=True))))
    assert lib_rows[0][:2] == ["Title", "Authors"]
    lib_titles = [r[0] for r in lib_rows[1:]]
    lib_authors = [r[1] for r in lib_rows[1:]]
    assert "'=cmd|' /C calc'!A0" in lib_titles
    assert "'+Evil Author" in lib_authors
    assert "Biology Grade 10" in lib_titles
    assert "M. Phiri" in lib_authors

    # 2. Boarding CSV export: formula warden neutralized, ordinary house & headers preserved
    h1_res = client.post(
        "/api/boarding/houses",
        json={
            "name": "Kafue Hostel",
            "code": "KAF-1",
            "gender_policy": "mixed",
            "warden_name": "  +HYPERLINK(\"http://evil\")",
        },
    )
    assert h1_res.status_code == 201
    h1_id = h1_res.get_json()["house"]["id"]
    assert client.post(
        "/api/boarding/rooms",
        json={"house_id": h1_id, "room_number": "K-101", "capacity": 4},
    ).status_code == 201

    h2_res = client.post(
        "/api/boarding/houses",
        json={
            "name": "Zambezi Hostel",
            "code": "ZAM-1",
            "gender_policy": "boys",
            "warden_name": "Mr. Banda",
        },
    )
    assert h2_res.status_code == 201
    h2_id = h2_res.get_json()["house"]["id"]
    assert client.post(
        "/api/boarding/rooms",
        json={"house_id": h2_id, "room_number": "Z-101", "capacity": 4},
    ).status_code == 201

    brd_resp = client.get("/api/boarding/reports/house_room_register?format=csv")
    assert brd_resp.status_code == 200
    assert "text/csv" in brd_resp.content_type
    brd_rows = list(csv.reader(io.StringIO(brd_resp.get_data(as_text=True))))
    assert brd_rows[0] == [
        "House", "Warden", "Room", "Floor", "Capacity", "Active Beds", "Occupied", "Available", "Status"
    ]
    wardens = [r[1] for r in brd_rows[1:]]
    assert "'+HYPERLINK(\"http://evil\")" in wardens
    assert "Mr. Banda" in wardens

    # 3. Staff Roll Call CSV export: formula remarks neutralized, ordinary staff & headers preserved
    s_res = client.post(
        "/api/staff-roll-call/staff",
        json={
            "staff_no": "EMP-701",
            "first_name": "Grace",
            "last_name": "Mulenga",
            "staff_category": "support",
            "employment_type": "full_time",
            "employment_status": "active",
            "roll_call_eligible": True,
        },
    )
    assert s_res.status_code == 201
    staff_id = s_res.get_json()["staff"]["id"]
    today_iso = datetime.date.today().isoformat()
    mark_res = client.post(
        "/api/staff-roll-call/daily",
        json={
            "attendance_date": today_iso,
            "entries": [
                {
                    "staff_member_id": staff_id,
                    "status": "Late",
                    "arrival_time": "08:15",
                    "remarks": "@SUM(1+1)",
                }
            ],
        },
    )
    assert mark_res.status_code in (200, 201)

    src_resp = client.get(f"/api/staff-roll-call/reports/daily_register?date={today_iso}&format=csv")
    assert src_resp.status_code == 200
    assert "text/csv" in src_resp.content_type
    src_rows = list(csv.reader(io.StringIO(src_resp.get_data(as_text=True))))
    assert src_rows[0] == [
        "Date", "Staff No", "Staff Name", "Category", "Job Title", "Status", "Arrival Time", "Remarks", "Marked By"
    ]
    matched = [r for r in src_rows[1:] if r[1] == "EMP-701"]
    assert len(matched) == 1
    assert matched[0][2] == "Grace Mulenga"
    assert matched[0][5] == "Late"
    assert matched[0][7] == "'@SUM(1+1)"


# ══════════════════════════════════════════════════════════════════════════════
#  WP-7-2: ISOLATED CONFIG.IS_PRODUCTION TESTS
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "env_vars,expected_prod",
    [
        ({"FLASK_ENV": "production"}, True),
        ({"K_SERVICE": "schoolstacks-run"}, True),
        ({"VERCEL_ENV": "production"}, True),
        ({"VERCEL_ENV": " Production "}, True),
        ({"VERCEL_ENV": "preview"}, False),
        ({"VERCEL_ENV": "development"}, False),
        ({}, False),
    ],
)
def test_wp7_2_config_is_production_detection_and_security_defaults(monkeypatch, env_vars, expected_prod):
    import config as cfg_module

    # Prevent load_dotenv() from re-populating local .env values during isolated reload
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)

    # Clear all production-signal and derived env vars in isolation
    for key in (
        "FLASK_ENV",
        "K_SERVICE",
        "VERCEL_ENV",
        "APP_PROTOCOL",
        "LIPILA_ENV",
        "LIPILA_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    for k, v in env_vars.items():
        monkeypatch.setenv(k, v)

    try:
        reloaded = importlib.reload(cfg_module)
        assert reloaded.Config.IS_PRODUCTION is expected_prod
        assert reloaded.Config.SESSION_COOKIE_SECURE is expected_prod
        assert reloaded.Config.APP_PROTOCOL == ("https" if expected_prod else "http")
        if expected_prod:
            assert reloaded.Config.LIPILA_SIMULATOR_ENABLED is False
        else:
            assert reloaded.Config.LIPILA_SIMULATOR_ENABLED is True
    finally:
        # Restore module cleanly under monkeypatch undo
        monkeypatch.undo()
        importlib.reload(cfg_module)
