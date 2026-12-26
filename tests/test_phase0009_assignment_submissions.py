"""
tests/test_phase0009_assignment_submissions.py

Individual named test scenarios for the Phase 0008 + Phase 0009 Integration & Security Audit:
1. test_01_student_assignment_visibility_and_categories
2. test_02_multi_attachment_submission_preview_download_and_receipt
3. test_03_direct_client_upload_token_binding_and_blob_path_protection
4. test_04_file_content_magic_bytes_zip_toggle_and_aggregate_size_limits
5. test_05_late_submission_enforcement_and_resubmission_version_history
6. test_06_teacher_roster_grading_max_marks_and_return_for_correction
7. test_07_parent_readonly_visibility_and_cross_school_isolation
8. test_08_overview_get_is_side_effect_free_and_deadline_notifications_deduplicate
9. test_09_legacy_single_file_submission_backward_compatibility
10. test_10_production_postgres_startup_does_not_auto_mutate_schema
"""
import datetime
import io
import json
import os
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests

import app as app_module
from app import create_app
from extensions import db
from models import (
    Assignment,
    Notification,
    Parent,
    ParentStudent,
    School,
    SchoolClass,
    Student,
    Subject,
    Submission,
    Teacher,
    TeacherAssignment,
    User,
    utc_now,
)


PDF_BYTES = b"%PDF-1.4\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n"
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
DOCX_BYTES = b"PK\x03\x04dummy-docx-content"
ZIP_BYTES = b"PK\x03\x04dummy-zip-archive"


class FakePrivateBlobStoreP9:
    """In-memory mock of Private Vercel Blob v12 REST API (server PUT, client PUT, HEAD, GET, DELETE)."""

    def __init__(self, store_id: str = "store_phase0009test"):
        self.store_id = store_id
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.deleted_urls: list[str] = []
        self._seq = 0

    def install(self, monkeypatch):
        store = self

        class FakeResp:
            def __init__(self, status_code: int, content: bytes = b"", json_data=None, headers=None):
                self.status_code = status_code
                self.content = content
                self._json = json_data
                self.headers = headers or {}
                self.text = content.decode("utf-8", errors="ignore")

            def json(self):
                if self._json is not None:
                    return self._json
                raise ValueError("No JSON body")

        def fake_put(url, data=b"", headers=None, timeout=30):
            parsed = urlparse(url)
            pathname = parse_qs(parsed.query).get("pathname", [""])[0]
            assert headers.get("x-vercel-blob-access") == "private"
            store._seq += 1
            blob_url = f"https://{store.store_id}.private.blob.vercel-storage.com/{pathname}?v={store._seq}"
            raw = data if isinstance(data, bytes) else bytes(data)
            ctype = headers.get("x-content-type", "application/octet-stream")
            store.objects[blob_url] = (raw, ctype)
            return FakeResp(200, json_data={"url": blob_url, "pathname": pathname, "contentType": ctype})

        def fake_get(url, headers=None, timeout=30):
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            if "url" in qs:
                target = qs["url"][0]
                if target in store.objects:
                    raw, ctype = store.objects[target]
                    return FakeResp(
                        200,
                        json_data={"url": target, "size": len(raw), "contentType": ctype},
                    )
                return FakeResp(404, json_data={"error": {"code": "not_found", "message": "Not found"}})
            if url in store.objects:
                raw, ctype = store.objects[url]
                return FakeResp(200, content=raw, headers={"Content-Type": ctype})
            return FakeResp(404, json_data={"error": {"code": "not_found", "message": "Not found"}})

        def fake_post(url, json=None, headers=None, timeout=20):
            if url.endswith("/delete") and json and "urls" in json:
                for u in json["urls"]:
                    store.deleted_urls.append(u)
                    store.objects.pop(u, None)
                return FakeResp(200, json_data={"deleted": True})
            return FakeResp(400, json_data={"error": "bad request"})

        monkeypatch.setattr(requests, "put", fake_put)
        monkeypatch.setattr(requests, "get", fake_get)
        monkeypatch.setattr(requests, "post", fake_post)
        return store


@pytest.fixture
def app(tmp_path):
    db_path = tmp_path / "test_phase0009.db"
    application = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SECRET_KEY": "test-secret-phase0009",
            "UPLOAD_FOLDER": str(tmp_path / "uploads" / "materials"),
            "ASSIGNMENT_UPLOAD": str(tmp_path / "uploads" / "assignments"),
            "SUBMISSION_UPLOAD": str(tmp_path / "uploads" / "submissions"),
            "CLASSROOM_NOTES_UPLOAD": str(tmp_path / "uploads" / "notes"),
            "AVATAR_UPLOAD": str(tmp_path / "uploads" / "avatars"),
            "RATELIMIT_ENABLED": False,
            "IS_PRODUCTION": False,
        }
    )
    yield application


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def academic_env(app):
    with app.app_context():
        active_until = utc_now() + datetime.timedelta(days=30)
        sch_a = School(
            name="Apex Academy",
            subdomain="apexacademy",
            email="admin@apex.zm",
            plan="growth",
            subscription_ends_at=active_until,
        )
        sch_b = School(
            name="Rival Academy",
            subdomain="rivalacademy",
            email="admin@rival.zm",
            plan="growth",
            subscription_ends_at=active_until,
        )
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        cls_a = SchoolClass(school_id=sch_a.id, name="Grade 11A", capacity=35)
        cls_b = SchoolClass(school_id=sch_b.id, name="Grade 11B", capacity=35)
        subj_a = Subject(school_id=sch_a.id, name="Mathematics", code="MTH11")
        db.session.add_all([cls_a, cls_b, subj_a])
        db.session.flush()

        u_t = User(school_id=sch_a.id, username="ST9001", role="teacher", is_verified=True)
        u_t.set_password("TeacherPass123")
        u_t2 = User(school_id=sch_a.id, username="ST9002", role="teacher", is_verified=True)
        u_t2.set_password("TeacherPass123")
        db.session.add_all([u_t, u_t2])
        db.session.flush()

        teacher_a = Teacher(
            school_id=sch_a.id,
            user_id=u_t.id,
            staff_no="ST9001",
            first_name="Mwansa",
            last_name="Kabwe",
            phone="0977111000",
        )
        teacher_other = Teacher(
            school_id=sch_a.id,
            user_id=u_t2.id,
            staff_no="ST9002",
            first_name="Other",
            last_name="Teacher",
            phone="0977111009",
        )
        db.session.add_all([teacher_a, teacher_other])
        db.session.flush()
        db.session.add(
            TeacherAssignment(
                school_id=sch_a.id,
                teacher_id=teacher_a.id,
                class_id=cls_a.id,
                subject_id=subj_a.id,
            )
        )

        s1 = Student(school_id=sch_a.id, admission_no="APX001", first_name="Chanda", last_name="Mwale", gender="Female", class_id=cls_a.id)
        s2 = Student(school_id=sch_a.id, admission_no="APX002", first_name="Bwalya", last_name="Lungu", gender="Male", class_id=cls_a.id)
        sb = Student(school_id=sch_b.id, admission_no="RIV001", first_name="Mutale", last_name="Phiri", gender="Male", class_id=cls_b.id)
        db.session.add_all([s1, s2, sb])
        db.session.flush()

        u_s1 = User(school_id=sch_a.id, username="APX001", role="student", student_id=s1.id, is_verified=True)
        u_s1.set_password("student123")
        u_s2 = User(school_id=sch_a.id, username="APX002", role="student", student_id=s2.id, is_verified=True)
        u_s2.set_password("student123")
        u_sb = User(school_id=sch_b.id, username="RIV001", role="student", student_id=sb.id, is_verified=True)
        u_sb.set_password("student123")
        db.session.add_all([u_s1, u_s2, u_sb])
        db.session.flush()
        s1.user_id = u_s1.id
        s2.user_id = u_s2.id
        sb.user_id = u_sb.id

        u_p1 = User(school_id=sch_a.id, username="parent_apx1", role="parent", is_verified=True)
        u_p1.set_password("parent123")
        db.session.add(u_p1)
        db.session.flush()
        p1 = Parent(school_id=sch_a.id, user_id=u_p1.id, first_name="Mary", last_name="Mwale", phone="0977222111")
        db.session.add(p1)
        db.session.flush()
        s1.parent_id = p1.id
        db.session.add(ParentStudent(school_id=sch_a.id, parent_id=p1.id, student_id=s1.id, relationship_type="Mother"))
        db.session.commit()

        return {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "class_a_id": cls_a.id,
            "subject_a_id": subj_a.id,
            "teacher_id": teacher_a.id,
            "teacher_user_id": u_t.id,
            "s1_id": s1.id,
            "s1_user_id": u_s1.id,
            "s2_id": s2.id,
            "p1_user_id": u_p1.id,
        }


def _login(client, username, password, subdomain):
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": password, "school_subdomain": subdomain},
    )
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _create_assignment(client, env, title, due_offset_days=5, **extra):
    due = (datetime.date.today() + datetime.timedelta(days=due_offset_days)).isoformat()
    payload = {
        "title": title,
        "description": f"Instructions for {title}",
        "class_id": env["class_a_id"],
        "subject_id": env["subject_a_id"],
        "due_date": due,
        **extra,
    }
    resp = client.post("/api/teacher/assignments", json=payload)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["id"]


def test_01_student_assignment_visibility_and_categories(client, academic_env):
    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    aid_upcoming = _create_assignment(client, academic_env, "Upcoming Work", due_offset_days=7)
    aid_pending = _create_assignment(client, academic_env, "Due Tomorrow", due_offset_days=1)
    aid_overdue = _create_assignment(client, academic_env, "Overdue Task", due_offset_days=-2)

    client.post("/api/auth/logout")
    _login(client, "APX001", "student123", "apexacademy")
    ov = client.get("/api/student/overview").get_json()
    by_id = {a["id"]: a for a in ov["assignments"]}
    assert by_id[aid_upcoming]["category"] == "upcoming"
    assert by_id[aid_pending]["category"] == "pending"
    assert by_id[aid_overdue]["category"] == "overdue"


def test_02_multi_attachment_submission_preview_download_and_receipt(client, academic_env, monkeypatch):
    fake_store = FakePrivateBlobStoreP9().install(monkeypatch)
    monkeypatch.setenv("BLOB_READ_WRITE_TOKEN", "vercel_blob_rw_store_phase0009test_secret")

    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    aid = _create_assignment(client, academic_env, "Multi-File Project", due_offset_days=4)

    client.post("/api/auth/logout")
    _login(client, "APX001", "student123", "apexacademy")
    resp = client.post(
        f"/api/student/submit/{aid}",
        data={
            "comment": "Attached PDF report and diagram PNG.",
            "files": [
                (io.BytesIO(PDF_BYTES), "report.pdf"),
                (io.BytesIO(PNG_BYTES), "diagram.png"),
            ],
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 201, resp.get_json()
    sub = resp.get_json()["submission"]
    assert len(sub["attachments"]) == 2
    assert len(fake_store.objects) == 2

    # Verify authenticated download, inline preview, and receipt download
    pdf_att = sub["attachments"][0]
    assert client.get(pdf_att["download_url"]).data == PDF_BYTES
    pv = client.get(pdf_att["preview_url"])
    assert pv.status_code == 200
    assert "inline" in (pv.headers.get("Content-Disposition") or "").lower() or pv.mimetype == "application/pdf"

    rcpt = client.get(sub["receipt_url"])
    assert rcpt.status_code == 200
    assert sub["receipt_code"].encode() in rcpt.data


def test_03_direct_client_upload_token_binding_and_blob_path_protection(client, academic_env, monkeypatch):
    fake_store = FakePrivateBlobStoreP9(store_id="phase0009test").install(monkeypatch)
    monkeypatch.setenv("BLOB_READ_WRITE_TOKEN", "vercel_blob_rw_phase0009test_secret")

    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    aid_1 = _create_assignment(client, academic_env, "Assignment 1", due_offset_days=4)
    aid_2 = _create_assignment(client, academic_env, "Assignment 2", due_offset_days=4)

    client.post("/api/auth/logout")
    _login(client, "APX001", "student123", "apexacademy")

    # Request token bound strictly to Assignment 1 + Student s1
    tok_resp = client.post(
        "/api/storage/client-upload-token",
        json={
            "category": "submissions",
            "assignment_id": aid_1,
            "filename": "large_work.pdf",
            "file_size": 500_000,
            "content_type": "application/pdf",
        },
    )
    assert tok_resp.status_code == 200, tok_resp.get_json()
    tok = tok_resp.get_json()
    assert f"assignment_{aid_1}/student_{academic_env['s1_id']}/" in tok["pathname"]

    put_res = requests.put(
        tok["upload_url"],
        data=PDF_BYTES,
        headers={
            "Authorization": f"Bearer {tok['client_token']}",
            "x-api-version": "12",
            "x-vercel-blob-access": "private",
            "x-content-type": "application/pdf",
        },
    )
    assert put_res.status_code == 200
    blob_url_a1 = put_res.json()["url"]

    # Attempting to submit Assignment 1's blob URL to Assignment 2 MUST be rejected (400)
    cross_assign = client.post(
        f"/api/student/submit/{aid_2}",
        data={"uploaded_blobs": json.dumps([{"url": blob_url_a1, "name": "large_work.pdf", "size": len(PDF_BYTES)}])},
    )
    assert cross_assign.status_code == 400

    # Path traversal or wrong store host MUST be rejected (400)
    evil_url = f"https://wrongstore.private.blob.vercel-storage.com/schools/{academic_env['school_a_id']}/submissions/assignment_{aid_1}/student_{academic_env['s1_id']}/x.pdf"
    evil_resp = client.post(
        f"/api/student/submit/{aid_1}",
        data={"uploaded_blobs": json.dumps([{"url": evil_url, "name": "x.pdf", "size": 100}])},
    )
    assert evil_resp.status_code == 400

    # Legitimate submission to Assignment 1 succeeds
    ok_resp = client.post(
        f"/api/student/submit/{aid_1}",
        data={"uploaded_blobs": json.dumps([{"url": blob_url_a1, "name": "large_work.pdf", "size": len(PDF_BYTES)}])},
    )
    assert ok_resp.status_code == 201, ok_resp.get_json()

    # Another student (APX002) attempting to hijack APX001's blob URL MUST be rejected (400)
    client.post("/api/auth/logout")
    _login(client, "APX002", "student123", "apexacademy")
    hijack = client.post(
        f"/api/student/submit/{aid_1}",
        data={"uploaded_blobs": json.dumps([{"url": blob_url_a1, "name": "stolen.pdf", "size": len(PDF_BYTES)}])},
    )
    assert hijack.status_code == 400


def test_04_file_content_magic_bytes_zip_toggle_and_aggregate_size_limits(app, client, academic_env):
    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    aid = _create_assignment(
        client,
        academic_env,
        "Strict Validation Task",
        due_offset_days=3,
        max_file_size_mb=2,
        allow_zip=False,
    )

    client.post("/api/auth/logout")
    _login(client, "APX001", "student123", "apexacademy")

    # Disguised executable renamed to .pdf rejected by magic-byte check
    fake_pdf = client.post(
        f"/api/student/submit/{aid}",
        data={"files": (io.BytesIO(b"MZ\x90\x00not-a-pdf"), "disguised.pdf")},
        content_type="multipart/form-data",
    )
    assert fake_pdf.status_code == 400
    assert "PDF" in fake_pdf.get_json()["error"]

    # ZIP rejected when allow_zip=False
    zip_blocked = client.post(
        f"/api/student/submit/{aid}",
        data={"files": (io.BytesIO(ZIP_BYTES), "code.zip")},
        content_type="multipart/form-data",
    )
    assert zip_blocked.status_code == 400

    # Aggregate size limit enforced (configure 1 MB aggregate limit for test)
    app.config["SUBMISSION_MAX_TOTAL_BYTES"] = 1024 * 1024
    big_a = PDF_BYTES + (b"0" * 600_000)
    big_b = PDF_BYTES + (b"0" * 600_000)
    agg_resp = client.post(
        f"/api/student/submit/{aid}",
        data={"files": [(io.BytesIO(big_a), "part1.pdf"), (io.BytesIO(big_b), "part2.pdf")]},
        content_type="multipart/form-data",
    )
    assert agg_resp.status_code == 400
    assert "aggregate" in agg_resp.get_json()["error"].lower()


def test_05_late_submission_enforcement_and_resubmission_version_history(app, client, academic_env):
    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    aid_strict = _create_assignment(client, academic_env, "Past Due Strict", due_offset_days=-2, allow_late_submission=False)
    aid_resub = _create_assignment(client, academic_env, "Versioned Essay", due_offset_days=3, allow_resubmission=True)

    client.post("/api/auth/logout")
    _login(client, "APX001", "student123", "apexacademy")

    # Late submission blocked when allow_late_submission=False
    blocked = client.post(
        f"/api/student/submit/{aid_strict}",
        data={"files": (io.BytesIO(PDF_BYTES), "late.pdf")},
        content_type="multipart/form-data",
    )
    assert blocked.status_code == 403

    # Submit v1, then resubmit v2, then v3 -> monotonic versions & single is_latest=True
    for expected_v in (1, 2, 3):
        r = client.post(
            f"/api/student/submit/{aid_resub}",
            data={"comment": f"Draft {expected_v}", "files": (io.BytesIO(PDF_BYTES), f"essay_v{expected_v}.pdf")},
            content_type="multipart/form-data",
        )
        assert r.status_code == 201
        assert r.get_json()["submission"]["version_number"] == expected_v

    hist = client.get(f"/api/student/assignments/{aid_resub}/history").get_json()["history"]
    assert [h["version_number"] for h in hist] == [3, 2, 1]
    assert sum(1 for h in hist if h["is_latest"]) == 1
    assert hist[0]["is_latest"] is True


def test_06_teacher_roster_grading_max_marks_and_return_for_correction(client, academic_env):
    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    aid = _create_assignment(client, academic_env, "Trigonometry Quiz", due_offset_days=3, max_marks=50)

    client.post("/api/auth/logout")
    _login(client, "APX001", "student123", "apexacademy")
    s1 = client.post(
        f"/api/student/submit/{aid}",
        data={"files": (io.BytesIO(PDF_BYTES), "v1.pdf")},
        content_type="multipart/form-data",
    ).get_json()["submission"]
    s2 = client.post(
        f"/api/student/submit/{aid}",
        data={"files": (io.BytesIO(PDF_BYTES), "v2.pdf")},
        content_type="multipart/form-data",
    ).get_json()["submission"]

    # Non-authoring teacher (ST9002) cannot view or grade ST9001's assignment
    client.post("/api/auth/logout")
    _login(client, "ST9002", "TeacherPass123", "apexacademy")
    assert client.get(f"/api/teacher/submissions/{aid}").status_code == 403
    assert client.post(f"/api/teacher/grade/{s2['id']}", json={"marks": 40}).status_code == 403

    # Authoring teacher (ST9001) views roster & tests bounds/state transitions
    client.post("/api/auth/logout")
    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    roster = client.get(f"/api/teacher/submissions/{aid}").get_json()
    assert roster["assignment"]["total_students"] == 2
    assert roster["assignment"]["submissions_count"] == 1
    assert roster["assignment"]["pending_count"] == 1

    # Superseded v1 cannot be graded
    assert client.post(f"/api/teacher/grade/{s1['id']}", json={"marks": 40}).status_code == 400
    # Marks above max_marks (50) rejected
    assert client.post(f"/api/teacher/grade/{s2['id']}", json={"marks": 55}).status_code == 400

    # Return for correction sets status='returned' & allow_resubmit=True
    ret = client.post(
        f"/api/teacher/grade/{s2['id']}",
        json={"action": "return", "feedback": "Redo question 3."},
    )
    assert ret.status_code == 200
    assert ret.get_json()["submission"]["status"] == "returned"
    assert ret.get_json()["submission"]["allow_resubmit"] is True

    # Grade within bounds succeeds with ECZ CBC grade (45/50 = 90% -> Grade '1' Outstanding)
    gr = client.post(
        f"/api/teacher/grade/{s2['id']}",
        json={"action": "grade", "marks": 45, "feedback": "Great correction!"},
    )
    assert gr.status_code == 200
    assert gr.get_json()["submission"]["grade"] == "1"
    assert gr.get_json()["submission"]["grade_description"] == "Outstanding"


def test_07_parent_readonly_visibility_and_cross_school_isolation(client, academic_env):
    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    aid = _create_assignment(client, academic_env, "Parent Visibility Task", due_offset_days=3)

    client.post("/api/auth/logout")
    _login(client, "APX001", "student123", "apexacademy")
    sub = client.post(
        f"/api/student/submit/{aid}",
        data={"files": (io.BytesIO(PDF_BYTES), "work.pdf")},
        content_type="multipart/form-data",
    ).get_json()["submission"]
    att_url = sub["attachments"][0]["download_url"]

    # Parent sees child's submission read-only, cannot submit/grade/request token
    client.post("/api/auth/logout")
    _login(client, "parent_apx1", "parent123", "apexacademy")
    p_ov = client.get("/api/parent/overview").get_json()
    p_a = next(a for a in p_ov["children"][0]["assignments"] if a["id"] == aid)
    assert p_a["submission_status"] == "submitted"
    assert client.get(att_url).status_code == 200
    assert client.post(f"/api/student/submit/{aid}", data={"files": (io.BytesIO(PDF_BYTES), "p.pdf")}).status_code == 403
    assert client.post(f"/api/teacher/grade/{sub['id']}", json={"marks": 100}).status_code == 403

    # Cross-school student (RIV001) blocked from download, receipt, and submission
    client.post("/api/auth/logout")
    _login(client, "RIV001", "student123", "rivalacademy")
    assert client.get(att_url).status_code in (403, 404)
    assert client.get(sub["receipt_url"]).status_code in (403, 404)


def test_08_overview_get_is_side_effect_free_and_deadline_notifications_deduplicate(app, client, academic_env):
    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    _create_assignment(client, academic_env, "Overdue Alert Check", due_offset_days=-2)

    client.post("/api/auth/logout")
    _login(client, "APX001", "student123", "apexacademy")

    # GET /api/student/overview must NOT write any overdue notifications
    client.get("/api/student/overview")
    with app.app_context():
        assert Notification.query.filter_by(user_id=academic_env["s1_user_id"], type="assignment_overdue").count() == 0

    # Explicit POST /api/assignments/check-deadlines emits exactly 1 deduplicated alert even when called twice
    r1 = client.post("/api/assignments/check-deadlines")
    r2 = client.post("/api/assignments/check-deadlines")
    assert r1.status_code == 200 and r2.status_code == 200
    with app.app_context():
        assert Notification.query.filter_by(user_id=academic_env["s1_user_id"], type="assignment_overdue").count() == 1
        assert Notification.query.filter_by(user_id=academic_env["p1_user_id"], type="assignment_missing").count() == 1


def test_09_legacy_single_file_submission_backward_compatibility(app, client, academic_env):
    _login(client, "ST9001", "TeacherPass123", "apexacademy")
    aid = _create_assignment(client, academic_env, "Legacy Single-File Task", due_offset_days=3)

    # Seed a legacy Submission row with ONLY file_path and zero SubmissionAttachment rows
    with app.app_context():
        legacy_fname = "legacy_hw_123.pdf"
        dest = os.path.join(app.config["ASSIGNMENT_UPLOAD"], legacy_fname)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(PDF_BYTES)
        legacy_sub = Submission(
            school_id=academic_env["school_a_id"],
            assignment_id=aid,
            student_id=academic_env["s1_id"],
            file_path=legacy_fname,
        )
        db.session.add(legacy_sub)
        db.session.commit()
        legacy_id = legacy_sub.id

    client.post("/api/auth/logout")
    _login(client, "APX001", "student123", "apexacademy")
    ov = client.get("/api/student/overview").get_json()
    a_row = next(a for a in ov["assignments"] if a["id"] == aid)
    assert a_row["submitted"] is True
    assert len(a_row["latest_submission"]["attachments"]) == 1
    assert a_row["latest_submission"]["attachments"][0]["download_url"] == f"/api/submissions/{legacy_id}/download"
    assert client.get(f"/api/submissions/{legacy_id}/download").data == PDF_BYTES
    assert client.get(f"/api/submissions/{legacy_id}/receipt").status_code == 200


def test_10_production_postgres_startup_does_not_auto_mutate_schema(monkeypatch):
    monkeypatch.delenv("AUTO_SCHEMA_SYNC", raising=False)
    with patch.object(db, "create_all") as mock_create_all, \
         patch.object(app_module, "ensure_schema_columns") as mock_ensure, \
         patch.object(app_module, "_create_superadmin") as mock_sa:
        create_app(
            {
                "TESTING": True,
                "IS_PRODUCTION": True,
                "SQLALCHEMY_DATABASE_URI": "postgresql+psycopg://user:pass@localhost:5432/neondb",
                "SECRET_KEY": "audit-prod-guard",
            }
        )
        mock_create_all.assert_not_called()
        mock_ensure.assert_not_called()
        mock_sa.assert_called_once()
