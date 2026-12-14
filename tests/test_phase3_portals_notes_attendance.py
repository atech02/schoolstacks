"""
tests/test_phase3_portals_notes_attendance.py — End-to-end verification of Phase 3:
1. Student Portal authentication, admission_no login, overview, timetable, attendance, and isolation.
2. Permanent single daily attendance submission enforcement (AttendanceSession unique constraint + 409).
3. Classroom Notes CRUD, file upload/download authorization, teacher ownership, student & parent visibility.
4. Teacher content ownership isolation (Assignments & Materials) vs Student/Parent class-based visibility.
5. Parent multi-child overview isolation & enriched profile/subscription endpoint role protection.
"""
import io
import datetime
import pytest
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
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
    AcademicYear,
    Term,
    Attendance,
    AttendanceSession,
    Assignment,
    Material,
    ClassroomNote,
)


@pytest.fixture
def phase3_env(tmp_path):
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "WTF_CSRF_ENABLED": False,
        "SECRET_KEY": "phase3-test-secret",
        "UPLOAD_FOLDER": str(tmp_path / "materials"),
        "ASSIGNMENT_UPLOAD": str(tmp_path / "assignments"),
        "CLASSROOM_NOTES_UPLOAD": str(tmp_path / "classroom_notes"),
    })

    with app.app_context():
        db.create_all()

        # School A
        school_a = School(
            name="Alpha Academy",
            subdomain="alpha",
            email="admin@alpha.edu",
            is_active=True,
            plan="starter",
            subscription_ends_at=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30),
        )
        school_b = School(name="Beta College", subdomain="beta", email="admin@beta.edu", is_active=True, plan="free")
        db.session.add_all([school_a, school_b])
        db.session.flush()

        ay_a = AcademicYear(school_id=school_a.id, year="2026")
        db.session.add(ay_a)
        db.session.flush()
        term_a = Term(
            school_id=school_a.id,
            name="Term 1 2026",
            start_date=datetime.date(2026, 1, 10),
            end_date=datetime.date(2026, 4, 15),
            is_active=True,
            academic_year_id=ay_a.id,
        )
        db.session.add(term_a)
        db.session.flush()

        # Classes & Subjects in School A
        c8a = SchoolClass(school_id=school_a.id, name="Grade 8A", grade_level="Grade 8", capacity=40)
        c9a = SchoolClass(school_id=school_a.id, name="Grade 9A", grade_level="Grade 9", capacity=40)
        c_b1 = SchoolClass(school_id=school_b.id, name="Beta Class 1", grade_level="Grade 8", capacity=40)
        db.session.add_all([c8a, c9a, c_b1])
        db.session.flush()

        subj_math = Subject(school_id=school_a.id, name="Mathematics", code="MATH")
        subj_eng = Subject(school_id=school_a.id, name="English", code="ENG")
        subj_b = Subject(school_id=school_b.id, name="Science", code="SCI")
        db.session.add_all([subj_math, subj_eng, subj_b])
        db.session.flush()

        # Admin A
        admin_a = User(
            school_id=school_a.id,
            username="admin_a",
            email="admin@alpha.edu",
            password_hash=generate_password_hash("Admin123!"),
            role="admin",
            is_verified=True,
        )
        # Teacher A (Class Teacher of 8A, teaches Math in 8A)
        t_a_user = User(
            school_id=school_a.id,
            username="teacher_a",
            email="ta@alpha.edu",
            password_hash=generate_password_hash("Teacher123!"),
            role="teacher",
            is_verified=True,
        )
        # Teacher B (Subject teacher of English in 8A AND class teacher of 9A)
        t_b_user = User(
            school_id=school_a.id,
            username="teacher_b",
            email="tb@alpha.edu",
            password_hash=generate_password_hash("Teacher123!"),
            role="teacher",
            is_verified=True,
        )
        # School B Teacher
        t_other_user = User(
            school_id=school_b.id,
            username="teacher_beta",
            email="t@beta.edu",
            password_hash=generate_password_hash("Teacher123!"),
            role="teacher",
            is_verified=True,
        )
        db.session.add_all([admin_a, t_a_user, t_b_user, t_other_user])
        db.session.flush()

        t_a = Teacher(school_id=school_a.id, user_id=t_a_user.id, staff_no="STF-A1", first_name="Alice", last_name="Mwansa", is_active=True)
        t_b = Teacher(school_id=school_a.id, user_id=t_b_user.id, staff_no="STF-B1", first_name="Brian", last_name="Phiri", is_active=True)
        t_other = Teacher(school_id=school_b.id, user_id=t_other_user.id, staff_no="STF-BETA", first_name="Carl", last_name="Banda", is_active=True)
        db.session.add_all([t_a, t_b, t_other])
        db.session.flush()

        c8a.class_teacher_id = t_a.id
        c9a.class_teacher_id = t_b.id
        c_b1.class_teacher_id = t_other.id

        db.session.add_all([
            TeacherAssignment(school_id=school_a.id, teacher_id=t_a.id, class_id=c8a.id, subject_id=subj_math.id),
            TeacherAssignment(school_id=school_a.id, teacher_id=t_b.id, class_id=c8a.id, subject_id=subj_eng.id),
            TeacherAssignment(school_id=school_a.id, teacher_id=t_b.id, class_id=c9a.id, subject_id=subj_eng.id),
            TeacherAssignment(school_id=school_b.id, teacher_id=t_other.id, class_id=c_b1.id, subject_id=subj_b.id),
        ])

        # Students in School A (8A and 9A) and School B
        stu_8a = Student(school_id=school_a.id, class_id=c8a.id, admission_no="ADM-8A-01", first_name="Chanda", last_name="Mulenga", gender="Female", status="active")
        stu_9a = Student(school_id=school_a.id, class_id=c9a.id, admission_no="ADM-9A-01", first_name="David", last_name="Mulenga", gender="Male", status="active")
        stu_b = Student(school_id=school_b.id, class_id=c_b1.id, admission_no="BETA-001", first_name="Eva", last_name="Zulu", gender="Female", status="active")
        db.session.add_all([stu_8a, stu_9a, stu_b])
        db.session.flush()

        stu_8a_user = User(school_id=school_a.id, username="ADM-8A-01", role="student", student_id=stu_8a.id, password_hash=generate_password_hash("student123"), is_verified=True)
        stu_9a_user = User(school_id=school_a.id, username="ADM-9A-01", role="student", student_id=stu_9a.id, password_hash=generate_password_hash("student123"), is_verified=True)
        stu_b_user = User(school_id=school_b.id, username="BETA-001", role="student", student_id=stu_b.id, password_hash=generate_password_hash("student123"), is_verified=True)
        db.session.add_all([stu_8a_user, stu_9a_user, stu_b_user])
        db.session.flush()
        stu_8a.user_id = stu_8a_user.id
        stu_9a.user_id = stu_9a_user.id
        stu_b.user_id = stu_b_user.id

        # Multi-child Parent in School A (linked to stu_8a AND stu_9a)
        parent_user = User(school_id=school_a.id, username="parent_mulenga", role="parent", password_hash=generate_password_hash("parent123"), is_verified=True)
        db.session.add(parent_user)
        db.session.flush()
        parent_rec = Parent(school_id=school_a.id, user_id=parent_user.id, first_name="Grace", last_name="Mulenga", phone="0977123456")
        db.session.add(parent_rec)
        db.session.flush()
        db.session.add_all([
            ParentStudent(school_id=school_a.id, parent_id=parent_rec.id, student_id=stu_8a.id),
            ParentStudent(school_id=school_a.id, parent_id=parent_rec.id, student_id=stu_9a.id),
        ])

        db.session.commit()

        yield {
            "app": app,
            "client": app.test_client(),
            "school_a_id": school_a.id,
            "school_b_id": school_b.id,
            "c8a_id": c8a.id,
            "c9a_id": c9a.id,
            "c_b1_id": c_b1.id,
            "subj_math_id": subj_math.id,
            "subj_eng_id": subj_eng.id,
            "subj_b_id": subj_b.id,
            "stu_8a_id": stu_8a.id,
            "stu_9a_id": stu_9a.id,
            "t_a_id": t_a.id,
            "t_b_id": t_b.id,
        }


def _login(client, username, password, subdomain=None):
    payload = {"username": username, "password": password}
    if subdomain:
        payload["school_subdomain"] = subdomain
    return client.post("/api/auth/login", json=payload)


# ── PHASE 1: STUDENT PORTAL ACCESS & ISOLATION ───────────────────────

def test_student_portal_login_and_overview(phase3_env):
    c = phase3_env["client"]
    # Case-insensitive admission_no login
    r = _login(c, "adm-8a-01", "student123", "alpha")
    assert r.status_code == 200
    assert r.get_json()["user"]["role"] == "student"

    # Enriched profile via /api/bootstrap
    boot = c.get("/api/bootstrap").get_json()
    assert boot["authenticated"] is True
    assert boot["user"]["full_name"] == "Chanda Mulenga"
    assert boot["user"]["identifier"] == "ADM-8A-01"
    assert boot["user"]["school_name"] == "Alpha Academy"

    # Overview returns complete student data including attendance object & classroom_notes list
    ov = c.get("/api/student/overview")
    assert ov.status_code == 200
    data = ov.get_json()
    assert data["student"]["admission_no"] == "ADM-8A-01"
    assert data["student"]["class_name"] == "Grade 8A"
    assert isinstance(data["attendance"], dict)
    assert isinstance(data["attendance"]["records"], list)
    assert isinstance(data["classroom_notes"], list)
    assert data["active_term"]["name"] == "Term 1 2026"

    # Timetable & Attendance endpoints succeed
    assert c.get("/api/student/timetable").status_code == 200
    assert c.get("/api/student/attendance").status_code == 200

    # Student cannot access admin or billing subscription endpoints
    assert c.get("/api/billing/plans").status_code == 403
    assert c.get("/api/admin/overview").status_code == 403


# ── PHASE 2: PERMANENT SINGLE DAILY ATTENDANCE SUBMISSION ────────────

def test_daily_attendance_permanent_single_submission_and_db_lock(phase3_env):
    c = phase3_env["client"]
    app = phase3_env["app"]
    c8a_id = phase3_env["c8a_id"]
    c9a_id = phase3_env["c9a_id"]
    stu_8a_id = phase3_env["stu_8a_id"]
    today = datetime.date.today().isoformat()

    # Login as Teacher A (designated class teacher of 8A)
    assert _login(c, "teacher_a", "Teacher123!", "alpha").status_code == 200

    # 1. First submission succeeds
    r1 = c.post(f"/api/teacher/attendance/{c8a_id}", json={
        "date": today,
        "records": {str(stu_8a_id): "Present"},
        "allow_edit": False,
    })
    assert r1.status_code == 200
    assert r1.get_json()["already_recorded"] is True

    # 2. Second submission without allow_edit is strictly blocked with HTTP 409
    r2 = c.post(f"/api/teacher/attendance/{c8a_id}", json={
        "date": today,
        "records": {str(stu_8a_id): "Absent"},
        "allow_edit": False,
    })
    assert r2.status_code == 409
    body2 = r2.get_json()
    assert body2["code"] == "ATTENDANCE_ALREADY_SAVED"
    assert body2["data"]["already_saved"] is True

    # Verify original record was NOT overwritten and no duplicate rows exist
    with app.app_context():
        rows = Attendance.query.filter_by(class_id=c8a_id, date=datetime.date.today()).all()
        assert len(rows) == 1
        assert rows[0].status == "Present"
        sessions = AttendanceSession.query.filter_by(class_id=c8a_id, date=datetime.date.today()).all()
        assert len(sessions) == 1

        # Verify DB-level UniqueConstraint prevents concurrent duplicate AttendanceSession
        dup_session = AttendanceSession(
            school_id=phase3_env["school_a_id"],
            class_id=c8a_id,
            date=datetime.date.today(),
        )
        db.session.add(dup_session)
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()

    # 3. Reopening same date recognises existing register
    get_res = c.get(f"/api/teacher/attendance/{c8a_id}?date={today}")
    assert get_res.status_code == 200
    assert get_res.get_json()["already_recorded"] is True

    # 4. Unauthorised Teacher B cannot submit or edit 8A's daily attendance
    assert _login(c, "teacher_b", "Teacher123!", "alpha").status_code == 200
    r_unauth = c.post(f"/api/teacher/attendance/{c8a_id}", json={
        "date": today,
        "records": {str(stu_8a_id): "Absent"},
        "allow_edit": True,
    })
    assert r_unauth.status_code == 403

    # 5. Different class (9A) on the same date succeeds for Teacher B
    r_other_class = c.post(f"/api/teacher/attendance/{c9a_id}", json={
        "date": today,
        "records": {str(phase3_env["stu_9a_id"]): "Present"},
        "allow_edit": False,
    })
    assert r_other_class.status_code == 200

    # 6. Authorised correction by Admin succeeds in-place without duplicates
    assert _login(c, "admin_a", "Admin123!", "alpha").status_code == 200
    r_corr = c.post(f"/api/teacher/attendance/{c8a_id}", json={
        "date": today,
        "records": {str(stu_8a_id): "Late"},
        "allow_edit": True,
    })
    assert r_corr.status_code == 200
    with app.app_context():
        rows = Attendance.query.filter_by(class_id=c8a_id, date=datetime.date.today()).all()
        assert len(rows) == 1
        assert rows[0].status == "Late"


# ── PHASE 3 & 4: CLASSROOM NOTES & TEACHER CONTENT OWNERSHIP ─────────

def test_classroom_notes_and_teacher_content_ownership(phase3_env):
    c = phase3_env["client"]
    c8a_id = phase3_env["c8a_id"]
    subj_math_id = phase3_env["subj_math_id"]
    subj_eng_id = phase3_env["subj_eng_id"]

    # Teacher A creates Assignment, Study Material, and Classroom Note for Grade 8A
    assert _login(c, "teacher_a", "Teacher123!", "alpha").status_code == 200

    r_assign_a = c.post("/api/teacher/assignments", json={
        "title": "Math Homework 1",
        "description": "Solve algebra problems 1-10",
        "class_id": c8a_id,
        "subject_id": subj_math_id,
        "due_date": "2026-12-20",
    })
    assert r_assign_a.status_code == 201
    assign_a_id = r_assign_a.get_json()["id"]

    r_mat_a = c.post("/api/teacher/materials", data={
        "title": "Math Formula Sheet",
        "description": "All key formulas",
        "class_id": str(c8a_id),
        "subject_id": str(subj_math_id),
        "file": (io.BytesIO(b"%PDF-1.4 math formulas"), "formulas.pdf"),
    }, content_type="multipart/form-data")
    assert r_mat_a.status_code == 201
    mat_a_id = r_mat_a.get_json()["id"]

    r_note_a = c.post("/api/teacher/notes", data={
        "title": "Quadratic Equations Board Notes",
        "description": "Step-by-step factoring examples",
        "topic": "Chapter 4: Quadratics",
        "class_id": str(c8a_id),
        "subject_id": str(subj_math_id),
        "is_published": "true",
        "file": (io.BytesIO(b"PPTX slide content"), "quadratics.pptx"),
    }, content_type="multipart/form-data")
    assert r_note_a.status_code == 201
    note_a_id = r_note_a.get_json()["id"]

    # Teacher A can edit & download their own note
    assert c.put(f"/api/teacher/notes/{note_a_id}", json={"description": "Updated factoring examples"}).status_code == 200
    assert c.get(f"/api/notes/{note_a_id}/download").status_code == 200

    # Teacher B (ALSO teaches Grade 8A!) logs in:
    # MUST NOT see Teacher A's assignment, material, or classroom note in their teacher portal!
    assert _login(c, "teacher_b", "Teacher123!", "alpha").status_code == 200
    ov_b = c.get("/api/teacher/overview").get_json()
    assert all(a["id"] != assign_a_id for a in ov_b["assignments"])
    assert all(m["id"] != mat_a_id for m in ov_b["materials"])
    assert all(n["id"] != note_a_id for n in ov_b["classroom_notes"])

    # Teacher B gets 403 trying to edit/archive/delete/download Teacher A's content
    assert c.put(f"/api/teacher/notes/{note_a_id}", json={"title": "Hijacked"}).status_code == 403
    assert c.post(f"/api/teacher/notes/{note_a_id}/archive", json={"is_archived": True}).status_code == 403
    assert c.delete(f"/api/teacher/notes/{note_a_id}").status_code == 403
    assert c.post(f"/api/materials/{mat_a_id}/archive", json={"is_archived": True}).status_code == 403
    assert c.delete(f"/api/materials/{mat_a_id}").status_code == 403
    assert c.delete(f"/api/teacher/assignments/{assign_a_id}").status_code == 403

    # Teacher B creates their own English note for Grade 8A
    r_note_b = c.post("/api/teacher/notes", data={
        "title": "Essay Writing Guide",
        "description": "Structuring argumentative essays",
        "class_id": str(c8a_id),
        "subject_id": str(subj_eng_id),
        "is_published": "true",
    }, content_type="multipart/form-data")
    assert r_note_b.status_code == 201
    note_b_id = r_note_b.get_json()["id"]

    # Student in Grade 8A sees BOTH Teacher A's and Teacher B's published notes + assignment + material
    assert _login(c, "ADM-8A-01", "student123", "alpha").status_code == 200
    stu_ov = c.get("/api/student/overview").get_json()
    note_ids = {n["id"] for n in stu_ov["classroom_notes"]}
    assert note_a_id in note_ids
    assert note_b_id in note_ids
    assert stu_ov["assignments"][0]["teacher_name"] == "Alice Mwansa"
    assert stu_ov["materials"][0]["teacher_name"] == "Alice Mwansa"
    assert c.get(f"/api/notes/{note_a_id}/download").status_code == 200

    # Student in Grade 9A MUST NOT see Grade 8A's notes or download them
    assert _login(c, "ADM-9A-01", "student123", "alpha").status_code == 200
    stu9_ov = c.get("/api/student/overview").get_json()
    assert len(stu9_ov["classroom_notes"]) == 0
    assert c.get(f"/api/notes/{note_a_id}/download").status_code == 403

    # Student in School B MUST NOT access School A's note
    assert _login(c, "BETA-001", "student123", "beta").status_code == 200
    assert c.get(f"/api/notes/{note_a_id}/download").status_code == 404


# ── PHASE 5 & 7: PARENT MULTI-CHILD & SUBSCRIPTION PROTECTION ────────

def test_parent_multi_child_isolation_and_subscription_guards(phase3_env):
    c = phase3_env["client"]
    c8a_id = phase3_env["c8a_id"]
    subj_math_id = phase3_env["subj_math_id"]

    # Teacher A uploads a note for Grade 8A only
    assert _login(c, "teacher_a", "Teacher123!", "alpha").status_code == 200
    r_note = c.post("/api/teacher/notes", data={
        "title": "Grade 8A Science Notes",
        "description": "Ecosystems",
        "class_id": str(c8a_id),
        "subject_id": str(subj_math_id),
        "is_published": "true",
        "file": (io.BytesIO(b"PDF data"), "eco.pdf"),
    }, content_type="multipart/form-data")
    assert r_note.status_code == 201
    note_id = r_note.get_json()["id"]

    # Teacher cannot access /api/billing/plans
    assert c.get("/api/billing/plans").status_code == 403

    # Parent logs in: has 2 linked children (Chanda in 8A, David in 9A)
    assert _login(c, "parent_mulenga", "parent123", "alpha").status_code == 200
    # Parent cannot access /api/billing/plans
    assert c.get("/api/billing/plans").status_code == 403

    p_ov = c.get("/api/parent/overview").get_json()
    assert len(p_ov["children"]) == 2
    child_8a = next(ch for ch in p_ov["children"] if ch["class_name"] == "Grade 8A")
    child_9a = next(ch for ch in p_ov["children"] if ch["class_name"] == "Grade 9A")
    assert len(child_8a["classroom_notes"]) == 1
    assert len(child_9a["classroom_notes"]) == 0
    assert c.get(f"/api/notes/{note_id}/download").status_code == 200

    # Admin CAN access /api/billing/plans
    assert _login(c, "admin_a", "Admin123!", "alpha").status_code == 200
    assert c.get("/api/billing/plans").status_code == 200
