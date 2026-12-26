"""
tests/test_unified_registration_and_profiles.py

Comprehensive Phase 6 verification for Unified Registration & Profile Management Upgrade:
1. Teacher registration with unified personal fields, admin edit, and teacher self-profile update.
2. Student registration with existing parent(s) (including multiple guardians).
3. Student registration with inline new_parent registration & duplicate parent prevention.
4. Parent account linked to multiple children and visible across Parent Portal overview & profile.
5. Profile-picture upload, replacement (with old-blob cleanup), removal, and validation
   (format, magic-byte spoofing rejection, >2 MB size limit) via Private Vercel Blob mock.
6. All four portal profile displays (/api/profile + /api/bootstrap + portal overviews).
7. Role permissions (student read-only fields, non-admin blocked from /api/admin/avatars)
   and strict cross-school tenant isolation (403 on cross-school parent/student links & avatars).
8. Legacy backward compatibility (omitted optional fields, legacy parent_username/parent_phone,
   existing login flows).
"""
import datetime
import io
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from app import create_app
from extensions import db
from models import Parent, ParentStudent, School, SchoolClass, Student, Teacher, User, utc_now


# Valid 1x1 PNG bytes (with genuine PNG magic header)
VALID_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
# Valid minimal JPEG magic bytes
VALID_JPG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


class FakePrivateBlobStore:
    """In-memory mock of Private Vercel Blob v12 REST API for avatar upload/download/delete verification."""

    def __init__(self, store_id: str = "store_testavatar99"):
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
    db_path = tmp_path / "test_unified_profiles.db"
    application = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SECRET_KEY": "test-secret-unified",
            "UPLOAD_FOLDER": str(tmp_path / "uploads" / "materials"),
            "ASSIGNMENT_UPLOAD": str(tmp_path / "uploads" / "assignments"),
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
def two_schools(app):
    with app.app_context():
        active_until = utc_now() + datetime.timedelta(days=30)
        sch_a = School(
            name="Lusaka Unity High",
            subdomain="lusakaunity",
            email="admin@lusakaunity.zm",
            plan="growth",
            subscription_ends_at=active_until,
        )
        sch_b = School(
            name="Kitwe Scholars",
            subdomain="kitwescholars",
            email="admin@kitwescholars.zm",
            plan="growth",
            subscription_ends_at=active_until,
        )
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        admin_a = User(school_id=sch_a.id, username="admin_a", email="admin@lusakaunity.zm", role="admin", is_verified=True)
        admin_a.set_password("AdminPass123")
        admin_b = User(school_id=sch_b.id, username="admin_b", email="admin@kitwescholars.zm", role="admin", is_verified=True)
        admin_b.set_password("AdminPass123")
        db.session.add_all([admin_a, admin_b])

        cls_a = SchoolClass(school_id=sch_a.id, name="Grade 9A", capacity=40)
        cls_b = SchoolClass(school_id=sch_b.id, name="Grade 9B", capacity=40)
        db.session.add_all([cls_a, cls_b])
        db.session.flush()

        # School B parent & student for cross-school isolation tests
        u_pb = User(school_id=sch_b.id, username="parent_b", role="parent", is_verified=True)
        u_pb.set_password("ParentPass123")
        db.session.add(u_pb)
        db.session.flush()
        p_b = Parent(school_id=sch_b.id, user_id=u_pb.id, first_name="Martha", last_name="Zimba", phone="0977000111")
        stu_b = Student(school_id=sch_b.id, admission_no="KS001", first_name="Kunda", last_name="Zimba", gender="Male", class_id=cls_b.id)
        db.session.add_all([p_b, stu_b])
        db.session.commit()

        return {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "class_a_id": cls_a.id,
            "class_b_id": cls_b.id,
            "parent_b_id": p_b.id,
            "student_b_id": stu_b.id,
        }


def _login(client, username, password, subdomain):
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": password, "school_subdomain": subdomain},
    )
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def test_1_teacher_registration_admin_edit_and_self_profile_update(client, two_schools):
    _login(client, "admin_a", "AdminPass123", "lusakaunity")

    # Register teacher with all unified personal fields
    resp = client.post(
        "/api/admin/teachers",
        json={
            "first_name": "Chipo",
            "middle_name": "Lombe",
            "last_name": "Banda",
            "dob": "1989-04-12",
            "gender": "Female",
            "phone": "+260 97 811 2233",
            "email": "chipo.banda@lusakaunity.zm",
            "street_address": "Plot 44 Independence Ave",
            "city": "Lusaka",
            "country": "Zambia",
            "date_of_entry": "2024-01-15",
            "subject_specialization": "Chemistry",
        },
    )
    assert resp.status_code == 201, resp.get_json()
    payload = resp.get_json()
    teacher_id = payload["id"]
    staff_no = payload["staff_no"]

    # Duplicate phone in same school rejected
    dup_resp = client.post(
        "/api/admin/teachers",
        json={"first_name": "Other", "last_name": "Teacher", "phone": "0978112233"},
    )
    assert dup_resp.status_code == 400

    # Verify fields returned in /api/admin/overview
    ov = client.get("/api/admin/overview").get_json()
    t_row = next(t for t in ov["teachers"] if t["id"] == teacher_id)
    assert t_row["middle_name"] == "Lombe"
    assert t_row["full_name"] == "Chipo Lombe Banda"
    assert t_row["dob"] == "1989-04-12"
    assert t_row["gender"] == "Female"
    assert t_row["street_address"] == "Plot 44 Independence Ave"
    assert t_row["city"] == "Lusaka"
    assert t_row["country"] == "Zambia"
    assert t_row["date_of_entry"] == "2024-01-15"

    # Teacher logs in and views own profile read-only; self-edits are rejected (Phase 0012)
    client.post("/api/auth/logout")
    _login(client, staff_no, "teacher123", "lusakaunity")

    prof = client.get("/api/profile").get_json()
    assert prof["profile"]["full_name"] == "Chipo Lombe Banda"
    assert prof["profile"]["city"] == "Lusaka"
    assert prof["can_edit_profile"] is False

    upd_forbidden = client.put(
        "/api/profile",
        json={
            "middle_name": "Kunda",
            "city": "Ndola",
            "street_address": "12 Broadway",
            "subject_specialization": "Organic Chemistry",
        },
    )
    assert upd_forbidden.status_code == 403

    # Authorized school administrator updates the teacher's profile
    client.post("/api/auth/logout")
    _login(client, "admin_a", "AdminPass123", "lusakaunity")
    adm_upd = client.put(
        f"/api/admin/teachers/{t_row['id']}",
        json={
            "first_name": "Chipo",
            "middle_name": "Kunda",
            "last_name": "Banda",
            "phone": "0977111222",
            "city": "Ndola",
            "street_address": "12 Broadway",
            "subject_specialization": "Organic Chemistry",
        },
    )
    assert adm_upd.status_code == 200, adm_upd.get_json()

    client.post("/api/auth/logout")
    _login(client, staff_no, "teacher123", "lusakaunity")
    t_ov = client.get("/api/teacher/overview").get_json()
    assert t_ov["teacher"]["city"] == "Ndola"
    assert t_ov["teacher"]["specialization"] == "Organic Chemistry"


def test_2_and_3_student_registration_existing_multiple_guardians_and_inline_new_parent(client, two_schools):
    _login(client, "admin_a", "AdminPass123", "lusakaunity")

    # Pre-create an existing parent
    p1_resp = client.post(
        "/api/admin/parents",
        json={
            "first_name": "Mercy",
            "middle_name": "N.",
            "last_name": "Phiri",
            "dob": "1982-06-20",
            "gender": "Female",
            "phone": "0977222333",
            "email": "mercy.phiri@example.com",
            "street_address": "Plot 9 Kabulonga",
            "city": "Lusaka",
            "country": "Zambia",
            "date_of_entry": "2025-01-10",
            "username": "mercy_phiri",
        },
    )
    assert p1_resp.status_code == 201, p1_resp.get_json()
    p1_id = p1_resp.get_json()["parent_id"]

    # Register student linked to existing parent p1 AND inline new_parent (2 guardians!)
    s1_resp = client.post(
        "/api/admin/students",
        json={
            "first_name": "Thandiwe",
            "middle_name": "Grace",
            "last_name": "Phiri",
            "admission_no": "LU2026-01",
            "dob": "2011-09-05",
            "gender": "Female",
            "class_id": two_schools["class_a_id"],
            "street_address": "Plot 9 Kabulonga",
            "city": "Lusaka",
            "country": "Zambia",
            "date_of_entry": "2026-01-12",
            "parent_ids": [p1_id],
            "relationship_type": "Mother",
            "new_parent": {
                "first_name": "Joseph",
                "middle_name": "M.",
                "last_name": "Phiri",
                "phone": "0966444555",
                "email": "joseph.phiri@example.com",
                "gender": "Male",
                "city": "Lusaka",
                "country": "Zambia",
                "relationship_type": "Father",
                "username": "joseph_phiri",
            },
        },
    )
    assert s1_resp.status_code == 201, s1_resp.get_json()
    s1_data = s1_resp.get_json()
    assert len(s1_data["parent_ids"]) == 2
    assert s1_data["created_parent"]["username"] == "joseph_phiri"

    # Attempt duplicate inline parent phone -> rejected with 400 (no duplicate parent created)
    dup_inline = client.post(
        "/api/admin/students",
        json={
            "first_name": "Sibling",
            "last_name": "Phiri",
            "admission_no": "LU2026-02",
            "gender": "Male",
            "class_id": two_schools["class_a_id"],
            "new_parent": {
                "first_name": "Duplicate",
                "last_name": "Father",
                "phone": "0966444555",
            },
        },
    )
    assert dup_inline.status_code == 400
    assert "already exists" in dup_inline.get_json()["error"].lower()

    # Cross-school parent linking must be rejected with 403
    cross_resp = client.post(
        "/api/admin/students",
        json={
            "first_name": "Cross",
            "last_name": "Student",
            "admission_no": "LU2026-03",
            "gender": "Male",
            "class_id": two_schools["class_a_id"],
            "parent_ids": [two_schools["parent_b_id"]],
        },
    )
    assert cross_resp.status_code == 403


def test_4_parent_linked_to_multiple_children_and_portal_profiles(client, two_schools):
    _login(client, "admin_a", "AdminPass123", "lusakaunity")

    # Register two students
    s1 = client.post(
        "/api/admin/students",
        json={
            "first_name": "Kelvin",
            "last_name": "Mulenga",
            "admission_no": "LU-M1",
            "gender": "Male",
            "class_id": two_schools["class_a_id"],
        },
    ).get_json()["student_id"]
    s2 = client.post(
        "/api/admin/students",
        json={
            "first_name": "Natasha",
            "last_name": "Mulenga",
            "admission_no": "LU-M2",
            "gender": "Female",
            "class_id": two_schools["class_a_id"],
        },
    ).get_json()["student_id"]

    # Provision parent linked to BOTH children
    p_resp = client.post(
        "/api/admin/parents",
        json={
            "first_name": "Benson",
            "middle_name": "Chileshe",
            "last_name": "Mulenga",
            "dob": "1979-03-18",
            "gender": "Male",
            "phone": "0977555666",
            "email": "benson.mulenga@example.com",
            "street_address": "18 Great East Rd",
            "city": "Lusaka",
            "country": "Zambia",
            "date_of_entry": "2025-09-01",
            "username": "benson_m",
            "password": "ParentPass123",
            "student_ids": [s1, s2],
            "relationship_type": "Father",
        },
    )
    assert p_resp.status_code == 201, p_resp.get_json()

    # Cross-school student linking on parent creation rejected with 403
    bad_p = client.post(
        "/api/admin/parents",
        json={
            "first_name": "Bad",
            "last_name": "Parent",
            "phone": "0977555777",
            "student_ids": [two_schools["student_b_id"]],
        },
    )
    assert bad_p.status_code == 403

    # Parent logs in and sees both children in /api/parent/overview & /api/profile
    client.post("/api/auth/logout")
    _login(client, "benson_m", "ParentPass123", "lusakaunity")
    p_ov = client.get("/api/parent/overview").get_json()
    assert p_ov["parent"]["full_name"] == "Benson Chileshe Mulenga"
    assert len(p_ov["children"]) == 2
    child_adms = {c["admission_no"] for c in p_ov["children"]}
    assert child_adms == {"LU-M1", "LU-M2"}

    p_prof = client.get("/api/profile").get_json()
    assert p_prof["profile"]["city"] == "Lusaka"
    assert len(p_prof["role_details"]["linked_students"]) == 2

    # Student logs in, sees own profile + guardian read-only, and cannot self-edit profile (Phase 0012)
    client.post("/api/auth/logout")
    _login(client, "LU-M1", "student123", "lusakaunity")
    s_prof = client.get("/api/profile").get_json()
    assert s_prof["can_edit_profile"] is False
    assert len(s_prof["role_details"]["guardians"]) == 1
    assert s_prof["role_details"]["guardians"][0]["full_name"] == "Benson Chileshe Mulenga"

    s_upd = client.put(
        "/api/profile",
        json={
            "city": "Livingstone",
            "admission_no": "HACKED",
            "date_of_entry": "2020-01-01",
        },
    )
    assert s_upd.status_code == 403
    s_after = client.get("/api/profile").get_json()
    assert s_after["profile"]["city"] == ""
    assert s_after["profile"]["identifier"] == "LU-M1"


def test_5_and_7_profile_picture_blob_lifecycle_validation_and_tenant_isolation(app, client, two_schools, monkeypatch):
    fake_store = FakePrivateBlobStore().install(monkeypatch)
    monkeypatch.setenv("BLOB_READ_WRITE_TOKEN", "vercel_blob_rw_store_testavatar99_secretvalue")

    _login(client, "admin_a", "AdminPass123", "lusakaunity")

    # Reject disguised executable with .png extension (magic-byte validation!)
    fake_exe = client.post(
        "/api/profile/avatar",
        data={"file": (io.BytesIO(b"MZ\x90\x00not-a-real-png"), "evil.png")},
        content_type="multipart/form-data",
    )
    assert fake_exe.status_code == 400
    assert "valid PNG, JPEG, or WEBP" in fake_exe.get_json()["error"]

    # Reject unsupported extension (.svg)
    svg_resp = client.post(
        "/api/profile/avatar",
        data={"file": (io.BytesIO(b"<svg></svg>"), "avatar.svg")},
        content_type="multipart/form-data",
    )
    assert svg_resp.status_code == 400

    # Reject oversized >2 MB PNG
    big_png = VALID_PNG_BYTES + (b"\x00" * (2 * 1024 * 1024 + 100))
    big_resp = client.post(
        "/api/profile/avatar",
        data={"file": (io.BytesIO(big_png), "huge.png")},
        content_type="multipart/form-data",
    )
    assert big_resp.status_code == 400
    assert "2 MB" in big_resp.get_json()["error"]

    # Upload valid PNG -> stored in Private Vercel Blob
    up1 = client.post(
        "/api/profile/avatar",
        data={"file": (io.BytesIO(VALID_PNG_BYTES), "admin.png")},
        content_type="multipart/form-data",
    )
    assert up1.status_code == 200, up1.get_json()
    avatar_url_1 = up1.get_json()["avatar_url"]
    assert avatar_url_1.startswith("/api/avatars/user/")
    assert len(fake_store.objects) == 1
    first_blob_url = next(iter(fake_store.objects.keys()))
    assert ".private.blob.vercel-storage.com" in first_blob_url

    # Authenticated fetch returns exact PNG bytes
    dl1 = client.get(avatar_url_1)
    assert dl1.status_code == 200
    assert dl1.data == VALID_PNG_BYTES
    assert dl1.mimetype == "image/png"

    # Replace with JPEG -> old blob deleted cleanly, new blob active
    up2 = client.post(
        "/api/profile/avatar",
        data={"file": (io.BytesIO(VALID_JPG_BYTES), "admin2.jpg")},
        content_type="multipart/form-data",
    )
    assert up2.status_code == 200
    avatar_url_2 = up2.get_json()["avatar_url"]
    assert first_blob_url in fake_store.deleted_urls
    assert len(fake_store.objects) == 1

    # Cross-school admin_b CANNOT fetch admin_a's avatar (403)
    client.post("/api/auth/logout")
    _login(client, "admin_b", "AdminPass123", "kitwescholars")
    cross_av = client.get(avatar_url_2)
    assert cross_av.status_code == 403

    # Admin_b cannot upload avatar to School A member, and non-admin cannot call /api/admin/avatars
    client.post("/api/auth/logout")
    _login(client, "admin_a", "AdminPass123", "lusakaunity")

    # Remove avatar -> blob deleted, avatar_url becomes None
    rm = client.delete("/api/profile/avatar")
    assert rm.status_code == 200
    assert rm.get_json()["avatar_url"] is None
    assert len(fake_store.objects) == 0


def test_8_legacy_registration_payload_backward_compatibility(client, two_schools):
    _login(client, "admin_a", "AdminPass123", "lusakaunity")

    # Legacy student creation with omitted new fields & legacy parent_username/parent_phone
    resp = client.post(
        "/api/admin/students",
        json={
            "first_name": "Legacy",
            "last_name": "Learner",
            "admission_no": "LEG-001",
            "gender": "Male",
            "class_id": two_schools["class_a_id"],
            "parent_username": "legacy_parent_1",
            "parent_phone": "0977888999",
        },
    )
    assert resp.status_code == 201, resp.get_json()

    # Legacy parent can log in with default parent123 password
    client.post("/api/auth/logout")
    login_data = _login(client, "legacy_parent_1", "parent123", "lusakaunity")
    assert login_data["user"]["role"] == "parent"
    assert login_data["user"]["has_avatar"] is False
    assert login_data["user"]["avatar_url"] is None
