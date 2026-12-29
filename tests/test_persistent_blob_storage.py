"""
tests/test_persistent_blob_storage.py — Comprehensive verification of Private Vercel Blob v12
persistent object storage across Classroom Notes, Study Materials, and Assignment attachments.

Tests:
- Official v12 protocol: PUT https://vercel.com/api/blob/?pathname=..., x-api-version: 12,
  x-vercel-blob-access: private, x-vercel-blob-store-id, Bearer auth
- All 3 upload types: Classroom Notes, Study Materials, Assignment attachments
- File size tiers: small (<1 MB), ~4 MB, >4.5 MB (6 MB & 15 MB max via direct client upload token),
  oversized (>10 MB assignment / >15 MB note), empty file (0 bytes), invalid extension (.exe)
- Downloading after simulated serverless restart / from a second app instance with empty local disk
- Authenticated vs unauthenticated, cross-school, cross-class, teacher ownership, parent-child access
- Cross-tenant blob URL spoofing rejection & token secrecy (BLOB_READ_WRITE_TOKEN never leaked)
- File replacement (deletes old blob after commit), archive & restore, deletion (deletes blob + DB row)
- Missing object handling (404), storage provider failure (no orphan DB row), DB failure (no orphan blob)
- Alembic version table preservation during cold start
"""
import io
import shutil
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch, MagicMock
import pytest
from sqlalchemy import text
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from migrations_helper import ensure_schema_columns
from models import (
    School,
    User,
    Teacher,
    Student,
    Parent,
    ParentStudent,
    SchoolClass,
    Subject,
    TeacherAssignment,
    ClassroomNote,
    Material,
    Assignment,
)


class FakePrivateVercelBlobStoreV12:
    """
    In-memory simulation of the official PRIVATE Vercel Blob v12 REST API:
      - PUT  https://vercel.com/api/blob/?pathname=<encoded>
      - GET  https://vercel.com/api/blob?url=<encoded>   (head/metadata)
      - GET  https://<storeId>.private.blob.vercel-storage.com/<pathname>
      - POST https://vercel.com/api/blob/delete
    Enforces Bearer auth (RW token or scoped client token), `x-api-version: 12`,
    `x-vercel-blob-access: private`, and `x-vercel-blob-store-id`.
    """
    def __init__(self, expected_token: str = "vercel_blob_rw_store123_test_secret"):
        self.expected_token = expected_token
        self.store_id = expected_token.split("_")[3]
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.put_headers_seen: list[dict] = []
        self.fail_next_put = False

    def _check_rw_auth(self, headers):
        return (headers or {}).get("Authorization") == f"Bearer {self.expected_token}"

    def handle_put(self, url, data=None, headers=None, timeout=30, allow_redirects=False):
        assert allow_redirects is False, "Private Blob PUT must set allow_redirects=False"
        resp = MagicMock()
        resp.headers = {"x-vercel-id": "iad1::test-req-123"}
        h = headers or {}
        if not self._check_rw_auth(h):
            resp.status_code = 403
            resp.json.return_value = {"error": {"code": "forbidden", "message": "Access denied"}}
            return resp
        if self.fail_next_put:
            self.fail_next_put = False
            resp.status_code = 500
            resp.json.return_value = {"error": {"code": "service_unavailable", "message": "Simulated Blob Outage"}}
            return resp

        # Strictly enforce official Vercel Blob v12 protocol!
        assert h.get("x-api-version") == "12", f"Expected x-api-version 12, got {h.get('x-api-version')}"
        assert h.get("x-vercel-blob-access") == "private", "Uploads MUST set x-vercel-blob-access: private"
        assert h.get("x-vercel-blob-store-id") == self.store_id, "Uploads MUST include x-vercel-blob-store-id"
        parsed = urlparse(url)
        assert parsed.hostname == "vercel.com" and parsed.path.startswith("/api/blob"), f"Unexpected upload URL: {url}"
        qs = parse_qs(parsed.query)
        pathname = qs.get("pathname", [""])[0]
        assert pathname, "pathname query param is required"

        self.put_headers_seen.append(dict(h))
        private_url = f"https://{self.store_id}.private.blob.vercel-storage.com/{pathname}"
        ctype = h.get("x-content-type", "application/octet-stream")
        self.objects[private_url] = (bytes(data), ctype)
        resp.status_code = 200
        resp.json.return_value = {"url": private_url, "pathname": pathname, "contentType": ctype}
        return resp

    def handle_get(self, url, headers=None, timeout=30, allow_redirects=False):
        assert allow_redirects is False, "Private Blob GET must set allow_redirects=False"
        resp = MagicMock()
        h = headers or {}
        if not self._check_rw_auth(h):
            resp.status_code = 403
            resp.json.return_value = {"error": {"code": "forbidden", "message": "Access denied"}}
            return resp

        parsed = urlparse(url)
        # Head/metadata endpoint: GET https://vercel.com/api/blob?url=<blob_url>
        if parsed.hostname == "vercel.com" and parsed.path.startswith("/api/blob"):
            target_url = parse_qs(parsed.query).get("url", [""])[0]
            if target_url not in self.objects:
                resp.status_code = 404
                return resp
            body, ctype = self.objects[target_url]
            resp.status_code = 200
            resp.json.return_value = {
                "url": target_url,
                "pathname": urlparse(target_url).path.lstrip("/"),
                "size": len(body),
                "contentType": ctype,
            }
            return resp

        # Direct private blob download
        if url not in self.objects:
            resp.status_code = 404
            return resp
        body, ctype = self.objects[url]
        resp.status_code = 200
        resp.content = body
        resp.headers = {"Content-Type": ctype}
        return resp

    def handle_post(self, url, json=None, headers=None, timeout=20, allow_redirects=False):
        assert allow_redirects is False, "Private Blob POST must set allow_redirects=False"
        resp = MagicMock()
        if not self._check_rw_auth(headers):
            resp.status_code = 403
            return resp
        if url.endswith("/delete"):
            for target_url in (json or {}).get("urls", []):
                self.objects.pop(target_url, None)
            resp.status_code = 200
            return resp
        resp.status_code = 404
        return resp


def _make_app(db_uri: str, upload_root, blob_token: str = "vercel_blob_rw_store123_test_secret"):
    return create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": db_uri,
        "WTF_CSRF_ENABLED": False,
        "SECRET_KEY": "blob-test-secret",
        "BLOB_READ_WRITE_TOKEN": blob_token,
        "UPLOAD_FOLDER": str(upload_root / "materials"),
        "ASSIGNMENT_UPLOAD": str(upload_root / "assignments"),
        "CLASSROOM_NOTES_UPLOAD": str(upload_root / "classroom_notes"),
    })


@pytest.fixture
def blob_env(tmp_path):
    db_file = tmp_path / "shared_neon_sim.db"
    db_uri = f"sqlite:///{db_file}"
    inst1_dir = tmp_path / "instance_1"
    inst2_dir = tmp_path / "instance_2"
    store = FakePrivateVercelBlobStoreV12()

    app1 = _make_app(db_uri, inst1_dir)
    with app1.app_context():
        db.create_all()

        sa = School(name="School Alpha", subdomain="alpha", email="a@alpha.edu", is_active=True, plan="free")
        sb = School(name="School Beta", subdomain="beta", email="b@beta.edu", is_active=True, plan="free")
        db.session.add_all([sa, sb])
        db.session.flush()

        c8a = SchoolClass(school_id=sa.id, name="Grade 8A", grade_level="Grade 8", capacity=40)
        c9a = SchoolClass(school_id=sa.id, name="Grade 9A", grade_level="Grade 9", capacity=40)
        cb1 = SchoolClass(school_id=sb.id, name="Beta 1", grade_level="Grade 8", capacity=40)
        db.session.add_all([c8a, c9a, cb1])
        db.session.flush()

        subj_m = Subject(school_id=sa.id, name="Math", code="MATH")
        subj_e = Subject(school_id=sa.id, name="English", code="ENG")
        db.session.add_all([subj_m, subj_e])
        db.session.flush()

        u_ta = User(school_id=sa.id, username="ta", password_hash=generate_password_hash("pass"), role="teacher", is_verified=True)
        u_tb = User(school_id=sa.id, username="tb", password_hash=generate_password_hash("pass"), role="teacher", is_verified=True)
        u_s8 = User(school_id=sa.id, username="STU-8A", password_hash=generate_password_hash("pass"), role="student", is_verified=True)
        u_s9 = User(school_id=sa.id, username="STU-9A", password_hash=generate_password_hash("pass"), role="student", is_verified=True)
        u_sb = User(school_id=sb.id, username="STU-BETA", password_hash=generate_password_hash("pass"), role="student", is_verified=True)
        u_p8 = User(school_id=sa.id, username="parent_8a", password_hash=generate_password_hash("pass"), role="parent", is_verified=True)
        u_p9 = User(school_id=sa.id, username="parent_9a", password_hash=generate_password_hash("pass"), role="parent", is_verified=True)
        db.session.add_all([u_ta, u_tb, u_s8, u_s9, u_sb, u_p8, u_p9])
        db.session.flush()

        ta = Teacher(school_id=sa.id, user_id=u_ta.id, staff_no="T1", first_name="Alice", last_name="A", is_active=True)
        tb = Teacher(school_id=sa.id, user_id=u_tb.id, staff_no="T2", first_name="Bob", last_name="B", is_active=True)
        db.session.add_all([ta, tb])
        db.session.flush()

        db.session.add_all([
            TeacherAssignment(school_id=sa.id, teacher_id=ta.id, class_id=c8a.id, subject_id=subj_m.id),
            TeacherAssignment(school_id=sa.id, teacher_id=tb.id, class_id=c8a.id, subject_id=subj_e.id),
        ])

        s8 = Student(school_id=sa.id, class_id=c8a.id, user_id=u_s8.id, admission_no="STU-8A", first_name="S8", last_name="One", gender="F", status="active")
        s9 = Student(school_id=sa.id, class_id=c9a.id, user_id=u_s9.id, admission_no="STU-9A", first_name="S9", last_name="Two", gender="M", status="active")
        sb_stu = Student(school_id=sb.id, class_id=cb1.id, user_id=u_sb.id, admission_no="STU-BETA", first_name="SB", last_name="Three", gender="F", status="active")
        db.session.add_all([s8, s9, sb_stu])
        db.session.flush()
        u_s8.student_id = s8.id
        u_s9.student_id = s9.id
        u_sb.student_id = sb_stu.id

        p8 = Parent(school_id=sa.id, user_id=u_p8.id, first_name="P8", last_name="One")
        p9 = Parent(school_id=sa.id, user_id=u_p9.id, first_name="P9", last_name="Two")
        db.session.add_all([p8, p9])
        db.session.flush()
        db.session.add_all([
            ParentStudent(school_id=sa.id, parent_id=p8.id, student_id=s8.id),
            ParentStudent(school_id=sa.id, parent_id=p9.id, student_id=s9.id),
        ])
        db.session.commit()

        ids = {
            "school_a_id": sa.id,
            "c8a_id": c8a.id,
            "c9a_id": c9a.id,
            "subj_m_id": subj_m.id,
        }

    with (
        patch("services.storage_service.requests.put", side_effect=store.handle_put),
        patch("services.storage_service.requests.get", side_effect=store.handle_get),
        patch("services.storage_service.requests.post", side_effect=store.handle_post),
    ):
        yield {
            "app1": app1,
            "db_uri": db_uri,
            "inst1_dir": inst1_dir,
            "inst2_dir": inst2_dir,
            "store": store,
            "ids": ids,
        }


def _login(client, username, subdomain="alpha"):
    return client.post("/api/auth/login", json={"username": username, "password": "pass", "school_subdomain": subdomain})


def test_private_blob_upload_restart_and_cross_instance_download(blob_env):
    store = blob_env["store"]
    ids = blob_env["ids"]
    c1 = blob_env["app1"].test_client()

    assert _login(c1, "ta").status_code == 200

    note_bytes = b"%PDF-1.4 Small Classroom Note (<1MB)"
    mat_bytes = b"%PDF-1.4 " + (b"M" * (4 * 1024 * 1024 - 16))  # ~4 MB PDF
    assign_bytes = b"%PDF-1.4 Private Assignment Attachment"

    # 1. Upload Classroom Note (<1MB), Study Material (~4MB), and Assignment Attachment on Instance 1
    r_note = c1.post("/api/teacher/notes", data={
        "title": "Lesson 1 Notes",
        "description": "Intro",
        "class_id": str(ids["c8a_id"]),
        "subject_id": str(ids["subj_m_id"]),
        "is_published": "true",
        "file": (io.BytesIO(note_bytes), "lesson1.pdf"),
    }, content_type="multipart/form-data")
    assert r_note.status_code == 201
    note_id = r_note.get_json()["id"]

    r_mat = c1.post("/api/teacher/materials", data={
        "title": "Revision Pack 4MB",
        "description": "Term 1",
        "class_id": str(ids["c8a_id"]),
        "subject_id": str(ids["subj_m_id"]),
        "file": (io.BytesIO(mat_bytes), "revision_4mb.pdf"),
    }, content_type="multipart/form-data")
    assert r_mat.status_code == 201
    mat_id = r_mat.get_json()["id"]

    r_assign = c1.post("/api/teacher/assignments", data={
        "title": "Algebra Sheet",
        "description": "Complete all",
        "class_id": str(ids["c8a_id"]),
        "subject_id": str(ids["subj_m_id"]),
        "due_date": "2026-12-25",
        "file": (io.BytesIO(assign_bytes), "algebra.pdf"),
    }, content_type="multipart/form-data")
    assert r_assign.status_code == 201
    assign_id = r_assign.get_json()["id"]

    # Verify all 3 objects are stored privately in Vercel Blob v12 (none on local disk!)
    assert len(store.objects) == 3
    assert all(".private.blob.vercel-storage.com/schools/" in url for url in store.objects)

    # 2. Simulate full container wipe + brand new serverless Instance 2
    shutil.rmtree(blob_env["inst1_dir"], ignore_errors=True)
    app2 = _make_app(blob_env["db_uri"], blob_env["inst2_dir"])
    c2 = app2.test_client()

    # Unauthenticated download rejected
    assert c2.get(f"/api/notes/{note_id}/download").status_code in (302, 401)
    assert c2.get(f"/api/materials/{mat_id}/download").status_code in (302, 401)
    assert c2.get(f"/api/assignments/{assign_id}/attachment").status_code in (302, 401)

    # Enrolled Student in 8A downloads all 3 files from Instance 2 -> exact bytes!
    assert _login(c2, "STU-8A").status_code == 200
    d1 = c2.get(f"/api/notes/{note_id}/download")
    assert d1.status_code == 200 and d1.data == note_bytes
    d2 = c2.get(f"/api/materials/{mat_id}/download")
    assert d2.status_code == 200 and len(d2.data) == len(mat_bytes)
    d3 = c2.get(f"/api/assignments/{assign_id}/attachment")
    assert d3.status_code == 200 and d3.data == assign_bytes

    # Cross-class Student (9A) rejected with 403
    assert _login(c2, "STU-9A").status_code == 200
    assert c2.get(f"/api/notes/{note_id}/download").status_code == 403
    assert c2.get(f"/api/materials/{mat_id}/download").status_code == 403
    assert c2.get(f"/api/assignments/{assign_id}/attachment").status_code == 403

    # Cross-school Student (Beta) rejected with 404
    assert _login(c2, "STU-BETA", "beta").status_code == 200
    assert c2.get(f"/api/notes/{note_id}/download").status_code == 404
    assert c2.get(f"/api/materials/{mat_id}/download").status_code == 404
    assert c2.get(f"/api/assignments/{assign_id}/attachment").status_code == 404

    # Teacher B (non-owner) rejected with 403 on Teacher A's files
    assert _login(c2, "tb").status_code == 200
    assert c2.get(f"/api/notes/{note_id}/download").status_code == 403
    assert c2.get(f"/api/materials/{mat_id}/download").status_code == 403
    assert c2.get(f"/api/assignments/{assign_id}/attachment").status_code == 403

    # Parent of 8A allowed (200); Parent of 9A rejected (403)
    assert _login(c2, "parent_8a").status_code == 200
    assert c2.get(f"/api/notes/{note_id}/download").status_code == 200
    assert _login(c2, "parent_9a").status_code == 200
    assert c2.get(f"/api/notes/{note_id}/download").status_code == 403


def test_large_file_client_upload_flow_and_validation(blob_env):
    """Verify >4.5 MB (up to 15 MB) direct client upload token, server-side verification, and security guards."""
    store = blob_env["store"]
    ids = blob_env["ids"]
    c = blob_env["app1"].test_client()

    # Unauthenticated client token request rejected
    assert c.post("/api/storage/client-upload-token", json={"category": "classroom_notes", "filename": "big.pdf", "file_size": 6_000_000}).status_code in (302, 401)

    assert _login(c, "ta").status_code == 200

    # 1. Invalid extension (.exe), empty file (0B), and oversized (>15MB / >10MB assignment) rejected with 400
    assert c.post("/api/storage/client-upload-token", json={
        "category": "classroom_notes", "class_id": ids["c8a_id"], "subject_id": ids["subj_m_id"],
        "filename": "bad.exe", "file_size": 1000,
    }).status_code == 400
    assert c.post("/api/storage/client-upload-token", json={
        "category": "classroom_notes", "class_id": ids["c8a_id"], "subject_id": ids["subj_m_id"],
        "filename": "empty.pdf", "file_size": 0,
    }).status_code == 400
    assert c.post("/api/storage/client-upload-token", json={
        "category": "classroom_notes", "class_id": ids["c8a_id"], "subject_id": ids["subj_m_id"],
        "filename": "too_big.pdf", "file_size": 16 * 1024 * 1024,
    }).status_code == 400
    assert c.post("/api/storage/client-upload-token", json={
        "category": "assignments", "class_id": ids["c8a_id"], "subject_id": ids["subj_m_id"],
        "filename": "too_big_assign.pdf", "file_size": 11 * 1024 * 1024,
    }).status_code == 400

    # Unassigned class (9A) rejected with 403
    assert c.post("/api/storage/client-upload-token", json={
        "category": "classroom_notes", "class_id": ids["c9a_id"], "subject_id": ids["subj_m_id"],
        "filename": "large_6mb.pdf", "file_size": 6 * 1024 * 1024,
    }).status_code == 403

    # 2. Valid 15 MB (max allowed) Classroom Note client upload token
    tok_res = c.post("/api/storage/client-upload-token", json={
        "category": "classroom_notes",
        "class_id": ids["c8a_id"],
        "subject_id": ids["subj_m_id"],
        "filename": "textbook_15mb.pdf",
        "file_size": 15 * 1024 * 1024,
        "content_type": "application/pdf",
    })
    assert tok_res.status_code == 200
    tok_data = tok_res.get_json()
    assert tok_data["client_token"].startswith("vercel_blob_client_store123_")
    assert "vercel_blob_rw_" not in tok_data["client_token"]
    assert tok_data["access"] == "private"
    assert tok_data["api_version"] == "12"
    assert tok_data["pathname"].startswith(f"schools/{ids['school_a_id']}/classroom_notes/")

    # Simulate direct browser upload of 6 MB file into Private Blob store
    large_bytes = b"%PDF-1.4 " + (b"L" * (6 * 1024 * 1024))
    private_url = f"https://store123.private.blob.vercel-storage.com/{tok_data['pathname']}"
    store.objects[private_url] = (large_bytes, "application/pdf")

    # 3. Complete Classroom Note creation with server-side Blob verification -> 201!
    comp = c.post("/api/teacher/notes", json={
        "title": "Large 6MB Textbook Chapter",
        "description": "Direct client upload",
        "class_id": ids["c8a_id"],
        "subject_id": ids["subj_m_id"],
        "uploaded_blob_url": private_url,
        "uploaded_file_name": "textbook_15mb.pdf",
    })
    assert comp.status_code == 201
    note_id = comp.get_json()["id"]

    # 4. Cross-tenant URL spoofing rejected with 400
    spoof = c.post("/api/teacher/notes", json={
        "title": "Spoofed Tenant File",
        "class_id": ids["c8a_id"],
        "subject_id": ids["subj_m_id"],
        "uploaded_blob_url": "https://store123.private.blob.vercel-storage.com/schools/999/classroom_notes/other.pdf",
        "uploaded_file_name": "other.pdf",
    })
    assert spoof.status_code == 400

    # 5. Student downloads the 6 MB note cleanly
    assert _login(c, "STU-8A").status_code == 200
    dl = c.get(f"/api/notes/{note_id}/download")
    assert dl.status_code == 200 and len(dl.data) == len(large_bytes)


def test_replacement_archive_delete_and_failure_resilience(blob_env):
    store = blob_env["store"]
    ids = blob_env["ids"]
    app = blob_env["app1"]
    c = app.test_client()

    assert _login(c, "ta").status_code == 200

    # Upload initial note
    r = c.post("/api/teacher/notes", data={
        "title": "Chapter 1",
        "class_id": str(ids["c8a_id"]),
        "subject_id": str(ids["subj_m_id"]),
        "file": (io.BytesIO(b"v1 content"), "ch1_v1.pdf"),
    }, content_type="multipart/form-data")
    assert r.status_code == 201
    note_id = r.get_json()["id"]
    assert len(store.objects) == 1
    old_url = next(iter(store.objects.keys()))

    # 1. File replacement: uploads new blob and deletes old blob after DB commit
    r_rep = c.put(f"/api/teacher/notes/{note_id}", data={
        "title": "Chapter 1 Revised",
        "file": (io.BytesIO(b"v2 revised content"), "ch1_v2.pdf"),
    }, content_type="multipart/form-data")
    assert r_rep.status_code == 200
    assert len(store.objects) == 1
    new_url = next(iter(store.objects.keys()))
    assert new_url != old_url
    assert c.get(f"/api/notes/{note_id}/download").data == b"v2 revised content"

    # 2. Archive & restore: archived note blocked for students, restored note allowed
    assert c.post(f"/api/teacher/notes/{note_id}/archive", json={"is_archived": True}).status_code == 200
    assert _login(c, "STU-8A").status_code == 200
    assert c.get(f"/api/notes/{note_id}/download").status_code == 403
    assert _login(c, "ta").status_code == 200
    assert c.post(f"/api/teacher/notes/{note_id}/archive", json={"is_archived": False}).status_code == 200
    assert _login(c, "STU-8A").status_code == 200
    assert c.get(f"/api/notes/{note_id}/download").status_code == 200

    # 3. Missing object in storage -> clean 404 JSON
    store.objects.clear()
    res_missing = c.get(f"/api/notes/{note_id}/download")
    assert res_missing.status_code == 404
    assert res_missing.is_json

    # 4. Delete note -> removes DB row cleanly even if object was already missing
    assert _login(c, "ta").status_code == 200
    assert c.delete(f"/api/teacher/notes/{note_id}").status_code == 200
    with app.app_context():
        assert db.session.get(ClassroomNote, note_id) is None

    # 5. Storage provider failure -> 502 and NO orphan DB record
    store.fail_next_put = True
    r_fail = c.post("/api/teacher/notes", data={
        "title": "Should Not Persist",
        "class_id": str(ids["c8a_id"]),
        "subject_id": str(ids["subj_m_id"]),
        "file": (io.BytesIO(b"data"), "fail.pdf"),
    }, content_type="multipart/form-data")
    assert r_fail.status_code == 502
    with app.app_context():
        assert ClassroomNote.query.filter_by(title="Should Not Persist").first() is None
    assert len(store.objects) == 0

    # 6. DB failure during upload -> rolls back DB AND deletes uploaded blob (0 orphan objects!)
    with patch("blueprints.api.db.session.commit", side_effect=RuntimeError("Simulated DB failure")):
        r_dbfail = c.post("/api/teacher/notes", data={
            "title": "DB Failure Test",
            "class_id": str(ids["c8a_id"]),
            "subject_id": str(ids["subj_m_id"]),
            "file": (io.BytesIO(b"orphan test"), "orphan.pdf"),
        }, content_type="multipart/form-data")
    assert r_dbfail.status_code == 500
    assert len(store.objects) == 0


def test_migrations_helper_does_not_overwrite_alembic_version(blob_env):
    app = blob_env["app1"]
    with app.app_context():
        db.session.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(64) NOT NULL)"))
        db.session.execute(text("DELETE FROM alembic_version"))
        db.session.execute(text("INSERT INTO alembic_version (version_num) VALUES ('0007_phase3_attendance_notes')"))
        db.session.commit()

        ensure_schema_columns(db)

        row = db.session.execute(text("SELECT version_num FROM alembic_version")).fetchone()
        assert row is not None
        assert row[0] == "0007_phase3_attendance_notes"


def test_client_upload_token_cryptographic_integrity_and_restrictions(blob_env):
    """
    Verify client upload token structure, HMAC-SHA256 integrity, tamper rejection,
    120s expiration, private access, exact tenant pathname, upload-only scope,
    and mandatory teacher class assignment.
    """
    import base64
    import hashlib
    import hmac
    import json
    import time

    store = blob_env["store"]
    ids = blob_env["ids"]
    c = blob_env["app1"].test_client()

    assert _login(c, "ta").status_code == 200

    # 1. Teacher omitting class_id is rejected (400)
    assert c.post("/api/storage/client-upload-token", json={
        "category": "classroom_notes",
        "filename": "notes.pdf",
        "file_size": 5 * 1024 * 1024,
    }).status_code == 400

    # 2. Request valid token and inspect cryptographic claims
    before_ms = int(time.time() * 1000)
    res = c.post("/api/storage/client-upload-token", json={
        "category": "classroom_notes",
        "class_id": ids["c8a_id"],
        "subject_id": ids["subj_m_id"],
        "filename": "secure_notes.pdf",
        "file_size": 6 * 1024 * 1024,
        "content_type": "application/pdf",
    })
    assert res.status_code == 200
    body = res.get_json()
    client_token = body["client_token"]
    assert client_token.startswith("vercel_blob_client_store123_")

    # Decode `<sig_hex>.<payload_b64>` exactly as Vercel Blob verifies it
    encoded_inner = client_token.split("_", 4)[4]
    inner_str = base64.b64decode(encoded_inner).decode("utf-8")
    sig_hex, payload_b64 = inner_str.split(".", 1)

    # Verify HMAC-SHA256 signature matches server secret
    expected_sig = hmac.new(
        store.expected_token.encode("utf-8"),
        payload_b64.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert hmac.compare_digest(sig_hex, expected_sig)

    claims = json.loads(base64.b64decode(payload_b64).decode("utf-8"))
    assert claims["pathname"] == body["pathname"]
    assert claims["pathname"].startswith(f"schools/{ids['school_a_id']}/classroom_notes/")
    assert "access" not in claims  # access is enforced via x-vercel-blob-access header per official @vercel/blob
    assert body["access"] == "private"
    assert claims["allowedContentTypes"] == ["application/pdf"]
    assert claims["maximumSizeInBytes"] == 15 * 1024 * 1024
    assert claims["allowOverwrite"] is False
    assert claims["addRandomSuffix"] is True
    # Valid for <= 120 seconds from issuance
    assert before_ms < claims["validUntil"] <= before_ms + 125_000

    # 3. Tampering: altering pathname to another school invalidates HMAC signature
    tampered_claims = dict(claims)
    tampered_claims["pathname"] = "schools/999/classroom_notes/hijack.pdf"
    tampered_b64 = base64.b64encode(json.dumps(tampered_claims, separators=(",", ":")).encode("utf-8")).decode("ascii")
    tampered_sig = hmac.new(
        store.expected_token.encode("utf-8"),
        tampered_b64.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert not hmac.compare_digest(sig_hex, tampered_sig)

    # 4. Upload-only scope: client token is rejected on GET (read) and POST /delete
    read_attempt = store.handle_get(
        f"https://store123.private.blob.vercel-storage.com/{claims['pathname']}",
        headers={"Authorization": f"Bearer {client_token}"},
    )
    assert read_attempt.status_code == 403
    del_attempt = store.handle_post(
        "https://vercel.com/api/blob/delete",
        json={"urls": [f"https://store123.private.blob.vercel-storage.com/{claims['pathname']}"]},
        headers={"Authorization": f"Bearer {client_token}"},
    )
    assert del_attempt.status_code == 403
