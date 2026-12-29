"""
Phase 0015 — Stage 2 (WP7): Teacher Attendance Date Restriction Tests.

Verifies:
1. Teacher can mark attendance for the current school date.
2. Teacher cannot mark attendance for yesterday (403 PAST_ATTENDANCE_DATE_FORBIDDEN).
3. Teacher cannot mark attendance for tomorrow (400 FUTURE_ATTENDANCE_DATE_FORBIDDEN).
4. allow_edit=True does not bypass teacher date restrictions.
5. Subject attendance rejects past and future dates.
6. Legacy /teacher/attendance/<class_id> rejects past and future dates.
7. Teacher cannot mark attendance for an unassigned class or subject.
8. School timezone resolution including UTC/CAT date-boundary behavior.
9. Administrator correction permissions remain intact.
10. Existing historical attendance records are preserved untouched.
"""
import datetime
from types import SimpleNamespace
import pytest

from app import create_app
from extensions import db
from models import (
    School,
    User,
    Teacher,
    Student,
    SchoolClass,
    Subject,
    TeacherAssignment,
    ClassTeacherAllocation,
    Attendance,
    SubjectAttendance,
    utc_now,
)
from utils import get_school_today, resolve_school_timezone


@pytest.fixture
def wp7_env(tmp_path):
    db_file = tmp_path / "wp7_attendance.db"

    app = create_app({
        "TESTING": True,
        "SECRET_KEY": "wp7-test-secret",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
        "SQLALCHEMY_TRACK_MODIFICATIONS": False,
        "WTF_CSRF_ENABLED": False,
        "RATELIMIT_ENABLED": False,
        "DEFAULT_SCHOOL_TIMEZONE": "Africa/Lusaka",
    })
    with app.app_context():
        db.create_all()
        school = School(
            name="Lusaka High",
            subdomain="lusakahigh",
            email="admin@lusakahigh.edu.zm",
            plan="enterprise",
            is_active=True,
            subscription_ends_at=utc_now() + datetime.timedelta(days=365),
        )
        db.session.add(school)
        db.session.flush()

        admin_user = User(
            school_id=school.id,
            username="wp7admin",
            email="admin@lusakahigh.edu.zm",
            role="admin",
            is_verified=True,
        )
        admin_user.set_password("AdminPass123!")
        db.session.add(admin_user)

        t1_user = User(
            school_id=school.id,
            username="WP7T1",
            email="t1@lusakahigh.edu.zm",
            role="teacher",
            is_verified=True,
        )
        t1_user.set_password("Teacher123!")
        db.session.add(t1_user)

        t2_user = User(
            school_id=school.id,
            username="WP7T2",
            email="t2@lusakahigh.edu.zm",
            role="teacher",
            is_verified=True,
        )
        t2_user.set_password("Teacher123!")
        db.session.add(t2_user)
        db.session.flush()

        t1 = Teacher(
            school_id=school.id,
            user_id=t1_user.id,
            first_name="Mwansa",
            last_name="Phiri",
            staff_no="STF-WP7-1",
            is_active=True,
        )
        t2 = Teacher(
            school_id=school.id,
            user_id=t2_user.id,
            first_name="Chipo",
            last_name="Banda",
            staff_no="STF-WP7-2",
            is_active=True,
        )
        db.session.add_all([t1, t2])
        db.session.flush()

        cls_a = SchoolClass(
            school_id=school.id,
            name="Grade 10A",
            capacity=40,
            class_teacher_id=t1.id,
            is_active=True,
        )
        cls_b = SchoolClass(
            school_id=school.id,
            name="Grade 10B",
            capacity=40,
            class_teacher_id=t2.id,
            is_active=True,
        )
        db.session.add_all([cls_a, cls_b])
        db.session.flush()

        db.session.add_all([
            ClassTeacherAllocation(
                school_id=school.id,
                class_id=cls_a.id,
                teacher_id=t1.id,
                academic_year="2026",
                status="active",
            ),
            ClassTeacherAllocation(
                school_id=school.id,
                class_id=cls_b.id,
                teacher_id=t2.id,
                academic_year="2026",
                status="active",
            ),
        ])

        subj_math = Subject(school_id=school.id, name="Mathematics", code="MTH10")
        subj_bio = Subject(school_id=school.id, name="Biology", code="BIO10")
        db.session.add_all([subj_math, subj_bio])
        db.session.flush()

        # T1 teaches Math in 10A (NOT Biology in 10A, NOT anything in 10B)
        db.session.add(
            TeacherAssignment(
                school_id=school.id,
                teacher_id=t1.id,
                class_id=cls_a.id,
                subject_id=subj_math.id,
            )
        )

        stu_a = Student(
            school_id=school.id,
            admission_no="ADM-WP7-1",
            first_name="Kelvin",
            last_name="Lungu",
            class_id=cls_a.id,
            status="active",
        )
        stu_b = Student(
            school_id=school.id,
            admission_no="ADM-WP7-2",
            first_name="Mutale",
            last_name="Zulu",
            class_id=cls_b.id,
            status="active",
        )
        db.session.add_all([stu_a, stu_b])
        db.session.flush()

        # Seed a historical attendance record 3 days ago to verify preservation & read-only viewing
        school_today = get_school_today(school)
        hist_date = school_today - datetime.timedelta(days=3)
        db.session.add(
            Attendance(
                school_id=school.id,
                student_id=stu_a.id,
                class_id=cls_a.id,
                date=hist_date,
                status="Present",
                remarks="Historical record",
                recorded_by_id=t1_user.id,
            )
        )
        db.session.commit()

        ids = {
            "school_id": school.id,
            "class_a_id": cls_a.id,
            "class_b_id": cls_b.id,
            "subj_math_id": subj_math.id,
            "subj_bio_id": subj_bio.id,
            "stu_a_id": stu_a.id,
            "stu_b_id": stu_b.id,
            "hist_date": hist_date,
        }

    with app.test_client() as client:
        yield app, client, ids


def _login(client, username, password):
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": password, "subdomain": "lusakahigh"},
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)


def test_1_2_3_4_10_teacher_daily_attendance_today_past_future_and_allow_edit(wp7_env):
    app, client, ids = wp7_env
    _login(client, "WP7T1", "Teacher123!")

    with app.app_context():
        school_today = get_school_today()
    yesterday = school_today - datetime.timedelta(days=1)
    tomorrow = school_today + datetime.timedelta(days=1)
    hist_date = ids["hist_date"]

    # Overview exposes school_today
    ov = client.get("/api/teacher/overview")
    assert ov.status_code == 200
    assert ov.get_json()["school_today"] == school_today.isoformat()

    # GET for today returns school_today and can_mark_date=True
    get_today = client.get(f"/api/teacher/attendance/{ids['class_a_id']}?date={school_today.isoformat()}")
    assert get_today.status_code == 200
    gt_json = get_today.get_json()
    assert gt_json["school_today"] == school_today.isoformat()
    assert gt_json["can_mark_date"] is True

    # GET for historical date remains viewable read-only (can_mark_date=False)
    get_hist = client.get(f"/api/teacher/attendance/{ids['class_a_id']}?date={hist_date.isoformat()}")
    assert get_hist.status_code == 200
    gh_json = get_hist.get_json()
    assert gh_json["can_mark_date"] is False
    assert gh_json["already_recorded"] is True

    # 1. Teacher CAN mark attendance for today
    post_today = client.post(
        f"/api/teacher/attendance/{ids['class_a_id']}",
        json={"date": school_today.isoformat(), "records": {str(ids["stu_a_id"]): "Present"}},
    )
    assert post_today.status_code == 200

    # 2. Teacher CANNOT mark attendance for yesterday (403 PAST_ATTENDANCE_DATE_FORBIDDEN)
    post_yest = client.post(
        f"/api/teacher/attendance/{ids['class_a_id']}",
        json={"date": yesterday.isoformat(), "records": {str(ids["stu_a_id"]): "Absent"}},
    )
    assert post_yest.status_code == 403
    py_json = post_yest.get_json()
    assert py_json["code"] == "PAST_ATTENDANCE_DATE_FORBIDDEN"
    assert py_json["school_today"] == school_today.isoformat()

    # 3. Teacher CANNOT mark attendance for tomorrow (400 FUTURE_ATTENDANCE_DATE_FORBIDDEN)
    post_tom = client.post(
        f"/api/teacher/attendance/{ids['class_a_id']}",
        json={"date": tomorrow.isoformat(), "records": {str(ids["stu_a_id"]): "Present"}},
    )
    assert post_tom.status_code == 400
    pt_json = post_tom.get_json()
    assert pt_json["code"] == "FUTURE_ATTENDANCE_DATE_FORBIDDEN"
    assert pt_json["school_today"] == school_today.isoformat()

    # 4. allow_edit=True does NOT bypass past or future date restrictions
    post_hist_edit = client.post(
        f"/api/teacher/attendance/{ids['class_a_id']}",
        json={"date": hist_date.isoformat(), "allow_edit": True, "records": {str(ids["stu_a_id"]): "Absent"}},
    )
    assert post_hist_edit.status_code == 403
    assert post_hist_edit.get_json()["code"] == "PAST_ATTENDANCE_DATE_FORBIDDEN"

    post_tom_edit = client.post(
        f"/api/teacher/attendance/{ids['class_a_id']}",
        json={"date": tomorrow.isoformat(), "allow_edit": True, "records": {str(ids["stu_a_id"]): "Absent"}},
    )
    assert post_tom_edit.status_code == 400
    assert post_tom_edit.get_json()["code"] == "FUTURE_ATTENDANCE_DATE_FORBIDDEN"

    # 10. Existing historical attendance record remains untouched
    with app.app_context():
        hist_row = Attendance.query.filter_by(student_id=ids["stu_a_id"], date=hist_date).one()
        assert hist_row.status == "Present"
        assert hist_row.remarks == "Historical record"
        assert Attendance.query.filter_by(student_id=ids["stu_a_id"], date=yesterday).first() is None
        assert Attendance.query.filter_by(student_id=ids["stu_a_id"], date=tomorrow).first() is None


def test_5_subject_attendance_date_and_assignment_restrictions(wp7_env):
    app, client, ids = wp7_env
    _login(client, "WP7T1", "Teacher123!")

    with app.app_context():
        school_today = get_school_today()
    yesterday = school_today - datetime.timedelta(days=1)
    tomorrow = school_today + datetime.timedelta(days=1)

    # Today succeeds for assigned class+subject (10A + Math)
    ok = client.post(
        f"/api/teacher/subject-attendance/{ids['class_a_id']}/{ids['subj_math_id']}",
        json={"date": school_today.isoformat(), "records": {str(ids["stu_a_id"]): "Present"}},
    )
    assert ok.status_code == 200

    # GET exposes school_today and can_mark_date
    get_past = client.get(
        f"/api/teacher/subject-attendance/{ids['class_a_id']}/{ids['subj_math_id']}?date={yesterday.isoformat()}"
    )
    assert get_past.status_code == 200
    assert get_past.get_json()["can_mark_date"] is False

    # Past date rejected (403)
    past = client.post(
        f"/api/teacher/subject-attendance/{ids['class_a_id']}/{ids['subj_math_id']}",
        json={"date": yesterday.isoformat(), "records": {str(ids["stu_a_id"]): "Absent"}},
    )
    assert past.status_code == 403
    assert past.get_json()["code"] == "PAST_ATTENDANCE_DATE_FORBIDDEN"

    # Future date rejected (400)
    future = client.post(
        f"/api/teacher/subject-attendance/{ids['class_a_id']}/{ids['subj_math_id']}",
        json={"date": tomorrow.isoformat(), "records": {str(ids["stu_a_id"]): "Present"}},
    )
    assert future.status_code == 400
    assert future.get_json()["code"] == "FUTURE_ATTENDANCE_DATE_FORBIDDEN"

    # Unassigned subject (Biology in 10A) rejected (403)
    unassigned_subj = client.post(
        f"/api/teacher/subject-attendance/{ids['class_a_id']}/{ids['subj_bio_id']}",
        json={"date": school_today.isoformat(), "records": {str(ids["stu_a_id"]): "Present"}},
    )
    assert unassigned_subj.status_code == 403

    # Unassigned class (10B + Math) rejected (403)
    unassigned_cls = client.post(
        f"/api/teacher/subject-attendance/{ids['class_b_id']}/{ids['subj_math_id']}",
        json={"date": school_today.isoformat(), "records": {str(ids["stu_b_id"]): "Present"}},
    )
    assert unassigned_cls.status_code == 403

    with app.app_context():
        assert SubjectAttendance.query.filter_by(date=yesterday).count() == 0
        assert SubjectAttendance.query.filter_by(date=tomorrow).count() == 0


def test_6_7_legacy_teacher_attendance_route_restrictions(wp7_env):
    app, client, ids = wp7_env
    _login(client, "WP7T1", "Teacher123!")

    with app.app_context():
        school_today = get_school_today()
    yesterday = school_today - datetime.timedelta(days=1)
    tomorrow = school_today + datetime.timedelta(days=1)

    # Past date rejected on legacy route (403)
    r_past = client.post(
        f"/teacher/attendance/{ids['class_a_id']}",
        data={"date": yesterday.isoformat(), f"status_{ids['stu_a_id']}": "Absent"},
    )
    assert r_past.status_code == 403

    # Future date rejected on legacy route (400)
    r_future = client.post(
        f"/teacher/attendance/{ids['class_a_id']}",
        data={"date": tomorrow.isoformat(), f"status_{ids['stu_a_id']}": "Present"},
    )
    assert r_future.status_code == 400

    # Unassigned class 10B rejected on legacy route (403)
    r_unassigned = client.post(
        f"/teacher/attendance/{ids['class_b_id']}",
        data={"date": school_today.isoformat(), f"status_{ids['stu_b_id']}": "Present"},
    )
    assert r_unassigned.status_code == 403

    # Today succeeds on assigned class 10A
    r_ok = client.post(
        f"/teacher/attendance/{ids['class_a_id']}",
        data={"date": school_today.isoformat(), f"status_{ids['stu_a_id']}": "Present"},
    )
    assert r_ok.status_code == 302

    with app.app_context():
        assert Attendance.query.filter_by(student_id=ids["stu_a_id"], date=yesterday).first() is None
        assert Attendance.query.filter_by(student_id=ids["stu_a_id"], date=tomorrow).first() is None
        assert Attendance.query.filter_by(student_id=ids["stu_a_id"], date=school_today).first() is not None


def test_8_school_timezone_utc_cat_boundary_and_fallback(wp7_env):
    app, client, ids = wp7_env

    # At 2026-08-15 22:30:00 UTC:
    #   UTC date is 2026-08-15
    #   Africa/Lusaka (UTC+2) local time is 2026-08-16 00:30:00 -> date is 2026-08-16!
    boundary_utc = datetime.datetime(2026, 8, 15, 22, 30, 0, tzinfo=datetime.timezone.utc)

    with app.app_context():
        # Default fallback -> Africa/Lusaka
        assert get_school_today(now_utc=boundary_utc) == datetime.date(2026, 8, 16)

        # Invalid school.timezone falls back safely to DEFAULT_SCHOOL_TIMEZONE / Africa/Lusaka
        bad_school = SimpleNamespace(timezone="Invalid/Zone")
        assert str(resolve_school_timezone(bad_school)) == "Africa/Lusaka"
        assert get_school_today(school=bad_school, now_utc=boundary_utc) == datetime.date(2026, 8, 16)

        # Valid school.timezone takes highest priority (America/New_York is UTC-4 -> 2026-08-15 18:30)
        ny_school = SimpleNamespace(timezone="America/New_York")
        assert get_school_today(school=ny_school, now_utc=boundary_utc) == datetime.date(2026, 8, 15)

    # Also verify API respects monkeypatched school_today at boundary
    _login(client, "WP7T1", "Teacher123!")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("utils.get_school_today", lambda school=None, now_utc=None: datetime.date(2026, 8, 16))
        mp.setattr("blueprints.api.get_school_today", lambda school=None, now_utc=None: datetime.date(2026, 8, 16))

        # 2026-08-15 (UTC date, yesterday in Lusaka) is rejected as past!
        r_utc_date = client.post(
            f"/api/teacher/attendance/{ids['class_a_id']}",
            json={"date": "2026-08-15", "records": {str(ids["stu_a_id"]): "Present"}},
        )
        assert r_utc_date.status_code == 403
        assert r_utc_date.get_json()["code"] == "PAST_ATTENDANCE_DATE_FORBIDDEN"

        # 2026-08-16 (Lusaka date) is accepted!
        r_cat_date = client.post(
            f"/api/teacher/attendance/{ids['class_a_id']}",
            json={"date": "2026-08-16", "records": {str(ids["stu_a_id"]): "Present"}},
        )
        assert r_cat_date.status_code == 200


def test_9_admin_attendance_correction_permissions_preserved(wp7_env):
    app, client, ids = wp7_env
    _login(client, "wp7admin", "AdminPass123!")

    hist_date = ids["hist_date"]

    # Admin can correct historical attendance via /api/admin/attendance/correct
    r_correct = client.post(
        "/api/admin/attendance/correct",
        json={
            "student_id": ids["stu_a_id"],
            "class_id": ids["class_a_id"],
            "date": hist_date.isoformat(),
            "status": "Excused",
            "reason": "Verified medical note submitted to school office.",
        },
    )
    assert r_correct.status_code == 200

    # Admin can also post historical attendance via /api/teacher/attendance/<class_id>
    past_2 = hist_date - datetime.timedelta(days=1)
    r_admin_teacher_api = client.post(
        f"/api/teacher/attendance/{ids['class_a_id']}",
        json={"date": past_2.isoformat(), "records": {str(ids["stu_a_id"]): "Present"}},
    )
    assert r_admin_teacher_api.status_code == 200

    with app.app_context():
        corrected = Attendance.query.filter_by(student_id=ids["stu_a_id"], date=hist_date).one()
        assert corrected.status == "Excused"
