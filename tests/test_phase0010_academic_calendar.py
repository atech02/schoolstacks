"""
tests/test_phase0010_academic_calendar.py

Comprehensive Phase 0010 (Academic Calendar & Reminders) test suite:
1. test_01_admin_calendar_event_crud_and_invalid_date_validation
2. test_02_teacher_calendar_visibility_and_class_scope_permissions
3. test_03_student_calendar_visibility_and_readonly_enforcement
4. test_04_parent_multi_child_calendar_visibility_and_readonly_enforcement
5. test_05_reminder_processing_authorization_and_deduplication
6. test_06_cross_school_calendar_isolation
7. test_07_calendar_persistence_across_application_restarts
"""
import datetime
import os

import pytest

from app import create_app
from extensions import db
from models import (
    Assignment,
    CalendarEvent,
    Exam,
    Notification,
    Parent,
    ParentStudent,
    School,
    SchoolClass,
    Student,
    Subject,
    Teacher,
    TeacherAssignment,
    Term,
    User,
)


def _login(client, username: str, password: str = "Pass1234!"):
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, f"Login failed for {username}: {resp.get_json()}"
    return resp


def _logout(client):
    client.post("/api/auth/logout")


def _seed_calendar_world(app):
    """Create School A (admin, teacher, 2 classes, 2 students, 1 parent linked to both,
    term, exam, assignment) and School B (admin, class, student, calendar event)."""
    with app.app_context():
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        today = now.date()

        # ── School A ──
        sch_a = School(
            name="Alpha Academy",
            subdomain="alpha-cal",
            email="admin@alpha-cal.edu",
            is_active=True,
            is_email_verified=True,
        )
        db.session.add(sch_a)
        db.session.flush()

        cls_a1 = SchoolClass(school_id=sch_a.id, name="Grade 10A")
        cls_a2 = SchoolClass(school_id=sch_a.id, name="Grade 11B")
        subj_math = Subject(school_id=sch_a.id, name="Mathematics")
        term_a = Term(
            school_id=sch_a.id,
            name="Term 1 2026",
            start_date=today - datetime.timedelta(days=10),
            end_date=today + datetime.timedelta(days=60),
            is_active=True,
        )
        db.session.add_all([cls_a1, cls_a2, subj_math, term_a])
        db.session.flush()

        # Users in School A
        admin_a = User(school_id=sch_a.id, username="cal_admin_a", email="cal_admin_a@alpha.edu", role="admin", is_verified=True)
        admin_a.set_password("Pass1234!")

        teacher_a_user = User(school_id=sch_a.id, username="cal_teacher_a", email="cal_teacher_a@alpha.edu", role="teacher", is_verified=True)
        teacher_a_user.set_password("Pass1234!")

        stu_a1_user = User(school_id=sch_a.id, username="cal_stu_a1", email="cal_stu_a1@alpha.edu", role="student", is_verified=True)
        stu_a1_user.set_password("Pass1234!")

        stu_a2_user = User(school_id=sch_a.id, username="cal_stu_a2", email="cal_stu_a2@alpha.edu", role="student", is_verified=True)
        stu_a2_user.set_password("Pass1234!")

        parent_a_user = User(school_id=sch_a.id, username="cal_parent_a", email="cal_parent_a@alpha.edu", role="parent", is_verified=True)
        parent_a_user.set_password("Pass1234!")

        other_parent_user = User(school_id=sch_a.id, username="cal_parent_other", email="cal_parent_other@alpha.edu", role="parent", is_verified=True)
        other_parent_user.set_password("Pass1234!")

        db.session.add_all([admin_a, teacher_a_user, stu_a1_user, stu_a2_user, parent_a_user, other_parent_user])
        db.session.flush()

        teacher_a = Teacher(
            school_id=sch_a.id,
            user_id=teacher_a_user.id,
            first_name="Grace",
            last_name="Banda",
            staff_no="STF-CAL-01",
            email="cal_teacher_a@alpha.edu",
        )
        db.session.add(teacher_a)
        db.session.flush()

        # Teacher A is assigned ONLY to cls_a1 (Grade 10A), NOT cls_a2 (Grade 11B)
        ta = TeacherAssignment(
            school_id=sch_a.id,
            teacher_id=teacher_a.id,
            class_id=cls_a1.id,
            subject_id=subj_math.id,
        )
        db.session.add(ta)

        stu_a1 = Student(
            school_id=sch_a.id,
            user_id=stu_a1_user.id,
            first_name="Chanda",
            last_name="Phiri",
            admission_no="ADM-CAL-01",
            class_id=cls_a1.id,
            status="active",
        )
        stu_a2 = Student(
            school_id=sch_a.id,
            user_id=stu_a2_user.id,
            first_name="Mwila",
            last_name="Phiri",
            admission_no="ADM-CAL-02",
            class_id=cls_a2.id,
            status="active",
        )
        parent_a = Parent(
            school_id=sch_a.id,
            user_id=parent_a_user.id,
            first_name="Joseph",
            last_name="Phiri",
            email="cal_parent_a@alpha.edu",
            phone="0977100100",
        )
        other_parent = Parent(
            school_id=sch_a.id,
            user_id=other_parent_user.id,
            first_name="Mary",
            last_name="Zulu",
            email="cal_parent_other@alpha.edu",
            phone="0977200200",
        )
        db.session.add_all([stu_a1, stu_a2, parent_a, other_parent])
        db.session.flush()
        stu_a1_user.student_id = stu_a1.id
        stu_a2_user.student_id = stu_a2.id

        # Parent A linked to BOTH children (in different classes)
        db.session.add_all([
            ParentStudent(school_id=sch_a.id, parent_id=parent_a.id, student_id=stu_a1.id),
            ParentStudent(school_id=sch_a.id, parent_id=parent_a.id, student_id=stu_a2.id),
        ])

        # Upcoming Exam (tomorrow) for Grade 10A
        exam_a1 = Exam(
            school_id=sch_a.id,
            name="Mid-Term Mathematics Exam",
            term_id=term_a.id,
            class_id=cls_a1.id,
            subject_id=subj_math.id,
            start_date=today + datetime.timedelta(days=1),
            end_date=today + datetime.timedelta(days=1),
            status="scheduled",
        )
        # Upcoming Assignment (due tomorrow) for Grade 10A
        assign_a1 = Assignment(
            school_id=sch_a.id,
            title="Algebra Problem Set 1",
            description="Complete questions 1-10.",
            class_id=cls_a1.id,
            subject_id=subj_math.id,
            teacher_id=teacher_a.id,
            deadline=today + datetime.timedelta(days=1),
        )
        # Upcoming Assignment (due in 2 days) for Grade 11B (different teacher / unassigned to teacher_a)
        assign_a2 = Assignment(
            school_id=sch_a.id,
            title="Calculus Worksheet",
            description="Limits and continuity.",
            class_id=cls_a2.id,
            subject_id=subj_math.id,
            teacher_id=None,
            deadline=today + datetime.timedelta(days=2),
        )
        db.session.add_all([exam_a1, assign_a1, assign_a2])

        # ── School B ──
        sch_b = School(
            name="Beta College",
            subdomain="beta-cal",
            email="admin@beta-cal.edu",
            is_active=True,
            is_email_verified=True,
        )
        db.session.add(sch_b)
        db.session.flush()

        cls_b1 = SchoolClass(school_id=sch_b.id, name="Form 1")
        admin_b = User(school_id=sch_b.id, username="cal_admin_b", email="cal_admin_b@beta.edu", role="admin", is_verified=True)
        admin_b.set_password("Pass1234!")
        stu_b1_user = User(school_id=sch_b.id, username="cal_stu_b1", email="cal_stu_b1@beta.edu", role="student", is_verified=True)
        stu_b1_user.set_password("Pass1234!")
        db.session.add_all([cls_b1, admin_b, stu_b1_user])
        db.session.flush()

        stu_b1 = Student(
            school_id=sch_b.id,
            user_id=stu_b1_user.id,
            first_name="Lombe",
            last_name="Kunda",
            admission_no="ADM-B-01",
            class_id=cls_b1.id,
            status="active",
        )
        db.session.add(stu_b1)
        db.session.flush()

        ev_b = CalendarEvent(
            school_id=sch_b.id,
            title="Beta Confidential Board Day",
            category="meeting",
            start_datetime=now + datetime.timedelta(hours=12),
            end_datetime=now + datetime.timedelta(hours=14),
            all_day=False,
            audience="all",
            reminder_hours_before=24,
            created_by_user_id=admin_b.id,
        )
        db.session.add(ev_b)
        db.session.commit()

        return {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "cls_a1_id": cls_a1.id,
            "cls_a2_id": cls_a2.id,
            "cls_b1_id": cls_b1.id,
            "stu_a1_id": stu_a1.id,
            "stu_a2_id": stu_a2.id,
            "stu_a1_user_id": stu_a1_user.id,
            "stu_a2_user_id": stu_a2_user.id,
            "parent_a_user_id": parent_a_user.id,
            "teacher_a_user_id": teacher_a_user.id,
            "admin_a_user_id": admin_a.id,
            "ev_b_id": ev_b.id,
        }


@pytest.fixture
def cal_env(tmp_path, monkeypatch):
    db_path = tmp_path / "phase0010_cal.db"
    monkeypatch.setenv("CRON_SECRET", "test-cron-secret-phase0010")
    app = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SECRET_KEY": "test-secret-phase0010",
            "RATELIMIT_ENABLED": False,
            "IS_PRODUCTION": False,
        }
    )
    ids = _seed_calendar_world(app)
    client = app.test_client()
    return app, client, ids, db_path


def test_01_admin_calendar_event_crud_and_invalid_date_validation(cal_env):
    """Admin can create, view, update, and delete events; invalid/reversed dates and categories are rejected."""
    _, client, ids, _ = cal_env
    _login(client, "cal_admin_a")

    # Reject reversed dates (end < start)
    r_rev = client.post(
        "/api/calendar/events",
        json={
            "title": "Reversed Event",
            "category": "event",
            "start_datetime": "2026-06-15T14:00:00Z",
            "end_datetime": "2026-06-15T10:00:00Z",
            "audience": "all",
        },
    )
    assert r_rev.status_code == 400
    assert "earlier" in r_rev.get_json()["error"].lower()

    # Reject invalid date format
    r_bad_dt = client.post(
        "/api/calendar/events",
        json={
            "title": "Bad Date",
            "category": "event",
            "start_datetime": "not-a-date",
            "audience": "all",
        },
    )
    assert r_bad_dt.status_code == 400

    # Reject invalid category
    r_bad_cat = client.post(
        "/api/calendar/events",
        json={
            "title": "Bad Cat",
            "category": "party",
            "start_datetime": "2026-06-15T10:00:00Z",
            "audience": "all",
        },
    )
    assert r_bad_cat.status_code == 400

    # Reject out-of-range reminder hours
    r_bad_rem = client.post(
        "/api/calendar/events",
        json={
            "title": "Bad Reminder",
            "category": "event",
            "start_datetime": "2026-06-15T10:00:00Z",
            "reminder_hours_before": 9999,
            "audience": "all",
        },
    )
    assert r_bad_rem.status_code == 400

    # Valid creation with timezone-aware ISO string
    r_create = client.post(
        "/api/calendar/events",
        json={
            "title": "Founders Day Holiday",
            "description": "School closed for Founders Day.",
            "category": "holiday",
            "start_datetime": "2026-06-20T08:00:00+02:00",
            "end_datetime": "2026-06-20T17:00:00+02:00",
            "all_day": True,
            "location": "Main Campus",
            "audience": "all",
            "reminder_hours_before": 48,
        },
    )
    assert r_create.status_code == 201
    ev_data = r_create.get_json()["event"]
    raw_id = ev_data["raw_id"]
    assert ev_data["title"] == "Founders Day Holiday"
    assert ev_data["category"] == "holiday"
    assert ev_data["editable"] is True

    # GET returns created event + term + exam + assignments
    r_get = client.get("/api/calendar/events")
    assert r_get.status_code == 200
    payload = r_get.get_json()
    sources = {e["source"] for e in payload["events"]}
    assert {"calendar_event", "term", "exam", "assignment"}.issubset(sources)
    assert payload["permissions"]["can_create_schoolwide"] is True
    assert payload["permissions"]["can_process_reminders"] is True

    # Update event
    r_upd = client.put(
        f"/api/calendar/events/{raw_id}",
        json={
            "title": "Founders Day Celebration",
            "location": "Assembly Hall",
            "reminder_hours_before": 24,
        },
    )
    assert r_upd.status_code == 200
    assert r_upd.get_json()["event"]["title"] == "Founders Day Celebration"
    assert r_upd.get_json()["event"]["location"] == "Assembly Hall"

    # Delete event
    r_del = client.delete(f"/api/calendar/events/{raw_id}")
    assert r_del.status_code == 200

    # Confirm deleted
    r_get2 = client.get("/api/calendar/events")
    assert all(e["id"] != f"event-{raw_id}" for e in r_get2.get_json()["events"])


def test_02_teacher_calendar_visibility_and_class_scope_permissions(cal_env):
    """Teachers see school-wide & assigned-class items; can CRUD only own assigned-class events."""
    _, client, ids, _ = cal_env

    # Admin creates a school-wide event first
    _login(client, "cal_admin_a")
    r_adm = client.post(
        "/api/calendar/events",
        json={
            "title": "Staff Development Workshop",
            "category": "meeting",
            "start_datetime": "2026-07-05T09:00:00Z",
            "end_datetime": "2026-07-05T12:00:00Z",
            "audience": "teachers",
        },
    )
    assert r_adm.status_code == 201
    adm_ev_id = r_adm.get_json()["event"]["raw_id"]
    _logout(client)

    # Teacher logs in
    _login(client, "cal_teacher_a")

    # Cannot create school-wide event
    r_forbid_all = client.post(
        "/api/calendar/events",
        json={
            "title": "Unauthorized School Event",
            "category": "event",
            "start_datetime": "2026-07-10T09:00:00Z",
            "audience": "all",
        },
    )
    assert r_forbid_all.status_code == 403

    # Cannot create event for unassigned class (cls_a2)
    r_forbid_cls = client.post(
        "/api/calendar/events",
        json={
            "title": "Unassigned Class Event",
            "category": "event",
            "start_datetime": "2026-07-10T09:00:00Z",
            "audience": "class",
            "class_id": ids["cls_a2_id"],
        },
    )
    assert r_forbid_cls.status_code == 403

    # CAN create event for assigned class (cls_a1)
    r_ok = client.post(
        "/api/calendar/events",
        json={
            "title": "Grade 10A Math Revision",
            "category": "event",
            "start_datetime": "2026-07-11T14:00:00Z",
            "end_datetime": "2026-07-11T15:30:00Z",
            "audience": "class",
            "class_id": ids["cls_a1_id"],
        },
    )
    assert r_ok.status_code == 201
    t_ev_id = r_ok.get_json()["event"]["raw_id"]

    # Teacher cannot edit or delete admin's event
    assert client.put(f"/api/calendar/events/{adm_ev_id}", json={"title": "Hijacked"}).status_code == 403
    assert client.delete(f"/api/calendar/events/{adm_ev_id}").status_code == 403

    # Teacher CAN edit and delete own assigned-class event
    assert client.put(f"/api/calendar/events/{t_ev_id}", json={"title": "Grade 10A Math Lab"}).status_code == 200
    r_list = client.get("/api/calendar/events")
    assert r_list.status_code == 200
    evs = r_list.get_json()["events"]
    titles = {e["title"] for e in evs}
    assert "Staff Development Workshop" in titles
    assert "Grade 10A Math Lab" in titles
    assert "Due: Algebra Problem Set 1" in titles
    assert "Due: Calculus Worksheet" not in titles  # cls_a2 not assigned to teacher

    assert client.delete(f"/api/calendar/events/{t_ev_id}").status_code == 200


def test_03_student_calendar_visibility_and_readonly_enforcement(cal_env):
    """Students see school/student/own-class events, exams, and assignment deadlines; cannot write."""
    _, client, ids, _ = cal_env

    # Seed events with different audiences as Admin
    _login(client, "cal_admin_a")
    for payload in [
        {"title": "All-School Assembly", "category": "event", "start_datetime": "2026-08-01T08:00:00Z", "audience": "all"},
        {"title": "Teachers Only Briefing", "category": "meeting", "start_datetime": "2026-08-02T08:00:00Z", "audience": "teachers"},
        {"title": "Grade 10A Science Trip", "category": "sports", "start_datetime": "2026-08-03T08:00:00Z", "audience": "class", "class_id": ids["cls_a1_id"]},
        {"title": "Grade 11B Debate", "category": "sports", "start_datetime": "2026-08-04T08:00:00Z", "audience": "class", "class_id": ids["cls_a2_id"]},
    ]:
        assert client.post("/api/calendar/events", json=payload).status_code == 201
    _logout(client)

    # Student 1 (Grade 10A) logs in
    _login(client, "cal_stu_a1")
    r_get = client.get("/api/calendar/events")
    assert r_get.status_code == 200
    body = r_get.get_json()
    titles = {e["title"] for e in body["events"]}

    assert "All-School Assembly" in titles
    assert "Grade 10A Science Trip" in titles
    assert "Exam: Mid-Term Mathematics Exam" in titles
    assert "Due: Algebra Problem Set 1" in titles
    assert "Teachers Only Briefing" not in titles
    assert "Grade 11B Debate" not in titles
    assert "Due: Calculus Worksheet" not in titles
    assert body["permissions"]["can_create"] is False
    assert all(e["editable"] is False for e in body["events"])

    # Student cannot create, update, delete, or trigger reminders
    assert client.post("/api/calendar/events", json={"title": "Hack", "start_datetime": "2026-08-05T08:00:00Z"}).status_code == 403
    assert client.post("/api/calendar/reminders/process").status_code == 403


def test_04_parent_multi_child_calendar_visibility_and_readonly_enforcement(cal_env):
    """Parents see relevant events/exams/assignments for linked children, support child_id filter, and are read-only."""
    _, client, ids, _ = cal_env

    # Admin creates class-specific events for both classes
    _login(client, "cal_admin_a")
    r1 = client.post(
        "/api/calendar/events",
        json={"title": "Grade 10A Parent Meet", "category": "meeting", "start_datetime": "2026-09-01T10:00:00Z", "audience": "class", "class_id": ids["cls_a1_id"]},
    )
    assert r1.status_code == 201
    ev1_id = r1.get_json()["event"]["raw_id"]
    assert client.post(
        "/api/calendar/events",
        json={"title": "Grade 11B Career Day", "category": "event", "start_datetime": "2026-09-02T10:00:00Z", "audience": "class", "class_id": ids["cls_a2_id"]},
    ).status_code == 201
    _logout(client)

    # Parent A (linked to both Chanda in 10A and Mwila in 11B)
    _login(client, "cal_parent_a")
    r_all = client.get("/api/calendar/events")
    assert r_all.status_code == 200
    data_all = r_all.get_json()
    assert len(data_all["children"]) == 2
    titles_all = {e["title"] for e in data_all["events"]}
    assert "Grade 10A Parent Meet" in titles_all
    assert "Grade 11B Career Day" in titles_all
    assert "Due: Algebra Problem Set 1 (Chanda)" in titles_all
    assert "Due: Calculus Worksheet (Mwila)" in titles_all
    assert data_all["permissions"]["can_create"] is False

    # Filter to child 1 (Grade 10A) only
    r_c1 = client.get(f"/api/calendar/events?child_id={ids['stu_a1_id']}")
    assert r_c1.status_code == 200
    titles_c1 = {e["title"] for e in r_c1.get_json()["events"]}
    assert "Grade 10A Parent Meet" in titles_c1
    assert "Due: Algebra Problem Set 1 (Chanda)" in titles_c1
    assert "Grade 11B Career Day" not in titles_c1
    assert "Due: Calculus Worksheet (Mwila)" not in titles_c1

    # Read-only enforcement for Parent
    assert client.post("/api/calendar/events", json={"title": "Parent Edit", "start_datetime": "2026-09-03T10:00:00Z"}).status_code == 403
    assert client.put(f"/api/calendar/events/{ev1_id}", json={"title": "Parent Update"}).status_code == 403
    assert client.delete(f"/api/calendar/events/{ev1_id}").status_code == 403
    assert client.post("/api/calendar/reminders/process").status_code == 403
    _logout(client)

    # Unlinked parent requesting stu_a1_id gets 403
    _login(client, "cal_parent_other")
    r_unlinked = client.get(f"/api/calendar/events?child_id={ids['stu_a1_id']}")
    assert r_unlinked.status_code == 403


def test_05_reminder_processing_authorization_and_deduplication(cal_env):
    """Reminder processor enforces auth, sends deduplicated event/exam/assignment reminders, and GET does zero DB writes."""
    app, client, ids, _ = cal_env

    # Unauthenticated request rejected with 401
    r_unauth = client.post("/api/calendar/reminders/process")
    assert r_unauth.status_code == 401

    # Invalid cron bearer rejected with 401
    r_bad_cron = client.post(
        "/api/calendar/reminders/process",
        headers={"Authorization": "Bearer wrong-secret"},
    )
    assert r_bad_cron.status_code == 401

    # Admin creates an upcoming event within 12 hours (reminder_hours_before=24)
    _login(client, "cal_admin_a")
    soon = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=10)).isoformat()
    soon_end = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=12)).isoformat()
    r_ev = client.post(
        "/api/calendar/events",
        json={
            "title": "Tomorrow Sports Day",
            "category": "sports",
            "start_datetime": soon,
            "end_datetime": soon_end,
            "audience": "class",
            "class_id": ids["cls_a1_id"],
            "reminder_hours_before": 24,
        },
    )
    assert r_ev.status_code == 201

    # Verify ordinary GET /api/calendar/events performs ZERO notification writes
    with app.app_context():
        before_count = Notification.query.count()
    assert client.get("/api/calendar/events").status_code == 200
    with app.app_context():
        assert Notification.query.count() == before_count

    # Admin triggers reminder processing -> creates event, exam, and assignment reminders
    r_proc1 = client.post("/api/calendar/reminders/process", json={"exam_reminder_hours": 48})
    assert r_proc1.status_code == 200
    p1 = r_proc1.get_json()
    assert p1["schools_processed"] == 1
    assert p1["event_reminders_created"] >= 2  # student + parent + teacher
    assert p1["exam_reminders_created"] >= 2   # student + parent
    assert p1["assignment_students_notified"] >= 1

    # Second run is 100% idempotent -> ZERO duplicate notifications created
    with app.app_context():
        count_after_first = Notification.query.count()
    r_proc2 = client.post("/api/calendar/reminders/process", json={"exam_reminder_hours": 48})
    assert r_proc2.status_code == 200
    p2 = r_proc2.get_json()
    assert p2["event_reminders_created"] == 0
    assert p2["exam_reminders_created"] == 0
    assert p2["assignment_students_notified"] == 0
    with app.app_context():
        assert Notification.query.count() == count_after_first
    _logout(client)

    # Scheduled Cron Bearer token processes all active schools (School A + School B)
    r_cron = client.post(
        "/api/calendar/reminders/process",
        headers={"Authorization": "Bearer test-cron-secret-phase0010"},
    )
    assert r_cron.status_code == 200
    pc = r_cron.get_json()
    assert pc["schools_processed"] == 2
    # School B had an upcoming event ("Beta Confidential Board Day") within 12h
    assert pc["event_reminders_created"] >= 1


def test_06_cross_school_calendar_isolation(cal_env):
    """Users from School A cannot view, edit, delete, or attach classes from School B."""
    _, client, ids, _ = cal_env
    _login(client, "cal_admin_a")

    # School A cannot see School B's event
    r_list = client.get("/api/calendar/events")
    assert r_list.status_code == 200
    titles = {e["title"] for e in r_list.get_json()["events"]}
    assert "Beta Confidential Board Day" not in titles

    # School A cannot edit or delete School B's event
    assert client.put(f"/api/calendar/events/{ids['ev_b_id']}", json={"title": "Cross-Tenant Hack"}).status_code == 404
    assert client.delete(f"/api/calendar/events/{ids['ev_b_id']}").status_code == 404

    # School A cannot create an event targeting School B's class
    r_cross_cls = client.post(
        "/api/calendar/events",
        json={
            "title": "Cross School Class Event",
            "category": "event",
            "start_datetime": "2026-10-01T09:00:00Z",
            "audience": "class",
            "class_id": ids["cls_b1_id"],
        },
    )
    assert r_cross_cls.status_code == 403


def test_07_calendar_persistence_across_application_restarts(cal_env, monkeypatch):
    """Calendar events and deduplicated reminder state persist across fresh Flask app instances."""
    app1, client1, ids, db_path = cal_env

    _login(client1, "cal_admin_a")
    soon = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=6)).isoformat()
    r_create = client1.post(
        "/api/calendar/events",
        json={
            "title": "Persistent Annual Prize Giving",
            "category": "event",
            "start_datetime": soon,
            "audience": "all",
            "reminder_hours_before": 24,
        },
    )
    assert r_create.status_code == 201
    r_rem1 = client1.post("/api/calendar/reminders/process")
    assert r_rem1.status_code == 200
    assert r_rem1.get_json()["event_reminders_created"] >= 1

    # Dispose first engine to simulate process restart
    with app1.app_context():
        db.session.remove()
        db.engine.dispose()

    # Boot fresh Flask application instance against same SQLite DB
    app2 = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "SECRET_KEY": "test-secret-phase0010",
            "RATELIMIT_ENABLED": False,
            "IS_PRODUCTION": False,
        }
    )
    client2 = app2.test_client()

    _login(client2, "cal_admin_a")
    r_get = client2.get("/api/calendar/events")
    assert r_get.status_code == 200
    titles = {e["title"] for e in r_get.get_json()["events"]}
    assert "Persistent Annual Prize Giving" in titles

    # Deduplication still holds across application restart
    r_rem2 = client2.post("/api/calendar/reminders/process")
    assert r_rem2.status_code == 200
    assert r_rem2.get_json()["event_reminders_created"] == 0
