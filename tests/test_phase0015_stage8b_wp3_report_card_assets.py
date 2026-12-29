"""
tests/test_phase0015_stage8b_wp3_report_card_assets.py
======================================================
Isolated automated tests for Stage 8B WP3 (Report-Card Signatures & Official School Stamp):
  - Model constraints & Migration 0017 upgrade/downgrade
  - Authorization, tenant isolation, and superadmin workspace scoping
  - Server-side CSRF token & same-origin validation
  - Pure-Python PNG/JPEG/WEBP structural image validation
  - Private Blob security (host, store ID, tenant prefix, redirect blocking, no token leak)
  - Transactional upload/replace/delete rollback & orphan cleanup safety
  - Report-card PDF/print rendering & independent degradation
  - WeasyPrint safe_weasyprint_url_fetcher data URI allowlist & hardening
  - ActivityLog audit events & secret/URL redaction

Uses isolated in-memory SQLite, temporary local upload directories, and mocked Blob HTTP only.
"""
from __future__ import annotations

import base64
import datetime
import importlib.util
import io
import logging
import os
import struct
import zlib
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    AcademicYear,
    ActivityLog,
    Exam,
    ReportCardRemark,
    Result,
    School,
    SchoolClass,
    SchoolReportCardAsset,
    Student,
    Subject,
    Term,
    User,
    utc_now,
)
from services import report_card_assets, storage_service
from utils import safe_weasyprint_url_fetcher


# ── Minimal Valid Binary Image Fixtures (Pure Python) ─────────────────────────

def _make_png(width: int = 8, height: int = 8) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # 1 filter byte + 3 RGB bytes per pixel per row (only build tiny actual pixels if small)
    if width <= 16 and height <= 16:
        raw_scanlines = b"".join(b"\x00" + b"\x11\x22\x33" * width for _ in range(height))
    else:
        raw_scanlines = b"\x00\x00\x00\x00"
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_jpeg(width: int = 8, height: int = 8) -> bytes:
    # SOI + APP0 + SOF0 + SOS + minimal scan + EOI
    app0_body = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    app0 = b"\xff\xe0" + struct.pack(">H", len(app0_body) + 2) + app0_body
    sof0_body = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_body) + 2) + sof0_body
    sos_body = b"\x01\x01\x00\x00\x3f\x00"
    sos = b"\xff\xda" + struct.pack(">H", len(sos_body) + 2) + sos_body
    return b"\xff\xd8" + app0 + sof0 + sos + b"\x00\x7f" + b"\xff\xd9"


def _make_webp_vp8l() -> bytes:
    # Minimal valid RIFF WEBP VP8L chunk (0x2F signature byte + 4 header bytes + payload)
    vp8l_payload = b"\x2f\x00\x00\x00\x00\x00\x00\x00"
    chunk = b"VP8L" + struct.pack("<I", len(vp8l_payload)) + vp8l_payload
    riff_size = 4 + len(chunk)  # "WEBP" + chunk
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + chunk


VALID_PNG = _make_png(12, 6)
VALID_JPEG = _make_jpeg(12, 6)
VALID_WEBP = _make_webp_vp8l()


# ── App & Seed Helpers ────────────────────────────────────────────────────────

@pytest.fixture()
def wp3_app(tmp_path):
    upload_dir = tmp_path / "rc_assets"
    upload_dir.mkdir(parents=True, exist_ok=True)
    app = create_app({
        "TESTING": True,
        "IS_PRODUCTION": False,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {},
        "SECRET_KEY": "wp3-test-secret-key",
        "WTF_CSRF_ENABLED": True,
        "BLOB_READ_WRITE_TOKEN": "",
        "BLOB_STORE_ID": "",
        "UPLOAD_FOLDER": str(tmp_path / "uploads"),
        "REPORT_CARD_ASSETS_UPLOAD": str(upload_dir),
    })
    with app.app_context():
        db.create_all()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def _mk_school(name: str, subdomain: str, plan: str = "starter") -> School:
    now = utc_now()
    sch = School(
        name=name,
        subdomain=subdomain,
        email=f"info@{subdomain}.zm",
        plan=plan,
        is_active=True,
        trial_ends_at=now + datetime.timedelta(days=14),
        subscription_ends_at=now + datetime.timedelta(days=30),
    )
    db.session.add(sch)
    db.session.flush()
    return sch


def _mk_user(school_id: int | None, username: str, role: str) -> User:
    u = User(
        school_id=school_id,
        username=username,
        email=f"{username}@test.zm",
        password_hash=generate_password_hash("Pass123!"),
        role=role,
        is_verified=True,
    )
    db.session.add(u)
    db.session.flush()
    return u


def _login(client, username: str, password: str = "Pass123!", school_subdomain: str | None = None) -> str:
    payload = {"username": username, "password": password}
    if school_subdomain:
        payload["school_subdomain"] = school_subdomain
    resp = client.post("/api/auth/login", json=payload)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    boot = client.get("/api/bootstrap")
    assert boot.status_code == 200
    token = boot.get_json().get("csrf_token")
    assert token
    return token


# ── 1. Model Constraints & Migration 0017 ─────────────────────────────────────

def test_model_constraints_one_row_per_school_nullable_and_mime_check(wp3_app):
    with wp3_app.app_context():
        s1 = _mk_school("Alpha Academy", "alpha")
        s2 = _mk_school("Beta Academy", "beta")
        db.session.commit()

        # Nullable slots allowed
        r1 = SchoolReportCardAsset(school_id=s1.id, headteacher_name="Dr. M. Banda")
        r2 = SchoolReportCardAsset(school_id=s2.id, headteacher_name="Mrs. C. Phiri")
        db.session.add_all([r1, r2])
        db.session.commit()
        assert r1.headteacher_signature_ref is None
        assert r1.school_stamp_ref is None
        assert r1.class_teacher_signature_ref is None

        # Duplicate school_id rejected
        db.session.add(SchoolReportCardAsset(school_id=s1.id))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()

        # Invalid MIME rejected by check constraint
        r1 = SchoolReportCardAsset.query.filter_by(school_id=s1.id).first()
        r1.headteacher_signature_mime = "image/svg+xml"
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_migration_0017_upgrade_and_downgrade_isolated_sqlite():
    mig_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "migrations",
        "versions",
        "0017_phase0015_stage8b_wp3_report_card_assets.py",
    )
    spec = importlib.util.spec_from_file_location("mig_0017_wp3", mig_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.revision == "0017_phase0015_stage8b_wp3_report_card_assets"
    assert mod.down_revision == "0016_phase0015_stage8b_wp2_subscription_expiry_warnings"

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE schools (id INTEGER PRIMARY KEY, name VARCHAR(150))"))
        conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(80))"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()

        insp = sa.inspect(conn)
        assert "school_report_card_assets" in insp.get_table_names()
        cols = {c["name"] for c in insp.get_columns("school_report_card_assets")}
        assert {
            "school_id",
            "headteacher_signature_ref",
            "headteacher_signature_mime",
            "school_stamp_ref",
            "class_teacher_signature_ref",
            "headteacher_name",
            "headteacher_title",
            "class_teacher_name",
            "class_teacher_title",
            "updated_by_user_id",
        }.issubset(cols)

        # Idempotent re-run of upgrade()
        with Operations.context(ctx):
            mod.upgrade()

        # Downgrade removes ONLY WP3 table
        with Operations.context(ctx):
            mod.downgrade()
        tables_after = set(sa.inspect(conn).get_table_names())
        assert "school_report_card_assets" not in tables_after
        assert "schools" in tables_after and "users" in tables_after
    engine.dispose()


# ── 2. Authorization, Tenancy & Superadmin Scoping ────────────────────────────

def test_authorization_tenancy_and_superadmin_scoping(wp3_app):
    with wp3_app.app_context():
        s1 = _mk_school("School One", "schone")
        s2 = _mk_school("School Two", "schtwo")
        _mk_user(s1.id, "admin1", "admin")
        _mk_user(s2.id, "admin2", "admin")
        _mk_user(s1.id, "teacher1", "teacher")
        _mk_user(s1.id, "student1", "student")
        _mk_user(s1.id, "parent1", "parent")
        _mk_user(None, "super1", "superadmin")
        db.session.commit()

    # Non-admin roles denied on all 5 endpoints
    for uname in ("teacher1", "student1", "parent1"):
        c = wp3_app.test_client()
        tok = _login(c, uname, school_subdomain="schone")
        assert c.get("/api/admin/report-card-assets").status_code == 403
        assert c.get("/api/admin/report-card-assets/headteacher_signature/image").status_code == 403
        assert c.post(
            "/api/admin/report-card-assets/headteacher_signature",
            data={"file": (io.BytesIO(VALID_PNG), "sig.png")},
            headers={"X-CSRFToken": tok},
        ).status_code == 403
        assert c.put(
            "/api/admin/report-card-assets/metadata",
            json={"headteacher_name": "Hack"},
            headers={"X-CSRFToken": tok},
        ).status_code == 403
        assert c.delete(
            "/api/admin/report-card-assets/headteacher_signature",
            headers={"X-CSRFToken": tok},
        ).status_code == 403

    # Admin1 uploads for School One; Admin2 cannot see or overwrite School One
    c1 = wp3_app.test_client()
    tok1 = _login(c1, "admin1", school_subdomain="schone")
    up = c1.post(
        "/api/admin/report-card-assets/headteacher_signature",
        data={"file": (io.BytesIO(VALID_PNG), "ht.png")},
        headers={"X-CSRFToken": tok1},
    )
    assert up.status_code == 200, up.get_data(as_text=True)
    body1 = up.get_json()
    assert body1["assets"]["headteacher_signature"]["has_image"] is True
    assert "private.blob.vercel-storage.com" not in str(body1)

    c2 = wp3_app.test_client()
    tok2 = _login(c2, "admin2", school_subdomain="schtwo")
    get2 = c2.get("/api/admin/report-card-assets?school_id=1")
    assert get2.status_code == 200
    assert get2.get_json()["assets"]["headteacher_signature"]["has_image"] is False
    assert c2.get("/api/admin/report-card-assets/headteacher_signature/image").status_code == 404
    # Admin2 delete cannot affect School One
    del2 = c2.delete(
        "/api/admin/report-card-assets/headteacher_signature",
        headers={"X-CSRFToken": tok2},
    )
    assert del2.status_code == 200
    assert c1.get("/api/admin/report-card-assets/headteacher_signature/image").status_code == 200

    # Superadmin without selected school is denied
    cs = wp3_app.test_client()
    toks = _login(cs, "super1")
    no_ctx = cs.get("/api/admin/report-card-assets")
    assert no_ctx.status_code == 400
    assert no_ctx.get_json()["code"] == "SCHOOL_CONTEXT_REQUIRED"

    # Superadmin WITH explicitly selected school succeeds & logs actor_role=superadmin
    with cs.session_transaction() as sess:
        sess["selected_school_subdomain"] = "schone"
    ok_ctx = cs.put(
        "/api/admin/report-card-assets/metadata",
        json={"headteacher_name": "Dr. Super Verified"},
        headers={"X-CSRFToken": toks},
    )
    assert ok_ctx.status_code == 200
    assert ok_ctx.get_json()["metadata"]["headteacher_name"] == "Dr. Super Verified"
    with wp3_app.app_context():
        log = ActivityLog.query.filter_by(event_type="report_card_asset_metadata_updated").order_by(ActivityLog.id.desc()).first()
        assert log is not None
        assert log.actor_role == "superadmin"


# ── 3. CSRF & Same-Origin Enforcement ─────────────────────────────────────────

def test_csrf_and_same_origin_enforcement(wp3_app):
    with wp3_app.app_context():
        s = _mk_school("CSRF School", "csrfsch")
        _mk_user(s.id, "adm_csrf", "admin")
        db.session.commit()

    c = wp3_app.test_client()
    valid_tok = _login(c, "adm_csrf", school_subdomain="csrfsch")

    # Missing token rejected on POST, PUT, DELETE
    r_miss = c.post(
        "/api/admin/report-card-assets/school_stamp",
        data={"file": (io.BytesIO(VALID_PNG), "stamp.png")},
    )
    assert r_miss.status_code == 403
    assert r_miss.get_json()["code"] == "CSRF_REQUIRED"

    assert c.put("/api/admin/report-card-assets/metadata", json={"headteacher_name": "X"}).status_code == 403
    assert c.delete("/api/admin/report-card-assets/school_stamp").status_code == 403

    # Invalid token rejected
    r_bad = c.put(
        "/api/admin/report-card-assets/metadata",
        json={"headteacher_name": "X"},
        headers={"X-CSRFToken": "not-a-valid-token"},
    )
    assert r_bad.status_code == 403
    assert r_bad.get_json()["code"] == "CSRF_INVALID"

    # Cross-origin Origin header rejected even with valid token
    r_orig = c.put(
        "/api/admin/report-card-assets/metadata",
        json={"headteacher_name": "X"},
        headers={"X-CSRFToken": valid_tok, "Origin": "https://evil.example.com"},
    )
    assert r_orig.status_code == 403
    assert r_orig.get_json()["code"] == "CSRF_ORIGIN_MISMATCH"

    # Valid token + matching origin succeeds
    r_ok = c.put(
        "/api/admin/report-card-assets/metadata",
        json={"headteacher_name": "Valid Admin"},
        headers={"X-CSRFToken": valid_tok, "Origin": "http://localhost"},
    )
    assert r_ok.status_code == 200


# ── 4. Pure-Python Image Validation ───────────────────────────────────────────

def test_image_validation_png_jpeg_webp_and_rejections(wp3_app):
    with wp3_app.app_context():
        # Valid formats accepted
        _, m_png = report_card_assets.validate_report_card_image_bytes(VALID_PNG, expected_ext="png")
        assert m_png == "image/png"
        _, m_jpg = report_card_assets.validate_report_card_image_bytes(VALID_JPEG, expected_ext="jpg")
        assert m_jpg == "image/jpeg"
        _, m_webp = report_card_assets.validate_report_card_image_bytes(VALID_WEBP, expected_ext="webp")
        assert m_webp == "image/webp"

        # Empty rejected
        with pytest.raises(ValueError, match="empty"):
            report_card_assets.validate_report_card_image_bytes(b"", expected_ext="png")

        # Oversized (> 2 MB) rejected
        with pytest.raises(ValueError, match="2 MB"):
            report_card_assets.validate_report_card_image_bytes(VALID_PNG + b"\x00" * (2 * 1024 * 1024), expected_ext="png")

        # SVG & HTML rejected
        with pytest.raises(ValueError):
            report_card_assets.validate_report_card_image_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", expected_ext="png")
        with pytest.raises(ValueError):
            report_card_assets.validate_report_card_image_bytes(b"<!DOCTYPE html><html><script>alert(1)</script></html>", expected_ext="png")

        # Extension mismatch rejected (.png containing JPEG)
        with pytest.raises(ValueError, match="extension"):
            report_card_assets.validate_report_card_image_bytes(VALID_JPEG, expected_ext="png")

        # Spoofed MIME rejected
        with pytest.raises(ValueError, match="MIME"):
            report_card_assets.validate_report_card_image_bytes(VALID_PNG, expected_mime="image/jpeg")

        # Truncated PNG (missing IEND) rejected
        with pytest.raises(ValueError, match="PNG"):
            report_card_assets.validate_report_card_image_bytes(VALID_PNG[:-12], expected_ext="png")

        # PNG dimensions > 4096x4096 rejected
        huge_png = _make_png(5000, 100)
        with pytest.raises(ValueError, match="4096"):
            report_card_assets.validate_report_card_image_bytes(huge_png, expected_ext="png")

        # Truncated JPEG (missing EOI) rejected
        with pytest.raises(ValueError, match="JPEG"):
            report_card_assets.validate_report_card_image_bytes(VALID_JPEG[:-2], expected_ext="jpg")

        # Malformed WEBP (bad RIFF length) rejected
        bad_webp = b"RIFF" + struct.pack("<I", 9999) + b"WEBP" + b"VP8L\x04\x00\x00\x00\x2f\x00\x00\x00"
        with pytest.raises(ValueError, match="WEBP"):
            report_card_assets.validate_report_card_image_bytes(bad_webp, expected_ext="webp")


# ── 5. Private Blob Security & No Token Leakage ───────────────────────────────

def test_private_blob_validation_and_redirect_blocking(wp3_app):
    wp3_app.config["BLOB_READ_WRITE_TOKEN"] = "vercel_blob_rw_storeABC_secret123"
    wp3_app.config["BLOB_STORE_ID"] = "storeABC"

    with wp3_app.app_context():
        valid_url = "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/1700_s.png"
        assert storage_service.validate_school_blob_ref(
            valid_url, 1, "report_card_assets", expected_subpath="school_stamp"
        ) == valid_url

        # Cross-tenant rejected
        with pytest.raises(ValueError):
            storage_service.validate_school_blob_ref(
                "https://storeabc.private.blob.vercel-storage.com/schools/2/report_card_assets/school_stamp/1700_s.png",
                1,
                "report_card_assets",
            )

        # Wrong category rejected
        with pytest.raises(ValueError):
            storage_service.validate_school_blob_ref(
                "https://storeabc.private.blob.vercel-storage.com/schools/1/avatars/1700_a.png",
                1,
                "report_card_assets",
            )

        # Wrong store ID rejected
        with pytest.raises(ValueError):
            storage_service.validate_school_blob_ref(
                "https://wrongstore.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/1700_s.png",
                1,
                "report_card_assets",
            )

        # Unvalidated external host rejected BEFORE requests.get is ever called (no token leak)
        with patch("services.storage_service.requests.get") as mock_get:
            with pytest.raises(ValueError):
                storage_service.download_file(
                    "https://attacker.example.com/schools/1/report_card_assets/school_stamp/x.png",
                    school_id=1,
                    category="report_card_assets",
                )
            assert mock_get.call_count == 0

        # HTTP 302 redirect rejected on download & upload & delete
        redir_resp = MagicMock(status_code=302, headers={"Location": "https://evil.example.com"})
        with patch("services.storage_service.requests.get", return_value=redir_resp) as mock_get:
            with pytest.raises(storage_service.StorageError, match="redirect"):
                storage_service.download_file(valid_url, school_id=1, category="report_card_assets")
            assert mock_get.call_args.kwargs.get("allow_redirects") is False

        with patch("services.storage_service.requests.post", return_value=redir_resp) as mock_post:
            deleted = storage_service.delete_file(valid_url, school_id=1, category="report_card_assets")
            assert deleted is False
            assert mock_post.call_args.kwargs.get("allow_redirects") is False


# ── 6. Transactional Replacement, Rollback & ActivityLog Safety ───────────────

def test_transactional_replace_rollback_and_activity_log_safety(wp3_app):
    with wp3_app.app_context():
        s = _mk_school("Tx School", "txsch")
        u = _mk_user(s.id, "adm_tx", "admin")
        db.session.commit()
        sid, uid = s.id, u.id

    c = wp3_app.test_client()
    tok = _login(c, "adm_tx", school_subdomain="txsch")

    # 1. Initial upload
    r1 = c.post(
        "/api/admin/report-card-assets/headteacher_signature",
        data={"file": (io.BytesIO(VALID_PNG), "ht_v1.png")},
        headers={"X-CSRFToken": tok},
    )
    assert r1.status_code == 200
    with wp3_app.app_context():
        row = SchoolReportCardAsset.query.filter_by(school_id=sid).first()
        old_ref = row.headteacher_signature_ref
        assert old_ref
        old_path = os.path.join(wp3_app.config["REPORT_CARD_ASSETS_UPLOAD"], old_ref.replace("/", os.sep))
        assert os.path.isfile(old_path)

    # 2. Failed DB commit during replacement cleans up NEW file & preserves OLD ref/file & rolls back ActivityLog
    with patch.object(db.session, "commit", side_effect=RuntimeError("simulated DB commit failure")):
        r_fail = c.post(
            "/api/admin/report-card-assets/headteacher_signature",
            data={"file": (io.BytesIO(VALID_JPEG), "ht_v2.jpg")},
            headers={"X-CSRFToken": tok},
        )
    assert r_fail.status_code == 500
    with wp3_app.app_context():
        row = SchoolReportCardAsset.query.filter_by(school_id=sid).first()
        assert row.headteacher_signature_ref == old_ref
        assert os.path.isfile(old_path)
        assert ActivityLog.query.filter_by(school_id=sid, event_type="report_card_asset_replaced").count() == 0

    # 3. Successful replacement deletes old file only after commit
    r2 = c.post(
        "/api/admin/report-card-assets/headteacher_signature",
        data={"file": (io.BytesIO(VALID_JPEG), "ht_v2.jpg")},
        headers={"X-CSRFToken": tok},
    )
    assert r2.status_code == 200
    with wp3_app.app_context():
        row = SchoolReportCardAsset.query.filter_by(school_id=sid).first()
        new_ref = row.headteacher_signature_ref
        assert new_ref != old_ref
        assert not os.path.isfile(old_path)

        # Verify ActivityLog events and no sensitive data
        logs = ActivityLog.query.filter_by(school_id=sid, target_type="school_report_card_assets").all()
        ev_types = {l.event_type for l in logs}
        assert {"report_card_asset_uploaded", "report_card_asset_replaced"}.issubset(ev_types)
        for l in logs:
            assert l.category == "academic"
            combined = f"{l.description} {l.metadata_json or ''}"
            assert "data:image" not in combined
            assert "vercel_blob_" not in combined
            assert "private.blob.vercel-storage.com" not in combined

    # 4. Invalid cross-tenant old ref is NEVER deleted during delete/replace
    with wp3_app.app_context():
        row = SchoolReportCardAsset.query.filter_by(school_id=sid).first()
        row.school_stamp_ref = f"schools/{sid + 999}/report_card_assets/school_stamp/foreign.png"
        row.school_stamp_mime = "image/png"
        db.session.commit()

    with patch("services.storage_service.requests.post") as mock_del_post:
        r_del = c.delete("/api/admin/report-card-assets/school_stamp", headers={"X-CSRFToken": tok})
        assert r_del.status_code == 200
        assert mock_del_post.call_count == 0


# ── 7. Report-Card Rendering, Degradation & Isolation ─────────────────────────

def test_report_card_rendering_independent_degradation_and_isolation(wp3_app, caplog):
    with wp3_app.app_context():
        s1 = _mk_school("Render School A", "rendera", plan="starter")
        s2 = _mk_school("Render School B", "renderb", plan="starter")
        _mk_user(s1.id, "adm_ra", "admin")
        _mk_user(s2.id, "adm_rb", "admin")
        ay = AcademicYear(school_id=s1.id, year="2026")
        db.session.add(ay)
        db.session.flush()
        term = Term(
            school_id=s1.id,
            academic_year_id=ay.id,
            name="Term 1",
            start_date=datetime.date(2026, 1, 10),
            end_date=datetime.date(2026, 4, 10),
            is_active=True,
        )
        cls = SchoolClass(school_id=s1.id, name="Grade 9A")
        subj = Subject(school_id=s1.id, name="Mathematics", code="MTH")
        db.session.add_all([term, cls, subj])
        db.session.flush()
        stu = Student(
            school_id=s1.id,
            admission_no="ADM-001",
            first_name="Chanda",
            last_name="Mulenga",
            class_id=cls.id,
            status="active",
        )
        exam = Exam(school_id=s1.id, name="End of Term", term_id=term.id, class_id=cls.id)
        db.session.add_all([stu, exam])
        db.session.flush()
        db.session.add(Result(school_id=s1.id, student_id=stu.id, subject_id=subj.id, exam_id=exam.id, marks=84.0, status="published"))
        db.session.add(ReportCardRemark(school_id=s1.id, student_id=stu.id, term_id=term.id, headteacher_remark="Excellent term."))
        db.session.commit()
        s1_id, stu_id, term_id = s1.id, stu.id, term.id

    c1 = wp3_app.test_client()
    tok1 = _login(c1, "adm_ra", school_subdomain="rendera")

    # Baseline: no assets -> valid HTML/print with blank sign lines and ECZ grading intact
    resp_empty = c1.get(f"/student/report-card/{stu_id}/{term_id}?print=1")
    assert resp_empty.status_code == 200
    html_empty = resp_empty.get_data(as_text=True)
    assert "sign-line-blank" in html_empty
    assert "Excellent term." in html_empty
    assert "84.0%" in html_empty

    # Upload all 3 assets + metadata for School A
    assert c1.post("/api/admin/report-card-assets/headteacher_signature", data={"file": (io.BytesIO(VALID_PNG), "ht.png")}, headers={"X-CSRFToken": tok1}).status_code == 200
    assert c1.post("/api/admin/report-card-assets/school_stamp", data={"file": (io.BytesIO(VALID_WEBP), "st.webp")}, headers={"X-CSRFToken": tok1}).status_code == 200
    assert c1.post("/api/admin/report-card-assets/class_teacher_signature", data={"file": (io.BytesIO(VALID_JPEG), "ct.jpg")}, headers={"X-CSRFToken": tok1}).status_code == 200
    assert c1.put(
        "/api/admin/report-card-assets/metadata",
        json={
            "headteacher_name": "Dr. M. Banda",
            "headteacher_title": "Principal",
            "class_teacher_name": "Mr. J. Zulu",
            "class_teacher_title": "Senior Class Teacher",
        },
        headers={"X-CSRFToken": tok1},
    ).status_code == 200

    # Print and download (fallback HTML when WeasyPrint absent) render identical embedded data URIs
    r_print = c1.get(f"/student/report-card/{stu_id}/{term_id}?print=1")
    r_dl = c1.get(f"/student/report-card/{stu_id}/{term_id}?download=1")
    assert r_print.status_code == 200 and r_dl.status_code == 200
    html_print = r_print.get_data(as_text=True)
    html_dl = r_dl.get_data(as_text=True)
    for html_doc in (html_print, html_dl):
        assert "data:image/png;base64," in html_doc
        assert "data:image/webp;base64," in html_doc
        assert "data:image/jpeg;base64," in html_doc
        assert "Dr. M. Banda" in html_doc
        assert "Principal" in html_doc
        assert "Mr. J. Zulu" in html_doc
        assert "private.blob.vercel-storage.com" not in html_doc

    # Missing file for one slot degrades independently while remaining 2 slots still render
    with wp3_app.app_context():
        row = SchoolReportCardAsset.query.filter_by(school_id=s1_id).first()
        stamp_path = os.path.join(wp3_app.config["REPORT_CARD_ASSETS_UPLOAD"], row.school_stamp_ref.replace("/", os.sep))
        os.remove(stamp_path)

    with caplog.at_level(logging.WARNING, logger="services.report_card_assets"):
        r_deg = c1.get(f"/student/report-card/{stu_id}/{term_id}?print=1")
    assert r_deg.status_code == 200
    html_deg = r_deg.get_data(as_text=True)
    assert "data:image/png;base64," in html_deg
    assert "data:image/jpeg;base64," in html_deg
    assert "data:image/webp;base64," not in html_deg
    log_txt = " ".join(r.getMessage() for r in caplog.records)
    assert f"school_id={s1_id}" in log_txt
    assert "slot=school_stamp" in log_txt

    # Cross-school isolation: School B has no assets and never receives School A's assets
    with wp3_app.app_context():
        s2_row = School.query.filter_by(subdomain="renderb").first()
        loaded_s2 = report_card_assets.load_report_card_render_assets(s2_row.id)
        assert loaded_s2["headteacher_signature_uri"] is None
        assert loaded_s2["school_stamp_uri"] is None
        assert loaded_s2["class_teacher_signature_uri"] is None


# ── 8. WeasyPrint safe_weasyprint_url_fetcher Data URI Hardening ──────────────

def test_safe_weasyprint_url_fetcher_data_uri_hardening(wp3_app):
    with wp3_app.app_context():
        # Valid PNG, JPEG, WEBP data URIs accepted
        for mime, raw in (("image/png", VALID_PNG), ("image/jpeg", VALID_JPEG), ("image/webp", VALID_WEBP)):
            uri = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
            fetched = safe_weasyprint_url_fetcher(uri)
            assert fetched["mime_type"] == mime
            assert fetched["string"] == raw

        # SVG rejected
        svg_uri = "data:image/svg+xml;base64," + base64.b64encode(b"<svg></svg>").decode("ascii")
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher(svg_uri)

        # HTML rejected
        html_uri = "data:text/html;base64," + base64.b64encode(b"<script>alert(1)</script>").decode("ascii")
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher(html_uri)

        # Non-base64 data URI rejected
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher("data:image/png,raw-not-base64")

        # Invalid base64 rejected
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher("data:image/png;base64,!!!not-valid-base64!!!")

        # MIME / magic mismatch rejected (claims PNG, contains JPEG)
        mismatch_uri = "data:image/png;base64," + base64.b64encode(VALID_JPEG).decode("ascii")
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher(mismatch_uri)

        # Oversized decoded image (> 2 MB) rejected
        big_uri = "data:image/png;base64," + base64.b64encode(VALID_PNG + b"\x00" * (2 * 1024 * 1024)).decode("ascii")
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher(big_uri)

        # Unsafe remote / local schemes remain rejected
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher("http://example.com/logo.png")
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher("file:///etc/passwd")


# ── 9. WP3 Polish Tests (WP3-A1 through WP3-A5) ───────────────────────────────

def _make_webp_vp8_lossy(width: int = 16, height: int = 16, sync: bytes = b"\x9d\x01\x2a", keyframe: bool = True) -> bytes:
    # 3-byte frame tag (bit 0 == 0 for keyframe) + 3-byte sync + 2-byte width + 2-byte height + pad
    tag0 = 0x00 if keyframe else 0x01
    vp8_payload = bytes([tag0, 0x00, 0x00]) + sync + struct.pack("<HH", width, height) + b"\x00\x00"
    chunk = b"VP8 " + struct.pack("<I", len(vp8_payload)) + vp8_payload
    riff_size = 4 + len(chunk)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + chunk


def _make_webp_vp8x(width: int = 16, height: int = 16) -> bytes:
    w_m1 = width - 1
    h_m1 = height - 1
    vp8x_payload = (
        b"\x00\x00\x00\x00"
        + bytes([w_m1 & 0xFF, (w_m1 >> 8) & 0xFF, (w_m1 >> 16) & 0xFF])
        + bytes([h_m1 & 0xFF, (h_m1 >> 8) & 0xFF, (h_m1 >> 16) & 0xFF])
    )
    chunk = b"VP8X" + struct.pack("<I", len(vp8x_payload)) + vp8x_payload
    riff_size = 4 + len(chunk)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + chunk


def test_wp3_a1_exact_blob_hostname_and_encoded_path_rejection(wp3_app):
    wp3_app.config["BLOB_READ_WRITE_TOKEN"] = "vercel_blob_rw_storeABC_secret123"
    wp3_app.config["BLOB_STORE_ID"] = "storeABC"

    with wp3_app.app_context():
        valid = "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/1700_s.png"
        assert storage_service.validate_school_blob_ref(valid, 1, "report_card_assets", expected_subpath="school_stamp") == valid

        # Extra subdomains & lookalike hosts rejected
        bad_hosts = [
            "https://storeabc.evil.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/1700_s.png",
            "https://x.storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/1700_s.png",
            "https://storeabc-private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/1700_s.png",
            "https://storeabc.private.blob.vercel-storage.com.evil.com/schools/1/report_card_assets/school_stamp/1700_s.png",
            "https://storeabc.private.blob.vercel-storage.com:8443/schools/1/report_card_assets/school_stamp/1700_s.png",
            "https://user:pass@storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/1700_s.png",
        ]
        for url in bad_hosts:
            with pytest.raises(ValueError):
                storage_service.validate_school_blob_ref(url, 1, "report_card_assets")

        # Encoded traversal, slashes, backslashes, double encoding, query, fragment rejected
        bad_paths = [
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/a%2fb.png",
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/a%2Fb.png",
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/a%5cb.png",
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/a%5Cb.png",
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/%252e%252e/b.png",
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/../other.png",
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/./other.png",
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets//school_stamp/s.png",
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/s.png?x=1",
            "https://storeabc.private.blob.vercel-storage.com/schools/1/report_card_assets/school_stamp/s.png#frag",
        ]
        for url in bad_paths:
            with pytest.raises(ValueError):
                storage_service.validate_school_blob_ref(url, 1, "report_card_assets")

        # Local dev ref works cleanly and rejects encoded slashes
        local_ok = "schools/1/report_card_assets/school_stamp/1700_stamp.png"
        assert storage_service.validate_school_blob_ref(local_ok, 1, "report_card_assets", expected_subpath="school_stamp") == local_ok
        with pytest.raises(ValueError):
            storage_service.validate_school_blob_ref("schools/1/report_card_assets/school_stamp/a%2fb.png", 1, "report_card_assets")


def test_wp3_a2_production_https_origin_referer_enforcement(wp3_app):
    with wp3_app.app_context():
        s = _mk_school("Prod Origin School", "prodorig")
        _mk_user(s.id, "adm_po", "admin")
        db.session.commit()

    c = wp3_app.test_client()
    tok = _login(c, "adm_po", school_subdomain="prodorig")

    # Local dev HTTP remains functional when IS_PRODUCTION is False
    wp3_app.config["IS_PRODUCTION"] = False
    r_dev = c.put(
        "/api/admin/report-card-assets/metadata",
        json={"headteacher_title": "Dev Principal"},
        headers={"X-CSRFToken": tok, "Origin": "http://localhost:5173"},
    )
    assert r_dev.status_code == 200

    # Production mode enforces HTTPS on Origin and Referer
    wp3_app.config["IS_PRODUCTION"] = True
    try:
        # Valid HTTPS same-origin Origin accepted
        r_https_orig = c.put(
            "/api/admin/report-card-assets/metadata",
            json={"headteacher_title": "Prod Principal"},
            headers={"X-CSRFToken": tok, "Origin": "https://localhost"},
        )
        assert r_https_orig.status_code == 200

        # Valid HTTPS same-origin Referer (without Origin) accepted
        r_https_ref = c.put(
            "/api/admin/report-card-assets/metadata",
            json={"headteacher_title": "Prod Principal 2"},
            headers={"X-CSRFToken": tok, "Referer": "https://localhost/admin"},
        )
        assert r_https_ref.status_code == 200

        # HTTP Origin, HTTP Referer, wrong scheme, wrong host, wrong port, user-info, malformed rejected
        bad_headers_list = [
            {"X-CSRFToken": tok, "Origin": "http://localhost"},
            {"X-CSRFToken": tok, "Referer": "http://localhost/admin"},
            {"X-CSRFToken": tok, "Origin": "ftp://localhost"},
            {"X-CSRFToken": tok, "Origin": "https://evil.example.com"},
            {"X-CSRFToken": tok, "Origin": "https://localhost:8443"},
            {"X-CSRFToken": tok, "Origin": "https://user@localhost"},
            {"X-CSRFToken": tok, "Origin": "not-a-valid-origin"},
            {"X-CSRFToken": tok, "Referer": "https://localhost.evil.com/admin"},
        ]
        for hdrs in bad_headers_list:
            resp = c.put(
                "/api/admin/report-card-assets/metadata",
                json={"headteacher_title": "Blocked"},
                headers=hdrs,
            )
            assert resp.status_code == 403, f"Expected 403 for headers {hdrs}, got {resp.status_code}"
            assert resp.get_json()["code"] == "CSRF_ORIGIN_MISMATCH"

        # Valid HTTPS Origin still rejected when CSRF token is missing or invalid
        assert c.put(
            "/api/admin/report-card-assets/metadata",
            json={"headteacher_title": "No CSRF"},
            headers={"Origin": "https://localhost"},
        ).status_code == 403
        assert c.put(
            "/api/admin/report-card-assets/metadata",
            json={"headteacher_title": "Bad CSRF"},
            headers={"X-CSRFToken": "invalid", "Origin": "https://localhost"},
        ).status_code == 403
    finally:
        wp3_app.config["IS_PRODUCTION"] = False


def test_wp3_a3_image_trailing_bytes_dimensions_and_webp_variants(wp3_app):
    with wp3_app.app_context():
        # PNG trailing bytes after IEND rejected
        with pytest.raises(ValueError, match="trailing"):
            report_card_assets.validate_report_card_image_bytes(VALID_PNG + b"<script>x</script>", expected_ext="png")

        # JPEG trailing bytes after EOI rejected
        with pytest.raises(ValueError, match="trailing"):
            report_card_assets.validate_report_card_image_bytes(VALID_JPEG + b"EXTRA", expected_ext="jpg")

        # JPEG > 4096 width or height rejected
        with pytest.raises(ValueError, match="4096"):
            report_card_assets.validate_report_card_image_bytes(_make_jpeg(5000, 100), expected_ext="jpg")
        with pytest.raises(ValueError, match="4096"):
            report_card_assets.validate_report_card_image_bytes(_make_jpeg(100, 5000), expected_ext="jpg")

        # Valid WEBP VP8 lossy & VP8X accepted
        _, m_vp8 = report_card_assets.validate_report_card_image_bytes(_make_webp_vp8_lossy(200, 80), expected_ext="webp")
        assert m_vp8 == "image/webp"
        _, m_vp8x = report_card_assets.validate_report_card_image_bytes(_make_webp_vp8x(200, 80), expected_ext="webp")
        assert m_vp8x == "image/webp"

        # WEBP dimension limits enforced (> 4096 rejected)
        with pytest.raises(ValueError, match="4096"):
            report_card_assets.validate_report_card_image_bytes(_make_webp_vp8x(5000, 100), expected_ext="webp")
        with pytest.raises(ValueError, match="4096"):
            report_card_assets.validate_report_card_image_bytes(_make_webp_vp8_lossy(5000, 100), expected_ext="webp")

        # Invalid VP8 sync bytes & non-keyframe rejected
        with pytest.raises(ValueError, match="sync"):
            report_card_assets.validate_report_card_image_bytes(_make_webp_vp8_lossy(16, 16, sync=b"\x00\x00\x00"), expected_ext="webp")
        with pytest.raises(ValueError, match="keyframe"):
            report_card_assets.validate_report_card_image_bytes(_make_webp_vp8_lossy(16, 16, keyframe=False), expected_ext="webp")


def test_wp3_a4_concurrent_first_row_upload_and_metadata_races(wp3_app):
    with wp3_app.app_context():
        s = _mk_school("Race School", "racesch")
        _mk_user(s.id, "adm_race", "admin")
        db.session.commit()
        sid = s.id

    c = wp3_app.test_client()
    tok = _login(c, "adm_race", school_subdomain="racesch")

    # 1. Simulate same-slot first-row race: winner inserts row with headteacher_signature right before loser commits
    winner_ref = f"schools/{sid}/report_card_assets/headteacher_signature/1700_winner.png"
    winner_path = os.path.join(wp3_app.config["REPORT_CARD_ASSETS_UPLOAD"], winner_ref.replace("/", os.sep))
    os.makedirs(os.path.dirname(winner_path), exist_ok=True)
    with open(winner_path, "wb") as fh:
        fh.write(VALID_PNG)

    real_commit = db.session.commit
    race_state = {"fired": False}

    def _same_slot_race_commit():
        if not race_state["fired"]:
            race_state["fired"] = True
            db.session.rollback()
            # Winner persists its row before loser's retry check
            now = utc_now()
            db.session.add(
                SchoolReportCardAsset(
                    school_id=sid,
                    headteacher_signature_ref=winner_ref,
                    headteacher_signature_mime="image/png",
                    headteacher_signature_updated_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            real_commit()
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed: school_report_card_assets.school_id"))
        return real_commit()

    with patch.object(db.session, "commit", side_effect=_same_slot_race_commit):
        resp_conflict = c.post(
            "/api/admin/report-card-assets/headteacher_signature",
            data={"file": (io.BytesIO(VALID_JPEG), "loser.jpg")},
            headers={"X-CSRFToken": tok},
        )
    # Recognized race returns deliberate HTTP 409 (NOT 500)
    assert resp_conflict.status_code == 409
    assert resp_conflict.get_json()["code"] == "CONCURRENT_ASSET_CONFLICT"

    # Winner's ref & file remain untouched; loser's uploaded file was cleaned up
    with wp3_app.app_context():
        row = SchoolReportCardAsset.query.filter_by(school_id=sid).first()
        assert row is not None
        assert row.headteacher_signature_ref == winner_ref
        assert os.path.isfile(winner_path)
        slot_dir = os.path.dirname(winner_path)
        assert os.listdir(slot_dir) == ["1700_winner.png"]

    # 2. Simulate different-slot first-row race (new school): winner inserts school_stamp, loser uploads headteacher_signature -> succeeds cleanly
    with wp3_app.app_context():
        s2 = _mk_school("Race School 2", "racesch2")
        _mk_user(s2.id, "adm_race2", "admin")
        db.session.commit()
        sid2 = s2.id

    c2 = wp3_app.test_client()
    tok2 = _login(c2, "adm_race2", school_subdomain="racesch2")
    stamp_ref = f"schools/{sid2}/report_card_assets/school_stamp/1700_stamp.png"
    diff_state = {"fired": False}

    def _diff_slot_race_commit():
        if not diff_state["fired"]:
            diff_state["fired"] = True
            db.session.rollback()
            now = utc_now()
            db.session.add(
                SchoolReportCardAsset(
                    school_id=sid2,
                    school_stamp_ref=stamp_ref,
                    school_stamp_mime="image/png",
                    school_stamp_updated_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            real_commit()
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))
        return real_commit()

    with patch.object(db.session, "commit", side_effect=_diff_slot_race_commit):
        resp_ok = c2.post(
            "/api/admin/report-card-assets/headteacher_signature",
            data={"file": (io.BytesIO(VALID_PNG), "ht.png")},
            headers={"X-CSRFToken": tok2},
        )
    assert resp_ok.status_code == 200
    with wp3_app.app_context():
        row2 = SchoolReportCardAsset.query.filter_by(school_id=sid2).first()
        assert row2.school_stamp_ref == stamp_ref
        assert row2.headteacher_signature_ref is not None

    # 3. Metadata first-row race reconciles cleanly without HTTP 500
    with wp3_app.app_context():
        s3 = _mk_school("Race School 3", "racesch3")
        _mk_user(s3.id, "adm_race3", "admin")
        db.session.commit()
        sid3 = s3.id

    c3 = wp3_app.test_client()
    tok3 = _login(c3, "adm_race3", school_subdomain="racesch3")
    meta_state = {"fired": False}

    def _meta_race_commit():
        if not meta_state["fired"]:
            meta_state["fired"] = True
            db.session.rollback()
            now = utc_now()
            db.session.add(SchoolReportCardAsset(school_id=sid3, class_teacher_name="Existing CT", created_at=now, updated_at=now))
            real_commit()
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))
        return real_commit()

    with patch.object(db.session, "commit", side_effect=_meta_race_commit):
        resp_meta = c3.put(
            "/api/admin/report-card-assets/metadata",
            json={"headteacher_name": "Dr. Reconciled"},
            headers={"X-CSRFToken": tok3},
        )
    assert resp_meta.status_code == 200
    assert resp_meta.get_json()["metadata"]["headteacher_name"] == "Dr. Reconciled"
    assert resp_meta.get_json()["metadata"]["class_teacher_name"] == "Existing CT"


def test_wp3_a5_frontend_per_slot_mutation_state_runtime():
    """Compile ReportCardAssetsPanel helpers in-memory via esbuild + Node.js (zero emitted files)."""
    import shutil
    import subprocess
    from pathlib import Path

    node_bin = shutil.which("node")
    if not node_bin:
        for base in (os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")):
            if not base:
                continue
            fnm_versions = Path(base) / "fnm" / "node-versions"
            if fnm_versions.exists():
                for child in sorted(fnm_versions.iterdir(), reverse=True):
                    cand = child / "installation" / "node.exe"
                    if cand.exists():
                        node_bin = str(cand)
                        break
            if node_bin:
                break
    assert node_bin, "Node.js binary is required to run WP3 frontend runtime assertions"

    js_driver = r"""
const assert = require('assert');
const path = require('path');
const esbuild = require(path.resolve('frontend/node_modules/esbuild'));

// Extract and compile only the pure exported helpers from ReportCardAssetsPanel.tsx in memory
const fs = require('fs');
const src = fs.readFileSync(path.resolve('frontend/src/components/ReportCardAssetsPanel.tsx'), 'utf8');
const helperEnd = src.indexOf('interface ReportCardAssetsMetadata');
assert(helperEnd > 0, 'Expected helper definitions before ReportCardAssetsMetadata');
const helperSrc = src.slice(src.indexOf('export type AssetSlot'), helperEnd);

const built = esbuild.transformSync(helperSrc, { loader: 'ts', format: 'cjs' });
const mod = { exports: {} };
new Function('exports', 'module', built.code)(mod.exports, mod);
const { mergeSlotAssetUpdate, isSlotMutationBusy } = mod.exports;

const initial = {
  headteacher_signature: { slot: 'headteacher_signature', has_image: false, mime_type: null, updated_at: null, preview_url: null },
  school_stamp: { slot: 'school_stamp', has_image: true, mime_type: 'image/png', updated_at: '2026-01-01', preview_url: '/api/admin/report-card-assets/school_stamp/image?v=orig' },
  class_teacher_signature: { slot: 'class_teacher_signature', has_image: false, mime_type: null, updated_at: null, preview_url: null },
};

// Out-of-order completion: Slot A (headteacher) & Slot B (class_teacher) started concurrently.
// Slot B finishes first with stale snapshot for Slot A; then Slot A finishes with stale snapshot for Slot B.
const respB = {
  ...initial,
  class_teacher_signature: { slot: 'class_teacher_signature', has_image: true, mime_type: 'image/jpeg', updated_at: '2026-01-02', preview_url: '/api/admin/report-card-assets/class_teacher_signature/image?v=b1' },
};
const respA = {
  ...initial,
  headteacher_signature: { slot: 'headteacher_signature', has_image: true, mime_type: 'image/png', updated_at: '2026-01-02', preview_url: '/api/admin/report-card-assets/headteacher_signature/image?v=a1' },
};

const afterB = mergeSlotAssetUpdate(initial, 'class_teacher_signature', respB);
const afterA = mergeSlotAssetUpdate(afterB, 'headteacher_signature', respA);

assert.strictEqual(afterA.headteacher_signature.has_image, true);
assert.strictEqual(afterA.class_teacher_signature.has_image, true, 'Out-of-order response must NOT erase Slot B update');
assert.strictEqual(afterA.school_stamp.preview_url, initial.school_stamp.preview_url, 'Untouched slot preview must remain intact');

// Failed / empty response leaves previous state intact
const afterFail = mergeSlotAssetUpdate(afterA, 'school_stamp', null);
assert.strictEqual(afterFail, afterA);

// Same-slot concurrent mutation guard
const busy = { headteacher_signature: 'uploading' };
assert.strictEqual(isSlotMutationBusy(busy, 'headteacher_signature'), true);
assert.strictEqual(isSlotMutationBusy(busy, 'school_stamp'), false);
console.log('WP3_A5_FRONTEND_OK');
"""
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run([node_bin, "-e", js_driver], cwd=str(root), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"Frontend runtime test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "WP3_A5_FRONTEND_OK" in proc.stdout

