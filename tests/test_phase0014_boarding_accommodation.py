"""
Phase 0014 — Feature A: Boarding Accommodation Management Automated Test Suite.
"""
from __future__ import annotations

import concurrent.futures
import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    BoardingAllocation,
    LibraryStaffPermission,
    Parent,
    School,
    SchoolClass,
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
def boarding_env(tmp_path):
    db_file = tmp_path / "phase0014_boarding.db"
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
            "SECRET_KEY": "test-phase0014-boarding-key",
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
        }
    )
    with app.app_context():
        db.create_all()
        pw = generate_password_hash("Pass1234!")

        sch_a = School(name="Kafue Boys Secondary", subdomain="kafue-boys", email="admin@kafue.zm")
        sch_b = School(name="Ndola Day School", subdomain="ndola-day", email="admin@ndola.zm")
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        cls_a = SchoolClass(school_id=sch_a.id, name="Grade 10A")
        cls_b = SchoolClass(school_id=sch_b.id, name="Grade 10B")
        db.session.add_all([cls_a, cls_b])
        db.session.flush()

        admin_a = User(school_id=sch_a.id, username="brd_admin_a", email="a@kafue.zm", password_hash=pw, role="admin", is_verified=True)
        admin_b = User(school_id=sch_b.id, username="brd_admin_b", email="b@ndola.zm", password_hash=pw, role="admin", is_verified=True)
        tch_u = User(school_id=sch_a.id, username="brd_tch_a", email="t@kafue.zm", password_hash=pw, role="teacher", is_verified=True)
        lib_u = User(school_id=sch_a.id, username="brd_lib_a", email="l@kafue.zm", password_hash=pw, role="teacher", is_verified=True)
        stu1_u = User(school_id=sch_a.id, username="KBS-001", email="s1@kafue.zm", password_hash=pw, role="student", is_verified=True)
        par_u = User(school_id=sch_a.id, username="brd_par_a", email="p@kafue.zm", password_hash=pw, role="parent", is_verified=True)
        db.session.add_all([admin_a, admin_b, tch_u, lib_u, stu1_u, par_u])
        db.session.flush()

        db.session.add(LibraryStaffPermission(school_id=sch_a.id, user_id=lib_u.id, granted_by_user_id=admin_a.id, is_active=True))

        s1 = Student(school_id=sch_a.id, user_id=stu1_u.id, admission_no="KBS-001", first_name="Chanda", last_name="Mulenga", class_id=cls_a.id)
        s2 = Student(school_id=sch_a.id, admission_no="KBS-002", first_name="Bwalya", last_name="Phiri", class_id=cls_a.id)
        s3 = Student(school_id=sch_b.id, admission_no="NDS-001", first_name="Mutale", last_name="Banda", class_id=cls_b.id)
        t1 = Teacher(school_id=sch_a.id, user_id=tch_u.id, staff_no="TCH-01", first_name="Mary", last_name="Tembo")
        p1 = Parent(school_id=sch_a.id, user_id=par_u.id, first_name="Grace", last_name="Mulenga")
        db.session.add_all([s1, s2, s3, t1, p1])
        db.session.commit()

        ids = {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "class_a_id": cls_a.id,
            "s1_id": s1.id,
            "s2_id": s2.id,
            "s3_id": s3.id,
        }
    return app, app.test_client(), ids


def test_01_boarding_feature_gate_default_off_toggle_and_data_preservation(boarding_env):
    _, client, ids = boarding_env
    _login(client, "brd_admin_a")

    # 1. Existing schools default to boarding_enabled=False
    s_get = client.get("/api/admin/settings")
    assert s_get.status_code == 200
    assert s_get.get_json()["boarding_enabled"] is False

    # 2. Disabled boarding APIs return 403 BOARDING_DISABLED
    r_off = client.get("/api/boarding/dashboard")
    assert r_off.status_code == 403
    assert r_off.get_json()["code"] == "BOARDING_DISABLED"

    # 3. Enabling boarding unlocks feature
    en = client.post("/api/admin/settings", json={"boarding_enabled": True})
    assert en.status_code == 200
    assert en.get_json()["school"]["boarding_enabled"] is True

    h = client.post("/api/boarding/houses", json={"name": "Zambezi House", "code": "ZAM", "gender_policy": "boys"})
    assert h.status_code == 201
    house_id = h.get_json()["house"]["id"]

    # 4. Disabling boarding hides API (403) without deleting existing records
    dis = client.post("/api/admin/settings", json={"boarding_enabled": False})
    assert dis.status_code == 200
    assert client.get("/api/boarding/houses").status_code == 403

    # Re-enabling confirms Zambezi House is still preserved
    assert client.post("/api/admin/settings", json={"boarding_enabled": True}).status_code == 200
    houses = client.get("/api/boarding/houses").get_json()["houses"]
    assert any(x["id"] == house_id and x["name"] == "Zambezi House" for x in houses)
    _logout(client)


def test_02_houses_rooms_beds_capacity_allocations_checkout_transfer_and_reports(boarding_env):
    app, client, ids = boarding_env
    _login(client, "brd_admin_a")
    assert client.post("/api/admin/settings", json={"boarding_enabled": True}).status_code == 200

    # Create house, room (capacity 2), and batch generate 2 beds
    h_id = client.post("/api/boarding/houses", json={"name": "Luangwa Hostel", "code": "LUA", "gender_policy": "boys"}).get_json()["house"]["id"]
    r_id = client.post("/api/boarding/rooms", json={"house_id": h_id, "room_number": "R101", "capacity": 2}).get_json()["room"]["id"]
    b_res = client.post("/api/boarding/beds", json={"room_id": r_id, "count": 2, "prefix": "B"})
    assert b_res.status_code == 201
    beds = b_res.get_json()["beds"]
    assert len(beds) == 2

    # Exceeding room capacity is rejected
    over = client.post("/api/boarding/beds", json={"room_id": r_id, "bed_code": "B03"})
    assert over.status_code == 400
    assert over.get_json()["code"] == "ROOM_CAPACITY_EXCEEDED"

    # Allocate student 1 to bed 0
    al1 = client.post("/api/boarding/allocations", json={"student_id": ids["s1_id"], "bed_id": beds[0]["id"], "check_in_date": "2026-01-12"})
    assert al1.status_code == 201
    alloc1_id = al1.get_json()["allocation"]["id"]

    # Student.class_id remains completely independent
    with app.app_context():
        assert db.session.get(Student, ids["s1_id"]).class_id == ids["class_a_id"]

    # Duplicate active student allocation rejected (409)
    dup_stu = client.post("/api/boarding/allocations", json={"student_id": ids["s1_id"], "bed_id": beds[1]["id"]})
    assert dup_stu.status_code == 409
    assert dup_stu.get_json()["code"] == "STUDENT_ALREADY_ALLOCATED"

    # Duplicate active bed allocation rejected (409)
    dup_bed = client.post("/api/boarding/allocations", json={"student_id": ids["s2_id"], "bed_id": beds[0]["id"]})
    assert dup_bed.status_code == 409
    assert dup_bed.get_json()["code"] == "BED_ALREADY_OCCUPIED"

    # Maintenance/retirement blocked while bed is occupied; invalid 'occupied' bed status rejected
    assert client.put(f"/api/boarding/beds/{beds[0]['id']}", json={"status": "maintenance"}).status_code == 409
    assert client.put(f"/api/boarding/beds/{beds[0]['id']}", json={"status": "occupied"}).status_code == 400
    assert client.delete(f"/api/boarding/rooms/{r_id}").status_code == 409
    assert client.delete(f"/api/boarding/houses/{h_id}").status_code == 409

    # Atomic transfer from bed 0 to bed 1 preserves old allocation as 'transferred'
    tr = client.post(
        f"/api/boarding/allocations/{alloc1_id}/transfer",
        json={"target_bed_id": beds[1]["id"], "transfer_date": "2026-02-01", "notes": "Roommate change"},
    )
    assert tr.status_code == 201
    tr_data = tr.get_json()
    assert tr_data["previous_allocation"]["status"] == "transferred"
    assert tr_data["new_allocation"]["status"] == "active"
    assert tr_data["new_allocation"]["transfer_from_allocation_id"] == alloc1_id
    new_alloc_id = tr_data["new_allocation"]["id"]

    # Checkout releases bed 1 and preserves full history
    co = client.post(f"/api/boarding/allocations/{new_alloc_id}/checkout", json={"check_out_date": "2026-04-10"})
    assert co.status_code == 200
    assert co.get_json()["allocation"]["status"] == "checked_out"

    hist = client.get(f"/api/boarding/students/{ids['s1_id']}/history").get_json()["history"]
    assert len(hist) == 2
    assert {h["status"] for h in hist} == {"transferred", "checked_out"}

    # Reports JSON & CSV
    for rt in ("occupancy", "available_beds", "house_room_register", "student_history"):
        assert client.get(f"/api/boarding/reports/{rt}").status_code == 200
        csv_r = client.get(f"/api/boarding/reports/{rt}?format=csv")
        assert csv_r.status_code == 200
        assert "text/csv" in csv_r.content_type
    _logout(client)


def test_03_boarding_concurrency_role_security_and_school_isolation(boarding_env):
    app, client, ids = boarding_env
    _login(client, "brd_admin_a")
    assert client.post("/api/admin/settings", json={"boarding_enabled": True}).status_code == 200
    h_id = client.post("/api/boarding/houses", json={"name": "Kafue Wing", "code": "KFW"}).get_json()["house"]["id"]
    r_id = client.post("/api/boarding/rooms", json={"house_id": h_id, "room_number": "R201", "capacity": 2}).get_json()["room"]["id"]
    beds = client.post("/api/boarding/beds", json={"room_id": r_id, "count": 2}).get_json()["beds"]
    _logout(client)

    # Role security: teacher, librarian, student, parent all denied (403)
    for uname in ("brd_tch_a", "brd_lib_a", "KBS-001", "brd_par_a"):
        _login(client, uname)
        assert client.get("/api/boarding/dashboard").status_code == 403
        assert client.post("/api/boarding/houses", json={"name": "Hack", "code": "HK"}).status_code == 403
        _logout(client)

    # Cross-school isolation: School B admin cannot access School A house/bed/student
    _login(client, "brd_admin_b")
    assert client.post("/api/admin/settings", json={"boarding_enabled": True}).status_code == 200
    assert client.put(f"/api/boarding/houses/{h_id}", json={"name": "Stolen"}).status_code == 404
    assert client.post("/api/boarding/allocations", json={"student_id": ids["s3_id"], "bed_id": beds[0]["id"]}).status_code == 404
    assert client.get(f"/api/boarding/students/{ids['s1_id']}/history").status_code == 404
    _logout(client)

    # Concurrent race: 2 students competing for the SAME bed -> exactly 1 succeeds (201), 1 fails (409)
    def _race_bed(stu_id: int):
        c = app.test_client()
        _login(c, "brd_admin_a")
        return c.post("/api/boarding/allocations", json={"student_id": stu_id, "bed_id": beds[0]["id"]}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(_race_bed, [ids["s1_id"], ids["s2_id"]]))
    assert sorted(codes) == [201, 409]

    with app.app_context():
        assert BoardingAllocation.query.filter_by(bed_id=beds[0]["id"], status="active").count() == 1


def test_04_migration_0014_real_upgrade_and_downgrade(tmp_path):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mig_path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0014_phase0014_boarding_and_staff_roll_call.py"
    spec = importlib.util.spec_from_file_location("mig_0014_real", mig_path)
    mig_mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mig_mod)

    assert mig_mod.revision == "0014_phase0014_boarding_staff"
    assert mig_mod.down_revision == "0013_phase0013_library"

    expected_tables = {
        "boarding_houses",
        "boarding_rooms",
        "boarding_beds",
        "boarding_allocations",
        "staff_members",
        "staff_roll_call_sessions",
        "staff_attendance_records",
        "staff_attendance_audit_logs",
    }

    eng = sa.create_engine(f"sqlite:///{tmp_path / 'mig0014_real.db'}")
    with eng.begin() as conn:
        for base_tbl in ("schools", "users", "teachers", "students", "academic_years", "terms"):
            conn.execute(sa.text(f"CREATE TABLE {base_tbl} (id INTEGER PRIMARY KEY)"))

        ctx = MigrationContext.configure(conn)
        real_op = Operations(ctx)
        with patch.object(mig_mod, "op", real_op):
            mig_mod.upgrade()

        insp = sa.inspect(conn)
        assert expected_tables.issubset(set(insp.get_table_names()))
        assert "boarding_enabled" in {c["name"] for c in insp.get_columns("schools")}

        with patch.object(mig_mod, "op", real_op):
            mig_mod.downgrade()

        insp_after = sa.inspect(conn)
        assert expected_tables.isdisjoint(set(insp_after.get_table_names()))
        assert "boarding_enabled" not in {c["name"] for c in insp_after.get_columns("schools")}
    eng.dispose()


def test_05_targeted_concurrency_transfer_date_archive_and_ui_guards(boarding_env):
    from models import BoardingBed, BoardingRoom

    app, client, ids = boarding_env
    _login(client, "brd_admin_a")
    assert client.post("/api/admin/settings", json={"boarding_enabled": True}).status_code == 200

    h_id = client.post("/api/boarding/houses", json={"name": "Victoria House", "code": "VIC"}).get_json()["house"]["id"]
    r_id = client.post("/api/boarding/rooms", json={"house_id": h_id, "room_number": "V01", "capacity": 2}).get_json()["room"]["id"]
    _logout(client)

    # 1. Concurrent bed creation cannot exceed room capacity (3 workers each requesting 2 beds into capacity-2 room)
    def _add_beds(_):
        c = app.test_client()
        _login(c, "brd_admin_a")
        return c.post("/api/boarding/beds", json={"room_id": r_id, "count": 2, "prefix": "V"}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        bed_codes = list(pool.map(_add_beds, range(3)))
    assert bed_codes.count(201) == 1
    assert all(c in (201, 400, 409) for c in bed_codes)
    with app.app_context():
        assert BoardingBed.query.filter_by(room_id=r_id).count() == 2
        b_objs = BoardingBed.query.filter_by(room_id=r_id).order_by(BoardingBed.id.asc()).all()
        bed1_id, bed2_id = b_objs[0].id, b_objs[1].id

    # 2. Transfer date earlier than original check_in_date returns 400 without mutating allocation history
    _login(client, "brd_admin_a")
    alloc = client.post(
        "/api/boarding/allocations",
        json={"student_id": ids["s1_id"], "bed_id": bed1_id, "check_in_date": "2026-03-10"},
    ).get_json()["allocation"]
    bad_tr = client.post(
        f"/api/boarding/allocations/{alloc['id']}/transfer",
        json={"target_bed_id": bed2_id, "transfer_date": "2026-03-01"},
    )
    assert bad_tr.status_code == 400
    assert bad_tr.get_json()["code"] == "INVALID_TRANSFER_DATE"
    hist = client.get(f"/api/boarding/students/{ids['s1_id']}/history").get_json()["history"]
    assert len(hist) == 1 and hist[0]["status"] == "active" and hist[0]["bed_id"] == bed1_id

    # Bed with active allocation cannot be placed into maintenance or retired
    assert client.put(f"/api/boarding/beds/{bed1_id}", json={"status": "maintenance"}).status_code == 409
    assert client.put(f"/api/boarding/beds/{bed1_id}", json={"status": "retired"}).status_code == 409

    # Checkout s1 so we can test concurrent allocation vs maintenance & room archive races
    assert client.post(f"/api/boarding/allocations/{alloc['id']}/checkout", json={"check_out_date": "2026-03-12"}).status_code == 200
    _logout(client)

    # 3. Concurrent race: allocate bed2 vs set bed2 to maintenance -> never both active allocation AND maintenance
    def _race_alloc_vs_maint(kind: str):
        c = app.test_client()
        _login(c, "brd_admin_a")
        if kind == "alloc":
            return c.post("/api/boarding/allocations", json={"student_id": ids["s2_id"], "bed_id": bed2_id}).status_code
        return c.put(f"/api/boarding/beds/{bed2_id}", json={"status": "maintenance"}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        r_codes = list(pool.map(_race_alloc_vs_maint, ["alloc", "maint"]))
    assert all(c in (200, 201, 409) for c in r_codes)
    with app.app_context():
        b2 = db.session.get(BoardingBed, bed2_id)
        active_on_b2 = BoardingAllocation.query.filter_by(bed_id=bed2_id, status="active").count()
        assert not (b2.status != "available" and active_on_b2 > 0)

    # 4. Concurrent race: archive room vs allocate bed1 -> never both archived room AND active allocation
    r2_id = None
    _login(client, "brd_admin_a")
    r2_id = client.post("/api/boarding/rooms", json={"house_id": h_id, "room_number": "V02", "capacity": 1}).get_json()["room"]["id"]
    b3_id = client.post("/api/boarding/beds", json={"room_id": r2_id, "bed_code": "V02-B1"}).get_json()["beds"][0]["id"]
    _logout(client)

    def _race_room_archive(kind: str):
        c = app.test_client()
        _login(c, "brd_admin_a")
        if kind == "archive":
            return c.delete(f"/api/boarding/rooms/{r2_id}").status_code
        return c.post("/api/boarding/allocations", json={"student_id": ids["s1_id"], "bed_id": b3_id}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        ra_codes = list(pool.map(_race_room_archive, ["archive", "alloc"]))
    assert all(c in (200, 201, 400, 409) for c in ra_codes)
    with app.app_context():
        r2 = db.session.get(BoardingRoom, r2_id)
        active_in_r2 = BoardingAllocation.query.filter_by(room_id=r2_id, status="active").count()
        assert not (r2.status == "archived" and active_in_r2 > 0)

    # 5. Frontend state & mobile UX guard verification (code-level regression checks)
    root = Path(__file__).resolve().parents[1]
    admin_tsx = (root / "frontend" / "src" / "pages" / "AdminPortal.tsx").read_text(encoding="utf-8")
    assert "useState<boolean | null>(null)" in admin_tsx
    assert "if (!isBoardingEnabled && activeTab === 'boarding')" in admin_tsx
    assert "item.id !== 'boarding' || isBoardingEnabled" in admin_tsx

    brd_tsx = (root / "frontend" / "src" / "components" / "BoardingAccommodationPanel.tsx").read_text(encoding="utf-8")
    assert "ConfirmDialog" in brd_tsx
    assert "onClose={() => setArchiveConfirm" in brd_tsx
    assert "d-md-none" in brd_tsx and "Transfer" in brd_tsx and "Check Out" in brd_tsx
