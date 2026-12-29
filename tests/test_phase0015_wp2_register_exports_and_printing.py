"""
Phase 0015 (Stage 5) — Admin Teacher, Student & Parent Register CSV Exports and Printing
Automated security, CSV correctness, filtering, pagination, and print-layout test suite.
"""
from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    Parent,
    ParentStudent,
    School,
    SchoolClass,
    Student,
    Subject,
    Teacher,
    TeacherAssignment,
    User,
)


def _login(client, username: str, password: str = "Pass1234!"):
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"Login failed for {username}: {resp.get_data(as_text=True)}"
    return resp


def _logout(client):
    client.post("/api/auth/logout")


def _parse_csv(resp) -> tuple[list[str], list[list[str]]]:
    raw = resp.get_data()
    assert raw.startswith(b"\xef\xbb\xbf"), "CSV response must include UTF-8 BOM"
    text = raw.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert len(rows) >= 1
    return rows[0], rows[1:]


@pytest.fixture
def register_env(tmp_path):
    db_file = tmp_path / "phase0015_stage5_registers.db"
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
            "SECRET_KEY": "test-phase0015-stage5-key",
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
        }
    )

    with app.app_context():
        db.create_all()
        pw = generate_password_hash("Pass1234!")

        sch_a = School(name="Lusaka High Academy", subdomain="lusaka-high", email="admin@lusaka.zm")
        sch_b = School(name="Ndola Girls School", subdomain="ndola-girls", email="admin@ndola.zm")
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        admin_a = User(school_id=sch_a.id, username="reg_admin_a", email="adm_a@l.zm", password_hash=pw, role="admin", is_verified=True)
        admin_b = User(school_id=sch_b.id, username="reg_admin_b", email="adm_b@n.zm", password_hash=pw, role="admin", is_verified=True)
        tch_u = User(school_id=sch_a.id, username="reg_tch_a", email="tch@l.zm", password_hash=pw, role="teacher", is_verified=True)
        stu_u = User(school_id=sch_a.id, username="LHA-001", email="stu@l.zm", password_hash=pw, role="student", is_verified=True)
        par_u1 = User(school_id=sch_a.id, username="reg_par_1", email="par1@l.zm", password_hash=pw, role="parent", is_verified=True)
        par_u2 = User(school_id=sch_a.id, username="reg_par_2", email="par2@l.zm", password_hash=pw, role="parent", is_verified=True)
        par_b_u = User(school_id=sch_b.id, username="reg_par_b", email="parb@n.zm", password_hash=pw, role="parent", is_verified=True)
        db.session.add_all([admin_a, admin_b, tch_u, stu_u, par_u1, par_u2, par_b_u])
        db.session.flush()

        # Teachers in School A (active, inactive, Unicode/quoting, formula-injection payload)
        t1 = Teacher(
            school_id=sch_a.id,
            user_id=tch_u.id,
            staff_no="TCH-001",
            first_name='Élodie, "M."',
            last_name="Mwansa",
            email="elodie@lusaka.zm",
            phone="+260977111222",
            gender="Female",
            subject_specialization="Mathematics",
            is_active=True,
            hire_date=date(2024, 1, 15),
        )
        t2 = Teacher(
            school_id=sch_a.id,
            staff_no="TCH-002",
            first_name="=CMD|' /C calc'!A0",
            last_name="Phiri",
            email="@evil.example",
            phone="-1+2",
            gender="",
            subject_specialization="History",
            is_active=False,
        )
        # Teacher in School B
        tb = Teacher(
            school_id=sch_b.id,
            staff_no="NDL-T01",
            first_name="Secret",
            last_name="SchoolBTeacher",
            email="secret@ndola.zm",
            is_active=True,
        )
        db.session.add_all([t1, t2, tb])
        db.session.flush()

        cls_a1 = SchoolClass(school_id=sch_a.id, name="Grade 10A", class_teacher_id=t1.id)
        cls_a2 = SchoolClass(school_id=sch_a.id, name="Grade 11B")
        cls_b1 = SchoolClass(school_id=sch_b.id, name="Grade 12Z", class_teacher_id=tb.id)
        db.session.add_all([cls_a1, cls_a2, cls_b1])
        db.session.flush()

        # Parents in School A (p1 linked, p2 unlinked) and School B
        p1 = Parent(
            school_id=sch_a.id,
            user_id=par_u1.id,
            first_name="Grace",
            last_name="Mulenga",
            phone="+260966123456",
            email="grace@lusaka.zm",
            gender="Female",
            city="Lusaka",
            country="Zambia",
        )
        p2 = Parent(
            school_id=sch_a.id,
            user_id=par_u2.id,
            first_name="=SUM(A1:A2)",
            last_name="Zulu",
            phone="0955000111",
            email="",
        )
        pb = Parent(
            school_id=sch_b.id,
            user_id=par_b_u.id,
            first_name="SchoolB",
            last_name="ParentOnly",
            phone="0977999888",
        )
        db.session.add_all([p1, p2, pb])
        db.session.flush()

        # 12 Students in School A (exceeds DataTable pageSize=8) + 1 in School B
        s1 = Student(
            school_id=sch_a.id,
            user_id=stu_u.id,
            admission_no="LHA-001",
            first_name="Chanda",
            last_name="Mulenga",
            class_id=cls_a1.id,
            gender="Female",
            dob=date(2010, 5, 14),
            phone="+260977333444",
            status="active",
            date_of_entry=date(2025, 1, 10),
        )
        s2 = Student(
            school_id=sch_a.id,
            admission_no="LHA-002",
            first_name="@Formula, Student",
            last_name="Banda",
            class_id=cls_a2.id,
            gender="Male",
            status="transferred",
        )
        extra_students = [
            Student(
                school_id=sch_a.id,
                admission_no=f"LHA-{idx:03d}",
                first_name=f"Learner{idx}",
                last_name="Tembo",
                class_id=cls_a1.id,
                status="active",
            )
            for idx in range(3, 13)
        ]
        sb = Student(
            school_id=sch_b.id,
            admission_no="NDL-001",
            first_name="SchoolB",
            last_name="SecretLearner",
            class_id=cls_b1.id,
            status="active",
        )
        db.session.add_all([s1, s2, *extra_students, sb])
        db.session.flush()

        db.session.add(ParentStudent(school_id=sch_a.id, parent_id=p1.id, student_id=s1.id, relationship_type="Mother"))
        db.session.add(ParentStudent(school_id=sch_b.id, parent_id=pb.id, student_id=sb.id, relationship_type="Father"))
        db.session.commit()

        ids = {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "cls_a1_id": cls_a1.id,
            "cls_a2_id": cls_a2.id,
        }

    return app, app.test_client(), ids


# ==============================================================================
#  CSV CORRECTNESS, FORMULA INJECTION, FILTERS & PAGINATION
# ==============================================================================

def test_teacher_register_csv_headers_filters_unicode_and_formula_protection(register_env):
    _, client, _ = register_env
    _login(client, "reg_admin_a")

    resp = client.get("/api/admin/teachers/export.csv")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("text/csv")
    assert "attachment;" in resp.headers["Content-Disposition"]
    assert "lusaka-high-teacher-register-" in resp.headers["Content-Disposition"]
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert "no-store" in (resp.headers.get("Cache-Control") or "")

    headers, rows = _parse_csv(resp)
    assert headers == [
        "Staff No",
        "Full Name",
        "Email",
        "Phone",
        "Gender",
        "Subject Specialization",
        "Assigned Classes",
        "Status",
        "Date of Entry",
    ]
    assert len(rows) == 2

    by_staff = {r[0]: r for r in rows}
    # Unicode + quotes preserved; phone starting with '+' neutralized against formula injection
    r1 = by_staff["TCH-001"]
    assert 'Élodie, "M."' in r1[1]
    assert r1[2] == "elodie@lusaka.zm"
    assert r1[3] == "'+260977111222"
    assert r1[6] == "Grade 10A"
    assert r1[7] == "Active"
    assert r1[8] == "2024-01-15"

    # Formula injection payloads neutralized ('=', '@', '-')
    r2 = by_staff["TCH-002"]
    assert r2[1].startswith("'=CMD|")
    assert r2[2] == "'@evil.example"
    assert r2[3] == "'-1+2"
    assert r2[4] == ""  # Empty gender handled cleanly
    assert r2[7] == "Inactive"

    # Status filter works
    active_resp = client.get("/api/admin/teachers/export.csv?status=active")
    _, active_rows = _parse_csv(active_resp)
    assert [r[0] for r in active_rows] == ["TCH-001"]

    # Search filter works
    search_resp = client.get("/api/admin/teachers/export.csv?search=History")
    _, search_rows = _parse_csv(search_resp)
    assert [r[0] for r in search_rows] == ["TCH-002"]


def test_student_register_csv_filters_and_complete_results_across_pagination(register_env):
    _, client, ids = register_env
    _login(client, "reg_admin_a")

    # All 12 School A students exported (more than single DataTable pageSize=8)
    resp_all = client.get("/api/admin/students/export.csv")
    assert resp_all.status_code == 200
    assert "lusaka-high-student-register-" in resp_all.headers["Content-Disposition"]
    headers, rows = _parse_csv(resp_all)
    assert headers == [
        "Admission No",
        "Full Name",
        "Class",
        "Gender",
        "Date of Birth",
        "Phone",
        "Email",
        "Parent / Guardian",
        "Guardian Phone",
        "Enrollment Status",
        "Date of Entry",
    ]
    assert len(rows) == 12

    by_adm = {r[0]: r for r in rows}
    assert by_adm["LHA-001"][1] == "Chanda Mulenga"
    assert by_adm["LHA-001"][2] == "Grade 10A"
    assert by_adm["LHA-001"][4] == "2010-05-14"
    assert by_adm["LHA-001"][5] == "'+260977333444"
    assert by_adm["LHA-001"][7] == "Grace Mulenga"
    assert by_adm["LHA-001"][8] == "'+260966123456"
    assert by_adm["LHA-001"][9] == "Active"
    assert by_adm["LHA-001"][10] == "2025-01-10"

    # Formula injection neutralized on '@Formula, Student'
    assert by_adm["LHA-002"][1].startswith("'@Formula, Student")

    # Class filter + Status filter + Search filter
    resp_cls = client.get(f"/api/admin/students/export.csv?class_id={ids['cls_a1_id']}&status=active")
    _, cls_rows = _parse_csv(resp_cls)
    assert len(cls_rows) == 11  # s1 + 10 extra_students

    resp_tr = client.get("/api/admin/students/export.csv?status=transferred")
    _, tr_rows = _parse_csv(resp_tr)
    assert [r[0] for r in tr_rows] == ["LHA-002"]

    resp_q = client.get("/api/admin/students/export.csv?search=Chanda")
    _, q_rows = _parse_csv(resp_q)
    assert [r[0] for r in q_rows] == ["LHA-001"]


def test_parent_register_csv_filters_relationships_and_formula_protection(register_env):
    _, client, _ = register_env
    _login(client, "reg_admin_a")

    resp = client.get("/api/admin/parents/export.csv")
    assert resp.status_code == 200
    assert "lusaka-high-parent-register-" in resp.headers["Content-Disposition"]
    headers, rows = _parse_csv(resp)
    assert headers == [
        "Full Name",
        "Username",
        "Phone",
        "Email",
        "Gender",
        "Linked Children",
        "Relationships",
        "Address",
    ]
    assert len(rows) == 2

    by_user = {r[1]: r for r in rows}
    p1_row = by_user["reg_par_1"]
    assert p1_row[0] == "Grace Mulenga"
    assert p1_row[2] == "'+260966123456"
    assert "Chanda Mulenga (LHA-001 - Grade 10A)" in p1_row[5]
    assert p1_row[6] == "Mother"
    assert "Lusaka, Zambia" in p1_row[7]

    p2_row = by_user["reg_par_2"]
    assert p2_row[0].startswith("'=SUM(A1:A2)")
    assert p2_row[5] == ""

    # Link status filters
    _, linked_rows = _parse_csv(client.get("/api/admin/parents/export.csv?link_status=linked"))
    assert [r[1] for r in linked_rows] == ["reg_par_1"]

    _, unlinked_rows = _parse_csv(client.get("/api/admin/parents/export.csv?link_status=unlinked"))
    assert [r[1] for r in unlinked_rows] == ["reg_par_2"]

    # Relationship filter
    _, rel_rows = _parse_csv(client.get("/api/admin/parents/export.csv?relationship=Mother"))
    assert [r[1] for r in rel_rows] == ["reg_par_1"]


# ==============================================================================
#  AUTHORIZATION & MULTI-TENANT ISOLATION
# ==============================================================================

def test_register_csv_authorization_blocks_non_admins_and_unauthenticated(register_env):
    _, client, _ = register_env
    endpoints = [
        "/api/admin/teachers/export.csv",
        "/api/admin/students/export.csv",
        "/api/admin/parents/export.csv",
    ]

    # Unauthenticated -> 401 or 302
    for ep in endpoints:
        assert client.get(ep).status_code in (401, 302)

    # Teacher, Student, Parent -> 403
    for username in ("reg_tch_a", "LHA-001", "reg_par_1"):
        _login(client, username)
        for ep in endpoints:
            assert client.get(ep).status_code == 403
        _logout(client)


def test_register_csv_tenant_isolation_blocks_cross_school_spoofing(register_env):
    _, client, ids = register_env
    _login(client, "reg_admin_a")

    # Spoofed school_id query param cannot leak School B records
    t_resp = client.get(f"/api/admin/teachers/export.csv?school_id={ids['school_b_id']}")
    assert t_resp.status_code == 200
    assert "SchoolBTeacher" not in t_resp.get_data(as_text=True)
    assert "NDL-T01" not in t_resp.get_data(as_text=True)

    s_resp = client.get(f"/api/admin/students/export.csv?school_id={ids['school_b_id']}")
    assert s_resp.status_code == 200
    assert "SecretLearner" not in s_resp.get_data(as_text=True)
    assert "NDL-001" not in s_resp.get_data(as_text=True)

    p_resp = client.get(f"/api/admin/parents/export.csv?school_id={ids['school_b_id']}")
    assert p_resp.status_code == 200
    assert "ParentOnly" not in p_resp.get_data(as_text=True)


# ==============================================================================
#  PRINT CONTROLS & A4 PRINT LAYOUT VERIFICATION
# ==============================================================================

def test_frontend_register_print_controls_and_print_css_guards():
    root = Path(__file__).resolve().parents[1]
    admin_tsx = (root / "frontend" / "src" / "pages" / "AdminPortal.tsx").read_text(encoding="utf-8")
    print_ts = (root / "frontend" / "src" / "utils" / "registerPrint.ts").read_text(encoding="utf-8")
    styles_css = (root / "frontend" / "src" / "styles" / "index.css").read_text(encoding="utf-8")

    # All three registers have Download CSV and Print Register buttons
    assert admin_tsx.count("Download CSV") >= 3
    assert admin_tsx.count("Print Register") >= 3
    assert "handleDownloadRegisterCsv('students')" in admin_tsx
    assert "handleDownloadRegisterCsv('teachers')" in admin_tsx
    assert "handleDownloadRegisterCsv('parents')" in admin_tsx
    assert "handlePrintStudents" in admin_tsx
    assert "handlePrintTeachers" in admin_tsx
    assert "handlePrintParents" in admin_tsx

    # Print utility covers A4, repeated headers, page numbers, active filters, CSS escaping, and safe cleanup
    assert "size: A4 landscape" in print_ts
    assert "display: table-header-group" in print_ts
    assert 'counter(page)' in print_ts
    assert "Active Filters:" in print_ts
    assert "Total Records:" in print_ts
    assert "escapeHtml" in print_ts
    assert "escapeCssString" in print_ts
    assert "PRINT_IFRAME_CLEANUP_FALLBACK_MS = 60_000" in print_ts
    assert "addEventListener('afterprint', cleanup)" in print_ts
    assert "removeEventListener('afterprint', cleanup)" in print_ts
    assert "parentFilterRelationship" in admin_tsx
    assert "All Relationships" in admin_tsx
    assert "searchFilter={matchesStudentSearch}" in admin_tsx
    assert "searchFilter={matchesParentSearch}" in admin_tsx

    # Print CSS hides navigation, sidebar, buttons, and modals
    assert "@media print" in styles_css
    assert ".edu-sidebar" in styles_css
    assert ".edu-topbar" in styles_css
    assert ".edu-modal-backdrop" in styles_css


# ==============================================================================
#  STAGE 5 POLISH — TEACHER ASSIGNMENTS, PARENT RELATIONSHIPS & SEARCH PARITY
# ==============================================================================

def test_teacher_assignment_deduplication_and_overview_csv_parity(register_env):
    """
    Verify teachers assigned via SchoolClass.class_teacher_id, TeacherAssignment,
    or BOTH receive deduplicated assigned_classes in /api/admin/overview AND CSV,
    and searching for a TeacherAssignment class finds the teacher in both.
    """
    app, client, ids = register_env
    with app.app_context():
        sch_a_id = ids["school_a_id"]
        cls_a1_id = ids["cls_a1_id"]
        cls_a2_id = ids["cls_a2_id"]

        subj = Subject(school_id=sch_a_id, name="Physics", code="PHY")
        db.session.add(subj)
        db.session.flush()

        t1 = Teacher.query.filter_by(school_id=sch_a_id, staff_no="TCH-001").first()
        t2 = Teacher.query.filter_by(school_id=sch_a_id, staff_no="TCH-002").first()

        # t1 is ALREADY class teacher of Grade 10A; add TeacherAssignment to Grade 10A (duplicate) + Grade 11B
        db.session.add(TeacherAssignment(school_id=sch_a_id, teacher_id=t1.id, class_id=cls_a1_id, subject_id=subj.id))
        db.session.add(TeacherAssignment(school_id=sch_a_id, teacher_id=t1.id, class_id=cls_a2_id, subject_id=subj.id))
        # t2 is NOT class teacher of any class, only assigned via TeacherAssignment to Grade 11B
        db.session.add(TeacherAssignment(school_id=sch_a_id, teacher_id=t2.id, class_id=cls_a2_id, subject_id=subj.id))
        db.session.commit()

    _login(client, "reg_admin_a")

    # 1. /api/admin/overview exposes deduplicated assigned_classes for both relationships
    ov = client.get("/api/admin/overview")
    assert ov.status_code == 200
    ov_teachers = {t["staff_no"]: t for t in ov.get_json()["teachers"]}
    assert ov_teachers["TCH-001"]["assigned_classes"] == ["Grade 10A", "Grade 11B"]
    assert ov_teachers["TCH-002"]["assigned_classes"] == ["Grade 11B"]

    # 2. CSV matches overview 1:1
    _, csv_rows = _parse_csv(client.get("/api/admin/teachers/export.csv"))
    csv_by_staff = {r[0]: r for r in csv_rows}
    assert csv_by_staff["TCH-001"][6] == "Grade 10A, Grade 11B"
    assert csv_by_staff["TCH-002"][6] == "Grade 11B"

    # 3. Searching by TeacherAssignment class ("Grade 11B") finds BOTH teachers in CSV
    _, search_rows = _parse_csv(client.get("/api/admin/teachers/export.csv?search=Grade%2011B"))
    assert {r[0] for r in search_rows} == {"TCH-001", "TCH-002"}


def test_parent_relationship_filters_multiple_children_and_legacy_parent_id(register_env):
    """
    Verify All Relationships, specific relationship types, linked+relationship combinations,
    multi-child parents with multiple relationship types, and legacy Student.parent_id links
    appear consistently in /api/admin/overview, /api/admin/parents, and CSV without cross-school leakage.
    """
    app, client, ids = register_env
    with app.app_context():
        sch_a_id = ids["school_a_id"]
        cls_a1_id = ids["cls_a1_id"]
        p1 = Parent.query.filter_by(school_id=sch_a_id, first_name="Grace").first()
        p2 = Parent.query.filter_by(school_id=sch_a_id, last_name="Zulu").first()
        s2 = Student.query.filter_by(school_id=sch_a_id, admission_no="LHA-002").first()
        s3 = Student.query.filter_by(school_id=sch_a_id, admission_no="LHA-003").first()

        # Give p1 a 2nd child with a second relationship type ("Legal Guardian")
        db.session.add(ParentStudent(school_id=sch_a_id, parent_id=p1.id, student_id=s2.id, relationship_type="Legal Guardian"))
        # Give p2 a legacy Student.parent_id link (not in ParentStudent)
        s3.parent_id = p2.id
        db.session.commit()

    _login(client, "reg_admin_a")

    # Overview and /api/admin/parents both reflect legacy link + multi-child relationships
    ov_parents = {p["username"]: p for p in client.get("/api/admin/overview").get_json()["parents"]}
    assert len(ov_parents["reg_par_1"]["linked_students"]) == 2
    assert {c["relationship_type"] for c in ov_parents["reg_par_1"]["linked_students"]} == {"Mother", "Legal Guardian"}
    assert len(ov_parents["reg_par_2"]["linked_students"]) == 1
    assert ov_parents["reg_par_2"]["linked_students"][0]["admission_no"] == "LHA-003"
    assert ov_parents["reg_par_2"]["linked_students"][0]["relationship_type"] == "Parent / Guardian"

    # CSV relationship filtering
    _, r_mother = _parse_csv(client.get("/api/admin/parents/export.csv?relationship=Mother"))
    assert [r[1] for r in r_mother] == ["reg_par_1"]

    _, r_legal = _parse_csv(client.get("/api/admin/parents/export.csv?relationship=Legal%20Guardian"))
    assert [r[1] for r in r_legal] == ["reg_par_1"]

    _, r_legacy = _parse_csv(client.get("/api/admin/parents/export.csv?relationship=Parent%20/%20Guardian"))
    assert [r[1] for r in r_legacy] == ["reg_par_2"]

    # Combined link_status=unlinked + relationship=Mother -> 0 rows
    _, r_combo = _parse_csv(client.get("/api/admin/parents/export.csv?link_status=unlinked&relationship=Mother"))
    assert r_combo == []

    # Cross-school relationship ("Father" exists only in School B) -> 0 rows for School A
    _, r_other = _parse_csv(client.get("/api/admin/parents/export.csv?relationship=Father"))
    assert r_other == []


def test_multiword_middle_name_guardian_and_child_search_parity_and_invalid_filters(register_env):
    """
    Verify multi-word full names, middle names, guardian names, linked-child names,
    CSV embedded newlines, and invalid filter values behave safely and consistently.
    """
    app, client, ids = register_env
    with app.app_context():
        sch_a_id = ids["school_a_id"]
        s1 = Student.query.filter_by(school_id=sch_a_id, admission_no="LHA-001").first()
        s1.middle_name = "Kabwe"
        p1 = Parent.query.filter_by(school_id=sch_a_id, first_name="Grace").first()
        p1.address = "Plot 42\nGreat East Road"
        db.session.commit()

    _login(client, "reg_admin_a")

    # Multi-word full name search ("Chanda Kabwe Mulenga")
    _, rows_full = _parse_csv(client.get("/api/admin/students/export.csv?search=Chanda%20Kabwe%20Mulenga"))
    assert [r[0] for r in rows_full] == ["LHA-001"]

    # Middle name search ("Kabwe")
    _, rows_mid = _parse_csv(client.get("/api/admin/students/export.csv?search=Kabwe"))
    assert [r[0] for r in rows_mid] == ["LHA-001"]

    # Guardian name search ("Grace Mulenga")
    _, rows_guard = _parse_csv(client.get("/api/admin/students/export.csv?search=Grace%20Mulenga"))
    assert [r[0] for r in rows_guard] == ["LHA-001"]

    # Parent search by linked child name ("Chanda")
    _, rows_child = _parse_csv(client.get("/api/admin/parents/export.csv?search=Chanda"))
    assert [r[1] for r in rows_child] == ["reg_par_1"]

    # Invalid class_id filter safely returns 0 rows (no 500)
    resp_invalid = client.get("/api/admin/students/export.csv?class_id=not-an-int")
    assert resp_invalid.status_code == 200
    _, rows_invalid = _parse_csv(resp_invalid)
    assert rows_invalid == []


# ==============================================================================
#  STAGE 5 PAGINATION RESET FIX — RUNTIME & PORTAL RESET-KEY TESTS
# ==============================================================================

def _find_node_binary() -> str | None:
    node = shutil.which("node")
    if node:
        return node
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        fnm_root = Path(local_app) / "fnm_multishells"
        if fnm_root.exists():
            for child in fnm_root.iterdir():
                candidate = child / "node.exe"
                if candidate.exists():
                    return str(candidate)
    return None


def test_datatable_pagination_runtime_behavior_and_reset_keys():
    """
    Compile the real DataTable component from frontend/src/components/ui/index.tsx
    and execute all 9 pagination scenarios at runtime in Node.js (no new dependencies),
    plus verify resetKey wiring across all externally filtered portal DataTables.
    """
    root = Path(__file__).resolve().parents[1]

    # 1. Verify resetKey wiring across externally filtered DataTables
    admin_tsx = (root / "frontend" / "src" / "pages" / "AdminPortal.tsx").read_text(encoding="utf-8")
    parent_tsx = (root / "frontend" / "src" / "pages" / "ParentPortal.tsx").read_text(encoding="utf-8")
    student_tsx = (root / "frontend" / "src" / "pages" / "StudentPortal.tsx").read_text(encoding="utf-8")
    super_tsx = (root / "frontend" / "src" / "pages" / "SuperadminPortal.tsx").read_text(encoding="utf-8")

    assert 'resetKey={`${studentFilterClass}|${studentFilterStatus}`}' in admin_tsx
    assert 'resetKey={teacherFilterStatus}' in admin_tsx
    assert 'resetKey={`${parentFilterLinkStatus}|${parentFilterRelationship}`}' in admin_tsx
    assert 'resetKey={`${resExamFilter}|${resClassFilter}|${resSubjFilter}`}' in admin_tsx
    assert 'resetKey={`${rcClassId}|${rcTermId}`}' in admin_tsx
    assert 'resetKey={`${selectedChildId ?? \'\'}|${notesSearch}`}' in parent_tsx
    assert parent_tsx.count("resetKey={selectedChildId ?? ''}") >= 6
    assert 'resetKey={notesSearch}' in student_tsx
    assert 'resetKey={`${schoolStatusFilter}|${schoolPlanFilter}`}' in super_tsx

    # 2. Execute compiled DataTable at runtime using existing esbuild + Node.js
    node_bin = _find_node_binary()
    assert node_bin is not None, "Node.js binary is required to run DataTable runtime pagination tests"

    js_driver = r"""
const assert = require('assert');
const path = require('path');
const esbuild = require(path.resolve('frontend/node_modules/esbuild'));

const out = esbuild.buildSync({
  entryPoints: [path.resolve('frontend/src/components/ui/index.tsx')],
  bundle: false,
  format: 'cjs',
  jsx: 'transform',
  write: false,
});

// Minimal deterministic React hook runtime for exercising DataTable directly
let hookIndex = 0;
const states = [];
const memos = [];
const refs = [];
const effects = [];
let pendingEffects = [];

function depsChanged(prev, next) {
  if (!prev || !next || prev.length !== next.length) return true;
  for (let i = 0; i < next.length; i++) {
    if (!Object.is(prev[i], next[i])) return true;
  }
  return false;
}

const fakeReact = {
  createElement(type, props, ...children) {
    return { type, props: { ...(props || {}), children } };
  },
  Fragment: Symbol('Fragment'),
  useState(initial) {
    const idx = hookIndex++;
    if (!(idx in states)) states[idx] = typeof initial === 'function' ? initial() : initial;
    const setState = (val) => {
      states[idx] = typeof val === 'function' ? val(states[idx]) : val;
    };
    return [states[idx], setState];
  },
  useMemo(factory, deps) {
    const idx = hookIndex++;
    if (!memos[idx] || depsChanged(memos[idx].deps, deps)) {
      memos[idx] = { deps, value: factory() };
    }
    return memos[idx].value;
  },
  useRef(initial) {
    const idx = hookIndex++;
    if (!(idx in refs)) refs[idx] = { current: initial };
    return refs[idx];
  },
  useEffect(fn, deps) {
    const idx = hookIndex++;
    if (!effects[idx] || depsChanged(effects[idx].deps, deps)) {
      effects[idx] = { deps };
      pendingEffects.push(fn);
    }
  },
};

const mod = { exports: {} };
const fakeJsxRuntime = {
  jsx(type, props, key) {
    return { type, props: { ...(props || {}), ...(key !== undefined ? { key } : {}) } };
  },
  jsxs(type, props, key) {
    return { type, props: { ...(props || {}), ...(key !== undefined ? { key } : {}) } };
  },
  Fragment: fakeReact.Fragment,
};
const customRequire = (name) => {
  if (name === 'react') return fakeReact;
  if (name === 'react/jsx-runtime') return fakeJsxRuntime;
  return require(name);
};
new Function('exports', 'require', 'module', out.outputFiles[0].text)(mod.exports, customRequire, mod);
const { DataTable, Button, EmptyState } = mod.exports;

function findNodes(node, pred, acc = []) {
  if (!node || typeof node !== 'object') return acc;
  if (Array.isArray(node)) {
    for (const item of node) findNodes(item, pred, acc);
    return acc;
  }
  if (pred(node)) acc.push(node);
  if (node.props && node.props.children) findNodes(node.props.children, pred, acc);
  return acc;
}

function getText(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(getText).join('');
  if (typeof node === 'object' && node.props && node.props.children) return getText(node.props.children);
  return '';
}

function render(props) {
  let tree;
  for (let pass = 0; pass < 5; pass++) {
    hookIndex = 0;
    pendingEffects = [];
    tree = DataTable(props);
    if (pendingEffects.length === 0) break;
    const toRun = pendingEffects.slice();
    pendingEffects = [];
    for (const fn of toRun) fn();
  }
  const rowsRendered = findNodes(tree, (n) => n.type === 'tr' && n.props && n.props.key !== undefined);
  const buttons = findNodes(tree, (n) => n.type === Button);
  const prevBtn = buttons.find((b) => getText(b).trim() === 'Previous');
  const nextBtn = buttons.find((b) => getText(b).trim() === 'Next');
  const searchInput = findNodes(tree, (n) => n.type === 'input' && n.props && n.props.type === 'search')[0];
  const fullText = getText(tree);
  return { tree, rowsRendered, prevBtn, nextBtn, searchInput, fullText };
}

const makeRows = (n) => Array.from({ length: n }, (_, i) => ({ id: i + 1, name: `Student ${i + 1}` }));
const baseCols = [{ header: 'Name', render: (r) => r.name }];
let rows20 = makeRows(20); // 3 pages at default pageSize = 8 (8, 8, 4)

// Scenario 9: Default pageSize = 8
let view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'all|all' });
assert.strictEqual(view.rowsRendered.length, 8, 'Default pageSize must remain 8');
assert(view.fullText.includes('Page 1 of 3'));

// Move to Page 2
view.nextBtn.props.onClick();
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'all|all' });
assert(view.fullText.includes('Page 2 of 3'), 'Should be on Page 2');

// Scenario 1: Page 2 survives an unrelated parent re-render
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'all|all' });
assert(view.fullText.includes('Page 2 of 3'), 'Unrelated re-render must preserve Page 2');

// Scenario 2: Page 2 survives a new array reference with identical records
view = render({ rows: [...rows20], columns: baseCols, searchKeys: ['name'], resetKey: 'all|all' });
assert(view.fullText.includes('Page 2 of 3'), 'Recreated rows array reference must preserve Page 2');

// Scenario 3: Changing search resets to Page 1
view.searchInput.props.onChange({ target: { value: 'Student 1' } });
view = render({ rows: [...rows20], columns: baseCols, searchKeys: ['name'], resetKey: 'all|all' });
assert(view.fullText.includes('Page 1 of 2'), 'Changing search must reset to Page 1');

// Move to Page 2 of filtered search results, then Scenario 4: Clearing search resets to Page 1
view.nextBtn.props.onClick();
view = render({ rows: [...rows20], columns: baseCols, searchKeys: ['name'], resetKey: 'all|all' });
assert(view.fullText.includes('Page 2 of 2'));
view.searchInput.props.onChange({ target: { value: '' } });
view = render({ rows: [...rows20], columns: baseCols, searchKeys: ['name'], resetKey: 'all|all' });
assert(view.fullText.includes('Page 1 of 3'), 'Clearing search must reset to Page 1');

// Scenario 5: Changing external filter resetKey resets from Page 2 to Page 1
view.nextBtn.props.onClick();
view = render({ rows: [...rows20], columns: baseCols, searchKeys: ['name'], resetKey: 'all|all' });
assert(view.fullText.includes('Page 2 of 3'));
view = render({ rows: [...rows20], columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
assert(view.fullText.includes('Page 1 of 3'), 'Changing resetKey must reset to Page 1');

// Scenario 6 & 7: Move to Page 3, shrink dataset to 12 records (2 pages) -> clamps to Page 2,
// and ONE click on Previous moves directly to Page 1
view.nextBtn.props.onClick();
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
view.nextBtn.props.onClick();
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
assert(view.fullText.includes('Page 3 of 3'), 'Should be on Page 3');

const rows12 = makeRows(12); // 2 pages (8, 4)
view = render({ rows: rows12, columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
assert(view.fullText.includes('Page 2 of 2'), 'Shrinking dataset must clamp Page 3 to Page 2');
assert.strictEqual(view.rowsRendered.length, 4);

view.prevBtn.props.onClick();
view = render({ rows: rows12, columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
assert(view.fullText.includes('Page 1 of 2'), 'Single Previous click after clamp must move to Page 1');

// Scenario 8: Page 2+ -> Empty dataset behaves safely without invalid pagination
view.nextBtn.props.onClick();
view = render({ rows: rows12, columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
assert(view.fullText.includes('Page 2 of 2'));
view = render({ rows: [], columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
assert.strictEqual(view.rowsRendered.length, 0);
assert.strictEqual(view.prevBtn, undefined, 'No pagination controls on empty dataset');
assert.strictEqual(view.nextBtn, undefined, 'No pagination controls on empty dataset');
const emptyNode = findNodes(view.tree, (n) => n.type === EmptyState)[0];
assert(emptyNode && emptyNode.props.title === 'No records found', 'EmptyState rendered safely');

// Scenario 10: Empty dataset -> Repopulated dataset restores valid Page 1 pagination
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
assert(view.fullText.includes('Page 1 of 3'), 'Repopulated dataset should start on Page 1 of 3');
assert.strictEqual(view.rowsRendered.length, 8);

// Scenario 11: Page 3 + simultaneous resetKey change + shrinkage to 2 pages -> MUST land on Page 1 (not Page 2)
view.nextBtn.props.onClick();
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
view.nextBtn.props.onClick();
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'class1|active' });
assert(view.fullText.includes('Page 3 of 3'), 'Should be on Page 3 before simultaneous resetKey + shrink');
view = render({ rows: rows12, columns: baseCols, searchKeys: ['name'], resetKey: 'class2|active' });
assert(view.fullText.includes('Page 1 of 2'), 'Simultaneous resetKey change + shrink must reset to Page 1, not Page 2');

// Scenario 12: Page 3 + simultaneous query change + shrinkage to 2 pages -> MUST land on Page 1 (not Page 2)
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'class2|active' });
view.nextBtn.props.onClick();
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'class2|active' });
view.nextBtn.props.onClick();
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'class2|active' });
assert(view.fullText.includes('Page 3 of 3'), 'Should be on Page 3 before simultaneous query + shrink');
view.searchInput.props.onChange({ target: { value: 'Student 1' } });
view = render({ rows: rows20, columns: baseCols, searchKeys: ['name'], resetKey: 'class2|active' });
assert(view.fullText.includes('Page 1 of 2'), 'Simultaneous query change + shrink must reset to Page 1, not Page 2');

console.log('DATATABLE_PAGINATION_RUNTIME_PASSED=12/12');
"""
    proc = subprocess.run(
        [node_bin, "-e", js_driver],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Node pagination test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "DATATABLE_PAGINATION_RUNTIME_PASSED=12/12" in proc.stdout


