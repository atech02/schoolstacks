"""
tests/test_phase0012_profiles_report_cards_grading_fees.py

Phase 0012 Automated Verification Suite:
  1. Profile permissions (read-only for Student, Teacher, Parent; full CRUD for same-school Admin; cross-school denied).
  2. Report card actions (Edit/Download/Print in Admin, Download/Print only in Student & Parent, strict ownership & printable layout).
  3. ECZ CBC (1–5) and ECZ GCE (1–9) grading scales (all exact boundaries, <0 / >100 rejection, configurable scale hierarchy, cross-API parity).
  4. Multiple fee categories & total school fees (Tuition, Accommodation, Sports, Activities, Examination, custom categories; duplicate prevention; category updates; multi-class/term isolation; partial payments & historical Payment immutability).
"""
import datetime
import io
from pathlib import Path

import pytest

from app import create_app
from extensions import db
from models import (
    AcademicYear,
    ActivityLog,
    Exam,
    FeeStructure,
    Parent,
    ParentStudent,
    Payment,
    ReportCardRemark,
    Result,
    School,
    SchoolClass,
    Student,
    Subject,
    Teacher,
    TeacherAssignment,
    Term,
    User,
)
from utils import (
    SCALE_ECZ_CBC,
    SCALE_ECZ_GCE,
    calculate_balance,
    calculate_grade,
    calculate_overall_performance,
    evaluate_grade,
    get_student_term_fee_summary,
    validate_exam_score,
)


VALID_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture
def p12_env(tmp_path):
    db_path = tmp_path / "phase0012.db"
    avatar_dir = tmp_path / "avatars"
    avatar_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SECRET_KEY": "test-secret-phase0012",
            "RATELIMIT_ENABLED": False,
            "IS_PRODUCTION": False,
            "AVATAR_UPLOAD": str(avatar_dir),
            "UPLOAD_FOLDER": str(avatar_dir),
        }
    )

    with app.app_context():
        today = datetime.date.today()
        active_until = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(days=30)

        sch_a = School(
            name="Kabulonga National Academy",
            subdomain="kabulongana",
            email="office@kna.zm",
            phone="0977000111",
            address="Plot 402 Kabulonga Road, Lusaka",
            logo_url="https://schoolstacks.vercel.app/images/logo.jpg",
            currency="ZMW",
            grading_scale=SCALE_ECZ_CBC,
            plan="growth",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        sch_b = School(
            name="Ndola Copperbelt High",
            subdomain="ndolacopper",
            email="office@nch.zm",
            currency="ZMW",
            grading_scale=SCALE_ECZ_GCE,
            plan="starter",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        ay_a = AcademicYear(school_id=sch_a.id, year="2026")
        db.session.add(ay_a)
        db.session.flush()

        cls_a1 = SchoolClass(school_id=sch_a.id, name="Form 1A", capacity=40, grade_level="Form 1", academic_year="2026")
        cls_a2 = SchoolClass(school_id=sch_a.id, name="Grade 12 GCE", capacity=35, grade_level="Grade 12", academic_year="2026")
        cls_b1 = SchoolClass(school_id=sch_b.id, name="Form 1B", capacity=40, grade_level="Form 1", academic_year="2026")
        db.session.add_all([cls_a1, cls_a2, cls_b1])
        db.session.flush()

        term_a1 = Term(
            school_id=sch_a.id,
            name="Term 1 2026",
            start_date=today - datetime.timedelta(days=15),
            end_date=today + datetime.timedelta(days=75),
            is_active=True,
            academic_year_id=ay_a.id,
        )
        term_a2 = Term(
            school_id=sch_a.id,
            name="Term 2 2026",
            start_date=today + datetime.timedelta(days=90),
            end_date=today + datetime.timedelta(days=180),
            is_active=False,
            academic_year_id=ay_a.id,
        )
        term_b1 = Term(
            school_id=sch_b.id,
            name="Term 1 2026",
            start_date=today - datetime.timedelta(days=15),
            end_date=today + datetime.timedelta(days=75),
            is_active=True,
        )
        db.session.add_all([term_a1, term_a2, term_b1])
        db.session.flush()

        subj_math = Subject(school_id=sch_a.id, name="Mathematics", code="MAT")
        subj_sci = Subject(school_id=sch_a.id, name="Integrated Science", code="SCI")
        subj_eng = Subject(school_id=sch_a.id, name="English Language", code="ENG")
        db.session.add_all([subj_math, subj_sci, subj_eng])
        db.session.flush()

        exam_a1 = Exam(school_id=sch_a.id, name="End of Term 1 Exam", term_id=term_a1.id, exam_type="Main")
        db.session.add(exam_a1)
        db.session.flush()

        # Users in School A
        admin_a = User(school_id=sch_a.id, username="p12_admin_a", email="admin@kna.zm", role="admin", first_name="Mutale", last_name="Banda", is_verified=True)
        admin_a.set_password("Pass1234!")
        tch_u = User(school_id=sch_a.id, username="STF-P12-01", email="tch@kna.zm", role="teacher", first_name="Chanda", last_name="Phiri", city="Lusaka", is_verified=True)
        tch_u.set_password("Pass1234!")
        stu1_u = User(school_id=sch_a.id, username="KNA-2026-01", email="stu1@kna.zm", role="student", first_name="Luyando", last_name="Mwanza", city="Lusaka", is_verified=True)
        stu1_u.set_password("Pass1234!")
        stu2_u = User(school_id=sch_a.id, username="KNA-2026-02", email="stu2@kna.zm", role="student", first_name="Thabo", last_name="Tembo", city="Lusaka", is_verified=True)
        stu2_u.set_password("Pass1234!")
        par1_u = User(school_id=sch_a.id, username="p12_parent_1", email="par1@kna.zm", role="parent", first_name="Grace", last_name="Mwanza", city="Lusaka", is_verified=True)
        par1_u.set_password("Pass1234!")

        # Users in School B
        admin_b = User(school_id=sch_b.id, username="p12_admin_b", email="admin@nch.zm", role="admin", first_name="Bwalya", last_name="Kunda", is_verified=True)
        admin_b.set_password("Pass1234!")

        db.session.add_all([admin_a, tch_u, stu1_u, stu2_u, par1_u, admin_b])
        db.session.flush()

        tch_a = Teacher(
            school_id=sch_a.id,
            user_id=tch_u.id,
            staff_no="STF-P12-01",
            first_name="Chanda",
            last_name="Phiri",
            email="tch@kna.zm",
            phone="+260977111222",
            city="Lusaka",
            subject_specialization="Mathematics",
        )
        par_a1 = Parent(
            school_id=sch_a.id,
            user_id=par1_u.id,
            first_name="Grace",
            last_name="Mwanza",
            email="par1@kna.zm",
            phone="+260977333444",
            city="Lusaka",
        )
        db.session.add_all([tch_a, par_a1])
        db.session.flush()

        stu_a1 = Student(
            school_id=sch_a.id,
            user_id=stu1_u.id,
            admission_no="KNA-2026-01",
            first_name="Luyando",
            middle_name="K.",
            last_name="Mwanza",
            gender="Female",
            city="Lusaka",
            class_id=cls_a1.id,
            parent_id=par_a1.id,
            status="active",
        )
        stu_a2 = Student(
            school_id=sch_a.id,
            user_id=stu2_u.id,
            admission_no="KNA-2026-02",
            first_name="Thabo",
            last_name="Tembo",
            gender="Male",
            city="Lusaka",
            class_id=cls_a2.id,
            status="active",
        )
        stu_b1 = Student(
            school_id=sch_b.id,
            admission_no="NCH-2026-01",
            first_name="Mwila",
            last_name="Chileshe",
            gender="Female",
            class_id=cls_b1.id,
            status="active",
        )
        db.session.add_all([stu_a1, stu_a2, stu_b1])
        db.session.flush()
        stu1_u.student_id = stu_a1.id
        stu2_u.student_id = stu_a2.id

        db.session.add(ParentStudent(
            school_id=sch_a.id,
            parent_id=par_a1.id,
            student_id=stu_a1.id,
            relationship_type="Mother",
        ))
        db.session.add_all([
            TeacherAssignment(school_id=sch_a.id, teacher_id=tch_a.id, class_id=cls_a1.id, subject_id=subj_math.id),
            TeacherAssignment(school_id=sch_a.id, teacher_id=tch_a.id, class_id=cls_a1.id, subject_id=subj_sci.id),
        ])
        db.session.commit()

        ids = {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "cls_a1_id": cls_a1.id,
            "cls_a2_id": cls_a2.id,
            "cls_b1_id": cls_b1.id,
            "term_a1_id": term_a1.id,
            "term_a2_id": term_a2.id,
            "term_b1_id": term_b1.id,
            "subj_math_id": subj_math.id,
            "subj_sci_id": subj_sci.id,
            "subj_eng_id": subj_eng.id,
            "exam_a1_id": exam_a1.id,
            "tch_a_id": tch_a.id,
            "par_a1_id": par_a1.id,
            "stu_a1_id": stu_a1.id,
            "stu_a2_id": stu_a2.id,
            "stu_b1_id": stu_b1.id,
        }

    return app, app.test_client(), ids


def _login(client, username: str, password: str = "Pass1234!"):
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"Login failed for {username}: {resp.get_json()}"
    return resp


def _logout(client):
    client.post("/api/auth/logout")


# ══════════════════════════════════════════════════════════════════════════════
#  TASK 1 — PROFILE PERMISSIONS
# ══════════════════════════════════════════════════════════════════════════════

def test_01_non_admin_profiles_are_readonly_and_self_updates_rejected(p12_env):
    """Students, Teachers, and Parents can view their profile read-only, but PUT /api/profile and avatar mutations return 403."""
    _, client, _ = p12_env

    for username, expected_role in [
        ("KNA-2026-01", "student"),
        ("STF-P12-01", "teacher"),
        ("p12_parent_1", "parent"),
    ]:
        _login(client, username)
        get_res = client.get("/api/profile")
        assert get_res.status_code == 200
        payload = get_res.get_json()
        assert payload["profile"]["role"] == expected_role
        assert payload["can_edit_profile"] is False

        # Self-update rejected with 403 PROFILE_READ_ONLY
        put_res = client.put("/api/profile", json={"city": "TamperedCity", "first_name": "Tampered"})
        assert put_res.status_code == 403
        assert put_res.get_json()["code"] == "PROFILE_READ_ONLY"

        # Self-avatar upload & delete rejected with 403 PROFILE_READ_ONLY
        av_up = client.post(
            "/api/profile/avatar",
            data={"file": (io.BytesIO(VALID_PNG_BYTES), "self.png")},
            content_type="multipart/form-data",
        )
        assert av_up.status_code == 403
        assert av_up.get_json()["code"] == "PROFILE_READ_ONLY"

        av_del = client.delete("/api/profile/avatar")
        assert av_del.status_code == 403
        assert av_del.get_json()["code"] == "PROFILE_READ_ONLY"

        # Confirm city was NOT changed
        after = client.get("/api/profile").get_json()
        assert after["profile"]["city"] == "Lusaka"
        _logout(client)


def test_02_admin_can_update_student_teacher_and_parent_profiles_and_cross_school_rejected(p12_env):
    """Same-school Admin can update Student, Teacher, Parent, and own profile; cross-school Admin is rejected."""
    _, client, ids = p12_env
    _login(client, "p12_admin_a")

    # Admin own profile is editable
    adm_prof = client.get("/api/profile").get_json()
    assert adm_prof["can_edit_profile"] is True
    assert client.put("/api/profile", json={"city": "Lusaka", "first_name": "Mutale", "last_name": "Banda"}).status_code == 200

    # Admin updates Student profile
    r_stu = client.put(
        f"/api/admin/students/{ids['stu_a1_id']}",
        json={
            "first_name": "Luyando",
            "middle_name": "Kasuba",
            "last_name": "Mwanza",
            "city": "Choma",
            "street_address": "14 Independence Ave",
            "class_id": ids["cls_a1_id"],
        },
    )
    assert r_stu.status_code == 200

    # Admin updates Teacher profile
    r_tch = client.put(
        f"/api/admin/teachers/{ids['tch_a_id']}",
        json={
            "first_name": "Chanda",
            "middle_name": "M.",
            "last_name": "Phiri",
            "phone": "0977111222",
            "city": "Kitwe",
            "subject_specialization": "Pure Mathematics",
        },
    )
    assert r_tch.status_code == 200

    # Admin updates Parent profile
    r_par = client.put(
        f"/api/admin/parents/{ids['par_a1_id']}",
        json={
            "first_name": "Grace",
            "middle_name": "N.",
            "last_name": "Mwanza",
            "phone": "0977333444",
            "city": "Livingstone",
        },
    )
    assert r_par.status_code == 200
    _logout(client)

    # Cross-school Admin B cannot update School A student, teacher, or parent (404 tenant isolation)
    _login(client, "p12_admin_b")
    assert client.put(f"/api/admin/students/{ids['stu_a1_id']}", json={"city": "Intruder"}).status_code == 404
    assert client.put(f"/api/admin/teachers/{ids['tch_a_id']}", json={"city": "Intruder", "phone": "0977111222"}).status_code == 404
    assert client.put(f"/api/admin/parents/{ids['par_a1_id']}", json={"first_name": "X", "last_name": "Y"}).status_code == 404
    _logout(client)

    # Non-admins cannot call admin member-update routes (403)
    _login(client, "STF-P12-01")
    assert client.put(f"/api/admin/students/{ids['stu_a1_id']}", json={"city": "No"}).status_code == 403
    assert client.put(f"/api/admin/teachers/{ids['tch_a_id']}", json={"city": "No"}).status_code == 403
    assert client.put(f"/api/admin/parents/{ids['par_a1_id']}", json={"city": "No"}).status_code == 403
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  TASK 3 — ECZ CBC (1–5) & ECZ GCE (1–9) GRADING SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "score,expected_grade,expected_desc",
    [
        (0, "5", "Unsatisfactory"),
        (39, "5", "Unsatisfactory"),
        (40, "4", "Satisfactory"),
        (49, "4", "Satisfactory"),
        (50, "3", "Basic"),
        (59, "3", "Basic"),
        (60, "2", "Advanced"),
        (69, "2", "Advanced"),
        (70, "1", "Outstanding"),
        (100, "1", "Outstanding"),
    ],
)
def test_03_ecz_cbc_grading_exact_boundaries(score, expected_grade, expected_desc):
    """Test every authoritative ECZ CBC boundary: 0, 39, 40, 49, 50, 59, 60, 69, 70, and 100."""
    info = evaluate_grade(score, scale=SCALE_ECZ_CBC)
    assert info["grade"] == expected_grade
    assert info["description"] == expected_desc
    assert info["scale"] == SCALE_ECZ_CBC
    assert calculate_grade(score, scale=SCALE_ECZ_CBC) == expected_grade


@pytest.mark.parametrize(
    "score,expected_grade,expected_desc",
    [
        (0, "9", "Fail / Unsatisfactory"),
        (39, "9", "Fail / Unsatisfactory"),
        (40, "8", "Lower Satisfactory"),
        (44, "8", "Lower Satisfactory"),
        (45, "7", "Upper Satisfactory"),
        (49, "7", "Upper Satisfactory"),
        (50, "6", "Lower Credit"),
        (54, "6", "Lower Credit"),
        (55, "5", "Upper Credit"),
        (59, "5", "Upper Credit"),
        (60, "4", "Lower Merit"),
        (64, "4", "Lower Merit"),
        (65, "3", "Upper Merit"),
        (69, "3", "Upper Merit"),
        (70, "2", "Lower Distinction"),
        (74, "2", "Lower Distinction"),
        (75, "1", "Upper Distinction"),
        (100, "1", "Upper Distinction"),
    ],
)
def test_04_ecz_gce_nine_point_scale_preserved_separately(score, expected_grade, expected_desc):
    """Verify ECZ GCE (1–9) grading scale remains preserved and distinct from ECZ CBC (1–5)."""
    info = evaluate_grade(score, scale=SCALE_ECZ_GCE)
    assert info["grade"] == expected_grade
    assert info["description"] == expected_desc
    assert info["scale"] == SCALE_ECZ_GCE

    ov_gce = calculate_overall_performance([80, 72, 66, 61, 56, 51], scale=SCALE_ECZ_GCE)
    assert ov_gce["best_six_points"] == 1 + 2 + 3 + 4 + 5 + 6


@pytest.mark.parametrize("bad_score", [-0.01, -1, -50, 100.01, 101, 250, "abc", True, None])
def test_05_score_validation_rejects_negative_above_100_and_malformed_values(p12_env, bad_score):
    """Scores below 0, above 100, or malformed are rejected in unit helpers and teacher/admin APIs."""
    with pytest.raises(ValueError):
        validate_exam_score(bad_score)
    if bad_score is not None:
        with pytest.raises(ValueError):
            evaluate_grade(bad_score, scale=SCALE_ECZ_CBC)

    if bad_score in (-1, 105, "abc"):
        _, client, ids = p12_env
        _login(client, "STF-P12-01")
        r_bad = client.post(
            f"/api/teacher/results/{ids['cls_a1_id']}/{ids['subj_math_id']}/{ids['exam_a1_id']}",
            json={"marks": {str(ids["stu_a1_id"]): bad_score}, "action": "save_draft"},
        )
        assert r_bad.status_code == 400
        _logout(client)


def test_06_consistent_grading_across_teacher_admin_student_parent_and_report_cards(p12_env):
    """Grades & descriptions match across teacher marks sheet, admin views, student/parent views, and report cards; scale configuration preserves raw marks."""
    app, client, ids = p12_env

    # Teacher enters marks (75 -> CBC 1 Outstanding; 55 -> CBC 3 Basic) and submits
    _login(client, "STF-P12-01")
    for subj_id, mark_val in [(ids["subj_math_id"], 75), (ids["subj_sci_id"], 55)]:
        res_post = client.post(
            f"/api/teacher/results/{ids['cls_a1_id']}/{subj_id}/{ids['exam_a1_id']}",
            json={"marks": {str(ids["stu_a1_id"]): mark_val}, "action": "submit_for_approval"},
        )
        assert res_post.status_code == 200
    _logout(client)

    # Admin approves both batches
    _login(client, "p12_admin_a")
    for subj_id in (ids["subj_math_id"], ids["subj_sci_id"]):
        ap = client.post(
            "/api/admin/results/approve",
            json={
                "exam_id": ids["exam_a1_id"],
                "class_id": ids["cls_a1_id"],
                "subject_id": subj_id,
                "action": "approve_publish",
            },
        )
        assert ap.status_code == 200

    # 1. Teacher GET sheet reflects CBC Grade 1 (Outstanding) for 75
    t_sheet = client.get(
        f"/api/teacher/results/{ids['cls_a1_id']}/{ids['subj_math_id']}/{ids['exam_a1_id']}"
    ).get_json()
    stu_row = next(s for s in t_sheet["students"] if s["id"] == ids["stu_a1_id"])
    assert stu_row["grade"] == "1"
    assert stu_row["grade_description"] == "Outstanding"

    # 2. Admin Results Overview & Report Cards API reflect CBC grades (avg = 65.0 -> CBC Grade 2 Advanced)
    adm_res = client.get("/api/admin/results/overview").get_json()
    by_subj = {r["subject_name"]: r for r in adm_res["results"]}
    assert by_subj["Mathematics"]["grade"] == "1"
    assert by_subj["Mathematics"]["grade_description"] == "Outstanding"
    assert by_subj["Integrated Science"]["grade"] == "3"
    assert by_subj["Integrated Science"]["grade_description"] == "Basic"

    adm_rc = client.get(f"/api/admin/report-cards?class_id={ids['cls_a1_id']}&term_id={ids['term_a1_id']}").get_json()
    card = next(c for c in adm_rc["student_cards"] if c["id"] == ids["stu_a1_id"])
    assert card["average"] == 65.0
    assert card["final_grade"] == "2"
    assert card["final_grade_description"] == "Advanced"
    _logout(client)

    # 3. Student Overview matches
    _login(client, "KNA-2026-01")
    stu_ov = client.get("/api/student/overview").get_json()
    stu_math = next(r for r in stu_ov["results"] if r["subject"] == "Mathematics")
    assert stu_math["grade"] == "1"
    assert stu_math["grade_description"] == "Outstanding"
    _logout(client)

    # 4. Parent Overview matches
    _login(client, "p12_parent_1")
    par_ov = client.get("/api/parent/overview").get_json()
    par_math = next(r for r in par_ov["children"][0]["results"] if r["subject"] == "Mathematics")
    assert par_math["grade"] == "1"
    assert par_math["grade_description"] == "Outstanding"
    _logout(client)

    # 5. Admin switches school grading scale to ECZ_GCE via /api/admin/settings -> 75 is GCE 1 (Distinction 1), 55 is GCE 5 (Credit 1), avg 65 is GCE 3 (Merit 1), without mutating stored marks!
    _login(client, "p12_admin_a")
    set_gce = client.post("/api/admin/settings", json={"name": "Kabulonga National Academy", "grading_scale": "ECZ_GCE"})
    assert set_gce.status_code == 200
    assert set_gce.get_json()["school"]["grading_scale"] == "ECZ_GCE"

    rc_gce = client.get(f"/api/report-cards/{ids['stu_a1_id']}/{ids['term_a1_id']}").get_json()
    gce_by_subj = {r["subject_name"]: r for r in rc_gce["subjects"]}
    assert gce_by_subj["Mathematics"]["marks"] == 75.0
    assert gce_by_subj["Mathematics"]["grade"] == "1"
    assert gce_by_subj["Mathematics"]["grade_description"] == "Upper Distinction"
    assert gce_by_subj["Integrated Science"]["marks"] == 55.0
    assert gce_by_subj["Integrated Science"]["grade"] == "5"
    assert gce_by_subj["Integrated Science"]["grade_description"] == "Upper Credit"
    assert rc_gce["overall"]["final_grade"] == "3"
    assert rc_gce["overall"]["final_grade_description"] == "Upper Merit"

    # Switch back to ECZ_CBC and verify raw DB marks were never overwritten
    client.post("/api/admin/settings", json={"name": "Kabulonga National Academy", "grading_scale": "ECZ_CBC"})
    with app.app_context():
        raw_scores = sorted(r.marks for r in Result.query.filter_by(student_id=ids["stu_a1_id"]).all())
        assert raw_scores == [55.0, 75.0]
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  TASK 2 — REPORT CARD ACTIONS (EDIT, DOWNLOAD, PRINT & OWNERSHIP)
# ══════════════════════════════════════════════════════════════════════════════

def test_07_report_card_edit_download_print_and_ownership_guards(p12_env):
    """Admin can edit report cards with audit logging; Student & Parent can download/print own/linked report cards only and cannot edit."""
    app, client, ids = p12_env

    # Seed an initial approved result
    with app.app_context():
        res = Result(
            school_id=ids["school_a_id"],
            student_id=ids["stu_a1_id"],
            subject_id=ids["subj_math_id"],
            exam_id=ids["exam_a1_id"],
            marks=62.0,
            status="published",
            remarks="Good work",
        )
        db.session.add(res)
        db.session.commit()
        res_id = res.id

    # Non-admins (Student, Parent, Teacher) CANNOT edit report cards (403)
    for non_admin in ("KNA-2026-01", "p12_parent_1", "STF-P12-01"):
        _login(client, non_admin)
        r_forbid = client.put(
            f"/api/admin/report-cards/{ids['stu_a1_id']}/{ids['term_a1_id']}",
            json={"class_teacher_remark": "Unauthorized edit"},
        )
        assert r_forbid.status_code == 403
        _logout(client)

    # Cross-school Admin B CANNOT edit or download School A report card (404)
    _login(client, "p12_admin_b")
    assert client.put(
        f"/api/admin/report-cards/{ids['stu_a1_id']}/{ids['term_a1_id']}",
        json={"class_teacher_remark": "Cross school"},
    ).status_code == 404
    assert client.get(f"/student/report-card/{ids['stu_a1_id']}/{ids['term_a1_id']}?download=1").status_code == 404
    _logout(client)

    # Same-school Admin edits report card (updates Math 62 -> 78, adds English 54, saves official remarks)
    _login(client, "p12_admin_a")
    r_bad_score = client.put(
        f"/api/admin/report-cards/{ids['stu_a1_id']}/{ids['term_a1_id']}",
        json={"subjects": [{"result_id": res_id, "marks": 120}]},
    )
    assert r_bad_score.status_code == 400

    r_edit = client.put(
        f"/api/admin/report-cards/{ids['stu_a1_id']}/{ids['term_a1_id']}",
        json={
            "subjects": [
                {"result_id": res_id, "marks": 78, "remarks": "Excellent algebraic reasoning"},
                {"subject_id": ids["subj_eng_id"], "exam_id": ids["exam_a1_id"], "marks": 54, "remarks": "Steady essay writing"},
            ],
            "class_teacher_remark": "Luyando showed exemplary leadership in Form 1A.",
            "headteacher_remark": "Commended by the Principal for strong Term 1 results.",
        },
    )
    assert r_edit.status_code == 200
    updated_rc = r_edit.get_json()["report_card"]
    assert updated_rc["overall"]["average"] == 66.0  # (78 + 54) / 2 -> CBC Grade 2 (Advanced)
    assert updated_rc["overall"]["final_grade"] == "2"
    assert updated_rc["overall"]["final_grade_description"] == "Advanced"
    assert updated_rc["class_teacher_remark"] == "Luyando showed exemplary leadership in Form 1A."
    assert updated_rc["headteacher_remark"] == "Commended by the Principal for strong Term 1 results."

    with app.app_context():
        assert ActivityLog.query.filter_by(
            school_id=ids["school_a_id"], event_type="report_card_updated"
        ).count() == 1
        assert ReportCardRemark.query.filter_by(
            school_id=ids["school_a_id"], student_id=ids["stu_a1_id"], term_id=ids["term_a1_id"]
        ).count() == 1
    _logout(client)

    # Student 1 can Download (?download=1) and Print (?print=1) OWN report card, but gets 403 on Student 2's report card
    _login(client, "KNA-2026-01")
    dl_own = client.get(f"/student/report-card/{ids['stu_a1_id']}/{ids['term_a1_id']}?download=1")
    assert dl_own.status_code == 200
    assert "attachment" in dl_own.headers.get("Content-Disposition", "")

    pr_own = client.get(f"/student/report-card/{ids['stu_a1_id']}/{ids['term_a1_id']}?print=1")
    assert pr_own.status_code == 200
    html_text = pr_own.get_data(as_text=True)
    assert "Kabulonga National Academy" in html_text
    assert "https://schoolstacks.vercel.app/images/logo.jpg" in html_text
    assert "Luyando Kasuba Mwanza" in html_text or "Luyando K. Mwanza" in html_text
    assert "KNA-2026-01" in html_text
    assert "Form 1A" in html_text
    assert "Term 1 2026" in html_text
    assert "Mathematics" in html_text
    assert "Outstanding" in html_text
    assert "English Language" in html_text
    assert "Basic" in html_text
    assert "Advanced" in html_text
    assert "Luyando showed exemplary leadership in Form 1A." in html_text
    assert "Commended by the Principal for strong Term 1 results." in html_text
    assert "window.print()" in html_text

    # Student 1 blocked from Student 2's report card (both download/print and JSON API)
    assert client.get(f"/student/report-card/{ids['stu_a2_id']}/{ids['term_a1_id']}?download=1").status_code == 403
    assert client.get(f"/api/report-cards/{ids['stu_a2_id']}/{ids['term_a1_id']}").status_code == 403
    _logout(client)

    # Parent 1 can download/print linked child (Student 1), but gets 403 on unlinked Student 2
    _login(client, "p12_parent_1")
    assert client.get(f"/student/report-card/{ids['stu_a1_id']}/{ids['term_a1_id']}?download=1").status_code == 200
    assert client.get(f"/student/report-card/{ids['stu_a1_id']}/{ids['term_a1_id']}?print=1").status_code == 200
    assert client.get(f"/student/report-card/{ids['stu_a2_id']}/{ids['term_a1_id']}?download=1").status_code == 403
    assert client.get(f"/api/report-cards/{ids['stu_a2_id']}/{ids['term_a1_id']}").status_code == 403
    _logout(client)


def test_08_portal_ui_report_card_buttons_and_readonly_profile_wiring():
    """Verify React portal components wire readOnly profiles for non-admins and exact report-card buttons per role."""
    repo_root = Path(__file__).resolve().parents[1]
    admin_tsx = (repo_root / "frontend" / "src" / "pages" / "AdminPortal.tsx").read_text(encoding="utf-8")
    student_tsx = (repo_root / "frontend" / "src" / "pages" / "StudentPortal.tsx").read_text(encoding="utf-8")
    parent_tsx = (repo_root / "frontend" / "src" / "pages" / "ParentPortal.tsx").read_text(encoding="utf-8")
    teacher_tsx = (repo_root / "frontend" / "src" / "pages" / "TeacherPortal.tsx").read_text(encoding="utf-8")

    # Non-admin portals render UnifiedProfilePanel in readOnly mode; AdminPortal keeps it editable
    assert "<UnifiedProfilePanel readOnly" in student_tsx
    assert "<UnifiedProfilePanel readOnly" in parent_tsx
    assert "<UnifiedProfilePanel readOnly" in teacher_tsx
    assert "<UnifiedProfilePanel" in admin_tsx
    assert "onProfileSaved={loadOverview}" in admin_tsx
    assert "<UnifiedProfilePanel readOnly" not in admin_tsx

    # AdminPortal has Edit (/api/admin/report-cards/), Download (?download=1), and Print (?print=1)
    assert "/api/admin/report-cards/" in admin_tsx
    assert "?download=1" in admin_tsx
    assert "?print=1" in admin_tsx

    # StudentPortal & ParentPortal have Download (?download=1) and Print (?print=1), and NO /api/admin/report-cards/ edit call
    for portal_src in (student_tsx, parent_tsx):
        assert "?download=1" in portal_src
        assert "?print=1" in portal_src
        assert "/api/admin/report-cards/" not in portal_src


# ══════════════════════════════════════════════════════════════════════════════
#  TASK 4 — MULTIPLE FEE CATEGORIES & TOTAL SCHOOL FEES
# ══════════════════════════════════════════════════════════════════════════════

def test_09_multiple_fee_categories_duplicate_protection_updates_and_total_balances(p12_env):
    """
    Verify:
      - Multiple independent categories save for the same class & term without overwriting each other.
      - Duplicate (school, class, term, category) is rejected with 409 Conflict.
      - Admin can update an existing category amount via PUT /api/admin/fees/<id>.
      - Different classes & terms maintain independent totals.
      - Partial payments, outstanding balances, receipts, and Student/Parent views sum all active categories.
      - Updating a fee structure does NOT rewrite historical Payment rows.
    """
    app, client, ids = p12_env
    _login(client, "p12_admin_a")

    # 1. Add 5 distinct categories to Form 1A for Term 1 2026
    categories_to_add = [
        ("Tuition", "2500.00"),
        ("Accommodation", "1800.00"),
        ("Sports", "250.00"),
        ("Activities", "150.00"),
        ("Examination", "300.00"),
        ("Science Lab", "200.00"),  # Custom school-approved fee category
    ]
    created_fee_ids = {}
    for cat, amt in categories_to_add:
        r_create = client.post(
            "/api/admin/fees",
            json={
                "scope": "individual",
                "class_id": ids["cls_a1_id"],
                "term_id": ids["term_a1_id"],
                "category": cat,
                "amount": amt,
            },
        )
        assert r_create.status_code == 201, r_create.get_json()
        created_fee_ids[cat] = r_create.get_json()["created_ids"][0]

    # Total for Form 1A Term 1 = 2500 + 1800 + 250 + 150 + 300 + 200 = K5200.00
    with app.app_context():
        summary = get_student_term_fee_summary(ids["stu_a1_id"], ids["term_a1_id"], ids["school_a_id"])
        assert len(summary["categories"]) == 6
        assert summary["total_fees"] == 5200.00
        assert summary["balance"] == 5200.00
        assert calculate_balance(ids["stu_a1_id"], ids["term_a1_id"], ids["school_a_id"]) == 5200.00

    # 2. Duplicate category for the same class & term is rejected with 409 Conflict (even with different casing)
    r_dup = client.post(
        "/api/admin/fees",
        json={
            "scope": "individual",
            "class_id": ids["cls_a1_id"],
            "term_id": ids["term_a1_id"],
            "category": "tuition",
            "amount": "9999.00",
        },
    )
    assert r_dup.status_code == 409
    assert r_dup.get_json()["code"] == "DUPLICATE_FEE_CATEGORY"

    # 3. Different class (Grade 12 GCE) and different term (Term 2) have independent amounts
    assert client.post(
        "/api/admin/fees",
        json={
            "scope": "individual",
            "class_id": ids["cls_a2_id"],
            "term_id": ids["term_a1_id"],
            "category": "Tuition",
            "amount": "3400.00",
        },
    ).status_code == 201
    assert client.post(
        "/api/admin/fees",
        json={
            "scope": "individual",
            "class_id": ids["cls_a2_id"],
            "term_id": ids["term_a1_id"],
            "category": "Examination",
            "amount": "600.00",
        },
    ).status_code == 201
    assert client.post(
        "/api/admin/fees",
        json={
            "scope": "individual",
            "class_id": ids["cls_a1_id"],
            "term_id": ids["term_a2_id"],
            "category": "Tuition",
            "amount": "2600.00",
        },
    ).status_code == 201

    with app.app_context():
        assert calculate_balance(ids["stu_a2_id"], ids["term_a1_id"], ids["school_a_id"]) == 4000.00
        assert calculate_balance(ids["stu_a1_id"], ids["term_a2_id"], ids["school_a_id"]) == 2600.00
        assert calculate_balance(ids["stu_a1_id"], ids["term_a1_id"], ids["school_a_id"]) == 5200.00

    # 4. Record partial payment of K2000.00 for Student 1 in Term 1 -> remaining balance = K3200.00
    r_pay = client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a1_id"],
            "term_id": ids["term_a1_id"],
            "amount": "2000.00",
            "bank_reference": "BNK-P12-MULTICAT-01",
        },
    )
    assert r_pay.status_code == 201
    pay_id = r_pay.get_json()["payment_id"]
    pay_ref = r_pay.get_json()["reference"]

    # Overpayment above K3200.00 is rejected by hardened manual payment endpoint
    assert client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": ids["stu_a1_id"],
            "term_id": ids["term_a1_id"],
            "amount": "3200.01",
            "bank_reference": "BNK-P12-OVER",
        },
    ).status_code == 400

    # 5. Admin updates Sports fee from K250.00 -> K350.00 via PUT /api/admin/fees/<id>
    #    Also verify collision check: renaming Sports -> Tuition returns 409
    sports_id = created_fee_ids["Sports"]
    assert client.put(
        f"/api/admin/fees/{sports_id}",
        json={"category": "Tuition", "amount": "350.00"},
    ).status_code == 409

    r_upd_fee = client.put(
        f"/api/admin/fees/{sports_id}",
        json={"amount": "350.00"},
    )
    assert r_upd_fee.status_code == 200

    # New total = K5300.00, paid = K2000.00 (untouched!), remaining balance = K3300.00
    rcpt = client.get(f"/api/billing/receipt/{pay_id}").get_json()
    assert rcpt["amount_paid"] == 2000.00
    assert rcpt["reference"] == pay_ref
    assert rcpt["total_term_fees"] == 5300.00
    assert rcpt["total_term_paid"] == 2000.00
    assert rcpt["remaining_balance"] == 3300.00
    assert len(rcpt["fee_breakdown"]) == 6
    _logout(client)

    # 6. Student & Parent portals both reflect exact 6-category breakdown, K5300 total, K2000 paid, K3300 balance
    _login(client, "KNA-2026-01")
    stu_t1 = next(
        b for b in client.get("/api/student/overview").get_json()["fee_balances"]
        if b["term_id"] == ids["term_a1_id"]
    )
    assert stu_t1["total_fees"] == 5300.00
    assert stu_t1["amount_paid"] == 2000.00
    assert stu_t1["balance"] == 3300.00
    assert len(stu_t1["categories"]) == 6
    _logout(client)

    _login(client, "p12_parent_1")
    par_t1 = next(
        b for b in client.get("/api/parent/overview").get_json()["children"][0]["fee_balances"]
        if b["term_id"] == ids["term_a1_id"]
    )
    assert par_t1["total_fees"] == 5300.00
    assert par_t1["amount_paid"] == 2000.00
    assert par_t1["balance"] == 3300.00
    assert len(par_t1["categories"]) == 6
    _logout(client)

    # Confirm historical Payment transaction record in DB was never rewritten
    with app.app_context():
        p_rec = db.session.get(Payment, pay_id)
        assert p_rec.amount_paid == 2000.00
        assert p_rec.reference == pay_ref
        assert p_rec.bank_reference == "BNK-P12-MULTICAT-01"
