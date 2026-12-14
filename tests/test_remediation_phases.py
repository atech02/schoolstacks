"""
tests/test_remediation_phases.py — Unit tests verifying:
1. Global API error handler returning JSON (no raw HTML 500s).
2. Daily attendance duplicate prevention (HTTP 409 ATTENDANCE_ALREADY_SAVED).
3. Teacher deletion safety and clean foreign key handling.
4. Fee structure multi-scope creation (all, grade, selected, individual).
"""
import json
import datetime
import pytest
from app import create_app
from extensions import db
from models import (
    School,
    User,
    Teacher,
    SchoolClass,
    Term,
    AcademicYear,
    Attendance,
    FeeStructure,
    Timetable,
    utc_now,
)
from werkzeug.security import generate_password_hash


@pytest.fixture
def test_client():
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "WTF_CSRF_ENABLED": False,
        "SECRET_KEY": "test-secret-key",
    })

    with app.app_context():
        db.create_all()

        # Seed test school and users
        school = School(
            name="Remediation High School",
            subdomain="remediation-test",
            email="admin@remediation.edu",
            is_active=True,
            plan="free",
        )
        db.session.add(school)
        db.session.commit()

        # Seed admin
        admin_user = User(
            school_id=school.id,
            username="testadmin",
            email="admin@remediation.edu",
            password_hash=generate_password_hash("AdminPass123!"),
            role="admin",
            is_verified=True,
        )
        db.session.add(admin_user)

        # Seed academic year and term
        ay = AcademicYear(school_id=school.id, year="2026")
        db.session.add(ay)
        db.session.commit()

        term = Term(
            school_id=school.id,
            name="Term 1 2026",
            start_date=datetime.date(2026, 1, 10),
            end_date=datetime.date(2026, 4, 15),
            is_active=True,
            academic_year_id=ay.id,
        )
        db.session.add(term)
        db.session.commit()

        # Seed classes
        c1 = SchoolClass(school_id=school.id, name="Grade 8A", grade_level="Grade 8", capacity=40)
        c2 = SchoolClass(school_id=school.id, name="Grade 8B", grade_level="Grade 8", capacity=40)
        c3 = SchoolClass(school_id=school.id, name="Grade 9A", grade_level="Grade 9", capacity=40)
        db.session.add_all([c1, c2, c3])
        db.session.commit()

        # Seed student
        from models import Student
        stu = Student(
            school_id=school.id,
            class_id=c1.id,
            admission_no="STU-001",
            first_name="Test",
            last_name="Student",
            gender="Male",
        )
        db.session.add(stu)
        db.session.commit()

        # Seed clean teacher
        t_user = User(
            school_id=school.id,
            username="cleanteacher",
            email="clean@remediation.edu",
            password_hash=generate_password_hash("TeacherPass123!"),
            role="teacher",
            is_verified=True,
        )
        db.session.add(t_user)
        db.session.commit()

        t_clean = Teacher(
            school_id=school.id,
            user_id=t_user.id,
            staff_no="T-CLEAN-01",
            first_name="Jane",
            last_name="Clean",
            is_active=True,
        )
        db.session.add(t_clean)
        db.session.commit()

        client = app.test_client()
        yield client, app, school, admin_user, term, [c1, c2, c3], t_clean, stu


def login_as(client, username, password):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def test_api_error_handler_returns_json_on_404(test_client):
    client, app, school, admin_user, term, classes, teacher, stu = test_client
    resp = client.get("/api/non-existent-endpoint")
    assert resp.status_code == 404
    assert resp.is_json
    data = resp.get_json()
    assert data["success"] is False
    assert "code" in data


def test_fee_structure_all_classes_scope(test_client):
    client, app, school, admin_user, term, classes, teacher, stu = test_client
    login_as(client, "testadmin", "AdminPass123!")

    # Set fees for 'all' classes
    resp = client.post("/api/admin/fees", json={
        "scope": "all",
        "term_id": term.id,
        "amount": 3500.0,
        "name": "General Tuition",
        "category": "Tuition",
    })
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["success"] is True
    assert data["classes_affected"] == len(classes)

    # Verify FeeStructure records created
    with app.app_context():
        fees = FeeStructure.query.filter_by(school_id=school.id, term_id=term.id).all()
        assert len(fees) == len(classes)
        for f in fees:
            assert f.amount == 3500.0
            assert f.category == "Tuition"


def test_fee_structure_grade_scope(test_client):
    client, app, school, admin_user, term, classes, teacher, stu = test_client
    login_as(client, "testadmin", "AdminPass123!")

    # Set fees for 'Grade 8'
    resp = client.post("/api/admin/fees", json={
        "scope": "grade",
        "grade_level": "Grade 8",
        "term_id": term.id,
        "amount": 2800.0,
        "category": "Tuition",
    })
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["classes_affected"] == 2  # Grade 8A and 8B

    with app.app_context():
        g8_fees = FeeStructure.query.filter_by(school_id=school.id, term_id=term.id).join(SchoolClass).filter(SchoolClass.grade_level == "Grade 8").all()
        assert len(g8_fees) == 2
        for f in g8_fees:
            assert f.amount == 2800.0


def test_attendance_duplicate_prevention_409(test_client):
    client, app, school, admin_user, term, classes, teacher, stu = test_client
    login_as(client, "testadmin", "AdminPass123!")

    class_id = classes[0].id
    today = datetime.date.today().isoformat()

    # Seed an existing attendance record for today
    with app.app_context():
        att = Attendance(
            school_id=school.id,
            class_id=class_id,
            student_id=stu.id,
            date=datetime.date.today(),
            status="Present",
        )
        db.session.add(att)
        db.session.commit()

    # Attempt to post attendance without allow_edit=True
    resp = client.post(f"/api/teacher/attendance/{class_id}", json={
        "date": today,
        "records": {},
        "allow_edit": False,
    })
    assert resp.status_code == 409
    data = resp.get_json()
    assert data["code"] == "ATTENDANCE_ALREADY_SAVED"
    assert data["already_recorded"] is True


def test_teacher_deletion_clean_and_blocked(test_client):
    client, app, school, admin_user, term, classes, teacher, stu = test_client
    login_as(client, "testadmin", "AdminPass123!")

    # Blocked deletion test: create a timetable slot for the teacher
    with app.app_context():
        tt = Timetable(
            school_id=school.id,
            class_id=classes[0].id,
            teacher_id=teacher.id,
            term_id=term.id,
            day="Monday",
            start_time="08:00",
            end_time="09:00",
        )
        db.session.add(tt)
        db.session.commit()

    # Attempt deletion while blocked
    resp = client.delete(f"/api/admin/teachers/{teacher.id}")
    assert resp.status_code == 400
    data = resp.get_json()
    assert data["code"] == "TEACHER_HAS_DEPENDENCIES"
    assert data["dependencies"]["timetable"] == 1
    assert data["recommendation"] == "deactivate"

    # Remove the blocking record and test clean deletion
    with app.app_context():
        Timetable.query.filter_by(teacher_id=teacher.id).delete()
        db.session.commit()

    resp_clean = client.delete(f"/api/admin/teachers/{teacher.id}")
    assert resp_clean.status_code == 200
    assert resp_clean.get_json()["success"] is True

    # Verify teacher and user deleted without FK errors
    with app.app_context():
        assert db.session.get(Teacher, teacher.id) is None
        assert User.query.filter_by(username="cleanteacher").first() is None


def test_study_material_lifecycle_and_validation(test_client):
    import io
    client, app, school, admin_user, term, classes, teacher, stu = test_client
    login_as(client, "testadmin", "AdminPass123!")

    # 1. Invalid file type (.exe) -> 400
    bad_data = {
        "title": "Malicious Software",
        "description": "Not allowed",
        "class_id": str(classes[0].id),
        "subject_id": "1",
        "file": (io.BytesIO(b"fake executable"), "virus.exe"),
    }
    resp = client.post("/api/teacher/materials", data=bad_data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "not allowed" in resp.get_json()["error"]

    # 2. Oversized file (> 15 MB) -> 400
    huge_file = io.BytesIO(b"0" * (16 * 1024 * 1024))
    huge_data = {
        "title": "Huge Document",
        "description": "Too big",
        "class_id": str(classes[0].id),
        "subject_id": "1",
        "file": (huge_file, "large.pdf"),
    }
    resp_huge = client.post("/api/teacher/materials", data=huge_data, content_type="multipart/form-data")
    assert resp_huge.status_code in (400, 413)
    assert resp_huge.is_json

    # 3. Valid file upload -> 201
    from models import Subject, Material
    with app.app_context():
        sub = Subject(school_id=school.id, name="Mathematics", code="MATH101")
        db.session.add(sub)
        db.session.commit()
        sub_id = sub.id

    valid_data = {
        "title": "Algebra Lesson Notes",
        "description": "Week 1 notes",
        "class_id": str(classes[0].id),
        "subject_id": str(sub_id),
        "file": (io.BytesIO(b"Sample PDF content for study"), "notes.pdf"),
    }
    resp_valid = client.post("/api/teacher/materials", data=valid_data, content_type="multipart/form-data")
    assert resp_valid.status_code == 201
    mat_id = resp_valid.get_json()["id"]

    # 4. Archive and Restore
    resp_archive = client.post(f"/api/materials/{mat_id}/archive", json={"is_archived": True})
    assert resp_archive.status_code == 200
    assert resp_archive.get_json()["is_archived"] is True

    resp_restore = client.post(f"/api/materials/{mat_id}/archive", json={"is_archived": False})
    assert resp_restore.status_code == 200
    assert resp_restore.get_json()["is_archived"] is False

    # 5. Delete material
    resp_delete = client.delete(f"/api/materials/{mat_id}")
    assert resp_delete.status_code == 200
    with app.app_context():
        assert db.session.get(Material, mat_id) is None


def test_tenant_isolation_and_role_access(test_client):
    client, app, school, admin_user, term, classes, teacher, stu = test_client

    # Create a second school (Tenant B)
    with app.app_context():
        school_b = School(
            name="Tenant B Secondary School",
            subdomain="tenant-b",
            email="admin@tenantb.edu",
            is_active=True,
            plan="free",
        )
        db.session.add(school_b)
        db.session.commit()

        user_b = User(
            school_id=school_b.id,
            username="admin_b",
            email="admin@tenantb.edu",
            password_hash=generate_password_hash("PasswordB123!"),
            role="admin",
            is_verified=True,
        )
        db.session.add(user_b)
        db.session.commit()

        cls_b = SchoolClass(school_id=school_b.id, name="Grade 8X", capacity=30)
        db.session.add(cls_b)
        db.session.commit()
        cls_b_id = cls_b.id

    # Log in as admin of School A
    login_as(client, "testadmin", "AdminPass123!")

    # Attempt to access or modify Tenant B's class
    resp_tamper = client.post(f"/api/teacher/attendance/{cls_b_id}", json={
        "date": datetime.date.today().isoformat(),
        "records": {},
    })
    # Must be 403 or 404 (tenant boundary violation blocked)
    assert resp_tamper.status_code in (403, 404)

    # Log in as Student of School A
    with app.app_context():
        stu_user = User(
            school_id=school.id,
            username="teststudent",
            student_id=stu.id,
            email="stu@remediation.edu",
            password_hash=generate_password_hash("StudentPass123!"),
            role="student",
            is_verified=True,
        )
        db.session.add(stu_user)
        db.session.commit()

    login_as(client, "teststudent", "StudentPass123!")

    # Attempt to call Admin-only fees endpoint as a Student
    resp_unauth = client.post("/api/admin/fees", json={"scope": "all", "amount": 100})
    assert resp_unauth.status_code == 403

