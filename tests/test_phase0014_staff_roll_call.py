"""
Phase 0014 — Feature B: Full-Time Staff Directory & Daily Roll Call Automated Test Suite.
"""
from __future__ import annotations

import concurrent.futures

import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    LibraryStaffPermission,
    Parent,
    School,
    StaffAttendanceAuditLog,
    StaffAttendanceRecord,
    Student,
    Teacher,
    User,
)


def _login(client, username: str, password: str = "Pass1234!"):
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"Login failed for {username}: {resp.get_data(as_text=True)}"
    return resp


def _logout(client):
    client.post("/api/auth/logout")


@pytest.fixture
def staff_env(tmp_path):
    db_file = tmp_path / "phase0014_staff.db"
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
            "SECRET_KEY": "test-phase0014-staff-key",
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
        }
    )
    with app.app_context():
        db.create_all()
        pw = generate_password_hash("Pass1234!")

        sch_a = School(name="Lusaka High", subdomain="lusaka-high", email="admin@lhigh.zm")
        sch_b = School(name="Kitwe Academy", subdomain="kitwe-acad", email="admin@kitwe.zm")
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        admin_a1 = User(school_id=sch_a.id, username="stf_admin_a1", email="a1@lhigh.zm", password_hash=pw, role="admin", is_verified=True)
        admin_a2 = User(school_id=sch_a.id, username="stf_admin_a2", email="a2@lhigh.zm", password_hash=pw, role="admin", is_verified=True)
        admin_b = User(school_id=sch_b.id, username="stf_admin_b", email="b@kitwe.zm", password_hash=pw, role="admin", is_verified=True)
        tch1_u = User(school_id=sch_a.id, username="stf_tch_1", email="t1@lhigh.zm", password_hash=pw, role="teacher", is_verified=True)
        lib_u = User(school_id=sch_a.id, username="stf_lib_1", email="lib@lhigh.zm", password_hash=pw, role="teacher", is_verified=True)
        stu_u = User(school_id=sch_a.id, username="LSH-001", email="s@lhigh.zm", password_hash=pw, role="student", is_verified=True)
        par_u = User(school_id=sch_a.id, username="stf_par_1", email="p@lhigh.zm", password_hash=pw, role="parent", is_verified=True)
        db.session.add_all([admin_a1, admin_a2, admin_b, tch1_u, lib_u, stu_u, par_u])
        db.session.flush()

        t1 = Teacher(school_id=sch_a.id, user_id=tch1_u.id, staff_no="TCH-101", first_name="Joseph", last_name="Mwansa", subject_specialization="Mathematics")
        t_lib = Teacher(school_id=sch_a.id, user_id=lib_u.id, staff_no="TCH-102", first_name="Esther", last_name="Banda", subject_specialization="English")
        db.session.add_all([t1, t_lib])
        db.session.add(LibraryStaffPermission(school_id=sch_a.id, user_id=lib_u.id, granted_by_user_id=admin_a1.id, is_active=True))
        db.session.add(Student(school_id=sch_a.id, user_id=stu_u.id, admission_no="LSH-001", first_name="Kabwe", last_name="Lungu"))
        db.session.add(Parent(school_id=sch_a.id, user_id=par_u.id, first_name="Peter", last_name="Lungu"))
        db.session.commit()

        ids = {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "admin_a1_uid": admin_a1.id,
            "t1_id": t1.id,
            "t_lib_id": t_lib.id,
        }
    return app, app.test_client(), ids


def test_01_staff_directory_sync_librarian_detection_and_eligibility(staff_env):
    _, client, ids = staff_env
    _login(client, "stf_admin_a1")

    # 1. Explicit employment_type required (no automatic full-time classification)
    no_type = client.post("/api/staff-roll-call/staff", json={"staff_no": "EMP-01", "first_name": "Grace", "last_name": "Phiri", "staff_category": "accounts_finance"})
    assert no_type.status_code == 400
    assert no_type.get_json()["code"] == "EMPLOYMENT_TYPE_REQUIRED"

    # 2. Register non-teaching full-time & part-time/casual staff without creating separate logins
    bursar = client.post(
        "/api/staff-roll-call/staff",
        json={
            "staff_no": "ACC-001",
            "first_name": "Grace",
            "last_name": "Phiri",
            "staff_category": "accounts_finance",
            "job_title": "School Bursar",
            "employment_type": "full_time",
            "roll_call_eligible": True,
        },
    )
    assert bursar.status_code == 201
    assert bursar.get_json()["staff"]["currently_eligible"] is True
    assert bursar.get_json()["staff"]["user_id"] is None

    casual = client.post(
        "/api/staff-roll-call/staff",
        json={
            "staff_no": "SUP-002",
            "first_name": "David",
            "last_name": "Zulu",
            "staff_category": "support",
            "job_title": "Casual Gardener",
            "employment_type": "casual",
            "roll_call_eligible": True,  # Must be forced False because casual!
        },
    )
    assert casual.status_code == 201
    assert casual.get_json()["staff"]["roll_call_eligible"] is False
    assert casual.get_json()["staff"]["currently_eligible"] is False

    # 3. Idempotent sync preview identifies unlinked teachers + librarian flag without creating records
    prev = client.post("/api/staff-roll-call/staff/sync-existing", json={})
    assert prev.status_code == 200
    cands = prev.get_json()["candidates"]
    assert len(cands) == 2
    lib_cand = next(c for c in cands if c["teacher_id"] == ids["t_lib_id"])
    assert lib_cand["is_librarian"] is True
    assert lib_cand["suggested_category"] == "librarian"

    # Sync confirm rejects missing employment_type
    bad_sync = client.post("/api/staff-roll-call/staff/sync-existing", json={"confirm": True, "items": [{"teacher_id": ids["t1_id"]}]})
    assert bad_sync.status_code == 400

    # Confirm sync with explicit classifications: t_lib = full_time (eligible), t1 = part_time (excluded)
    conf = client.post(
        "/api/staff-roll-call/staff/sync-existing",
        json={
            "confirm": True,
            "items": [
                {"teacher_id": ids["t_lib_id"], "employment_type": "full_time", "roll_call_eligible": True},
                {"teacher_id": ids["t1_id"], "employment_type": "part_time", "roll_call_eligible": True},
            ],
        },
    )
    assert conf.status_code == 201
    assert conf.get_json()["created_count"] == 2

    # Second sync is idempotent (0 new records created, 2 skipped)
    conf2 = client.post(
        "/api/staff-roll-call/staff/sync-existing",
        json={"confirm": True, "items": [{"teacher_id": ids["t_lib_id"], "employment_type": "full_time"}]},
    )
    assert conf2.status_code == 201
    assert conf2.get_json()["created_count"] == 0
    assert conf2.get_json()["skipped_count"] == 1

    # Daily roll call includes ONLY active full-time eligible staff (Bursar + Librarian = 2, excludes Casual & Part-Time Teacher)
    daily = client.get("/api/staff-roll-call/daily?date=2026-03-10").get_json()
    assert daily["summary"]["eligible_count"] == 2
    assert daily["summary"]["unmarked_count"] == 2
    _logout(client)


def test_02_daily_roll_call_statuses_corrections_audit_departure_and_reports(staff_env):
    app, client, _ = staff_env
    _login(client, "stf_admin_a1")

    staff_ids = []
    for idx, (cat, fname) in enumerate([
        ("teaching", "Alice"),
        ("librarian", "Brenda"),
        ("administration", "Charles"),
        ("accounts_finance", "Dora"),
        ("support", "Edwin"),
    ], start=1):
        r = client.post(
            "/api/staff-roll-call/staff",
            json={
                "staff_no": f"FT-00{idx}",
                "first_name": fname,
                "last_name": "Mwanza",
                "staff_category": cat,
                "employment_type": "full_time",
                "roll_call_eligible": True,
            },
        )
        assert r.status_code == 201
        staff_ids.append(r.get_json()["staff"]["id"])

    # Mark all 5 statuses in one daily roll call
    save = client.post(
        "/api/staff-roll-call/daily",
        json={
            "attendance_date": "2026-03-11",
            "entries": [
                {"staff_member_id": staff_ids[0], "status": "Present", "arrival_time": "07:20", "remarks": "On time"},
                {"staff_member_id": staff_ids[1], "status": "Late", "arrival_time": "08:15", "remarks": "Traffic"},
                {"staff_member_id": staff_ids[2], "status": "Absent"},
                {"staff_member_id": staff_ids[3], "status": "Excused", "remarks": "Bank errand"},
                {"staff_member_id": staff_ids[4], "status": "Sick", "remarks": "Medical note"},
            ],
        },
    )
    assert save.status_code == 201
    s_sum = save.get_json()["summary"]
    assert s_sum["present_count"] == 1
    assert s_sum["late_count"] == 1
    assert s_sum["absent_count"] == 1
    assert s_sum["excused_count"] == 1
    assert s_sum["sick_count"] == 1
    assert s_sum["unmarked_count"] == 0

    # Find Charles's Absent record and test mandatory correction reason + audit trail
    daily = client.get("/api/staff-roll-call/daily?date=2026-03-11").get_json()
    charles_rec = next(r["record"] for r in daily["rows"] if r["staff"]["id"] == staff_ids[2])

    # Correction without reason rejected (400)
    no_reason = client.put(f"/api/staff-roll-call/records/{charles_rec['id']}", json={"status": "Excused", "reason": ""})
    assert no_reason.status_code == 400
    assert no_reason.get_json()["code"] == "CORRECTION_REASON_REQUIRED"

    # Correction with reason creates StaffAttendanceAuditLog
    corr = client.put(
        f"/api/staff-roll-call/records/{charles_rec['id']}",
        json={"status": "Excused", "remarks": "Approved official leave", "reason": "Submitted leave slip"},
    )
    assert corr.status_code == 200
    assert corr.get_json()["audit"]["previous_status"] == "Absent"
    assert corr.get_json()["audit"]["new_status"] == "Excused"

    with app.app_context():
        assert StaffAttendanceAuditLog.query.filter_by(attendance_record_id=charles_rec["id"]).count() == 1

    # Staff member leaving (resigned) is excluded from future roll call while history is preserved
    dep = client.put(f"/api/staff-roll-call/staff/{staff_ids[4]}", json={"employment_status": "resigned", "left_at": "2026-03-12"})
    assert dep.status_code == 200
    assert dep.get_json()["staff"]["roll_call_eligible"] is False
    assert dep.get_json()["staff"]["currently_eligible"] is False

    next_day = client.get("/api/staff-roll-call/daily?date=2026-03-13").get_json()
    assert next_day["summary"]["eligible_count"] == 4
    hist = client.get(f"/api/staff-roll-call/history?staff_member_id={staff_ids[4]}").get_json()["records"]
    assert len(hist) == 1 and hist[0]["status"] == "Sick"

    # Daily, weekly, monthly summaries & CSV reports
    for p in ("daily", "weekly", "monthly"):
        sm_r = client.get(f"/api/staff-roll-call/summary?period={p}&date=2026-03-11")
        assert sm_r.status_code == 200
        assert sm_r.get_json()["total_marks"] == 5
    for rt in ("daily_register", "weekly_summary", "monthly_summary", "staff_history"):
        assert client.get(f"/api/staff-roll-call/reports/{rt}?date=2026-03-11").status_code == 200
        csv_r = client.get(f"/api/staff-roll-call/reports/{rt}?date=2026-03-11&format=csv")
        assert csv_r.status_code == 200 and "text/csv" in csv_r.content_type
    _logout(client)


def test_03_self_marking_prevention_concurrency_role_security_and_isolation(staff_env):
    app, client, ids = staff_env

    # Register Admin A1 as a full-time staff member (linked to admin_a1_uid)
    _login(client, "stf_admin_a1")
    self_sm = client.post(
        "/api/staff-roll-call/staff",
        json={
            "staff_no": "ADM-001",
            "user_id": ids["admin_a1_uid"],
            "first_name": "Head",
            "last_name": "Admin",
            "staff_category": "administration",
            "employment_type": "full_time",
            "roll_call_eligible": True,
        },
    )
    assert self_sm.status_code == 201
    self_sm_id = self_sm.get_json()["staff"]["id"]

    # Admin A1 CANNOT mark their own attendance (403 SELF_ATTENDANCE_FORBIDDEN)
    self_mark = client.post(
        "/api/staff-roll-call/daily",
        json={"attendance_date": "2026-03-15", "entries": [{"staff_member_id": self_sm_id, "status": "Present"}]},
    )
    assert self_mark.status_code == 403
    assert self_mark.get_json()["code"] == "SELF_ATTENDANCE_FORBIDDEN"
    _logout(client)

    # Admin A2 (another authorized school admin) CAN mark Admin A1's attendance
    _login(client, "stf_admin_a2")
    other_mark = client.post(
        "/api/staff-roll-call/daily",
        json={"attendance_date": "2026-03-15", "entries": [{"staff_member_id": self_sm_id, "status": "Present", "arrival_time": "07:30"}]},
    )
    assert other_mark.status_code == 201
    _logout(client)

    # Concurrent marking for the same staff & date never creates duplicate records
    def _concurrent_mark(_):
        c = app.test_client()
        _login(c, "stf_admin_a2")
        return c.post(
            "/api/staff-roll-call/daily",
            json={"attendance_date": "2026-03-16", "entries": [{"staff_member_id": self_sm_id, "status": "Present"}]},
        ).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        codes = list(pool.map(_concurrent_mark, range(3)))
    assert all(c in (201, 409) for c in codes)
    with app.app_context():
        assert StaffAttendanceRecord.query.filter_by(staff_member_id=self_sm_id, attendance_date=db.func.date("2026-03-16")).count() == 1

    # Role security: teacher, librarian, student, parent all denied (403)
    for uname in ("stf_tch_1", "stf_lib_1", "LSH-001", "stf_par_1"):
        _login(client, uname)
        assert client.get("/api/staff-roll-call/daily").status_code == 403
        assert client.post("/api/staff-roll-call/staff", json={"staff_no": "X", "first_name": "A", "last_name": "B", "employment_type": "full_time"}).status_code == 403
        _logout(client)

    # Cross-school isolation: School B admin cannot see/edit School A staff (404)
    _login(client, "stf_admin_b")
    assert client.put(f"/api/staff-roll-call/staff/{self_sm_id}", json={"job_title": "Hacked"}).status_code == 404
    assert client.post(
        "/api/staff-roll-call/daily",
        json={"attendance_date": "2026-03-17", "entries": [{"staff_member_id": self_sm_id, "status": "Present"}]},
    ).status_code == 404
    _logout(client)


def test_04_concurrent_sync_pagination_and_mobile_register_guards(staff_env):
    from pathlib import Path
    from models import StaffMember

    app, client, ids = staff_env

    # 1. Concurrent staff synchronisation for the same teacher -> zero HTTP 500s, exactly 1 StaffMember created
    def _sync_worker(_):
        c = app.test_client()
        _login(c, "stf_admin_a1")
        return c.post(
            "/api/staff-roll-call/staff/sync-existing",
            json={
                "confirm": True,
                "items": [{"teacher_id": ids["t1_id"], "employment_type": "full_time", "roll_call_eligible": True}],
            },
        ).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        sync_codes = list(pool.map(_sync_worker, range(3)))
    assert all(c in (201, 409) for c in sync_codes)
    with app.app_context():
        assert StaffMember.query.filter_by(school_id=ids["school_a_id"], teacher_id=ids["t1_id"]).count() == 1

    # 2. Staff Directory pagination & eligible_only filter (does not expose ineligible staff)
    _login(client, "stf_admin_a1")
    for idx, (emp_t, elig) in enumerate([
        ("full_time", True),
        ("full_time", True),
        ("part_time", False),
        ("casual", False),
    ], start=1):
        assert client.post(
            "/api/staff-roll-call/staff",
            json={
                "staff_no": f"PAG-00{idx}",
                "first_name": f"Staff{idx}",
                "last_name": "Demo",
                "staff_category": "support",
                "employment_type": emp_t,
                "roll_call_eligible": elig,
            },
        ).status_code == 201

    p1 = client.get("/api/staff-roll-call/staff?page=1&per_page=2").get_json()
    p2 = client.get("/api/staff-roll-call/staff?page=2&per_page=2").get_json()
    assert len(p1["staff"]) == 2 and len(p2["staff"]) == 2
    assert p1["pagination"]["total"] == 5 and p1["pagination"]["pages"] == 3
    assert {s["id"] for s in p1["staff"]}.isdisjoint({s["id"] for s in p2["staff"]})

    elig_p = client.get("/api/staff-roll-call/staff?eligible_only=1&page=1&per_page=10").get_json()
    assert elig_p["pagination"]["total"] == 3
    assert all(s["currently_eligible"] is True for s in elig_p["staff"])
    _logout(client)

    # 3. Mobile card view & pagination controls verified in StaffRollCallPanel.tsx
    root = Path(__file__).resolve().parents[1]
    stf_tsx = (root / "frontend" / "src" / "components" / "StaffRollCallPanel.tsx").read_text(encoding="utf-8")
    assert "d-md-none" in stf_tsx
    assert "Correct Attendance" in stf_tsx
    assert "dirPagination.pages > 1" in stf_tsx
