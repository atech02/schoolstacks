"""
tests/test_phase0015_library_circulation_and_remediation.py

Comprehensive automated tests for Phase 0015 Library Remediation:
  - Physical book registration, multiple copies & unique accession numbers
  - Concurrency-safe book issuing, duplicate issue prevention & simultaneous issue race
  - Book returns (good, damaged, lost), immutable history & active-loan withdrawal guard
  - Automatic overdue calculation, overdue endpoint & CSV/JSON reports
  - Student personal borrowing history & Parent linked-child restriction
  - Librarian permission enforcement, Teacher access denial & Admin management
  - Cross-school tenant isolation & cross-origin Origin/Referer rejection
  - Audit logging (ActivityLog)
  - Physical stocktaking interaction with issued copies & explicit reconciliation
  - Migration 0018 upgrade & safe downgrade on isolated SQLite DB
"""
from __future__ import annotations

import datetime
import os
import threading
import pytest

from app import create_app
from extensions import db
from models import (
    ActivityLog,
    LibraryBook,
    LibraryBookCopy,
    LibraryLoan,
    LibraryStaffPermission,
    Parent,
    ParentStudent,
    School,
    SchoolClass,
    Student,
    Teacher,
    User,
)


def _login(client, username, password, school_id):
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": password, "school_id": school_id},
    )
    assert resp.status_code == 200, resp.get_json()
    return resp


def _logout(client):
    client.post("/api/auth/logout")


@pytest.fixture
def circ_env(tmp_path):
    db_file = tmp_path / "library_circulation_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    app = create_app({
        "SQLALCHEMY_DATABASE_URI": db_url,
        "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"timeout": 15}},
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "RATELIMIT_ENABLED": False,
        "AUTO_SCHEMA_SYNC": False,
    })

    with app.app_context():
        db.create_all()

        sch_a = School(name="Alpha Academy", subdomain="alpha-lib", email="alpha@lib.test", plan="growth", is_active=True)
        sch_b = School(name="Beta College", subdomain="beta-lib", email="beta@lib.test", plan="growth", is_active=True)
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        cls_a = SchoolClass(school_id=sch_a.id, name="Grade 10A")
        cls_b = SchoolClass(school_id=sch_b.id, name="Grade 10B")
        db.session.add_all([cls_a, cls_b])
        db.session.flush()

        def _mk_user(school_id, username, role):
            u = User(
                school_id=school_id,
                username=username,
                email=f"{username}@school.test",
                role=role,
                is_verified=True,
            )
            u.set_password("StrongPass123!")
            db.session.add(u)
            db.session.flush()
            return u

        admin_a = _mk_user(sch_a.id, "lib_admin_a", "admin")
        teacher_lib_u = _mk_user(sch_a.id, "lib_teacher_1", "teacher")
        teacher_plain_u = _mk_user(sch_a.id, "plain_teacher_1", "teacher")
        stu_a1_u = _mk_user(sch_a.id, "stu_a1", "student")
        stu_a2_u = _mk_user(sch_a.id, "stu_a2", "student")
        parent_a1_u = _mk_user(sch_a.id, "parent_a1", "parent")

        admin_b = _mk_user(sch_b.id, "lib_admin_b", "admin")
        stu_b1_u = _mk_user(sch_b.id, "stu_b1", "student")

        t_lib = Teacher(school_id=sch_a.id, user_id=teacher_lib_u.id, staff_no="STF-001", first_name="Grace", last_name="Phiri")
        t_plain = Teacher(school_id=sch_a.id, user_id=teacher_plain_u.id, staff_no="STF-002", first_name="John", last_name="Banda")
        db.session.add_all([t_lib, t_plain])
        db.session.flush()

        stu_a1 = Student(
            school_id=sch_a.id, user_id=stu_a1_u.id, admission_no="ALP-001",
            first_name="Chanda", last_name="Mulenga", class_id=cls_a.id, status="active",
        )
        stu_a2 = Student(
            school_id=sch_a.id, user_id=stu_a2_u.id, admission_no="ALP-002",
            first_name="Mutale", last_name="Tembo", class_id=cls_a.id, status="active",
        )
        stu_b1 = Student(
            school_id=sch_b.id, user_id=stu_b1_u.id, admission_no="BET-001",
            first_name="Lombe", last_name="Kunda", class_id=cls_b.id, status="active",
        )
        db.session.add_all([stu_a1, stu_a2, stu_b1])
        db.session.flush()

        parent_a1 = Parent(
            school_id=sch_a.id, user_id=parent_a1_u.id, first_name="Mary", last_name="Mulenga", phone="0977000111",
        )
        db.session.add(parent_a1)
        db.session.flush()

        # Link parent_a1 ONLY to stu_a1 (NOT stu_a2)
        db.session.add(ParentStudent(school_id=sch_a.id, parent_id=parent_a1.id, student_id=stu_a1.id, relationship_type="Mother"))

        # Appoint teacher_lib_u as active Librarian in School A
        db.session.add(LibraryStaffPermission(
            school_id=sch_a.id, user_id=teacher_lib_u.id, teacher_id=t_lib.id,
            role_label="librarian", is_active=True, granted_by_user_id=admin_a.id,
        ))
        db.session.commit()

        ids = {
            "school_a": sch_a.id,
            "school_b": sch_b.id,
            "admin_a": admin_a.id,
            "teacher_lib_u": teacher_lib_u.id,
            "teacher_plain_u": teacher_plain_u.id,
            "stu_a1": stu_a1.id,
            "stu_a2": stu_a2.id,
            "stu_b1": stu_b1.id,
            "parent_a1": parent_a1.id,
            "admin_b": admin_b.id,
            "db_path": db_file,
            "db_url": db_url,
        }

    yield app, ids


def _register_book_with_copies(client, title="Introduction to Mathematics", qty=3):
    b_res = client.post(
        "/api/library/books",
        json={
            "title": title,
            "authors": ["Prof. K. Mwale"],
            "publisher": "Zambia Educational Publishers",
            "publication_year": 2024,
            "edition": "2nd",
            "language": "English",
            "subject_name": "Mathematics",
        },
    )
    assert b_res.status_code == 201, b_res.get_json()
    book = b_res.get_json()["book"]

    c_res = client.post(
        "/api/library/copies",
        json={"book_id": book["id"], "quantity": qty, "condition": "new"},
    )
    assert c_res.status_code == 201, c_res.get_json()
    copies = c_res.get_json()["copies"]
    return book, copies


def test_01_book_registration_multiple_copies_unique_accessions_and_manual_status_guards(circ_env):
    app, ids = circ_env
    client = app.test_client()
    _login(client, "lib_admin_a", "StrongPass123!", ids["school_a"])

    book, copies = _register_book_with_copies(client, "Introduction to Mathematics", qty=5)
    assert len(copies) == 5
    accessions = [c["accession_number"] for c in copies]
    assert len(set(accessions)) == 5

    # Manual creation with 'issued' or 'borrowed' must be rejected
    for bad in ("issued", "borrowed"):
        r = client.post("/api/library/copies", json={"book_id": book["id"], "status": bad})
        assert r.status_code == 400
        assert r.get_json()["code"] == "INVALID_COPY_STATUS"

    # Under repair is allowed as a manual inventory status
    upd = client.put(f"/api/library/copies/{copies[4]['id']}", json={"status": "under_repair"})
    assert upd.status_code == 200
    assert upd.get_json()["copy"]["status"] == "under_repair"


def test_02_issue_duplicate_prevention_return_good_damaged_lost_and_audit_logs(circ_env):
    app, ids = circ_env
    client = app.test_client()
    # Librarian (appointed teacher) performs circulation
    _login(client, "lib_teacher_1", "StrongPass123!", ids["school_a"])

    _, copies = _register_book_with_copies(client, "Biology Essentials", qty=3)
    c1, c2, c3 = copies

    # Search student
    s_res = client.get("/api/library/students/search?q=Chanda")
    assert s_res.status_code == 200
    assert any(s["id"] == ids["stu_a1"] for s in s_res.get_json()["students"])

    today = datetime.date.today()
    due = today + datetime.timedelta(days=14)

    # Issue copy 1
    iss1 = client.post(
        "/api/library/loans",
        json={
            "student_id": ids["stu_a1"],
            "copy_id": c1["id"],
            "issue_date": today.isoformat(),
            "due_date": due.isoformat(),
            "remarks": "Issued in clean state",
        },
    )
    assert iss1.status_code == 201, iss1.get_json()
    loan1 = iss1.get_json()["loan"]
    assert loan1["status"] == "issued"
    assert loan1["copy_status"] == "issued"
    assert loan1["issued_by"] == "lib_teacher_1"

    # Duplicate issue of same copy must fail with 409
    dup = client.post(
        "/api/library/loans",
        json={"student_id": ids["stu_a2"], "copy_id": c1["id"], "due_date": due.isoformat()},
    )
    assert dup.status_code == 409

    # Cannot withdraw or manually change status of an issued copy
    assert client.delete(f"/api/library/copies/{c1['id']}").status_code == 409
    assert client.put(f"/api/library/copies/{c1['id']}", json={"status": "available"}).status_code == 409

    # Return copy 1 in GOOD condition -> becomes available again, history preserved
    ret1 = client.post(
        f"/api/library/loans/{loan1['id']}/return",
        json={"return_condition": "good", "remarks": "Returned intact"},
    )
    assert ret1.status_code == 200, ret1.get_json()
    assert ret1.get_json()["loan"]["status"] == "returned"
    assert ret1.get_json()["copy"]["status"] == "available"
    assert ret1.get_json()["copy"]["condition"] == "good"

    # Double return rejected with 409
    assert client.post(f"/api/library/loans/{loan1['id']}/return", json={"return_condition": "good"}).status_code == 409

    # Issue copy 2 and return DAMAGED -> must NOT become available
    iss2 = client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": c2["id"]})
    assert iss2.status_code == 201
    loan2_id = iss2.get_json()["loan"]["id"]
    ret2 = client.post(
        f"/api/library/loans/{loan2_id}/return",
        json={"return_condition": "damaged", "remarks": "Torn cover"},
    )
    assert ret2.status_code == 200
    assert ret2.get_json()["copy"]["status"] == "damaged"
    assert ret2.get_json()["copy"]["condition"] == "damaged"
    # Damaged copy cannot be re-issued
    assert client.post("/api/library/loans", json={"student_id": ids["stu_a2"], "copy_id": c2["id"]}).status_code == 409

    # Issue copy 3 and mark LOST -> must NOT become available, loan status = lost
    iss3 = client.post("/api/library/loans", json={"student_id": ids["stu_a2"], "copy_id": c3["id"]})
    assert iss3.status_code == 201
    loan3_id = iss3.get_json()["loan"]["id"]
    ret3 = client.post(
        f"/api/library/loans/{loan3_id}/return",
        json={"return_condition": "lost", "remarks": "Student reported lost on bus"},
    )
    assert ret3.status_code == 200
    assert ret3.get_json()["loan"]["status"] == "lost"
    assert ret3.get_json()["copy"]["status"] == "lost"
    assert ret3.get_json()["copy"]["condition"] == "lost"
    assert client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": c3["id"]}).status_code == 409

    # Verify immutable loan history + ActivityLog audit records
    with app.app_context():
        assert LibraryLoan.query.filter_by(school_id=ids["school_a"]).count() == 3
        events = {
            row.event_type
            for row in ActivityLog.query.filter_by(school_id=ids["school_a"], category="library").all()
        }
        assert {"book_issued", "book_returned", "book_reported_lost"}.issubset(events)


def test_03_simultaneous_issue_attempts_concurrency_safety(circ_env):
    import sqlite3
    from sqlalchemy.exc import IntegrityError

    app, ids = circ_env
    admin_client = app.test_client()
    _login(admin_client, "lib_admin_a", "StrongPass123!", ids["school_a"])
    _, copies = _register_book_with_copies(admin_client, "Concurrent Physics", qty=2)
    copy_id = copies[0]["id"]
    copy2_id = copies[1]["id"]

    # Enable WAL + busy_timeout so two independent worker apps can contend safely on SQLite
    con = sqlite3.connect(str(ids["db_path"]))
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA busy_timeout=10000;")
    con.close()

    results = []
    barrier = threading.Barrier(2)

    def _attempt(student_id):
        # Independent Flask app / SQLAlchemy engine per thread (mirrors multi-worker WSGI)
        worker_app = create_app({
            "SQLALCHEMY_DATABASE_URI": ids["db_url"],
            "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"timeout": 15}},
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
            "AUTO_SCHEMA_SYNC": False,
        })
        c = worker_app.test_client()
        _login(c, "lib_teacher_1", "StrongPass123!", ids["school_a"])
        barrier.wait()
        r = c.post("/api/library/loans", json={"student_id": student_id, "copy_id": copy_id})
        results.append(r.status_code)

    t1 = threading.Thread(target=_attempt, args=(ids["stu_a1"],))
    t2 = threading.Thread(target=_attempt, args=(ids["stu_a2"],))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(results) == [201, 409], f"Expected exactly one 201 and one 409, got {results}"
    with app.app_context():
        assert LibraryLoan.query.filter_by(school_id=ids["school_a"], copy_id=copy_id, status="issued").count() == 1

        # Also directly verify DB partial unique index uq_library_loans_active_copy enforces uniqueness
        today = datetime.date.today()
        due = today + datetime.timedelta(days=14)
        cp2 = db.session.get(LibraryBookCopy, copy2_id)
        db.session.add(LibraryLoan(
            school_id=ids["school_a"], copy_id=copy2_id, book_id=cp2.book_id,
            student_id=ids["stu_a1"], issue_date=today, due_date=due, status="issued",
        ))
        db.session.commit()

        db.session.add(LibraryLoan(
            school_id=ids["school_a"], copy_id=copy2_id, book_id=cp2.book_id,
            student_id=ids["stu_a2"], issue_date=today, due_date=due, status="issued",
        ))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_04_overdue_monitoring_dashboard_and_csv_reports(circ_env):
    app, ids = circ_env
    client = app.test_client()
    _login(client, "lib_admin_a", "StrongPass123!", ids["school_a"])
    _, copies = _register_book_with_copies(client, "Zambian History", qty=2)

    past_issue = (datetime.date.today() - datetime.timedelta(days=20)).isoformat()
    past_due = (datetime.date.today() - datetime.timedelta(days=5)).isoformat()
    r = client.post(
        "/api/library/loans",
        json={"student_id": ids["stu_a1"], "copy_id": copies[0]["id"], "issue_date": past_issue, "due_date": past_due},
    )
    assert r.status_code == 201
    loan = r.get_json()["loan"]
    assert loan["is_overdue"] is True
    assert loan["overdue_days"] == 5

    ov = client.get("/api/library/loans/overdue")
    assert ov.status_code == 200
    ov_data = ov.get_json()
    assert ov_data["summary"]["total_overdue"] == 1
    assert ov_data["summary"]["max_overdue_days"] == 5
    assert ov_data["summary"]["affected_students"] == 1

    dash = client.get("/api/library/dashboard").get_json()
    assert dash["metrics"]["issued_copies"] == 1
    assert dash["metrics"]["overdue_loans"] == 1
    assert len(dash["recent_issues"]) == 1
    assert len(dash["overdue_loans_list"]) == 1

    rep_json = client.get("/api/library/reports/overdue_loans")
    assert rep_json.status_code == 200
    assert rep_json.get_json()["row_count"] == 1

    rep_csv = client.get("/api/library/reports/loans?format=csv")
    assert rep_csv.status_code == 200
    assert "Zambian History" in rep_csv.get_data(as_text=True)


def test_05_student_and_parent_borrowing_history_and_linked_child_isolation(circ_env):
    app, ids = circ_env
    client = app.test_client()
    _login(client, "lib_admin_a", "StrongPass123!", ids["school_a"])
    _, copies = _register_book_with_copies(client, "English Literature", qty=2)

    # Issue copy 0 to stu_a1 (linked to parent_a1) and copy 1 to stu_a2 (NOT linked to parent_a1)
    assert client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": copies[0]["id"]}).status_code == 201
    assert client.post("/api/library/loans", json={"student_id": ids["stu_a2"], "copy_id": copies[1]["id"]}).status_code == 201
    _logout(client)

    # Student 1 views own borrowing history
    _login(client, "stu_a1", "StrongPass123!", ids["school_a"])
    my = client.get("/api/library/my-loans")
    assert my.status_code == 200
    my_data = my.get_json()
    assert my_data["summary"]["active_loans"] == 1
    assert all(x["student_id"] == ids["stu_a1"] for x in my_data["all_loans"])
    # Student cannot access staff library routes or parent route
    assert client.get("/api/library/loans").status_code == 403
    assert client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": copies[0]["id"]}).status_code == 403
    assert client.get("/api/library/parent/loans").status_code == 403
    _logout(client)

    # Parent A1 sees ONLY stu_a1, NOT stu_a2
    _login(client, "parent_a1", "StrongPass123!", ids["school_a"])
    par = client.get("/api/library/parent/loans")
    assert par.status_code == 200
    children = par.get_json()["children"]
    assert [c["student_id"] for c in children] == [ids["stu_a1"]]
    assert children[0]["summary"]["active_loans"] == 1
    # Explicit attempt to query unlinked student_id -> 403
    forbid = client.get(f"/api/library/parent/loans?student_id={ids['stu_a2']}")
    assert forbid.status_code == 403
    assert forbid.get_json()["code"] == "CHILD_NOT_LINKED"
    # Parent cannot access staff routes or student route
    assert client.get("/api/library/loans").status_code == 403
    assert client.get("/api/library/my-loans").status_code == 403


def test_06_role_denials_cross_school_isolation_and_invalid_inputs(circ_env):
    app, ids = circ_env
    client = app.test_client()

    # Unauthenticated blocked
    unauth = client.get("/api/library/loans")
    assert unauth.status_code in (401, 302)

    # Plain teacher without Librarian permission is denied
    _login(client, "plain_teacher_1", "StrongPass123!", ids["school_a"])
    assert client.get("/api/library/loans").status_code == 403
    assert client.get("/api/library/students/search").status_code == 403
    assert client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": 1}).status_code == 403
    assert client.get("/api/library/my-loans").status_code == 403
    assert client.get("/api/library/parent/loans").status_code == 403
    _logout(client)

    # Admin A registers a book & copy and tests invalid inputs + cross-origin rejection
    _login(client, "lib_admin_a", "StrongPass123!", ids["school_a"])
    _, copies_a = _register_book_with_copies(client, "Chemistry Lab Manual", qty=1)

    # Due date earlier than issue date -> 400
    bad_due = client.post(
        "/api/library/loans",
        json={
            "student_id": ids["stu_a1"],
            "copy_id": copies_a[0]["id"],
            "issue_date": "2026-12-20",
            "due_date": "2026-12-10",
        },
    )
    assert bad_due.status_code == 400
    assert bad_due.get_json()["code"] == "INVALID_DUE_DATE"

    # Cross-origin state-changing request rejected with 403
    csrf_origin = client.post(
        "/api/library/loans",
        json={"student_id": ids["stu_a1"], "copy_id": copies_a[0]["id"]},
        headers={"Origin": "https://evil.example.com"},
    )
    assert csrf_origin.status_code == 403
    assert csrf_origin.get_json()["code"] == "INVALID_ORIGIN"

    # Cross-school student cannot be issued School A copy
    cross_stu = client.post(
        "/api/library/loans",
        json={"student_id": ids["stu_b1"], "copy_id": copies_a[0]["id"]},
    )
    assert cross_stu.status_code == 404

    # Issue legitimately in School A
    ok_loan = client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": copies_a[0]["id"]})
    assert ok_loan.status_code == 201
    loan_a_id = ok_loan.get_json()["loan"]["id"]

    # Invalid return condition -> 400
    bad_rc = client.post(f"/api/library/loans/{loan_a_id}/return", json={"return_condition": "destroyed"})
    assert bad_rc.status_code == 400
    _logout(client)

    # School B Admin cannot view, return, or issue School A records
    _login(client, "lib_admin_b", "StrongPass123!", ids["school_b"])
    assert client.get(f"/api/library/loans/{loan_a_id}").status_code == 404
    assert client.post(f"/api/library/loans/{loan_a_id}/return", json={"return_condition": "good"}).status_code == 404
    assert client.post("/api/library/loans", json={"student_id": ids["stu_b1"], "copy_id": copies_a[0]["id"]}).status_code == 404
    assert client.get("/api/library/loans").get_json()["loans"] == []


def test_07_stocktaking_excludes_issued_copies_and_protects_active_loans_on_reconcile(circ_env):
    app, ids = circ_env
    client = app.test_client()
    _login(client, "lib_admin_a", "StrongPass123!", ids["school_a"])
    _, copies = _register_book_with_copies(client, "Stocktake Geography", qty=3)

    # Issue copy 0 -> only copies 1 and 2 are expected on shelves
    assert client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": copies[0]["id"]}).status_code == 201

    st_res = client.post("/api/library/stocktakes", json={"title": "End of Term Audit", "scope_type": "all"})
    assert st_res.status_code == 201
    st = st_res.get_json()["stocktake"]
    assert st["expected_count"] == 2  # Issued copy excluded from shelf-expected count!

    # Scan copy 1 as found; leave copy 2 unscanned (missing)
    sc = client.post(f"/api/library/stocktakes/{st['id']}/scan", json={"code": copies[1]["accession_number"]})
    assert sc.status_code == 201

    # Complete stocktake -> copy 2 is missing, NOT auto-deleted/withdrawn
    comp = client.post(f"/api/library/stocktakes/{st['id']}/complete", json={})
    assert comp.status_code == 200
    assert comp.get_json()["discrepancies"]["missing_count"] == 1
    assert client.get(f"/api/library/copies/{copies[2]['id']}").get_json()["copy"]["status"] == "available"

    # Explicit reconciliation: attempt to mark both copy 0 (issued) and copy 2 (missing)
    # Copy 0 must remain 'issued'; copy 2 becomes 'missing'
    rec = client.post(
        f"/api/library/stocktakes/{st['id']}/reconcile",
        json={"mark_missing_copy_ids": [copies[0]["id"], copies[2]["id"]]},
    )
    assert rec.status_code == 200
    assert rec.get_json()["updated_count"] == 1
    assert client.get(f"/api/library/copies/{copies[0]['id']}").get_json()["copy"]["status"] == "issued"
    assert client.get(f"/api/library/copies/{copies[2]['id']}").get_json()["copy"]["status"] == "missing"


def test_08_migration_0018_upgrade_and_safe_downgrade(tmp_path):
    from unittest.mock import patch
    from alembic import command
    from alembic.config import Config as AlembicConfig
    import sqlalchemy as sa

    db_file = tmp_path / "mig_0018_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    app = create_app({
        "SQLALCHEMY_DATABASE_URI": db_url,
        "TESTING": True,
        "AUTO_SCHEMA_SYNC": False,
    })
    with app.app_context():
        # Create base schema up to 0017 (all tables except library_loans)
        db.create_all()
        with db.engine.begin() as conn:
            conn.execute(sa.text("DROP TABLE IF EXISTS library_loans"))

        cfg = AlembicConfig("migrations/alembic.ini")
        cfg.set_main_option("script_location", "migrations")
        cfg.set_main_option("sqlalchemy.url", db_url)

        # Prevent migrations/env.py's fileConfig() from disabling existing pytest caplog loggers
        with patch("logging.config.fileConfig"):
            command.stamp(cfg, "0017_phase0015_stage8b_wp3_report_card_assets")
            command.upgrade(cfg, "0018_phase0015_library_circulation_loans")

            insp = sa.inspect(db.engine)
            assert "library_loans" in insp.get_table_names()
            idx_names = {ix["name"] for ix in insp.get_indexes("library_loans")}
            assert "uq_library_loans_active_copy" in idx_names

            # Downgrade safely removes only library_loans and preserves library_books / library_book_copies
            command.downgrade(cfg, "0017_phase0015_stage8b_wp3_report_card_assets")
            insp2 = sa.inspect(db.engine)
            assert "library_loans" not in insp2.get_table_names()
            assert "library_books" in insp2.get_table_names()
            assert "library_book_copies" in insp2.get_table_names()


def test_09_aud_l1_origin_referer_production_https_and_malformed_rejection(circ_env):
    """AUD-L1: Enforce HTTPS same-origin in production, reject malformed/cross-origin, preserve local dev HTTP."""
    app, ids = circ_env
    client = app.test_client()
    _login(client, "lib_admin_a", "StrongPass123!", ids["school_a"])
    _, copies = _register_book_with_copies(client, "Origin Security Book", qty=3)

    # 1. Local development (IS_PRODUCTION=False): valid HTTP same-origin and Vite dev origin succeed
    app.config["IS_PRODUCTION"] = False
    dev_ok = client.post(
        "/api/library/books",
        json={"title": "Dev Origin Book"},
        headers={"Origin": "http://localhost"},
    )
    assert dev_ok.status_code == 201, dev_ok.get_json()

    vite_ok = client.post(
        "/api/library/books",
        json={"title": "Vite Dev Origin Book"},
        headers={"Origin": "http://localhost:5173"},
    )
    assert vite_ok.status_code == 201, vite_ok.get_json()

    # 2. Production (IS_PRODUCTION=True): HTTPS same-origin allowed; HTTP same-host rejected
    app.config["IS_PRODUCTION"] = True
    try:
        prod_https_ok = client.post(
            "/api/library/loans",
            json={"student_id": ids["stu_a1"], "copy_id": copies[0]["id"]},
            headers={"Origin": "https://localhost"},
            base_url="https://localhost",
        )
        assert prod_https_ok.status_code == 201, prod_https_ok.get_json()

        prod_http_origin = client.post(
            "/api/library/loans",
            json={"student_id": ids["stu_a1"], "copy_id": copies[1]["id"]},
            headers={"Origin": "http://localhost"},
            base_url="https://localhost",
        )
        assert prod_http_origin.status_code == 403
        assert prod_http_origin.get_json()["code"] == "INVALID_ORIGIN"

        prod_http_referer = client.post(
            "/api/library/loans",
            json={"student_id": ids["stu_a1"], "copy_id": copies[1]["id"]},
            headers={"Referer": "http://localhost/admin"},
            base_url="https://localhost",
        )
        assert prod_http_referer.status_code == 403
        assert prod_http_referer.get_json()["code"] == "INVALID_ORIGIN"

        # Cross-origin HTTPS rejected
        cross_https = client.post(
            "/api/library/loans",
            json={"student_id": ids["stu_a1"], "copy_id": copies[1]["id"]},
            headers={"Origin": "https://evil.example.com"},
            base_url="https://localhost",
        )
        assert cross_https.status_code == 403
        assert cross_https.get_json()["code"] == "INVALID_ORIGIN"

        # Valid Referer never overrides an invalid Origin
        origin_precedence = client.post(
            "/api/library/loans",
            json={"student_id": ids["stu_a1"], "copy_id": copies[1]["id"]},
            headers={"Origin": "https://evil.example.com", "Referer": "https://localhost/admin"},
            base_url="https://localhost",
        )
        assert origin_precedence.status_code == 403
        assert origin_precedence.get_json()["code"] == "INVALID_ORIGIN"

        # Malformed or unsupported origins rejected
        for bad_origin in (
            "null",
            "javascript:alert(1)",
            "https://user:pass@localhost",
            "https://localhost\\evil.com",
            "ftp://localhost",
        ):
            r_bad = client.post(
                "/api/library/loans",
                json={"student_id": ids["stu_a1"], "copy_id": copies[1]["id"]},
                headers={"Origin": bad_origin},
                base_url="https://localhost",
            )
            assert r_bad.status_code == 403, f"Expected 403 for malformed Origin={bad_origin!r}"
            assert r_bad.get_json()["code"] == "INVALID_ORIGIN"
    finally:
        app.config["IS_PRODUCTION"] = False


def test_10_aud_l2_concurrent_returns_rollback_and_active_loan_protections(circ_env):
    """AUD-L2: Canonical lock ordering, concurrent returns, mid-tx rollback, and active-loan guards."""
    import sqlite3
    from unittest.mock import patch

    app, ids = circ_env
    client = app.test_client()
    _login(client, "lib_admin_a", "StrongPass123!", ids["school_a"])
    _, copies = _register_book_with_copies(client, "Lock Ordering Physics", qty=3)

    con = sqlite3.connect(str(ids["db_path"]))
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA busy_timeout=10000;")
    con.close()

    # 1. Issue copy 0 and run two simultaneous return attempts across independent worker apps
    iss = client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": copies[0]["id"]})
    assert iss.status_code == 201
    loan0_id = iss.get_json()["loan"]["id"]

    ret_statuses = []
    barrier = threading.Barrier(2)

    def _attempt_return():
        worker_app = create_app({
            "SQLALCHEMY_DATABASE_URI": ids["db_url"],
            "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"timeout": 15}},
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
            "AUTO_SCHEMA_SYNC": False,
        })
        c = worker_app.test_client()
        _login(c, "lib_teacher_1", "StrongPass123!", ids["school_a"])
        barrier.wait()
        r = c.post(f"/api/library/loans/{loan0_id}/return", json={"return_condition": "good"})
        ret_statuses.append(r.status_code)

    t1 = threading.Thread(target=_attempt_return)
    t2 = threading.Thread(target=_attempt_return)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert sorted(ret_statuses) == [200, 409], f"Expected [200, 409] for concurrent returns, got {ret_statuses}"

    # 2. Mid-transaction failure during POST /loans rolls back copy status & loan insert atomically
    with patch("blueprints.library.record_activity", side_effect=RuntimeError("Simulated issue failure")):
        try:
            client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": copies[1]["id"]})
        except RuntimeError:
            pass
    with app.app_context():
        assert db.session.get(LibraryBookCopy, copies[1]["id"]).status == "available"
        assert LibraryLoan.query.filter_by(copy_id=copies[1]["id"]).count() == 0

    # 3. Issue copy 1 legitimately, then inject failure during return -> rolls back cleanly
    iss1 = client.post("/api/library/loans", json={"student_id": ids["stu_a1"], "copy_id": copies[1]["id"]})
    assert iss1.status_code == 201
    loan1_id = iss1.get_json()["loan"]["id"]

    with patch("blueprints.library.record_activity", side_effect=RuntimeError("Simulated return failure")):
        try:
            client.post(f"/api/library/loans/{loan1_id}/return", json={"return_condition": "good"})
        except RuntimeError:
            pass
    with app.app_context():
        assert db.session.get(LibraryLoan, loan1_id).status == "issued"
        assert db.session.get(LibraryBookCopy, copies[1]["id"]).status == "issued"

    # 4. Active-loan guards on withdraw, manual status edit, and stocktake reconcile
    w_res = client.delete(f"/api/library/copies/{copies[1]['id']}")
    assert w_res.status_code == 409
    assert w_res.get_json()["code"] == "COPY_CURRENTLY_ISSUED"

    e_res = client.put(f"/api/library/copies/{copies[1]['id']}", json={"status": "under_repair"})
    assert e_res.status_code == 409
    assert e_res.get_json()["code"] == "COPY_CURRENTLY_ISSUED"

    st_res = client.post("/api/library/stocktakes", json={"title": "Lock Guard Audit", "scope_type": "all"})
    assert st_res.status_code == 201
    st_id = st_res.get_json()["stocktake"]["id"]
    rec_res = client.post(
        f"/api/library/stocktakes/{st_id}/reconcile",
        json={"mark_missing_copy_ids": [copies[1]["id"]], "mark_damaged_copy_ids": [copies[1]["id"]]},
    )
    assert rec_res.status_code == 200
    assert rec_res.get_json()["updated_count"] == 0
    with app.app_context():
        assert db.session.get(LibraryBookCopy, copies[1]["id"]).status == "issued"
