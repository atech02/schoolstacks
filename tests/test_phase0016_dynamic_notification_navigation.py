"""
Phase 0016 — Dynamic Notification Navigation Automated Test Suite.

Covers:
1. Unread notification becomes read after single-click POST /api/notifications/<id>/read
2. Correct destination resolution across assignments, exam results, fees, announcements,
   attendance, library, subscription warnings, admin, and superadmin notifications
3. Already-read notification still returns valid destination
4. Unread counter updates immediately across read, list, read-all, and /api/bootstrap
5. Read status persists across subsequent fetches (refresh simulation)
6. API failure / invalid ID / unauthenticated access handled safely
7. Missing / unknown / external / cross-role destinations use safe internal fallback
8. Double-click / duplicate read calls are idempotent
9. Student and parent access restrictions (linked children only, own class only)
10. Teacher and admin permission boundaries
11. Superadmin notification visibility, unread counter, and navigation
12. Strict cross-school tenant isolation
"""

from __future__ import annotations

import datetime
import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    Announcement,
    Assignment,
    Exam,
    LibraryBook,
    LibraryBookCopy,
    LibraryLoan,
    Notification,
    Parent,
    ParentStudent,
    Payment,
    School,
    SchoolClass,
    Student,
    Subject,
    Teacher,
    Term,
    User,
)
from services.notifications import (
    build_notification_metadata,
    encode_notification_message,
    get_role_fallback_url,
    is_safe_internal_url,
    parse_notification_message,
    sanitize_internal_url,
)
from utils import send_notification


@pytest.fixture()
def app_ctx():
    app = create_app(
        {
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
            "AUTO_SCHEMA_SYNC": False,
            "ENABLE_SCHEDULER": False,
            "SECRET_KEY": "test-phase0016-secret",
        }
    )
    with app.app_context():
        db.create_all()

        # School A (active paid subscription)
        future_exp = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)
        school_a = School(
            name="Alpha Academy",
            subdomain="alpha",
            email="admin@alpha.test",
            plan="growth",
            is_active=True,
            subscription_ends_at=future_exp,
        )
        # School B (active paid subscription)
        school_b = School(
            name="Beta College",
            subdomain="beta",
            email="admin@beta.test",
            plan="growth",
            is_active=True,
            subscription_ends_at=future_exp,
        )
        db.session.add_all([school_a, school_b])
        db.session.flush()

        pw = generate_password_hash("Pass1234!")

        superadmin = User(
            username="superadmin",
            email="super@platform.test",
            password_hash=pw,
            role="superadmin",
            school_id=None,
            is_verified=True,
        )
        admin_a = User(
            username="admin_a",
            email="admin_a@alpha.test",
            password_hash=pw,
            role="admin",
            school_id=school_a.id,
            is_verified=True,
        )
        teacher_a_user = User(
            username="teacher_a",
            email="teacher_a@alpha.test",
            password_hash=pw,
            role="teacher",
            school_id=school_a.id,
            is_verified=True,
        )
        student_a1_user = User(
            username="student_a1",
            email="student_a1@alpha.test",
            password_hash=pw,
            role="student",
            school_id=school_a.id,
            is_verified=True,
        )
        student_a2_user = User(
            username="student_a2",
            email="student_a2@alpha.test",
            password_hash=pw,
            role="student",
            school_id=school_a.id,
            is_verified=True,
        )
        parent_a1_user = User(
            username="parent_a1",
            email="parent_a1@alpha.test",
            password_hash=pw,
            role="parent",
            school_id=school_a.id,
            is_verified=True,
        )
        admin_b = User(
            username="admin_b",
            email="admin_b@beta.test",
            password_hash=pw,
            role="admin",
            school_id=school_b.id,
            is_verified=True,
        )
        db.session.add_all(
            [
                superadmin,
                admin_a,
                teacher_a_user,
                student_a1_user,
                student_a2_user,
                parent_a1_user,
                admin_b,
            ]
        )
        db.session.flush()

        cls_a1 = SchoolClass(school_id=school_a.id, name="Grade 8A")
        cls_a2 = SchoolClass(school_id=school_a.id, name="Grade 9B")
        subj_a = Subject(school_id=school_a.id, name="Mathematics", code="MATH8")
        db.session.add_all([cls_a1, cls_a2, subj_a])
        db.session.flush()

        teacher_a = Teacher(
            school_id=school_a.id,
            user_id=teacher_a_user.id,
            staff_no="STF-001",
            first_name="Grace",
            last_name="Phiri",
        )
        parent_a1 = Parent(
            school_id=school_a.id,
            user_id=parent_a1_user.id,
            first_name="John",
            last_name="Banda",
            phone="0977111222",
        )
        db.session.add_all([teacher_a, parent_a1])
        db.session.flush()

        student_a1 = Student(
            school_id=school_a.id,
            user_id=student_a1_user.id,
            parent_id=parent_a1.id,
            class_id=cls_a1.id,
            admission_no="ADM-001",
            first_name="Chanda",
            last_name="Banda",
        )
        student_a2 = Student(
            school_id=school_a.id,
            user_id=student_a2_user.id,
            parent_id=None,
            class_id=cls_a2.id,
            admission_no="ADM-002",
            first_name="Mutale",
            last_name="Zimba",
        )
        db.session.add_all([student_a1, student_a2])
        db.session.flush()

        assign_a1 = Assignment(
            school_id=school_a.id,
            teacher_id=teacher_a.id,
            class_id=cls_a1.id,
            subject_id=subj_a.id,
            title="Algebra Worksheet 1",
            deadline=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3),
        )
        assign_a2 = Assignment(
            school_id=school_a.id,
            teacher_id=teacher_a.id,
            class_id=cls_a2.id,
            subject_id=subj_a.id,
            title="Grade 9 Geometry",
            deadline=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=4),
        )
        ann_a = Announcement(
            school_id=school_a.id,
            title="Mid-Term Assembly",
            message="Assembly starts at 08:00.",
            user_id=admin_a.id,
        )
        db.session.add_all([assign_a1, assign_a2, ann_a])
        db.session.commit()

        ctx_data = {
            "app": app,
            "school_a_id": school_a.id,
            "school_b_id": school_b.id,
            "superadmin_id": superadmin.id,
            "admin_a_id": admin_a.id,
            "teacher_a_user_id": teacher_a_user.id,
            "student_a1_user_id": student_a1_user.id,
            "student_a2_user_id": student_a2_user.id,
            "parent_a1_user_id": parent_a1_user.id,
            "admin_b_id": admin_b.id,
            "student_a1_id": student_a1.id,
            "student_a2_id": student_a2.id,
            "student_a2_name": f"{student_a2.first_name} {student_a2.last_name}",
            "assign_a1_id": assign_a1.id,
            "assign_a1_title": assign_a1.title,
            "assign_a2_title": assign_a2.title,
            "ann_a_id": ann_a.id,
            "ann_a_title": ann_a.title,
        }
    yield ctx_data


def _client_for(app, user_id: int, school_id: int | None):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)
        sess["_fresh"] = True
        if school_id is not None:
            sess["school_id"] = school_id
        else:
            sess.pop("school_id", None)
    return client


def _create_note(app, school_id: int, user_id: int, message: str, notif_type: str | None, is_read: bool = False) -> int:
    with app.app_context():
        note = Notification(
            school_id=school_id,
            user_id=user_id,
            message=message,
            type=notif_type,
            is_read=is_read,
        )
        db.session.add(note)
        db.session.commit()
        return note.id


def test_unread_click_marks_read_updates_count_and_persists_with_exact_destination(app_ctx):
    """Scenarios 1, 2, 4, 5: single click marks read, returns exact destination, updates count, persists."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    student_uid = app_ctx["student_a1_user_id"]
    assign_a1_id = app_ctx["assign_a1_id"]
    assign_a1_title = app_ctx["assign_a1_title"]
    ann_a_id = app_ctx["ann_a_id"]
    ann_a_title = app_ctx["ann_a_title"]

    n1_id = _create_note(
        app,
        school_a_id,
        student_uid,
        f"New Mathematics assignment: '{assign_a1_title}' (Due: 2027-01-10).",
        "assignment",
    )
    n2_id = _create_note(
        app,
        school_a_id,
        student_uid,
        f"New announcement: {ann_a_title}",
        "announcement",
    )

    client = _client_for(app, student_uid, school_a_id)

    # Initial bootstrap shows 2 unread
    boot_before = client.get("/api/bootstrap").get_json()
    assert boot_before["unread_notifications"] == 2

    # Single click on n1 marks it read and returns exact assignment deep link
    res = client.post(f"/api/notifications/{n1_id}/read")
    assert res.status_code == 200
    body = res.get_json()
    assert body["notification"]["is_read"] is True
    assert body["target_url"] == f"/student/dashboard?tab=assignments&assignment_id={assign_a1_id}"
    assert body["unread_notifications"] == 1

    # Persists on subsequent GET /api/notifications and /api/bootstrap (refresh simulation)
    listed = client.get("/api/notifications").get_json()
    assert listed["unread_notifications"] == 1
    by_id = {n["id"]: n for n in listed["notifications"]}
    assert by_id[n1_id]["is_read"] is True
    assert by_id[n2_id]["is_read"] is False
    assert by_id[n2_id]["target_url"] == f"/student/dashboard?tab=announcements&announcement_id={ann_a_id}"

    boot_after = client.get("/api/bootstrap").get_json()
    assert boot_after["unread_notifications"] == 1

    # Mark all read clears remaining unread count
    read_all = client.post("/api/notifications/read-all")
    assert read_all.status_code == 200
    assert read_all.get_json()["unread_notifications"] == 0
    assert client.get("/api/bootstrap").get_json()["unread_notifications"] == 0


def test_already_read_and_double_click_idempotency(app_ctx):
    """Scenarios 3 & 8: already-read notifications still navigate; double-click is safe & idempotent."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    student_uid = app_ctx["student_a1_user_id"]

    note_id = _create_note(
        app,
        school_a_id,
        student_uid,
        "Exam Results Published: Mathematics (Term 1) - Score: 88",
        "exam",
        is_read=False,
    )

    client = _client_for(app, student_uid, school_a_id)

    r1 = client.post(f"/api/notifications/{note_id}/read")
    r2 = client.post(f"/api/notifications/{note_id}/read")

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.get_json()["target_url"] == "/student/dashboard?tab=results"
    assert r2.get_json()["target_url"] == "/student/dashboard?tab=results"
    assert r1.get_json()["unread_notifications"] == 0
    assert r2.get_json()["unread_notifications"] == 0
    assert r2.get_json()["notification"]["is_read"] is True


def test_all_notification_types_destination_mapping_across_roles(app_ctx):
    """Scenario 2 & 10: verify assignment, exam, fee, announcement, attendance, library, subscription routes."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    admin_a_id = app_ctx["admin_a_id"]
    teacher_a_uid = app_ctx["teacher_a_user_id"]
    student_a1_uid = app_ctx["student_a1_user_id"]
    parent_a1_uid = app_ctx["parent_a1_user_id"]
    stu_a1_id = app_ctx["student_a1_id"]
    assign_a1_id = app_ctx["assign_a1_id"]
    assign_a1_title = app_ctx["assign_a1_title"]

    # Admin destinations
    admin_client = _client_for(app, admin_a_id, school_a_id)
    admin_cases = [
        ("subscription_expiry_warning", "Subscription expires in 7 days", "/billing/plans"),
        ("exam", "New exam marks submitted for approval: Math", "/admin/dashboard?tab=approvals"),
        ("fee", "Fee payment received for Term 1", "/admin/dashboard?tab=fees"),
        ("library_overdue", "Overdue library book alert", "/admin/dashboard?tab=library"),
        ("attendance", "Daily attendance summary", "/admin/dashboard?tab=attendance"),
    ]
    for n_type, msg, expected in admin_cases:
        n_id = _create_note(app, school_a_id, admin_a_id, msg, n_type)
        r = admin_client.post(f"/api/notifications/{n_id}/read")
        assert r.status_code == 200
        assert r.get_json()["target_url"] == expected

    # Teacher destinations
    teacher_client = _client_for(app, teacher_a_uid, school_a_id)
    teacher_cases = [
        (
            "assignment_submission",
            f"Chanda Banda (ADM-001) submitted '{assign_a1_title}' (v1).",
            f"/teacher/dashboard?tab=assignments&assignment_id={assign_a1_id}",
        ),
        ("exam", "Exam marks approved", "/teacher/dashboard?tab=results"),
        ("library", "Library inventory updated", "/teacher/dashboard?tab=library"),
        ("calendar_reminder", "Sports Day tomorrow", "/teacher/dashboard?tab=calendar"),
    ]
    for n_type, msg, expected in teacher_cases:
        n_id = _create_note(app, school_a_id, teacher_a_uid, msg, n_type)
        r = teacher_client.post(f"/api/notifications/{n_id}/read")
        assert r.status_code == 200
        assert r.get_json()["target_url"] == expected

    # Student destinations
    student_client = _client_for(app, student_a1_uid, school_a_id)
    student_cases = [
        ("fee", "Outstanding balance of K500.00 for Term 1", "/student/dashboard?tab=fees"),
        ("library_loan", "Book issued from school library", "/student/dashboard?tab=library"),
        ("attendance", "Marked late today", "/student/dashboard?tab=attendance"),
        ("material", "New material uploaded: Revision Pack", "/student/dashboard?tab=materials"),
    ]
    for n_type, msg, expected in student_cases:
        n_id = _create_note(app, school_a_id, student_a1_uid, msg, n_type)
        r = student_client.post(f"/api/notifications/{n_id}/read")
        assert r.status_code == 200
        assert r.get_json()["target_url"] == expected

    # Parent destinations (with automatic linked child_id!)
    parent_client = _client_for(app, parent_a1_uid, school_a_id)
    parent_cases = [
        (
            "attendance",
            "Attendance Alert: Chanda Banda was marked absent on 2027-01-01.",
            f"/parent/dashboard?tab=attendance&child_id={stu_a1_id}",
        ),
        (
            "assignment",
            f"New Mathematics assignment for Chanda Banda: '{assign_a1_title}'.",
            f"/parent/dashboard?tab=assignments&child_id={stu_a1_id}&assignment_id={assign_a1_id}",
        ),
        (
            "fee",
            "Fee payment confirmed for Chanda Banda",
            f"/parent/dashboard?tab=fees&child_id={stu_a1_id}",
        ),
        (
            "library_overdue",
            "Library book overdue for Chanda Banda",
            f"/parent/dashboard?tab=library&child_id={stu_a1_id}",
        ),
    ]
    for n_type, msg, expected in parent_cases:
        n_id = _create_note(app, school_a_id, parent_a1_uid, msg, n_type)
        r = parent_client.post(f"/api/notifications/{n_id}/read")
        assert r.status_code == 200
        assert r.get_json()["target_url"] == expected


def test_safe_fallback_and_open_redirect_prevention(app_ctx):
    """Scenario 7: external/malformed/cross-role URLs are blocked; unknown types fall back safely."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    student_a1_uid = app_ctx["student_a1_user_id"]

    # Unit verification of URL sanitizer
    for dangerous in [
        "https://evil.example/phish",
        "http://evil.example",
        "//evil.example/path",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "/student/../admin/dashboard",
        "/admin/dashboard",  # cross-role for student
        "/superadmin/schools",  # cross-role for student
        "\\admin\\dashboard",
        "",
        None,
    ]:
        assert is_safe_internal_url(dangerous, role="student") is False
        safe, used_fallback = sanitize_internal_url(dangerous, role="student")
        assert safe == get_role_fallback_url("student") == "/student/dashboard"
        assert used_fallback is True

    # Missing / unknown notification type falls back cleanly to role dashboard
    unknown_note_id = _create_note(
        app,
        school_a_id,
        student_a1_uid,
        "General platform update with no specific type",
        None,
    )
    client = _client_for(app, student_a1_uid, school_a_id)
    r = client.post(f"/api/notifications/{unknown_note_id}/read")
    assert r.status_code == 200
    body = r.get_json()
    assert body["target_url"] == "/student/dashboard"
    assert body["notification"]["fallback_used"] is True


def test_student_and_parent_access_restrictions(app_ctx):
    """Scenario 9: student cannot see other class assignment_id; parent only routes to linked children."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    student_a1_uid = app_ctx["student_a1_user_id"]
    student_a2_uid = app_ctx["student_a2_user_id"]
    parent_a1_uid = app_ctx["parent_a1_user_id"]
    stu_a1_id = app_ctx["student_a1_id"]
    stu_a2_id = app_ctx["student_a2_id"]
    stu_a2_name = app_ctx["student_a2_name"]
    assign_a2_title = app_ctx["assign_a2_title"]

    # Notification for Student A1 mentioning Class 2's assignment title must NOT attach assign_a2.id
    n_other_class_id = _create_note(
        app,
        school_a_id,
        student_a1_uid,
        f"Assignment reference: '{assign_a2_title}'.",
        "assignment",
    )
    # Notification belonging to Student A2
    n_stu2_id = _create_note(
        app,
        school_a_id,
        student_a2_uid,
        "Private note for Student A2",
        "exam",
    )
    # Notification for Parent A1 mentioning unlinked student Mutale Zimba (stu_a2)
    n_parent_unlinked_id = _create_note(
        app,
        school_a_id,
        parent_a1_uid,
        f"Attendance Alert: {stu_a2_name} was marked absent.",
        "attendance",
    )

    student_client = _client_for(app, student_a1_uid, school_a_id)

    r_cls = student_client.post(f"/api/notifications/{n_other_class_id}/read")
    assert r_cls.status_code == 200
    assert "assignment_id=" not in r_cls.get_json()["target_url"]
    assert r_cls.get_json()["target_url"] == "/student/dashboard?tab=assignments"

    # Student A1 cannot mark Student A2's notification read
    r_forbidden = student_client.post(f"/api/notifications/{n_stu2_id}/read")
    assert r_forbidden.status_code == 404

    # Parent A1 must NEVER get unlinked stu_a2.id in target_url
    parent_client = _client_for(app, parent_a1_uid, school_a_id)
    r_parent = parent_client.post(f"/api/notifications/{n_parent_unlinked_id}/read")
    assert r_parent.status_code == 200
    target = r_parent.get_json()["target_url"]
    assert f"child_id={stu_a2_id}" not in target
    assert target == f"/parent/dashboard?tab=attendance&child_id={stu_a1_id}"


def test_superadmin_notification_navigation_and_bootstrap_count(app_ctx):
    """Scenario 11: Platform Superadmin sees notifications, unread count, and valid /superadmin destinations."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    superadmin_id = app_ctx["superadmin_id"]

    n_sub_id = _create_note(app, school_a_id, superadmin_id, "Alpha Academy subscription upgraded", "subscription")
    n_recon_id = _create_note(app, school_a_id, superadmin_id, "Uncertain SMS reservation requires review", "reconciliation")
    n_school_id = _create_note(app, school_a_id, superadmin_id, "New school registered: Alpha Academy", "onboarding")

    client = _client_for(app, superadmin_id, None)

    boot = client.get("/api/bootstrap").get_json()
    assert boot["unread_notifications"] == 3

    listed = client.get("/api/notifications").get_json()
    assert listed["unread_notifications"] == 3
    assert len(listed["notifications"]) == 3

    r1 = client.post(f"/api/notifications/{n_sub_id}/read")
    assert r1.status_code == 200
    assert r1.get_json()["target_url"] == "/superadmin/subscriptions"
    assert r1.get_json()["unread_notifications"] == 2

    r2 = client.post(f"/api/notifications/{n_recon_id}/read")
    assert r2.status_code == 200
    assert r2.get_json()["target_url"] == "/superadmin/reconciliation"
    assert r2.get_json()["unread_notifications"] == 1

    r3 = client.post(f"/api/notifications/{n_school_id}/read")
    assert r3.status_code == 200
    assert r3.get_json()["target_url"] == f"/superadmin/schools/{school_a_id}"
    assert r3.get_json()["unread_notifications"] == 0


def test_cross_school_isolation_and_api_failure_handling(app_ctx):
    """Scenarios 6 & 12: strict cross-school isolation, 404 on invalid IDs, auth required."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    school_b_id = app_ctx["school_b_id"]
    admin_a_id = app_ctx["admin_a_id"]
    admin_b_id = app_ctx["admin_b_id"]
    ann_a_id = app_ctx["ann_a_id"]
    ann_a_title = app_ctx["ann_a_title"]

    note_a_id = _create_note(app, school_a_id, admin_a_id, f"New announcement: {ann_a_title}", "announcement")
    # Even if School B admin receives an announcement with the same title as School A's announcement,
    # School A's announcement_id must NEVER leak into School B's destination!
    note_b_id = _create_note(app, school_b_id, admin_b_id, f"New announcement: {ann_a_title}", "announcement")

    # Unauthenticated access is blocked
    anon = app.test_client()
    assert anon.get("/api/notifications").status_code in (302, 401)
    assert anon.post(f"/api/notifications/{note_a_id}/read").status_code in (302, 401)

    # School B Admin cannot read or mark School A's notification
    client_b = _client_for(app, admin_b_id, school_b_id)
    assert client_b.post(f"/api/notifications/{note_a_id}/read").status_code == 404

    # Non-existent notification ID returns 404 cleanly
    assert client_b.post("/api/notifications/999999/read").status_code == 404

    # School A's notification remains unread!
    with app.app_context():
        refreshed = db.session.get(Notification, note_a_id)
        assert refreshed is not None
        assert refreshed.is_read is False

    # School B's announcement notification does NOT leak School A's announcement_id
    r_b = client_b.post(f"/api/notifications/{note_b_id}/read")
    assert r_b.status_code == 200
    assert r_b.get_json()["target_url"] == "/admin/dashboard?tab=announcements"
    assert f"announcement_id={ann_a_id}" not in r_b.get_json()["target_url"]


# ══════════════════════════════════════════════════════════════════════════════
#  PHASE 0016.1 — STRUCTURED NOTIFICATION DESTINATIONS & SECURITY AUDIT TESTS
# ══════════════════════════════════════════════════════════════════════════════

def test_structured_destinations_exact_records_and_clean_message(app_ctx):
    """Structured metadata resolves exact exam, payment, library loan, assignment, announcement & attendance records."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    student_uid = app_ctx["student_a1_user_id"]
    parent_uid = app_ctx["parent_a1_user_id"]
    teacher_uid = app_ctx["teacher_a_user_id"]
    admin_uid = app_ctx["admin_a_id"]
    stu_a1_id = app_ctx["student_a1_id"]
    assign_a1_id = app_ctx["assign_a1_id"]
    ann_a_id = app_ctx["ann_a_id"]

    with app.app_context():
        term = Term(
            school_id=school_a_id,
            name="Term 1 2027",
            start_date=datetime.date.today(),
            end_date=datetime.date.today() + datetime.timedelta(days=90),
            is_active=True,
        )
        db.session.add(term)
        db.session.flush()

        exam = Exam(
            school_id=school_a_id,
            name="Mid-Term Exam",
            term_id=term.id,
        )
        payment = Payment(
            school_id=school_a_id,
            student_id=stu_a1_id,
            term_id=term.id,
            amount_paid=250.0,
            reference="RCPT-0016",
            status="completed",
        )
        book = LibraryBook(
            school_id=school_a_id,
            title="Integrated Science Grade 8",
            authors_text="CDC Zambia",
        )
        db.session.add_all([exam, payment, book])
        db.session.flush()

        copy = LibraryBookCopy(
            school_id=school_a_id,
            book_id=book.id,
            accession_number="ACC-0016",
            barcode="BC-0016",
            status="issued",
        )
        db.session.add(copy)
        db.session.flush()

        loan = LibraryLoan(
            school_id=school_a_id,
            book_id=book.id,
            copy_id=copy.id,
            student_id=stu_a1_id,
            due_date=datetime.date.today() + datetime.timedelta(days=7),
            status="issued",
        )
        db.session.add(loan)
        db.session.flush()

        # Emit structured notifications using send_notification()
        send_notification(
            student_uid,
            school_a_id,
            "Structured assignment notice without quoting title",
            "assignment",
            entity_type="assignment",
            entity_id=assign_a1_id,
        )
        send_notification(
            student_uid,
            school_a_id,
            "Structured exam results published",
            "exam",
            entity_type="exam",
            entity_id=exam.id,
        )
        send_notification(
            student_uid,
            school_a_id,
            "Structured payment confirmed",
            "fee",
            entity_type="payment",
            entity_id=payment.id,
        )
        send_notification(
            student_uid,
            school_a_id,
            "Structured library loan issued",
            "library_loan",
            entity_type="library_loan",
            entity_id=loan.id,
        )
        send_notification(
            parent_uid,
            school_a_id,
            "Structured parent attendance alert",
            "attendance",
            entity_type="attendance",
            entity_id=stu_a1_id,
            destination_params={"child_id": stu_a1_id},
        )
        send_notification(
            parent_uid,
            school_a_id,
            "Structured parent loan overdue",
            "library_overdue",
            entity_type="library_loan",
            entity_id=loan.id,
            destination_params={"child_id": stu_a1_id},
        )
        send_notification(
            teacher_uid,
            school_a_id,
            "Structured teacher submission notice",
            "assignment_submission",
            entity_type="assignment",
            entity_id=assign_a1_id,
        )
        send_notification(
            admin_uid,
            school_a_id,
            "Structured announcement posted",
            "announcement",
            entity_type="announcement",
            entity_id=ann_a_id,
        )
        db.session.commit()

        exam_id, payment_id, loan_id = exam.id, payment.id, loan.id
        stu_notes = Notification.query.filter_by(user_id=student_uid).order_by(Notification.id.asc()).all()
        assert len(stu_notes) == 4
        # display_message strips metadata trailer cleanly
        assert "<!--ss_meta:" not in stu_notes[0].display_message
        assert stu_notes[0].display_message == "Structured assignment notice without quoting title"

    # Verify student structured resolutions & clean serialized messages
    stu_client = _client_for(app, student_uid, school_a_id)
    stu_list = stu_client.get("/api/notifications").get_json()["notifications"]
    by_msg = {n["message"]: n for n in stu_list}
    assert "<!--ss_meta:" not in by_msg["Structured assignment notice without quoting title"]["message"]
    assert by_msg["Structured assignment notice without quoting title"]["target_url"] == f"/student/dashboard?tab=assignments&assignment_id={assign_a1_id}"
    assert by_msg["Structured assignment notice without quoting title"]["resolution_source"] == "structured"
    assert by_msg["Structured exam results published"]["target_url"] == f"/student/dashboard?tab=results&exam_id={exam_id}"
    assert by_msg["Structured payment confirmed"]["target_url"] == f"/student/dashboard?tab=fees&payment_id={payment_id}"
    assert by_msg["Structured library loan issued"]["target_url"] == f"/student/dashboard?tab=library&loan_id={loan_id}"

    # Verify parent structured resolutions
    par_client = _client_for(app, parent_uid, school_a_id)
    par_list = par_client.get("/api/notifications").get_json()["notifications"]
    p_by_msg = {n["message"]: n for n in par_list}
    assert p_by_msg["Structured parent attendance alert"]["target_url"] == f"/parent/dashboard?tab=attendance&child_id={stu_a1_id}"
    assert p_by_msg["Structured parent loan overdue"]["target_url"] == f"/parent/dashboard?tab=library&child_id={stu_a1_id}&loan_id={loan_id}"

    # Verify teacher & admin structured resolutions
    t_client = _client_for(app, teacher_uid, school_a_id)
    t_note = t_client.get("/api/notifications").get_json()["notifications"][0]
    assert t_note["target_url"] == f"/teacher/dashboard?tab=assignments&assignment_id={assign_a1_id}"

    a_client = _client_for(app, admin_uid, school_a_id)
    a_note = a_client.get("/api/notifications").get_json()["notifications"][0]
    assert a_note["target_url"] == f"/admin/dashboard?tab=announcements&announcement_id={ann_a_id}"


def test_deleted_records_invalid_ids_and_unauthorized_structured_targets(app_ctx):
    """Deleted records, invalid entity IDs, unauthorized ownership, and spoofed trailers fall back safely."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    school_b_id = app_ctx["school_b_id"]
    student_a1_uid = app_ctx["student_a1_user_id"]
    parent_a1_uid = app_ctx["parent_a1_user_id"]
    admin_b_uid = app_ctx["admin_b_id"]
    superadmin_id = app_ctx["superadmin_id"]
    stu_a2_id = app_ctx["student_a2_id"]
    ann_a_id = app_ctx["ann_a_id"]

    with app.app_context():
        # Create and then delete an announcement to test deleted-record handling
        temp_ann = Announcement(
            school_id=school_a_id,
            title="Temporary Notice",
            message="Will be deleted",
            user_id=app_ctx["admin_a_id"],
        )
        db.session.add(temp_ann)
        db.session.flush()
        deleted_ann_id = temp_ann.id

        # Create a payment belonging to Student A2 (unauthorized for Student A1 and Parent A1)
        term = Term(
            school_id=school_a_id,
            name="Term 2 2027",
            start_date=datetime.date.today(),
            end_date=datetime.date.today() + datetime.timedelta(days=90),
            is_active=True,
        )
        db.session.add(term)
        db.session.flush()
        other_payment = Payment(
            school_id=school_a_id,
            student_id=stu_a2_id,
            term_id=term.id,
            amount_paid=100.0,
            reference="RCPT-OTHER",
            status="completed",
        )
        db.session.add(other_payment)
        db.session.flush()
        other_payment_id = other_payment.id

        # Delete temp_ann
        db.session.delete(temp_ann)

        # 1. Deleted announcement notification for Student A1
        send_notification(
            student_a1_uid,
            school_a_id,
            "Deleted announcement notice",
            "announcement",
            entity_type="announcement",
            entity_id=deleted_ann_id,
        )
        # 2. Unauthorized payment_id (belongs to Student A2) for Student A1
        send_notification(
            student_a1_uid,
            school_a_id,
            "Other student payment",
            "fee",
            entity_type="payment",
            entity_id=other_payment_id,
        )
        # 3. Invalid negative/zero entity_id and external redirect attempt
        send_notification(
            student_a1_uid,
            school_a_id,
            "Malicious redirect attempt <!--ss_meta:{\"destination\":\"https://evil.example\"}-->",
            "announcement",
            entity_type="announcement",
            entity_id=-42,
            destination="https://evil.example/phish",
        )
        # 4. Parent A1 with unauthorized unlinked child_id (stu_a2)
        send_notification(
            parent_a1_uid,
            school_a_id,
            "Unlinked child payment",
            "fee",
            entity_type="payment",
            entity_id=other_payment_id,
            destination_params={"child_id": stu_a2_id},
        )
        # 5. Cross-school announcement_id (School A's ann_a_id inside School B Admin's notification)
        send_notification(
            admin_b_uid,
            school_b_id,
            "Cross-school announcement attempt",
            "announcement",
            entity_type="announcement",
            entity_id=ann_a_id,
        )
        # 6. Superadmin notification pointing to non-existent school_id
        send_notification(
            superadmin_id,
            school_a_id,
            "Deleted school alert",
            "school",
            entity_type="school",
            entity_id=999999,
        )
        db.session.commit()

    # Student A1 checks
    stu_client = _client_for(app, student_a1_uid, school_a_id)
    stu_notes = {n["message"]: n for n in stu_client.get("/api/notifications").get_json()["notifications"]}

    # Deleted announcement drops announcement_id and falls back to announcements tab safely
    del_n = stu_notes["Deleted announcement notice"]
    assert del_n["target_url"] == "/student/dashboard?tab=announcements"
    assert del_n["fallback_used"] is True

    # Unauthorized payment drops payment_id and falls back to fees tab safely
    pay_n = stu_notes["Other student payment"]
    assert pay_n["target_url"] == "/student/dashboard?tab=fees"
    assert "payment_id=" not in pay_n["target_url"]
    assert pay_n["fallback_used"] is True

    # Spoofed trailer stripped & external destination rejected
    mal_n = stu_notes["Malicious redirect attempt"]
    assert "evil.example" not in mal_n["target_url"]
    assert mal_n["target_url"].startswith("/student/")

    # Parent A1 cannot access unlinked stu_a2 or stu_a2's payment
    par_client = _client_for(app, parent_a1_uid, school_a_id)
    par_n = par_client.get("/api/notifications").get_json()["notifications"][0]
    assert f"child_id={stu_a2_id}" not in par_n["target_url"]
    assert "payment_id=" not in par_n["target_url"]
    assert par_n["target_url"] == "/parent/dashboard?tab=fees"
    assert par_n["fallback_used"] is True

    # School B Admin cannot access School A's announcement_id
    admin_b_client = _client_for(app, admin_b_uid, school_b_id)
    ab_n = admin_b_client.get("/api/notifications").get_json()["notifications"][0]
    assert ab_n["target_url"] == "/admin/dashboard?tab=announcements"
    assert f"announcement_id={ann_a_id}" not in ab_n["target_url"]
    assert ab_n["fallback_used"] is True

    # Superadmin non-existent school_id falls back to /superadmin/schools
    sa_client = _client_for(app, superadmin_id, None)
    sa_n = sa_client.get("/api/notifications").get_json()["notifications"][0]
    assert sa_n["target_url"] == "/superadmin/schools"
    assert sa_n["fallback_used"] is True


def test_parent_student_junction_table_linkage_supported(app_ctx):
    """Parent linked strictly via ParentStudent junction table (not Student.parent_id) is authorized."""
    app = app_ctx["app"]
    school_a_id = app_ctx["school_a_id"]
    parent_a1_uid = app_ctx["parent_a1_user_id"]
    stu_a2_id = app_ctx["student_a2_id"]

    with app.app_context():
        parent = Parent.query.filter_by(user_id=parent_a1_uid, school_id=school_a_id).first()
        db.session.add(ParentStudent(school_id=school_a_id, parent_id=parent.id, student_id=stu_a2_id))
        send_notification(
            parent_a1_uid,
            school_a_id,
            "Junction-linked child attendance alert",
            "attendance",
            entity_type="attendance",
            entity_id=stu_a2_id,
            destination_params={"child_id": stu_a2_id},
        )
        db.session.commit()

    par_client = _client_for(app, parent_a1_uid, school_a_id)
    n = par_client.get("/api/notifications").get_json()["notifications"][0]
    assert n["target_url"] == f"/parent/dashboard?tab=attendance&child_id={stu_a2_id}"
    assert n["fallback_used"] is False


def test_metadata_encoder_and_parser_edge_cases():
    """Unit tests for metadata encoder/parser: spoofing stripped, corrupted JSON safely ignored."""
    meta = build_notification_metadata(
        entity_type="assignment",
        entity_id=42,
        destination="https://evil.example",  # rejected
        destination_params={"child_id": 7, "evil_key": "x", "assignment_id": -5},
    )
    assert meta == {"entity_type": "assignment", "entity_id": 42, "destination_params": {"child_id": 7}}

    encoded = encode_notification_message("Hello <!--ss_meta:{\"entity_id\":999}-->", meta)
    clean, parsed = parse_notification_message(encoded)
    assert clean == "Hello"
    assert parsed == meta

    # Legacy plain text parses with None metadata
    clean_legacy, parsed_legacy = parse_notification_message("Legacy plain notification")
    assert clean_legacy == "Legacy plain notification"
    assert parsed_legacy is None

    # Corrupted trailer is stripped safely without raising
    clean_bad, parsed_bad = parse_notification_message("Broken\n<!--ss_meta:{not-json}-->")
    assert clean_bad == "Broken"
    assert parsed_bad is None


def test_unauthenticated_api_endpoints_return_401_json_not_html_redirect(app_ctx):
    """Unauthenticated /api/* requests must return HTTP 401 JSON, never 302 HTML redirect to /login."""
    app = app_ctx["app"]
    anon = app.test_client()

    for path in (
        "/api/admin/overview",
        "/api/notifications",
        "/api/admin/class-teachers",
        "/api/library/loans",
    ):
        resp = anon.get(path)
        assert resp.status_code == 401, f"{path} returned {resp.status_code}"
        assert resp.is_json
        body = resp.get_json()
        assert body.get("code") == "AUTH_REQUIRED"
        assert "error" in body

    post_resp = anon.post("/api/admin/teachers", json={"first_name": "Test"})
    assert post_resp.status_code == 401
    assert post_resp.is_json
    assert post_resp.get_json().get("code") == "AUTH_REQUIRED"

    # Legacy HTML route still redirects to login (302)
    html_resp = anon.get("/admin/dashboard")
    assert html_resp.status_code == 302


