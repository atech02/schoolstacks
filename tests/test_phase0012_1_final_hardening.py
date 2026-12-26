"""
Phase 0012.1 Final Hardening Regression Suite:
  1. Official ECZ GCE (1–9) grade descriptions, CBC (1–5) preservation, single-step rounding,
     and strict separation of subject grades, simple best-six sum, and official School Certificate
     qualification assessment (compulsory English Language, single sitting, eligibility verification).
  2. Historical grading protection (pinning effective scale onto Exam at creation; immunity to
     subsequent School default changes, SchoolClass override changes, and Student class promotions).
  3. Fee summary integrity after archiving some or all fee categories (all active, partial archive,
     all archived after partial payment, all archived after full payment, historical payments with
     no active structures, empty new term — verified across Admin, Student, Parent, Receipt, SMS).
  4. Fee-category concurrency & database-level partial functional unique index protection
     (`uq_fee_structures_active_category`, legacy NULL/mixed-case preservation, concurrent threads,
     and migration 0012 duplicate precheck behavior).
  5. School logo URL validation & WeasyPrint safe URL fetcher SSRF/local-file protection.
"""
from __future__ import annotations

import concurrent.futures
import datetime
import importlib.util
import socket
import sys
import types
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from app import create_app
from blueprints.api import _get_due_fee_reminders
from extensions import db
from models import (
    AcademicYear,
    Exam,
    FeeStructure,
    Parent,
    ParentStudent,
    Payment,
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
    assess_school_certificate_qualification,
    calculate_balance,
    calculate_overall_performance,
    evaluate_grade,
    get_grading_scale_note,
    get_student_term_fee_summary,
    is_english_language_subject,
    safe_weasyprint_url_fetcher,
    sanitize_school_logo_url_for_display,
    validate_school_logo_url,
)


@pytest.fixture
def p121_env(tmp_path):
    db_path = tmp_path / "phase0012_1.db"
    avatar_dir = tmp_path / "avatars"
    avatar_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "AVATAR_UPLOAD": str(avatar_dir),
            "UPLOAD_FOLDER": str(tmp_path / "uploads"),
            "ASSIGNMENT_UPLOAD": str(tmp_path / "assignments"),
            "SUBMISSION_UPLOAD": str(tmp_path / "submissions"),
            "ANNOUNCEMENT_UPLOAD": str(tmp_path / "announcements"),
        }
    )

    with app.app_context():
        active_until = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(days=30)
        sch = School(
            name="Munali Secondary & Basic School",
            subdomain="munali-p121",
            email="admin@munali.edu.zm",
            phone="0977100200",
            address="Great East Road, Lusaka",
            currency="ZMW",
            grading_scale="ECZ_CBC",
            plan="growth",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        sch_other = School(
            name="Kitwe Trust Academy",
            subdomain="kitwe-p121",
            email="admin@kitwe.edu.zm",
            currency="ZMW",
            grading_scale="ECZ_CBC",
            plan="starter",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        db.session.add_all([sch, sch_other])
        db.session.flush()

        ay = AcademicYear(school_id=sch.id, year="2026")
        db.session.add(ay)
        db.session.flush()

        term_1 = Term(
            school_id=sch.id,
            academic_year_id=ay.id,
            name="Term 1",
            start_date=datetime.date(2026, 1, 12),
            end_date=datetime.date(2026, 4, 10),
            is_active=True,
        )
        term_2 = Term(
            school_id=sch.id,
            academic_year_id=ay.id,
            name="Term 2",
            start_date=datetime.date(2026, 5, 11),
            end_date=datetime.date(2026, 8, 7),
            is_active=False,
        )
        term_3_empty = Term(
            school_id=sch.id,
            academic_year_id=ay.id,
            name="Term 3",
            start_date=datetime.date(2026, 9, 7),
            end_date=datetime.date(2026, 12, 4),
            is_active=False,
        )
        db.session.add_all([term_1, term_2, term_3_empty])
        db.session.flush()

        cls_cbc = SchoolClass(school_id=sch.id, name="Form 1A", grade_level="Form 1", academic_year="2026")
        cls_gce = SchoolClass(
            school_id=sch.id,
            name="Grade 12A",
            grade_level="Grade 12",
            academic_year="2026",
            grading_scale="ECZ_GCE",
        )
        db.session.add_all([cls_cbc, cls_gce])
        db.session.flush()

        subjects = [
            Subject(school_id=sch.id, name="English Language", code="1121"),
            Subject(school_id=sch.id, name="Mathematics", code="4024"),
            Subject(school_id=sch.id, name="Biology", code="5090"),
            Subject(school_id=sch.id, name="Science", code="5124"),
            Subject(school_id=sch.id, name="Civic Education", code="2030"),
            Subject(school_id=sch.id, name="Geography", code="2218"),
            Subject(school_id=sch.id, name="Literature in English", code="2011"),
        ]
        db.session.add_all(subjects)
        db.session.flush()

        pw = generate_password_hash("Pass1234!")
        adm_u = User(school_id=sch.id, username="p121_admin", email="admin@munali.edu.zm", password_hash=pw, role="admin", is_verified=True)
        adm_other_u = User(school_id=sch_other.id, username="p121_admin_other", email="admin@kitwe.edu.zm", password_hash=pw, role="admin", is_verified=True)
        tch_u = User(school_id=sch.id, username="STF-121", email="tch@munali.edu.zm", password_hash=pw, role="teacher", is_verified=True)
        par_u = User(school_id=sch.id, username="p121_parent", email="par@munali.edu.zm", password_hash=pw, role="parent", is_verified=True)
        par_unlinked_u = User(school_id=sch.id, username="p121_parent_other", email="par2@munali.edu.zm", password_hash=pw, role="parent", is_verified=True)
        stu_cbc_u = User(school_id=sch.id, username="MNL-CBC-01", email="s1@munali.edu.zm", password_hash=pw, role="student", is_verified=True)
        stu_gce_u = User(school_id=sch.id, username="MNL-GCE-01", email="s2@munali.edu.zm", password_hash=pw, role="student", is_verified=True)
        db.session.add_all([adm_u, adm_other_u, tch_u, par_u, par_unlinked_u, stu_cbc_u, stu_gce_u])
        db.session.flush()

        tch = Teacher(
            school_id=sch.id,
            user_id=tch_u.id,
            staff_no="STF-121",
            first_name="Bwalya",
            last_name="Mulenga",
            phone="0977222333",
        )
        par = Parent(
            school_id=sch.id,
            user_id=par_u.id,
            first_name="Mutinta",
            last_name="Hachileka",
            phone="0977444555",
        )
        par_unlinked = Parent(
            school_id=sch.id,
            user_id=par_unlinked_u.id,
            first_name="Daka",
            last_name="Zulu",
            phone="0977666777",
        )
        db.session.add_all([tch, par, par_unlinked])
        db.session.flush()

        stu_cbc = Student(
            school_id=sch.id,
            user_id=stu_cbc_u.id,
            admission_no="MNL-CBC-01",
            first_name="Chisomo",
            last_name="Hachileka",
            gender="Female",
            class_id=cls_cbc.id,
            parent_id=par.id,
            status="active",
        )
        stu_gce = Student(
            school_id=sch.id,
            user_id=stu_gce_u.id,
            admission_no="MNL-GCE-01",
            first_name="Kondwani",
            last_name="Hachileka",
            gender="Male",
            class_id=cls_gce.id,
            parent_id=par.id,
            status="active",
        )
        db.session.add_all([stu_cbc, stu_gce])
        db.session.flush()
        stu_cbc_u.student_id = stu_cbc.id
        stu_gce_u.student_id = stu_gce.id

        db.session.add_all([
            ParentStudent(school_id=sch.id, parent_id=par.id, student_id=stu_cbc.id, relationship_type="Mother"),
            ParentStudent(school_id=sch.id, parent_id=par.id, student_id=stu_gce.id, relationship_type="Mother"),
        ])
        for sb in subjects:
            db.session.add(TeacherAssignment(school_id=sch.id, teacher_id=tch.id, class_id=cls_cbc.id, subject_id=sb.id))
            db.session.add(TeacherAssignment(school_id=sch.id, teacher_id=tch.id, class_id=cls_gce.id, subject_id=sb.id))
        db.session.commit()

        ids = {
            "school_id": sch.id,
            "other_school_id": sch_other.id,
            "term_1_id": term_1.id,
            "term_2_id": term_2.id,
            "term_3_id": term_3_empty.id,
            "cls_cbc_id": cls_cbc.id,
            "cls_gce_id": cls_gce.id,
            "stu_cbc_id": stu_cbc.id,
            "stu_gce_id": stu_gce.id,
            "subjects": {sb.code: sb.id for sb in subjects},
        }

    return app, app.test_client(), ids


def _login(client, username: str, password: str = "Pass1234!"):
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.get_json()
    return resp


def _logout(client):
    client.post("/api/auth/logout")


# ══════════════════════════════════════════════════════════════════════════════
#  TASK 1 — ECZ GCE DESCRIPTIONS, CBC SEPARATION & QUALIFICATION ASSESSMENT
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "score,expected_grade,expected_desc,expected_broad",
    [
        (100, "1", "Upper Distinction", "Distinction"),
        (75, "1", "Upper Distinction", "Distinction"),
        (74, "2", "Lower Distinction", "Distinction"),
        (70, "2", "Lower Distinction", "Distinction"),
        (69, "3", "Upper Merit", "Merit"),
        (65, "3", "Upper Merit", "Merit"),
        (64, "4", "Lower Merit", "Merit"),
        (60, "4", "Lower Merit", "Merit"),
        (59, "5", "Upper Credit", "Credit"),
        (55, "5", "Upper Credit", "Credit"),
        (54, "6", "Lower Credit", "Credit"),
        (50, "6", "Lower Credit", "Credit"),
        (49, "7", "Upper Satisfactory", "Satisfactory"),
        (45, "7", "Upper Satisfactory", "Satisfactory"),
        (44, "8", "Lower Satisfactory", "Satisfactory"),
        (40, "8", "Lower Satisfactory", "Satisfactory"),
        (39, "9", "Fail / Unsatisfactory", "Unsatisfactory"),
        (0, "9", "Fail / Unsatisfactory", "Unsatisfactory"),
    ],
)
def test_01_ecz_gce_nine_boundaries_and_official_descriptions(score, expected_grade, expected_desc, expected_broad):
    info = evaluate_grade(score, scale=SCALE_ECZ_GCE)
    assert info["grade"] == expected_grade
    assert info["description"] == expected_desc
    assert info["broad_category"] == expected_broad
    assert info["scale"] == SCALE_ECZ_GCE


def test_02_cbc_and_gce_separation_and_single_step_boundary_rounding():
    # CBC preserved verbatim
    for score, grd, desc in [
        (70, "1", "Outstanding"),
        (69, "2", "Advanced"),
        (60, "2", "Advanced"),
        (59, "3", "Basic"),
        (50, "3", "Basic"),
        (49, "4", "Satisfactory"),
        (40, "4", "Satisfactory"),
        (39, "5", "Unsatisfactory"),
        (0, "5", "Unsatisfactory"),
    ]:
        cbc = evaluate_grade(score, scale=SCALE_ECZ_CBC)
        assert (cbc["grade"], cbc["description"]) == (grd, desc)

    # Single-step Decimal rounding prevents 39.496 -> 39.50 -> 40 double-rounding
    assert evaluate_grade("39.496", scale=SCALE_ECZ_CBC)["grade"] == "5"
    assert evaluate_grade("39.50", scale=SCALE_ECZ_CBC)["grade"] == "4"
    assert evaluate_grade("74.496", scale=SCALE_ECZ_GCE)["grade"] == "2"
    assert evaluate_grade("74.50", scale=SCALE_ECZ_GCE)["grade"] == "1"

    # GCE note explicitly distinguishes standardized ECZ exam grades from school percentage bands
    note = get_grading_scale_note(SCALE_ECZ_GCE)
    assert "school-level" in note.lower()
    assert "standardized" in note.lower()


def test_03_subject_grades_vs_best_six_vs_official_school_certificate_qualification():
    # 1. Standard school records (unverified subject ECZ eligibility): never claim Certificate award
    unverified_six = [
        {"subject_id": 1, "subject_name": "English Language", "subject_code": "1121", "exam_id": 10, "marks": 78},
        {"subject_id": 2, "subject_name": "Mathematics", "subject_code": "4024", "exam_id": 10, "marks": 82},
        {"subject_id": 3, "subject_name": "Biology", "subject_code": "5090", "exam_id": 10, "marks": 71},
        {"subject_id": 4, "subject_name": "Science", "subject_code": "5124", "exam_id": 10, "marks": 66},
        {"subject_id": 5, "subject_name": "Civic Education", "subject_code": "2030", "exam_id": 10, "marks": 62},
        {"subject_id": 6, "subject_name": "Geography", "subject_code": "2218", "exam_id": 10, "marks": 56},
    ]
    ov = calculate_overall_performance([r["marks"] for r in unverified_six], scale=SCALE_ECZ_GCE, subject_entries=unverified_six)
    assert ov["best_six_points"] == 1 + 1 + 2 + 3 + 4 + 5  # Simple arithmetic best-6 sum
    assert ov["qualification"]["qualified"] is None
    assert ov["qualification"]["status"] == "verification_required"
    assert "Qualification assessment requires examination eligibility verification" in ov["qualification"]["message"]

    # 2. Compulsory English Language failure (Grade 9) disqualifies even if 6 other subjects are Grade 1
    failed_english = [
        {"subject_id": 1, "subject_name": "English Language", "subject_code": "1121", "exam_id": 10, "marks": 32, "is_eligible": True},
        {"subject_id": 2, "subject_name": "Mathematics", "subject_code": "4024", "exam_id": 10, "marks": 90, "is_eligible": True},
        {"subject_id": 3, "subject_name": "Biology", "subject_code": "5090", "exam_id": 10, "marks": 88, "is_eligible": True},
        {"subject_id": 4, "subject_name": "Science", "subject_code": "5124", "exam_id": 10, "marks": 85, "is_eligible": True},
        {"subject_id": 5, "subject_name": "Civic Education", "subject_code": "2030", "exam_id": 10, "marks": 84, "is_eligible": True},
        {"subject_id": 6, "subject_name": "Geography", "subject_code": "2218", "exam_id": 10, "marks": 80, "is_eligible": True},
        {"subject_id": 7, "subject_name": "History", "subject_code": "2167", "exam_id": 10, "marks": 79, "is_eligible": True},
    ]
    ov_fail_eng = calculate_overall_performance(
        [r["marks"] for r in failed_english],
        scale=SCALE_ECZ_GCE,
        subject_entries=failed_english,
        single_sitting_verified=True,
    )
    assert ov_fail_eng["best_six_points"] == 6  # Best-6 arithmetic points = 6, proving best-6 != qualification!
    assert ov_fail_eng["qualification"]["qualified"] is False
    assert ov_fail_eng["qualification"]["reason_code"] == "ENGLISH_NOT_PASSED"

    # 3. Literature in English (2011) is NOT treated as compulsory English Language (1121)
    assert is_english_language_subject("English Language", "1121") is True
    assert is_english_language_subject("Literature in English", "2011") is False
    no_eng_entries = [
        {"subject_id": i, "subject_name": nm, "subject_code": cd, "exam_id": 10, "marks": 70}
        for i, (nm, cd) in enumerate(
            [
                ("Literature in English", "2011"),
                ("Mathematics", "4024"),
                ("Biology", "5090"),
                ("Science", "5124"),
                ("Civic Education", "2030"),
                ("Geography", "2218"),
            ],
            start=1,
        )
    ]
    q_no_eng = assess_school_certificate_qualification(no_eng_entries, scale=SCALE_ECZ_GCE)
    assert q_no_eng["qualified"] is None
    assert q_no_eng["reason_code"] == "ENGLISH_NOT_IDENTIFIED"

    # 4. Verified single-sitting + verified eligible subjects: Option 1 (6 passes + 1 credit) & Option 2 (5 passes + 2 credits)
    opt2_verified = [
        {"subject_id": 1, "subject_name": "English Language", "subject_code": "1121", "exam_id": 20, "marks": 44, "is_eligible": True},  # Grade 8 pass
        {"subject_id": 2, "subject_name": "Mathematics", "subject_code": "4024", "exam_id": 20, "marks": 55, "is_eligible": True},      # Grade 5 credit
        {"subject_id": 3, "subject_name": "Biology", "subject_code": "5090", "exam_id": 20, "marks": 52, "is_eligible": True},          # Grade 6 credit
        {"subject_id": 4, "subject_name": "Science", "subject_code": "5124", "exam_id": 20, "marks": 46, "is_eligible": True},          # Grade 7 pass
        {"subject_id": 5, "subject_name": "Geography", "subject_code": "2218", "exam_id": 20, "marks": 41, "is_eligible": True},        # Grade 8 pass
    ]
    q_opt2 = assess_school_certificate_qualification(opt2_verified, scale=SCALE_ECZ_GCE, single_sitting_verified=True)
    assert q_opt2["qualified"] is True
    assert q_opt2["reason_code"] == "QUALIFIED_OPTION_2"

    # 5 passes with only 1 credit fails both Option 1 and Option 2
    opt2_short_credit = [dict(r) for r in opt2_verified]
    opt2_short_credit[2]["marks"] = 45  # Drops Biology from Credit (6) to Satisfactory (7)
    q_short = assess_school_certificate_qualification(opt2_short_credit, scale=SCALE_ECZ_GCE, single_sitting_verified=True)
    assert q_short["qualified"] is False
    assert q_short["reason_code"] == "PASS_CREDIT_THRESHOLD_NOT_MET"

    # 5. Insufficient subjects (< 5) and multiple examination sittings
    q_few = assess_school_certificate_qualification(opt2_verified[:4], scale=SCALE_ECZ_GCE)
    assert q_few["qualified"] is None
    assert q_few["reason_code"] == "INSUFFICIENT_SUBJECTS"

    multi_sitting = [dict(r) for r in unverified_six]
    multi_sitting[3]["exam_id"] = 999  # Second sitting
    ov_multi = calculate_overall_performance([r["marks"] for r in multi_sitting], scale=SCALE_ECZ_GCE, subject_entries=multi_sitting)
    assert ov_multi["qualification"]["qualified"] is None
    assert ov_multi["qualification"]["reason_code"] == "MULTIPLE_SITTINGS"
    assert ov_multi["best_six_points"] is None


# ══════════════════════════════════════════════════════════════════════════════
#  TASK 2 — HISTORICAL GRADING PINNING & COEXISTENCE
# ══════════════════════════════════════════════════════════════════════════════

def test_04_historical_exam_grading_pinned_against_school_class_and_promotion_changes(p121_env):
    app, client, ids = p121_env
    _login(client, "p121_admin")

    # 1. Create Exam 1 for Form 1A (inherits School default ECZ_CBC and pins it!)
    r_ex_cbc = client.post(
        "/api/admin/exams",
        json={
            "name": "Form 1 Term 1 Exam",
            "term_id": ids["term_1_id"],
            "class_id": ids["cls_cbc_id"],
            "start_date": "2026-03-10",
            "end_date": "2026-03-12",
        },
    )
    assert r_ex_cbc.status_code == 201
    ex_cbc_json = r_ex_cbc.get_json()
    assert ex_cbc_json["grading_scale"] == "ECZ_CBC"
    assert ex_cbc_json["grading_scale_pinned"] is True
    ex_cbc_id = ex_cbc_json["id"]

    # 2. Create Exam 2 for Grade 12A (inherits Class override ECZ_GCE and pins it!)
    r_ex_gce = client.post(
        "/api/admin/exams",
        json={
            "name": "Grade 12 Mock Exam",
            "term_id": ids["term_1_id"],
            "class_id": ids["cls_gce_id"],
            "start_date": "2026-03-15",
            "end_date": "2026-03-18",
        },
    )
    assert r_ex_gce.status_code == 201
    ex_gce_json = r_ex_gce.get_json()
    assert ex_gce_json["grading_scale"] == "ECZ_GCE"
    assert ex_gce_json["grading_scale_pinned"] is True
    ex_gce_id = ex_gce_json["id"]
    _logout(client)

    # 3. Teacher enters 72% on both exams (72% = Grade 1 Outstanding on CBC; Grade 2 Lower Distinction on GCE)
    _login(client, "STF-121")
    math_id = ids["subjects"]["4024"]
    assert client.post(
        f"/api/teacher/results/{ids['cls_cbc_id']}/{math_id}/{ex_cbc_id}",
        json={"marks": {str(ids["stu_cbc_id"]): 72}, "action": "submit_for_approval"},
    ).status_code == 200
    assert client.post(
        f"/api/teacher/results/{ids['cls_gce_id']}/{math_id}/{ex_gce_id}",
        json={"marks": {str(ids["stu_gce_id"]): 72}, "action": "submit_for_approval"},
    ).status_code == 200
    _logout(client)

    _login(client, "p121_admin")
    for cid, eid in [(ids["cls_cbc_id"], ex_cbc_id), (ids["cls_gce_id"], ex_gce_id)]:
        assert client.post(
            "/api/admin/results/approve",
            json={"exam_id": eid, "class_id": cid, "subject_id": math_id, "action": "approve_publish"},
        ).status_code == 200

    # Verify initial coexistence before changing defaults
    rc_cbc_before = client.get(f"/api/report-cards/{ids['stu_cbc_id']}/{ids['term_1_id']}").get_json()
    rc_gce_before = client.get(f"/api/report-cards/{ids['stu_gce_id']}/{ids['term_1_id']}").get_json()
    assert (rc_cbc_before["subjects"][0]["grade"], rc_cbc_before["subjects"][0]["grade_description"]) == ("1", "Outstanding")
    assert (rc_gce_before["subjects"][0]["grade"], rc_gce_before["subjects"][0]["grade_description"]) == ("2", "Lower Distinction")

    # 4. Now flip School default to ECZ_GCE, flip Form 1A class override to ECZ_GCE, flip Grade 12A override to ECZ_CBC,
    #    reschedule Exam 1 venue without changing grading_scale, AND promote Form 1A student into Grade 12A!
    assert client.post("/api/admin/settings", json={"name": "Munali Secondary & Basic School", "grading_scale": "ECZ_GCE"}).status_code == 200
    assert client.put(f"/api/admin/classes/{ids['cls_cbc_id']}", json={"name": "Form 1A", "capacity": 40, "grading_scale": "ECZ_GCE"}).status_code == 200
    assert client.put(f"/api/admin/classes/{ids['cls_gce_id']}", json={"name": "Grade 12A", "capacity": 40, "grading_scale": "ECZ_CBC"}).status_code == 200
    assert client.put(
        f"/api/admin/exams/{ex_cbc_id}",
        json={"name": "Form 1 Term 1 Exam", "term_id": ids["term_1_id"], "venue": "Assembly Hall", "grading_scale": ""},
    ).status_code == 200
    with app.app_context():
        s_cbc = db.session.get(Student, ids["stu_cbc_id"])
        s_cbc.class_id = ids["cls_gce_id"]
        db.session.commit()

    # 5. Historical report cards retain their exact original grading interpretation!
    rc_cbc_after = client.get(f"/api/report-cards/{ids['stu_cbc_id']}/{ids['term_1_id']}").get_json()
    rc_gce_after = client.get(f"/api/report-cards/{ids['stu_gce_id']}/{ids['term_1_id']}").get_json()
    assert rc_cbc_after["grading_scale"] == "ECZ_CBC"
    assert (rc_cbc_after["subjects"][0]["grade"], rc_cbc_after["subjects"][0]["grade_description"]) == ("1", "Outstanding")
    assert rc_gce_after["grading_scale"] == "ECZ_GCE"
    assert (rc_gce_after["subjects"][0]["grade"], rc_gce_after["subjects"][0]["grade_description"]) == ("2", "Lower Distinction")
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  TASK 3 — FEE SUMMARY AFTER PARTIAL OR COMPLETE CATEGORY ARCHIVAL
# ══════════════════════════════════════════════════════════════════════════════

def test_05_fee_summaries_across_all_six_archival_scenarios_and_all_views(p121_env):
    app, client, ids = p121_env
    _login(client, "p121_admin")

    # Scenario 6: New term (Term 3) with no fee structures and no payments
    with app.app_context():
        s6 = get_student_term_fee_summary(ids["stu_cbc_id"], ids["term_3_id"], ids["school_id"])
        assert (s6["total_fees"], s6["amount_paid"], s6["balance"], s6["credit_amount"], s6["categories"]) == (0.0, 0.0, 0.0, 0.0, [])

    # Scenario 1: All categories active (Tuition K2000 + Accommodation K1200 + Sports K300 = K3500)
    fee_ids = []
    for cat, amt in [("Tuition", 2000), ("Accommodation", 1200), ("Sports", 300)]:
        r = client.post(
            "/api/admin/fees",
            json={"class_id": ids["cls_cbc_id"], "term_id": ids["term_1_id"], "category": cat, "amount": amt},
        )
        assert r.status_code == 201
        fee_ids.append(r.get_json()["created_ids"][0])

    p1 = client.post(
        "/api/admin/manual-payment",
        json={"student_id": ids["stu_cbc_id"], "term_id": ids["term_1_id"], "amount": "1500.00", "bank_reference": "BNK-P121-01"},
    )
    assert p1.status_code == 201
    pay_1_id = p1.get_json()["payment_id"]

    with app.app_context():
        s1 = get_student_term_fee_summary(ids["stu_cbc_id"], ids["term_1_id"], ids["school_id"])
        assert (s1["total_fees"], s1["amount_paid"], s1["balance"], len(s1["categories"])) == (3500.0, 1500.0, 2000.0, 3)

    # Scenario 2: Some categories archived (Archive Sports K300 -> active K3200, paid K1500, balance K1700)
    assert client.delete(f"/api/admin/fees/{fee_ids[2]}").status_code == 200
    with app.app_context():
        s2 = get_student_term_fee_summary(ids["stu_cbc_id"], ids["term_1_id"], ids["school_id"])
        assert (s2["total_fees"], s2["amount_paid"], s2["balance"], len(s2["categories"])) == (3200.0, 1500.0, 1700.0, 2)

    # Scenario 3: All categories archived after partial payment (K1500 paid, active total K0, balance K0, credit K1500)
    assert client.delete(f"/api/admin/fees/{fee_ids[0]}").status_code == 200
    assert client.delete(f"/api/admin/fees/{fee_ids[1]}").status_code == 200

    # Verify Receipt, Admin, SMS, Student, and Parent views when all categories are archived after partial payment!
    rcpt = client.get(f"/api/billing/receipt/{pay_1_id}").get_json()
    assert rcpt["amount_paid"] == 1500.0
    assert rcpt["total_term_paid"] == 1500.0
    assert rcpt["total_term_fees"] == 0.0
    assert rcpt["remaining_balance"] == 0.0
    assert rcpt["credit_amount"] == 1500.0

    adm_ov = client.get("/api/admin/overview").get_json()
    stu_adm_row = next(s for s in adm_ov["students"] if s["id"] == ids["stu_cbc_id"])
    assert stu_adm_row["balance"] == 0.0

    with app.app_context():
        due_sms = _get_due_fee_reminders(ids["school_id"], filter_due_only=False)
        assert not any(r["student_id"] == ids["stu_cbc_id"] for r in due_sms)
        # Confirm Payment row was NEVER mutated
        assert db.session.get(Payment, pay_1_id).amount_paid == 1500.0
    _logout(client)

    _login(client, "MNL-CBC-01")
    stu_ov = client.get("/api/student/overview").get_json()
    t1_stu = next(b for b in stu_ov["fee_balances"] if b["term_id"] == ids["term_1_id"])
    assert (t1_stu["total_fees"], t1_stu["amount_paid"], t1_stu["balance"], t1_stu["credit_amount"]) == (0.0, 1500.0, 0.0, 1500.0)
    assert len(stu_ov["payments"]) == 1
    _logout(client)

    _login(client, "p121_parent")
    par_ov = client.get("/api/parent/overview").get_json()
    child_cbc = next(c for c in par_ov["children"] if c["id"] == ids["stu_cbc_id"])
    t1_par = next(b for b in child_cbc["fee_balances"] if b["term_id"] == ids["term_1_id"])
    assert (t1_par["total_fees"], t1_par["amount_paid"], t1_par["balance"], t1_par["credit_amount"]) == (0.0, 1500.0, 0.0, 1500.0)
    _logout(client)

    # Scenario 4: All categories archived after FULL payment (Term 2: Tuition K1800 -> paid K1800 -> archived)
    _login(client, "p121_admin")
    r_t2 = client.post(
        "/api/admin/fees",
        json={"class_id": ids["cls_cbc_id"], "term_id": ids["term_2_id"], "category": "Tuition", "amount": 1800},
    )
    t2_fee_id = r_t2.get_json()["created_ids"][0]
    assert client.post(
        "/api/admin/manual-payment",
        json={"student_id": ids["stu_cbc_id"], "term_id": ids["term_2_id"], "amount": "1800.00", "bank_reference": "BNK-P121-02"},
    ).status_code == 201
    assert client.delete(f"/api/admin/fees/{t2_fee_id}").status_code == 200

    with app.app_context():
        s4 = get_student_term_fee_summary(ids["stu_cbc_id"], ids["term_2_id"], ids["school_id"])
        assert (s4["total_fees"], s4["amount_paid"], s4["balance"], s4["credit_amount"]) == (0.0, 1800.0, 0.0, 1800.0)

        # Scenario 5: Historical payment recorded in Term 3 where NO FeeStructure ever existed
        db.session.add(
            Payment(
                school_id=ids["school_id"],
                student_id=ids["stu_gce_id"],
                term_id=ids["term_3_id"],
                amount_paid=950.00,
                currency="ZMW",
                reference="RCT-HIST-950",
                bank_reference="BNK-HIST-950",
                payment_method="manual",
                status="completed",
            )
        )
        db.session.commit()
        s5 = get_student_term_fee_summary(ids["stu_gce_id"], ids["term_3_id"], ids["school_id"])
        assert (s5["total_fees"], s5["amount_paid"], s5["balance"], s5["credit_amount"]) == (0.0, 950.0, 0.0, 950.0)
        assert calculate_balance(ids["stu_gce_id"], ids["term_3_id"], ids["school_id"]) == 0.0
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  TASK 4 — FEE-CATEGORY CONCURRENCY & DB PARTIAL UNIQUE INDEX
# ══════════════════════════════════════════════════════════════════════════════

def test_06_db_partial_unique_index_legacy_null_and_concurrent_fee_creation(p121_env):
    app, _, ids = p121_env

    # 1. Legacy NULL category row is preserved and treated as 'tuition' by DB unique index
    with app.app_context():
        db.session.execute(
            sa.text(
                "INSERT INTO fee_structures (school_id, class_id, term_id, amount, category, is_active) "
                "VALUES (:s, :c, :t, 1500, NULL, 1)"
            ),
            {"s": ids["school_id"], "c": ids["cls_gce_id"], "t": ids["term_1_id"]},
        )
        db.session.commit()

        # Raw SQL duplicate active 'TUITION' insert is rejected at the database index level!
        with pytest.raises(IntegrityError):
            db.session.execute(
                sa.text(
                    "INSERT INTO fee_structures (school_id, class_id, term_id, amount, category, is_active) "
                    "VALUES (:s, :c, :t, 1600, '  TUITION ', 1)"
                ),
                {"s": ids["school_id"], "c": ids["cls_gce_id"], "t": ids["term_1_id"]},
            )
            db.session.commit()
        db.session.rollback()

        # Multiple archived (is_active = 0) rows for the same category ARE allowed by the partial index
        for amt in (1100, 1200):
            db.session.execute(
                sa.text(
                    "INSERT INTO fee_structures (school_id, class_id, term_id, amount, category, is_active) "
                    "VALUES (:s, :c, :t, :a, 'Sports', 0)"
                ),
                {"s": ids["school_id"], "c": ids["cls_gce_id"], "t": ids["term_1_id"], "a": amt},
            )
        db.session.commit()

    # 2. Concurrent multi-threaded POST /api/admin/fees race for the exact same (class, term, mixed-case category)
    def _worker_create_fee(cat_variant: str) -> int:
        c = app.test_client()
        _login(c, "p121_admin")
        resp = c.post(
            "/api/admin/fees",
            json={
                "class_id": ids["cls_gce_id"],
                "term_id": ids["term_1_id"],
                "category": cat_variant,
                "amount": "850.00",
            },
        )
        return resp.status_code

    variants = ["Accommodation", "accommodation", "ACCOMMODATION", "  Accommodation  "]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(_worker_create_fee, variants))

    assert statuses.count(201) == 1
    assert statuses.count(409) == 3

    with app.app_context():
        active_acc = FeeStructure.query.filter(
            FeeStructure.school_id == ids["school_id"],
            FeeStructure.class_id == ids["cls_gce_id"],
            FeeStructure.term_id == ids["term_1_id"],
            FeeStructure.is_active.is_(True),
            sa.func.lower(FeeStructure.category) == "accommodation",
        ).all()
        assert len(active_acc) == 1


def test_07_migration_0012_non_destructive_duplicate_precheck_and_upgrade_downgrade(tmp_path):
    mig_path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0012_phase0012_1_fee_category_unique_index.py"
    spec = importlib.util.spec_from_file_location("mig_0012_hardening", mig_path)
    mig_mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mig_mod)

    assert mig_mod.revision == "0012_phase0012_1_hardening"
    assert mig_mod.down_revision == "0011_phase0012_grading_fees"

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig0012_check.db'}")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE fee_structures ("
                "id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL, class_id INTEGER, "
                "term_id INTEGER, amount FLOAT NOT NULL, category VARCHAR(50), is_active BOOLEAN DEFAULT 1)"
            )
        )
        # Seed pre-existing conflicting NULL ('tuition') and 'Tuition' active rows
        conn.execute(sa.text("INSERT INTO fee_structures (school_id, class_id, term_id, amount, category, is_active) VALUES (1, 2, 3, 1000, NULL, 1)"))
        conn.execute(sa.text("INSERT INTO fee_structures (school_id, class_id, term_id, amount, category, is_active) VALUES (1, 2, 3, 1200, 'Tuition', 1)"))

        with patch.object(mig_mod.op, "get_bind", return_value=conn):
            with pytest.raises(RuntimeError, match="pre-existing duplicate active fee category"):
                mig_mod.upgrade()

        # Confirm neither row was destructively deleted or modified
        count_still = conn.execute(sa.text("SELECT COUNT(*) FROM fee_structures")).scalar()
        assert count_still == 2

        # Once administrator archives the superseded row (is_active = 0), upgrade() and downgrade() succeed cleanly
        conn.execute(sa.text("UPDATE fee_structures SET is_active = 0 WHERE id = 1"))
        with patch.object(mig_mod.op, "get_bind", return_value=conn):
            mig_mod.upgrade()
            assert mig_mod._has_index(conn, "fee_structures", mig_mod.INDEX_NAME) is True
            mig_mod.downgrade()
            assert mig_mod._has_index(conn, "fee_structures", mig_mod.INDEX_NAME) is False
    engine.dispose()


# ══════════════════════════════════════════════════════════════════════════════
#  TASK 5 — LOGO URL & WEASYPRINT PDF SSRF SECURITY
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "valid_logo",
    [
        "",
        "https://cdn.schoolstacks.edu.zm/assets/munali-crest.png",
        "/images/school-logo.png",
        "/static/img/crest.svg",
        "/assets/logo-banner.webp",
    ],
)
def test_08_valid_https_and_relative_school_logos_accepted(p121_env, valid_logo):
    _, client, _ = p121_env
    assert validate_school_logo_url(valid_logo) == valid_logo

    _login(client, "p121_admin")
    res = client.post("/api/admin/settings", json={"name": "Munali Secondary & Basic School", "logo_url": valid_logo})
    assert res.status_code == 200
    assert res.get_json()["school"]["logo_url"] == valid_logo
    _logout(client)


@pytest.mark.parametrize(
    "unsafe_logo",
    [
        "file:///etc/passwd",
        "file:///C:/Windows/win.ini",
        "javascript:alert(document.cookie)",
        "data:image/png;base64,iVBORw0KGgo=",
        "http://cdn.schoolstacks.edu.zm/logo.png",
        "C:\\Windows\\System32\\drivers\\etc\\hosts",
        "//evil.example.com/logo.png",
        "/static/../../app.py",
        "/etc/passwd",
        "https://localhost/logo.png",
        "https://127.0.0.1/logo.png",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.12/logo.png",
        "https://172.16.5.4/logo.png",
        "https://192.168.1.1/logo.png",
        "https://100.64.1.10/logo.png",
        "https://[::1]/logo.png",
        "https://[::ffff:127.0.0.1]/logo.png",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://intranet/logo.png",
        "https://admin:secret@cdn.schoolstacks.edu.zm/logo.png",
        "https://cdn.schoolstacks.edu.zm:8443/logo.png",
    ],
)
def test_09_unsafe_logo_schemes_paths_and_ssrf_targets_rejected(p121_env, unsafe_logo):
    _, client, _ = p121_env
    with pytest.raises(ValueError):
        validate_school_logo_url(unsafe_logo)
    assert sanitize_school_logo_url_for_display(unsafe_logo) == ""

    _login(client, "p121_admin")
    res = client.post("/api/admin/settings", json={"name": "Munali Secondary & Basic School", "logo_url": unsafe_logo})
    assert res.status_code == 400
    assert res.get_json()["code"] == "INVALID_LOGO_URL"
    _logout(client)


def test_10_weasyprint_safe_url_fetcher_blocks_ssrf_and_preserves_report_card_ownership(p121_env):
    app, client, ids = p121_env

    with app.app_context():
        # 1. Direct file:// and private IPs rejected immediately
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher("file:///etc/passwd")
        with pytest.raises(ValueError):
            safe_weasyprint_url_fetcher("https://169.254.169.254/latest/meta-data/")

        # 2. DNS-rebinding protection: public domain resolving to loopback/private IP is blocked BEFORE socket connect
        fake_loopback_dns = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))]
        with patch("utils.socket.getaddrinfo", return_value=fake_loopback_dns):
            with pytest.raises(ValueError, match="non-public IP"):
                safe_weasyprint_url_fetcher("https://rebind.example.com/logo.png")

    # 3. Verify report_card_pdf passes url_fetcher=safe_weasyprint_url_fetcher to weasyprint.HTML when available,
    #    sanitizes legacy unsafe DB logo_url, and enforces strict student/parent ownership!
    with app.app_context():
        sch = db.session.get(School, ids["school_id"])
        sch.logo_url = "file:///etc/shadow"  # Simulate legacy unvalidated DB value
        ex = Exam(school_id=ids["school_id"], name="Term 1 Exam", term_id=ids["term_1_id"], class_id=ids["cls_gce_id"], grading_scale="ECZ_GCE")
        db.session.add(ex)
        db.session.flush()
        db.session.add(
            Result(
                school_id=ids["school_id"],
                student_id=ids["stu_gce_id"],
                subject_id=ids["subjects"]["1121"],
                exam_id=ex.id,
                marks=76.0,
                status="published",
            )
        )
        db.session.commit()

    captured = {}

    class _FakeWeasyHTML:
        def __init__(self, *, string: str, url_fetcher=None):
            captured["html"] = string
            captured["url_fetcher"] = url_fetcher

        def write_pdf(self) -> bytes:
            return b"%PDF-1.4-SAFE-REPORT-CARD"

    fake_wp_mod = types.ModuleType("weasyprint")
    fake_wp_mod.HTML = _FakeWeasyHTML

    # Linked parent can download PDF via mocked WeasyPrint; unsafe legacy logo was stripped from HTML!
    _login(client, "p121_parent")
    with patch.dict(sys.modules, {"weasyprint": fake_wp_mod}):
        dl = client.get(f"/student/report-card/{ids['stu_gce_id']}/{ids['term_1_id']}?download=1")
        assert dl.status_code == 200
        assert dl.headers["Content-Type"] == "application/pdf"
        assert dl.data.startswith(b"%PDF-1.4")
        assert captured["url_fetcher"] is safe_weasyprint_url_fetcher
        assert "file:///etc/shadow" not in captured["html"]
        assert "Upper Distinction" in captured["html"]

    # Print HTML fallback remains intact
    pr = client.get(f"/student/report-card/{ids['stu_gce_id']}/{ids['term_1_id']}?print=1")
    assert pr.status_code == 200
    assert "Upper Distinction" in pr.get_data(as_text=True)
    assert "file:///etc/shadow" not in pr.get_data(as_text=True)
    _logout(client)

    # Unlinked parent and other student are denied (403); cross-school admin gets 404
    _login(client, "p121_parent_other")
    assert client.get(f"/student/report-card/{ids['stu_gce_id']}/{ids['term_1_id']}?download=1").status_code == 403
    _logout(client)

    _login(client, "MNL-CBC-01")
    assert client.get(f"/student/report-card/{ids['stu_gce_id']}/{ids['term_1_id']}?print=1").status_code == 403
    _logout(client)

    _login(client, "p121_admin_other")
    assert client.get(f"/student/report-card/{ids['stu_gce_id']}/{ids['term_1_id']}?download=1").status_code == 404
    _logout(client)
