"""
Phase 0015 (Stage 4) — Boarding Portal Visibility (Student & Parent Read-Only)
Security, tenant-isolation, feature-flag, and regression test suite.
"""
from __future__ import annotations

from datetime import date

import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    AcademicYear,
    BoardingAllocation,
    BoardingBed,
    BoardingHouse,
    BoardingRoom,
    Parent,
    ParentStudent,
    School,
    SchoolClass,
    Student,
    Teacher,
    Term,
    User,
)


def _login(client, username: str, password: str = "Pass1234!"):
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"Login failed for {username}: {resp.get_data(as_text=True)}"
    return resp


def _logout(client):
    client.post("/api/auth/logout")


@pytest.fixture
def portal_boarding_env(tmp_path):
    db_file = tmp_path / "phase0015_stage4_boarding.db"
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
            "SECRET_KEY": "test-phase0015-stage4-boarding-key",
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
        }
    )

    with app.app_context():
        db.create_all()
        pw = generate_password_hash("Pass1234!")

        sch_a = School(
            name="Kafue Boarding Secondary",
            subdomain="kafue-stage4",
            email="admin@kafue-stage4.zm",
            boarding_enabled=True,
        )
        sch_b = School(
            name="Kitwe Boarding Academy",
            subdomain="kitwe-stage4",
            email="admin@kitwe-stage4.zm",
            boarding_enabled=True,
        )
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        ay_a = AcademicYear(school_id=sch_a.id, year="2026")
        ay_b = AcademicYear(school_id=sch_b.id, year="2026")
        db.session.add_all([ay_a, ay_b])
        db.session.flush()

        term_a = Term(
            school_id=sch_a.id,
            academic_year_id=ay_a.id,
            name="Term 1",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 4, 30),
            is_active=True,
        )
        term_b = Term(
            school_id=sch_b.id,
            academic_year_id=ay_b.id,
            name="Term 1",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 4, 30),
            is_active=True,
        )
        db.session.add_all([term_a, term_b])
        db.session.flush()

        cls_a1 = SchoolClass(school_id=sch_a.id, name="Grade 10A")
        cls_a2 = SchoolClass(school_id=sch_a.id, name="Grade 11B")
        cls_b1 = SchoolClass(school_id=sch_b.id, name="Grade 12A")
        db.session.add_all([cls_a1, cls_a2, cls_b1])
        db.session.flush()

        admin_a = User(school_id=sch_a.id, username="st4_admin_a", email="adm_a@k.zm", password_hash=pw, role="admin", is_verified=True)
        admin_b = User(school_id=sch_b.id, username="st4_admin_b", email="adm_b@k.zm", password_hash=pw, role="admin", is_verified=True)
        tch_a = User(school_id=sch_a.id, username="st4_tch_a", email="tch_a@k.zm", password_hash=pw, role="teacher", is_verified=True)

        # School A students:
        # s1: active allocation + historical checked-out allocation
        # s2: active allocation (same school, different student; linked to parent_multi? no, unrelated to parent_one)
        # s3: no allocation (linked as 2nd child of parent_multi)
        stu1_u = User(school_id=sch_a.id, username="KAF-001", email="s1@k.zm", password_hash=pw, role="student", is_verified=True)
        stu2_u = User(school_id=sch_a.id, username="KAF-002", email="s2@k.zm", password_hash=pw, role="student", is_verified=True)
        stu3_u = User(school_id=sch_a.id, username="KAF-003", email="s3@k.zm", password_hash=pw, role="student", is_verified=True)

        # School B student:
        stu_b_u = User(school_id=sch_b.id, username="KIT-001", email="sb@k.zm", password_hash=pw, role="student", is_verified=True)

        # Parents in School A:
        # par_single: linked only to s1
        # par_multi: linked to s1 (allocated) and s3 (unallocated)
        # par_empty: linked to no children
        par_single_u = User(school_id=sch_a.id, username="st4_par_single", email="ps@k.zm", password_hash=pw, role="parent", is_verified=True)
        par_multi_u = User(school_id=sch_a.id, username="st4_par_multi", email="pm@k.zm", password_hash=pw, role="parent", is_verified=True)
        par_empty_u = User(school_id=sch_a.id, username="st4_par_empty", email="pe@k.zm", password_hash=pw, role="parent", is_verified=True)

        db.session.add_all([
            admin_a, admin_b, tch_a,
            stu1_u, stu2_u, stu3_u, stu_b_u,
            par_single_u, par_multi_u, par_empty_u,
        ])
        db.session.flush()

        t1 = Teacher(school_id=sch_a.id, user_id=tch_a.id, staff_no="T-01", first_name="Mary", last_name="Tembo")
        s1 = Student(school_id=sch_a.id, user_id=stu1_u.id, admission_no="KAF-001", first_name="Chanda", last_name="Mulenga", class_id=cls_a1.id)
        s2 = Student(school_id=sch_a.id, user_id=stu2_u.id, admission_no="KAF-002", first_name="Bwalya", last_name="Phiri", class_id=cls_a1.id)
        s3 = Student(school_id=sch_a.id, user_id=stu3_u.id, admission_no="KAF-003", first_name="Mwansa", last_name="Mulenga", class_id=cls_a2.id)
        sb = Student(school_id=sch_b.id, user_id=stu_b_u.id, admission_no="KIT-001", first_name="Mutale", last_name="Banda", class_id=cls_b1.id)

        p_single = Parent(school_id=sch_a.id, user_id=par_single_u.id, first_name="Grace", last_name="Mulenga")
        p_multi = Parent(school_id=sch_a.id, user_id=par_multi_u.id, first_name="Joseph", last_name="Mulenga")
        p_empty = Parent(school_id=sch_a.id, user_id=par_empty_u.id, first_name="Lombe", last_name="Zulu")

        db.session.add_all([t1, s1, s2, s3, sb, p_single, p_multi, p_empty])
        db.session.flush()

        db.session.add_all([
            ParentStudent(school_id=sch_a.id, parent_id=p_single.id, student_id=s1.id),
            ParentStudent(school_id=sch_a.id, parent_id=p_multi.id, student_id=s1.id),
            ParentStudent(school_id=sch_a.id, parent_id=p_multi.id, student_id=s3.id),
        ])

        # Boarding setup — School A
        house_a = BoardingHouse(
            school_id=sch_a.id,
            name="Zambezi House",
            code="ZAM",
            gender_policy="boys",
            warden_name="Mr. Kelvin Banda",
        )
        house_a_old = BoardingHouse(
            school_id=sch_a.id,
            name="Kafue House",
            code="KAF",
            gender_policy="boys",
            warden_name="Mr. Patrick Mwale",
        )
        db.session.add_all([house_a, house_a_old])
        db.session.flush()

        room_a1 = BoardingRoom(school_id=sch_a.id, house_id=house_a.id, room_number="101", floor="Ground", capacity=2)
        room_a_old = BoardingRoom(school_id=sch_a.id, house_id=house_a_old.id, room_number="005", floor="Ground", capacity=2)
        db.session.add_all([room_a1, room_a_old])
        db.session.flush()

        bed_a1 = BoardingBed(school_id=sch_a.id, house_id=house_a.id, room_id=room_a1.id, bed_code="101-A")
        bed_a2 = BoardingBed(school_id=sch_a.id, house_id=house_a.id, room_id=room_a1.id, bed_code="101-B")
        bed_a_old = BoardingBed(school_id=sch_a.id, house_id=house_a_old.id, room_id=room_a_old.id, bed_code="005-A")
        db.session.add_all([bed_a1, bed_a2, bed_a_old])
        db.session.flush()

        # s1 active + historical
        alloc_s1_old = BoardingAllocation(
            school_id=sch_a.id,
            student_id=s1.id,
            house_id=house_a_old.id,
            room_id=room_a_old.id,
            bed_id=bed_a_old.id,
            academic_year_id=ay_a.id,
            term_id=term_a.id,
            check_in_date=date(2025, 9, 1),
            check_out_date=date(2025, 12, 10),
            status="checked_out",
            allocated_by_user_id=admin_a.id,
            checked_out_by_user_id=admin_a.id,
            notes="End of term checkout",
        )
        alloc_s1_active = BoardingAllocation(
            school_id=sch_a.id,
            student_id=s1.id,
            house_id=house_a.id,
            room_id=room_a1.id,
            bed_id=bed_a1.id,
            academic_year_id=ay_a.id,
            term_id=term_a.id,
            check_in_date=date(2026, 1, 12),
            status="active",
            allocated_by_user_id=admin_a.id,
            notes="Lower bunk near window",
        )
        # s2 active (unrelated student in same room)
        alloc_s2_active = BoardingAllocation(
            school_id=sch_a.id,
            student_id=s2.id,
            house_id=house_a.id,
            room_id=room_a1.id,
            bed_id=bed_a2.id,
            academic_year_id=ay_a.id,
            term_id=term_a.id,
            check_in_date=date(2026, 1, 13),
            status="active",
            allocated_by_user_id=admin_a.id,
            notes="Confidential s2 note",
        )

        # Boarding setup — School B
        house_b = BoardingHouse(
            school_id=sch_b.id,
            name="Copperbelt House",
            code="COP",
            gender_policy="mixed",
            warden_name="Mrs. Chipo Lungu",
        )
        db.session.add(house_b)
        db.session.flush()
        room_b1 = BoardingRoom(school_id=sch_b.id, house_id=house_b.id, room_number="B-201", floor="2nd", capacity=2)
        db.session.add(room_b1)
        db.session.flush()
        bed_b1 = BoardingBed(school_id=sch_b.id, house_id=house_b.id, room_id=room_b1.id, bed_code="B201-1")
        db.session.add(bed_b1)
        db.session.flush()
        alloc_sb = BoardingAllocation(
            school_id=sch_b.id,
            student_id=sb.id,
            house_id=house_b.id,
            room_id=room_b1.id,
            bed_id=bed_b1.id,
            academic_year_id=ay_b.id,
            term_id=term_b.id,
            check_in_date=date(2026, 1, 14),
            status="active",
            allocated_by_user_id=admin_b.id,
        )

        db.session.add_all([alloc_s1_old, alloc_s1_active, alloc_s2_active, alloc_sb])
        db.session.commit()

        ids = {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "s1_id": s1.id,
            "s2_id": s2.id,
            "s3_id": s3.id,
            "sb_id": sb.id,
        }

    return app, app.test_client(), ids


# ==============================================================================
#  STUDENT PORTAL TESTS
# ==============================================================================

def test_student_views_own_active_allocation_and_history(portal_boarding_env):
    _, client, ids = portal_boarding_env
    _login(client, "KAF-001")

    res = client.get("/api/student/boarding")
    assert res.status_code == 200
    body = res.get_json()
    assert body["boarding_enabled"] is True
    assert body["student"]["id"] == ids["s1_id"]
    assert body["student"]["full_name"] == "Chanda Mulenga"
    assert body["student"]["admission_no"] == "KAF-001"
    assert body["student"]["class_name"] == "Grade 10A"

    active = body["active_allocation"]
    assert active is not None
    assert active["house_name"] == "Zambezi House"
    assert active["house_code"] == "ZAM"
    assert active["gender_policy"] == "boys"
    assert active["warden_name"] == "Mr. Kelvin Banda"
    assert active["room_number"] == "101"
    assert active["floor"] == "Ground"
    assert active["bed_code"] == "101-A"
    assert active["status"] == "active"
    assert active["check_in_date"] == "2026-01-12"
    assert active["academic_year_name"] == "2026"
    assert active["term_name"] == "Term 1"
    assert active["notes"] == "Lower bunk near window"

    # Privacy check: no internal admin fields or roommate details exposed
    for forbidden_key in ("allocated_by_user_id", "allocated_by_name", "checked_out_by_user_id", "checked_out_by_name", "roommates"):
        assert forbidden_key not in active
    assert "Bwalya" not in res.get_data(as_text=True)
    assert "Confidential s2 note" not in res.get_data(as_text=True)

    # Own history preserved
    assert len(body["history"]) == 1
    assert body["history"][0]["house_name"] == "Kafue House"
    assert body["history"][0]["status"] == "checked_out"


def test_student_without_allocation_receives_safe_empty_response(portal_boarding_env):
    _, client, ids = portal_boarding_env
    _login(client, "KAF-003")

    res = client.get("/api/student/boarding")
    assert res.status_code == 200
    body = res.get_json()
    assert body["boarding_enabled"] is True
    assert body["student"]["id"] == ids["s3_id"]
    assert body["active_allocation"] is None
    assert body["history"] == []


def test_student_cannot_access_another_student_or_other_school_records(portal_boarding_env):
    _, client, ids = portal_boarding_env
    _login(client, "KAF-001")

    # Query params attempting to spoof another student or school are ignored
    res = client.get(f"/api/student/boarding?student_id={ids['s2_id']}&school_id={ids['school_b_id']}")
    assert res.status_code == 200
    body = res.get_json()
    assert body["student"]["id"] == ids["s1_id"]
    assert body["active_allocation"]["bed_code"] == "101-A"
    assert "Copperbelt House" not in res.get_data(as_text=True)
    assert "101-B" not in res.get_data(as_text=True)

    # Student cannot access parent or admin boarding endpoints
    assert client.get("/api/parent/boarding").status_code == 403
    assert client.get(f"/api/parent/children/{ids['s2_id']}/boarding").status_code == 403
    assert client.get("/api/boarding/allocations").status_code == 403


def test_student_blocked_when_boarding_disabled(portal_boarding_env):
    app, client, ids = portal_boarding_env
    with app.app_context():
        sch_a = db.session.get(School, ids["school_a_id"])
        sch_a.boarding_enabled = False
        db.session.commit()

    _login(client, "KAF-001")
    res = client.get("/api/student/boarding")
    assert res.status_code == 403
    assert res.get_json()["code"] == "BOARDING_DISABLED"


def test_student_cannot_modify_accommodation_through_portal_endpoint(portal_boarding_env):
    _, client, _ = portal_boarding_env
    _login(client, "KAF-001")

    for method in (client.post, client.put, client.patch, client.delete):
        resp = method("/api/student/boarding", json={"bed_id": 1})
        assert resp.status_code == 405


# ==============================================================================
#  PARENT PORTAL TESTS
# ==============================================================================

def test_parent_views_single_linked_child_accommodation(portal_boarding_env):
    _, client, ids = portal_boarding_env
    _login(client, "st4_par_single")

    res = client.get("/api/parent/boarding")
    assert res.status_code == 200
    body = res.get_json()
    assert body["boarding_enabled"] is True
    assert len(body["children"]) == 1
    child = body["children"][0]
    assert child["student_id"] == ids["s1_id"]
    assert child["student_name"] == "Chanda Mulenga"
    assert child["admission_no"] == "KAF-001"
    assert child["class_name"] == "Grade 10A"
    assert child["active_allocation"]["house_name"] == "Zambezi House"
    assert child["active_allocation"]["room_number"] == "101"
    assert child["active_allocation"]["bed_code"] == "101-A"
    assert child["active_allocation"]["status"] == "active"
    assert len(child["history"]) == 1

    # Single-child endpoint also works for linked child
    res_one = client.get(f"/api/parent/children/{ids['s1_id']}/boarding")
    assert res_one.status_code == 200
    assert res_one.get_json()["active_allocation"]["bed_code"] == "101-A"

    # Privacy check: no roommate or internal admin fields
    raw = res.get_data(as_text=True)
    assert "Bwalya" not in raw
    assert "allocated_by_user_id" not in raw
    assert "checked_out_by_user_id" not in raw


def test_parent_views_multiple_linked_children_separately(portal_boarding_env):
    _, client, ids = portal_boarding_env
    _login(client, "st4_par_multi")

    res = client.get("/api/parent/boarding")
    assert res.status_code == 200
    body = res.get_json()
    assert len(body["children"]) == 2

    by_id = {c["student_id"]: c for c in body["children"]}
    assert set(by_id.keys()) == {ids["s1_id"], ids["s3_id"]}

    # Child 1 has active allocation
    assert by_id[ids["s1_id"]]["student_name"] == "Chanda Mulenga"
    assert by_id[ids["s1_id"]]["active_allocation"]["house_name"] == "Zambezi House"
    assert by_id[ids["s1_id"]]["active_allocation"]["bed_code"] == "101-A"

    # Child 2 has no active allocation (handled gracefully)
    assert by_id[ids["s3_id"]]["student_name"] == "Mwansa Mulenga"
    assert by_id[ids["s3_id"]]["active_allocation"] is None
    assert by_id[ids["s3_id"]]["history"] == []


def test_parent_without_linked_children_receives_safe_empty_response(portal_boarding_env):
    _, client, _ = portal_boarding_env
    _login(client, "st4_par_empty")

    res = client.get("/api/parent/boarding")
    assert res.status_code == 200
    body = res.get_json()
    assert body["boarding_enabled"] is True
    assert body["children"] == []


def test_parent_cannot_access_unrelated_or_cross_school_student(portal_boarding_env):
    _, client, ids = portal_boarding_env
    _login(client, "st4_par_single")

    # Unrelated student in the SAME school -> 403
    res_unrel = client.get(f"/api/parent/children/{ids['s2_id']}/boarding")
    assert res_unrel.status_code == 403
    assert res_unrel.get_json()["code"] == "FORBIDDEN_STUDENT"

    # Student in ANOTHER school -> 403
    res_other_school = client.get(f"/api/parent/children/{ids['sb_id']}/boarding")
    assert res_other_school.status_code == 403
    assert res_other_school.get_json()["code"] == "FORBIDDEN_STUDENT"

    # Spoofed query params on /api/parent/boarding do not leak other students or schools
    res_spoof = client.get(f"/api/parent/boarding?student_id={ids['s2_id']}&school_id={ids['school_b_id']}")
    assert res_spoof.status_code == 200
    returned_ids = [c["student_id"] for c in res_spoof.get_json()["children"]]
    assert returned_ids == [ids["s1_id"]]
    assert "Copperbelt House" not in res_spoof.get_data(as_text=True)


def test_parent_blocked_when_boarding_disabled(portal_boarding_env):
    app, client, ids = portal_boarding_env
    with app.app_context():
        sch_a = db.session.get(School, ids["school_a_id"])
        sch_a.boarding_enabled = False
        db.session.commit()

    _login(client, "st4_par_single")
    r1 = client.get("/api/parent/boarding")
    assert r1.status_code == 403
    assert r1.get_json()["code"] == "BOARDING_DISABLED"

    r2 = client.get(f"/api/parent/children/{ids['s1_id']}/boarding")
    assert r2.status_code == 403
    assert r2.get_json()["code"] == "BOARDING_DISABLED"


def test_parent_cannot_modify_accommodation_or_access_admin_routes(portal_boarding_env):
    _, client, ids = portal_boarding_env
    _login(client, "st4_par_single")

    for url in ("/api/parent/boarding", f"/api/parent/children/{ids['s1_id']}/boarding"):
        for method in (client.post, client.put, client.patch, client.delete):
            resp = method(url, json={"bed_id": 1})
            assert resp.status_code == 405

    # Cannot access admin boarding or staff roll-call routes
    assert client.get("/api/boarding/dashboard").status_code == 403
    assert client.get("/api/boarding/allocations").status_code == 403
    assert client.get("/api/staff-roll-call/summary").status_code == 403


# ==============================================================================
#  AUTHENTICATION, CROSS-ROLE & ADMIN PRESERVATION
# ==============================================================================

def test_unauthenticated_and_cross_role_access_rejected(portal_boarding_env):
    _, client, ids = portal_boarding_env

    # Unauthenticated -> 401 (or 302 redirect to login for non-JSON requests)
    assert client.get("/api/student/boarding").status_code in (401, 302)
    assert client.get("/api/parent/boarding").status_code in (401, 302)
    assert client.get(f"/api/parent/children/{ids['s1_id']}/boarding").status_code in (401, 302)

    # Teacher cannot call student/parent boarding routes
    _login(client, "st4_tch_a")
    assert client.get("/api/student/boarding").status_code == 403
    assert client.get("/api/parent/boarding").status_code == 403
    _logout(client)

    # Admin still has full access to /api/boarding/*
    _login(client, "st4_admin_a")
    dash = client.get("/api/boarding/dashboard")
    assert dash.status_code == 200
    assert dash.get_json()["summary"]["occupied_beds"] == 2
