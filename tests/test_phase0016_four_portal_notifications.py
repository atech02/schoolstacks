"""
Phase 0016.1 — Four-Portal Notification Remediation Automated Test Suite.

Covers all seven approved fixes end-to-end:
- FIX 1: School-wide & class-specific announcements notify Students, linked Parents
         (both ParentStudent and legacy Student.parent_id), Teachers, and other Admins.
- FIX 2: Examination mark submission notifies ALL active school admins (not just .first()),
         with strict cross-school isolation.
- FIX 3: Examination approval/publishing notifies responsible Teachers as well as Students & Parents;
         rejection continues working even without explicit class_id.
- FIX 4: Manual fee payment notifies Student and linked Parents transactionally with entity_type="payment";
         failed payments create zero notifications.
- FIX 5: API study material creation notifies active class Students and linked Parents with entity_type="material";
         other classes receive nothing; failed uploads create zero notifications.
- FIX 6: Assignment submission resolves authoring teacher, admin-created assignment class/subject teacher,
         and Teacher.staff_no fallback when Teacher.user_id is None; unrelated teachers receive nothing.
- FIX 7: Frontend ParentPortal <-> AppLayout notification sync event wiring verified.
"""

from __future__ import annotations

import datetime
import io
from pathlib import Path
import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    Assignment,
    ClassTeacherAllocation,
    Exam,
    FeeStructure,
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


@pytest.fixture()
def four_portal_env(tmp_path):
    app = create_app(
        {
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
            "AUTO_SCHEMA_SYNC": False,
            "ENABLE_SCHEDULER": False,
            "SECRET_KEY": "test-phase0016-four-portal-secret",
            "UPLOAD_FOLDER": str(tmp_path / "uploads"),
        }
    )
    with app.app_context():
        db.create_all()

        future_exp = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)
        school_a = School(
            name="Alpha School",
            subdomain="alpha",
            email="admin1@alpha.test",
            plan="growth",
            is_active=True,
            subscription_ends_at=future_exp,
        )
        school_b = School(
            name="Beta School",
            subdomain="beta",
            email="admin@beta.test",
            plan="growth",
            is_active=True,
            subscription_ends_at=future_exp,
        )
        db.session.add_all([school_a, school_b])
        db.session.flush()

        pw = generate_password_hash("Pass1234!")

        admin_a1 = User(username="admin_a1", email="admin1@alpha.test", password_hash=pw, role="admin", school_id=school_a.id, is_verified=True)
        admin_a2 = User(username="admin_a2", email="admin2@alpha.test", password_hash=pw, role="admin", school_id=school_a.id, is_verified=True)
        admin_b = User(username="admin_b", email="admin@beta.test", password_hash=pw, role="admin", school_id=school_b.id, is_verified=True)

        teacher_a1_u = User(username="ST1001", email="t1@alpha.test", password_hash=pw, role="teacher", school_id=school_a.id, is_verified=True)
        teacher_a2_u = User(username="ST1002", email="t2@alpha.test", password_hash=pw, role="teacher", school_id=school_a.id, is_verified=True)
        teacher_a3_u = User(username="ST1003", email="t3@alpha.test", password_hash=pw, role="teacher", school_id=school_a.id, is_verified=True)

        stu_a1_u = User(username="ADM101", email="s1@alpha.test", password_hash=pw, role="student", school_id=school_a.id, is_verified=True)
        stu_a2_u = User(username="ADM102", email="s2@alpha.test", password_hash=pw, role="student", school_id=school_a.id, is_verified=True)

        parent_a1_u = User(username="PAR101", email="p1@alpha.test", password_hash=pw, role="parent", school_id=school_a.id, is_verified=True)
        parent_a2_u = User(username="PAR102", email="p2@alpha.test", password_hash=pw, role="parent", school_id=school_a.id, is_verified=True)
        parent_unlinked_u = User(username="PAR999", email="p999@alpha.test", password_hash=pw, role="parent", school_id=school_a.id, is_verified=True)

        db.session.add_all([
            admin_a1, admin_a2, admin_b,
            teacher_a1_u, teacher_a2_u, teacher_a3_u,
            stu_a1_u, stu_a2_u,
            parent_a1_u, parent_a2_u, parent_unlinked_u,
        ])
        db.session.flush()

        cls_8a = SchoolClass(school_id=school_a.id, name="Grade 8A")
        cls_9b = SchoolClass(school_id=school_a.id, name="Grade 9B")
        subj_math = Subject(school_id=school_a.id, name="Mathematics", code="MTH")
        subj_sci = Subject(school_id=school_a.id, name="Science", code="SCI")
        term = Term(
            school_id=school_a.id,
            name="Term 1 2027",
            start_date=datetime.date.today(),
            end_date=datetime.date.today() + datetime.timedelta(days=90),
            is_active=True,
        )
        db.session.add_all([cls_8a, cls_9b, subj_math, subj_sci, term])
        db.session.flush()

        exam = Exam(school_id=school_a.id, name="Mid-Term Exam", term_id=term.id)
        fee_struct = FeeStructure(
            school_id=school_a.id,
            class_id=cls_8a.id,
            term_id=term.id,
            amount=1000.0,
            category="tuition",
            description="Term 1 Tuition",
        )
        db.session.add_all([exam, fee_struct])
        db.session.flush()

        # Teacher 1: Grade 8A Mathematics (normal user_id)
        t1 = Teacher(school_id=school_a.id, user_id=teacher_a1_u.id, staff_no="ST1001", first_name="Grace", last_name="Phiri", is_active=True)
        # Teacher 2: Grade 9B Science (different class)
        t2 = Teacher(school_id=school_a.id, user_id=teacher_a2_u.id, staff_no="ST1002", first_name="Peter", last_name="Banda", is_active=True)
        # Teacher 3: Grade 8A Science with NULL user_id (tests staff_no fallback!)
        t3 = Teacher(school_id=school_a.id, user_id=None, staff_no="ST1003", first_name="Mary", last_name="Lungu", is_active=True)

        p1 = Parent(school_id=school_a.id, user_id=parent_a1_u.id, first_name="John", last_name="Mulenga", phone="0977111001")
        p2 = Parent(school_id=school_a.id, user_id=parent_a2_u.id, first_name="Ruth", last_name="Mulenga", phone="0977111002")
        p_unlinked = Parent(school_id=school_a.id, user_id=parent_unlinked_u.id, first_name="Unlinked", last_name="Parent", phone="0977111099")
        db.session.add_all([t1, t2, t3, p1, p2, p_unlinked])
        db.session.flush()

        # Student 1 in Grade 8A: linked to p1 via legacy Student.parent_id AND to p2 via ParentStudent junction!
        s1 = Student(
            school_id=school_a.id,
            user_id=stu_a1_u.id,
            parent_id=p1.id,
            class_id=cls_8a.id,
            admission_no="ADM101",
            first_name="Chanda",
            last_name="Mulenga",
            status="active",
        )
        # Student 2 in Grade 9B (different class, no parent)
        s2 = Student(
            school_id=school_a.id,
            user_id=stu_a2_u.id,
            parent_id=None,
            class_id=cls_9b.id,
            admission_no="ADM102",
            first_name="Mutale",
            last_name="Zimba",
            status="active",
        )
        db.session.add_all([s1, s2])
        db.session.flush()

        db.session.add(ParentStudent(school_id=school_a.id, parent_id=p2.id, student_id=s1.id))
        db.session.add_all([
            TeacherAssignment(school_id=school_a.id, teacher_id=t1.id, class_id=cls_8a.id, subject_id=subj_math.id),
            TeacherAssignment(school_id=school_a.id, teacher_id=t2.id, class_id=cls_9b.id, subject_id=subj_sci.id),
            TeacherAssignment(school_id=school_a.id, teacher_id=t3.id, class_id=cls_8a.id, subject_id=subj_sci.id),
            ClassTeacherAllocation(school_id=school_a.id, teacher_id=t1.id, class_id=cls_8a.id, academic_year="2027", status="active"),
        ])
        db.session.commit()

        env = {
            "app": app,
            "school_a_id": school_a.id,
            "school_b_id": school_b.id,
            "admin_a1_id": admin_a1.id,
            "admin_a2_id": admin_a2.id,
            "admin_b_id": admin_b.id,
            "t1_id": t1.id,
            "t1_uid": teacher_a1_u.id,
            "t2_uid": teacher_a2_u.id,
            "t3_id": t3.id,
            "t3_uid": teacher_a3_u.id,
            "s1_id": s1.id,
            "s1_uid": stu_a1_u.id,
            "s2_id": s2.id,
            "s2_uid": stu_a2_u.id,
            "p1_uid": parent_a1_u.id,
            "p2_uid": parent_a2_u.id,
            "p_unlinked_uid": parent_unlinked_u.id,
            "cls_8a_id": cls_8a.id,
            "cls_9b_id": cls_9b.id,
            "subj_math_id": subj_math.id,
            "subj_sci_id": subj_sci.id,
            "term_id": term.id,
            "exam_id": exam.id,
        }
    yield env


def _client_for(app, user_id: int, school_id: int):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)
        sess["_fresh"] = True
        sess["school_id"] = school_id
    return client


def test_fix1_announcements_notify_all_roles_schoolwide_and_class_scoped(four_portal_env):
    """FIX 1: School-wide and class-specific announcements notify Students, Parents, Teachers, and other Admins."""
    app = four_portal_env["app"]
    sid = four_portal_env["school_a_id"]
    admin_client = _client_for(app, four_portal_env["admin_a1_id"], sid)

    # 1. School-wide announcement
    r_all = admin_client.post(
        "/api/admin/announcements",
        json={"title": "Sports Day Friday", "content": "Wear house colors."},
    )
    assert r_all.status_code == 201
    ann_all_id = r_all.get_json()["id"]

    with app.app_context():
        notes = Notification.query.filter_by(school_id=sid, type="announcement").all()
        notified_uids = [n.user_id for n in notes]
        # No duplicates
        assert len(notified_uids) == len(set(notified_uids))
        uid_set = set(notified_uids)
        # Creator excluded
        assert four_portal_env["admin_a1_id"] not in uid_set
        # Other admin, all teachers (including staff_no fallback t3), all students, all linked parents notified
        assert four_portal_env["admin_a2_id"] in uid_set
        assert four_portal_env["t1_uid"] in uid_set
        assert four_portal_env["t2_uid"] in uid_set
        assert four_portal_env["t3_uid"] in uid_set
        assert four_portal_env["s1_uid"] in uid_set
        assert four_portal_env["s2_uid"] in uid_set
        assert four_portal_env["p1_uid"] in uid_set
        assert four_portal_env["p2_uid"] in uid_set
        # Cross-school admin NEVER notified
        assert four_portal_env["admin_b_id"] not in uid_set

    # Verify Teacher, Parent, and Admin2 each see & navigate to exact announcement_id
    for uid, expected_prefix in [
        (four_portal_env["t1_uid"], f"/teacher/dashboard?tab=announcements&announcement_id={ann_all_id}"),
        (four_portal_env["p1_uid"], f"/parent/dashboard?tab=announcements&announcement_id={ann_all_id}"),
        (four_portal_env["p2_uid"], f"/parent/dashboard?tab=announcements&announcement_id={ann_all_id}"),
        (four_portal_env["admin_a2_id"], f"/admin/dashboard?tab=announcements&announcement_id={ann_all_id}"),
    ]:
        c = _client_for(app, uid, sid)
        listed = c.get("/api/notifications").get_json()["notifications"]
        assert len(listed) == 1
        assert listed[0]["target_url"] == expected_prefix
        read_res = c.post(f"/api/notifications/{listed[0]['id']}/read").get_json()
        assert read_res["target_url"] == expected_prefix
        assert read_res["unread_notifications"] == 0

    # 2. Class-specific announcement (Grade 8A only)
    r_cls = admin_client.post(
        "/api/admin/announcements",
        json={"title": "Grade 8A Trip", "content": "Bring permission slips.", "class_id": four_portal_env["cls_8a_id"]},
    )
    assert r_cls.status_code == 201
    ann_cls_id = r_cls.get_json()["id"]

    with app.app_context():
        cls_notes = [
            n for n in Notification.query.filter_by(school_id=sid, type="announcement").all()
            if "Grade 8A Trip" in n.display_message
        ]
        cls_uids = {n.user_id for n in cls_notes}
        # Grade 8A student, both linked parents, and Grade 8A teachers (t1 & t3) notified
        assert four_portal_env["s1_uid"] in cls_uids
        assert four_portal_env["p1_uid"] in cls_uids
        assert four_portal_env["p2_uid"] in cls_uids
        assert four_portal_env["t1_uid"] in cls_uids
        assert four_portal_env["t3_uid"] in cls_uids
        # Grade 9B student (s2) and Grade 9B teacher (t2) NOT notified!
        assert four_portal_env["s2_uid"] not in cls_uids
        assert four_portal_env["t2_uid"] not in cls_uids
        assert ann_cls_id > 0


def test_fix2_and_fix3_exam_submission_notifies_all_admins_and_publish_notifies_teacher(four_portal_env):
    """FIX 2 & 3: Submitting marks notifies all school admins; publishing & rejecting notify responsible teacher."""
    app = four_portal_env["app"]
    sid = four_portal_env["school_a_id"]
    t_client = _client_for(app, four_portal_env["t1_uid"], sid)

    # Teacher submits marks for Grade 8A Math
    r_sub = t_client.post(
        f"/api/teacher/results/{four_portal_env['cls_8a_id']}/{four_portal_env['subj_math_id']}/{four_portal_env['exam_id']}",
        json={
            "status": "submitted",
            "marks": {str(four_portal_env["s1_id"]): 85},
        },
    )
    assert r_sub.status_code == 200

    # Both Admin 1 and Admin 2 in School A receive the exam approval notification; School B admin receives nothing
    with app.app_context():
        exam_notes = Notification.query.filter_by(type="exam").all()
        notified_uids = {n.user_id for n in exam_notes}
        assert four_portal_env["admin_a1_id"] in notified_uids
        assert four_portal_env["admin_a2_id"] in notified_uids
        assert four_portal_env["admin_b_id"] not in notified_uids

    # Admin 1 rejects marks WITHOUT passing class_id -> Teacher 1 still notified!
    a_client = _client_for(app, four_portal_env["admin_a1_id"], sid)
    r_rej = a_client.post(
        "/api/admin/results/approve",
        json={
            "exam_id": four_portal_env["exam_id"],
            "subject_id": four_portal_env["subj_math_id"],
            "action": "reject_to_draft",
            "feedback": "Check question 4",
        },
    )
    assert r_rej.status_code == 200

    with app.app_context():
        t1_rej_notes = [
            n for n in Notification.query.filter_by(school_id=sid, user_id=four_portal_env["t1_uid"], type="exam").all()
            if "returned for revision" in n.display_message
        ]
        assert len(t1_rej_notes) == 1
        assert Notification.query.filter_by(school_id=sid, user_id=four_portal_env["t2_uid"], type="exam").count() == 0

    # Admin 1 approves & publishes marks -> Student 1, Parents 1 & 2, AND Teacher 1 notified!
    r_pub = a_client.post(
        "/api/admin/results/approve",
        json={
            "exam_id": four_portal_env["exam_id"],
            "subject_id": four_portal_env["subj_math_id"],
            "action": "approve_publish",
        },
    )
    assert r_pub.status_code == 200

    with app.app_context():
        t1_pub_notes = [
            n for n in Notification.query.filter_by(school_id=sid, user_id=four_portal_env["t1_uid"], type="exam").all()
            if "approved and published" in n.display_message
        ]
        assert len(t1_pub_notes) == 1
        assert Notification.query.filter_by(school_id=sid, user_id=four_portal_env["s1_uid"], type="exam").count() == 1
        assert Notification.query.filter_by(school_id=sid, user_id=four_portal_env["p1_uid"], type="exam").count() == 1
        assert Notification.query.filter_by(school_id=sid, user_id=four_portal_env["p2_uid"], type="exam").count() == 1
        # Unrelated teacher (t2) never notified
        assert Notification.query.filter_by(school_id=sid, user_id=four_portal_env["t2_uid"], type="exam").count() == 0


def test_fix4_manual_fee_payment_notifications_and_failure_safety(four_portal_env):
    """FIX 4: Manual fee payment notifies student & linked parents; failed payments create zero notifications."""
    app = four_portal_env["app"]
    sid = four_portal_env["school_a_id"]
    a_client = _client_for(app, four_portal_env["admin_a1_id"], sid)

    # Failed payment (exceeds balance 1000.0) -> 400 and ZERO notifications
    r_fail = a_client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": four_portal_env["s1_id"],
            "term_id": four_portal_env["term_id"],
            "amount": "9999.00",
            "bank_reference": "BNK-FAIL-1",
            "currency": "ZMW",
        },
    )
    assert r_fail.status_code == 400
    with app.app_context():
        assert Notification.query.filter_by(school_id=sid, type="fee").count() == 0

    # Valid payment -> notifies Student 1 and both linked Parents (p1, p2); unlinked parent gets nothing
    r_ok = a_client.post(
        "/api/admin/manual-payment",
        json={
            "student_id": four_portal_env["s1_id"],
            "term_id": four_portal_env["term_id"],
            "amount": "400.00",
            "bank_reference": "BNK-OK-1",
            "currency": "ZMW",
        },
    )
    assert r_ok.status_code == 201
    pay_id = r_ok.get_json()["payment_id"]

    # Student sees & navigates to payment_id
    s_client = _client_for(app, four_portal_env["s1_uid"], sid)
    s_notes = s_client.get("/api/notifications").get_json()["notifications"]
    assert len(s_notes) == 1
    assert s_notes[0]["target_url"] == f"/student/dashboard?tab=fees&payment_id={pay_id}"

    # Both linked parents see & navigate with child_id + payment_id
    for p_uid in (four_portal_env["p1_uid"], four_portal_env["p2_uid"]):
        p_client = _client_for(app, p_uid, sid)
        p_notes = p_client.get("/api/notifications").get_json()["notifications"]
        assert len(p_notes) == 1
        assert p_notes[0]["target_url"] == f"/parent/dashboard?tab=fees&child_id={four_portal_env['s1_id']}&payment_id={pay_id}"

    # Unlinked parent receives nothing
    u_client = _client_for(app, four_portal_env["p_unlinked_uid"], sid)
    assert u_client.get("/api/notifications").get_json()["notifications"] == []


def test_fix5_study_material_notifications_and_class_isolation(four_portal_env):
    """FIX 5: Uploading study material notifies class students & linked parents; other classes & failures excluded."""
    app = four_portal_env["app"]
    sid = four_portal_env["school_a_id"]
    t_client = _client_for(app, four_portal_env["t1_uid"], sid)

    # Failed upload (missing title) -> zero notifications
    r_bad = t_client.post(
        "/api/teacher/materials",
        data={
            "title": "",
            "class_id": str(four_portal_env["cls_8a_id"]),
            "subject_id": str(four_portal_env["subj_math_id"]),
        },
    )
    assert r_bad.status_code == 400
    with app.app_context():
        assert Notification.query.filter_by(school_id=sid, type="material").count() == 0

    # Valid PDF upload for Grade 8A Mathematics
    r_ok = t_client.post(
        "/api/teacher/materials",
        data={
            "title": "Fractions Revision Sheet",
            "description": "Practice problems",
            "class_id": str(four_portal_env["cls_8a_id"]),
            "subject_id": str(four_portal_env["subj_math_id"]),
            "file": (io.BytesIO(b"%PDF-1.4\n%test\n"), "fractions.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert r_ok.status_code == 201
    mat_id = r_ok.get_json()["id"]

    # Grade 8A student & linked parents notified with exact material_id
    s1_client = _client_for(app, four_portal_env["s1_uid"], sid)
    s1_notes = s1_client.get("/api/notifications").get_json()["notifications"]
    assert len(s1_notes) == 1
    assert s1_notes[0]["target_url"] == f"/student/dashboard?tab=materials&material_id={mat_id}"

    p1_client = _client_for(app, four_portal_env["p1_uid"], sid)
    p1_notes = p1_client.get("/api/notifications").get_json()["notifications"]
    assert len(p1_notes) == 1
    assert p1_notes[0]["target_url"] == f"/parent/dashboard?tab=materials&child_id={four_portal_env['s1_id']}&material_id={mat_id}"

    # Grade 9B student (s2) receives nothing!
    s2_client = _client_for(app, four_portal_env["s2_uid"], sid)
    assert s2_client.get("/api/notifications").get_json()["notifications"] == []


def test_fix6_assignment_submission_resolves_admin_created_and_staff_no_fallback(four_portal_env):
    """FIX 6: Student submission notifies authoring teacher, admin-created class/subject teacher, and staff_no fallback."""
    app = four_portal_env["app"]
    sid = four_portal_env["school_a_id"]

    with app.app_context():
        # Assignment 1: Admin-created (teacher_id=None) for Grade 8A Mathematics -> should resolve Teacher 1
        a_admin = Assignment(
            school_id=sid,
            teacher_id=None,
            class_id=four_portal_env["cls_8a_id"],
            subject_id=four_portal_env["subj_math_id"],
            title="Admin Created Math Homework",
            deadline=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3),
        )
        # Assignment 2: Owned by Teacher 3 whose Teacher.user_id is None -> should resolve via staff_no ST1003!
        a_t3 = Assignment(
            school_id=sid,
            teacher_id=four_portal_env["t3_id"],
            class_id=four_portal_env["cls_8a_id"],
            subject_id=four_portal_env["subj_sci_id"],
            title="Science Lab Report",
            deadline=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3),
        )
        db.session.add_all([a_admin, a_t3])
        db.session.commit()
        a_admin_id, a_t3_id = a_admin.id, a_t3.id

    s1_client = _client_for(app, four_portal_env["s1_uid"], sid)

    # Submit to admin-created assignment
    r1 = s1_client.post(
        f"/api/student/submit/{a_admin_id}",
        data={"comment": "Done", "file": (io.BytesIO(b"%PDF-1.4\n%hw1\n"), "hw1.pdf")},
        content_type="multipart/form-data",
    )
    assert r1.status_code == 201

    # Submit to Teacher 3's assignment (Teacher.user_id is None)
    r2 = s1_client.post(
        f"/api/student/submit/{a_t3_id}",
        data={"comment": "Lab done", "file": (io.BytesIO(b"%PDF-1.4\n%hw2\n"), "hw2.pdf")},
        content_type="multipart/form-data",
    )
    assert r2.status_code == 201

    # Teacher 1 receives notification for admin-created Grade 8A Math assignment
    t1_client = _client_for(app, four_portal_env["t1_uid"], sid)
    t1_notes = t1_client.get("/api/notifications").get_json()["notifications"]
    assert len(t1_notes) == 1
    assert t1_notes[0]["target_url"] == f"/teacher/dashboard?tab=assignments&assignment_id={a_admin_id}"

    # Teacher 3 receives notification via staff_no fallback
    t3_client = _client_for(app, four_portal_env["t3_uid"], sid)
    t3_notes = t3_client.get("/api/notifications").get_json()["notifications"]
    assert len(t3_notes) == 1
    assert t3_notes[0]["target_url"] == f"/teacher/dashboard?tab=assignments&assignment_id={a_t3_id}"

    # Unrelated Teacher 2 (Grade 9B) receives ZERO notifications!
    t2_client = _client_for(app, four_portal_env["t2_uid"], sid)
    assert t2_client.get("/api/notifications").get_json()["notifications"] == []


def test_fix7_frontend_parent_notification_sync_wiring():
    """FIX 7: Verify ParentPortal subscribes to AppLayout's notification sync event cleanly."""
    root = Path(__file__).resolve().parents[1]
    notif_util = (root / "frontend/src/utils/notifications.ts").read_text(encoding="utf-8")
    app_layout = (root / "frontend/src/layouts/AppLayout.tsx").read_text(encoding="utf-8")
    parent_portal = (root / "frontend/src/pages/ParentPortal.tsx").read_text(encoding="utf-8")

    assert "NOTIFICATIONS_SYNC_EVENT" in notif_util
    assert "emitNotificationsChanged" in notif_util
    assert "emitNotificationsChanged({ id: note.id })" in app_layout
    assert "emitNotificationsChanged({ allRead: true })" in app_layout
    assert "window.addEventListener(NOTIFICATIONS_SYNC_EVENT" in parent_portal
    assert "window.removeEventListener(NOTIFICATIONS_SYNC_EVENT" in parent_portal
