"""
Dynamic & Structured Notification Destination Resolver (Phase 0016 / 0016.1).

Reuses the existing ``notifications`` table without requiring any database column
or Alembic migration.

Structured destination metadata (``entity_type``, ``entity_id``, ``destination``,
``destination_params``) is stored in a compact, deterministic trailer inside
``Notification.message`` and stripped cleanly before display or API serialization.

Every destination — whether resolved from structured metadata or legacy message
text — is strictly validated on the backend against:
- authenticated user role and allowed route prefixes
- school tenant isolation (``school_id``)
- live database record existence (handles deleted records safely)
- parent-child linkage (both ``Student.parent_id`` and ``ParentStudent``)
- student class/assignment ownership
- open-redirect & unsafe-URL protections
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlencode

from models import (
    Announcement,
    Assignment,
    CalendarEvent,
    ClassTeacherAllocation,
    Exam,
    LibraryLoan,
    Material,
    Notification,
    Parent,
    ParentStudent,
    Payment,
    School,
    Student,
    Teacher,
    TeacherAssignment,
    User,
)


# ── Constants & Allowlists ───────────────────────────────────────────────────

META_PREFIX = "\n<!--ss_meta:"
META_SUFFIX = "-->"
_META_STRIP_RE = re.compile(r"\n?<!--ss_meta:.*?-->", re.DOTALL)
_SINGLE_QUOTED_RE = re.compile(r"'([^']{2,160})'")

ALLOWED_ENTITY_TYPES: frozenset[str] = frozenset(
    {
        "assignment",
        "submission",
        "announcement",
        "exam",
        "result",
        "report_card",
        "payment",
        "fee",
        "attendance",
        "calendar_event",
        "material",
        "library_loan",
        "subscription",
        "school",
        "reconciliation",
        "readiness",
        "activity",
        "student",
        "teacher",
        "sms",
    }
)

ALLOWED_DEST_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "tab",
        "child_id",
        "assignment_id",
        "submission_id",
        "announcement_id",
        "exam_id",
        "payment_id",
        "term_id",
        "loan_id",
        "event_id",
        "material_id",
        "date",
        "school_id",
    }
)

ROLE_ALLOWED_PREFIXES: dict[str, tuple[str, ...]] = {
    "superadmin": ("/superadmin", "/billing/"),
    "admin": ("/admin/", "/billing/"),
    "teacher": ("/teacher/",),
    "student": ("/student/",),
    "parent": ("/parent/",),
}

ROLE_FALLBACK_ROUTES: dict[str, str] = {
    "superadmin": "/superadmin",
    "admin": "/admin/dashboard",
    "teacher": "/teacher/dashboard",
    "student": "/student/dashboard",
    "parent": "/parent/dashboard",
}


# ── Safe URL & Metadata Helpers ──────────────────────────────────────────────

def get_role_fallback_url(role: str | None) -> str:
    """Return the safe default internal destination for a user role."""
    return ROLE_FALLBACK_ROUTES.get((role or "").strip().lower(), "/portal")


def is_safe_internal_url(url: str | None, role: str | None = None) -> bool:
    """
    Validate that ``url`` is strictly an internal relative application path.
    Blocks protocol-relative URLs (//evil.com), schemes (http:, javascript:),
    backslashes, control characters, traversal segments, and routes outside
    the user's role prefix.
    """
    if not url or not isinstance(url, str):
        return False
    candidate = url.strip()
    if not candidate.startswith("/"):
        return False
    if candidate.startswith("//") or "\\" in candidate:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return False
    path_only = candidate.split("?", 1)[0].split("#", 1)[0]
    if ":" in path_only:
        return False
    if ".." in path_only.split("/"):
        return False
    if role:
        role_key = role.strip().lower()
        allowed = ROLE_ALLOWED_PREFIXES.get(role_key)
        if allowed:
            if not any(
                path_only == prefix.rstrip("/") or path_only.startswith(prefix)
                for prefix in allowed
            ):
                return False
    return True


def sanitize_internal_url(url: str | None, role: str | None) -> tuple[str, bool]:
    """Return (safe_url, fallback_used)."""
    if is_safe_internal_url(url, role=role):
        return url.strip(), False
    return get_role_fallback_url(role), True


def _parse_positive_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = int(val)
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def build_notification_metadata(
    *,
    entity_type: str | None = None,
    entity_id: Any = None,
    destination: str | None = None,
    destination_params: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Build a sanitized, canonical structured metadata dict for storage.
    Never invents IDs or persists invalid/unsafe keys.
    """
    meta: dict[str, Any] = {}

    if isinstance(entity_type, str):
        et = entity_type.strip().lower()
        if et in ALLOWED_ENTITY_TYPES:
            meta["entity_type"] = et

    eid = _parse_positive_int(entity_id)
    if eid is not None:
        meta["entity_id"] = eid

    if isinstance(destination, str) and is_safe_internal_url(destination):
        meta["destination"] = destination.strip()

    if isinstance(destination_params, dict):
        clean_params: dict[str, Any] = {}
        for k, v in destination_params.items():
            if not isinstance(k, str) or k not in ALLOWED_DEST_PARAM_KEYS:
                continue
            if v is None or isinstance(v, bool):
                continue
            if k.endswith("_id"):
                pid = _parse_positive_int(v)
                if pid is not None:
                    clean_params[k] = pid
            else:
                sval = str(v).strip()
                if sval and len(sval) <= 64 and not any(ord(c) < 32 for c in sval):
                    clean_params[k] = sval
        if clean_params:
            meta["destination_params"] = clean_params

    return meta or None


def strip_notification_metadata(raw_message: str | None) -> str:
    """Remove any embedded structured metadata trailer from a notification message."""
    if not raw_message:
        return ""
    return _META_STRIP_RE.sub("", raw_message).rstrip()


def encode_notification_message(
    message: str,
    metadata: dict[str, Any] | None = None,
) -> str:
    """
    Encode ``message`` with optional validated structured metadata trailer.
    Strips any pre-existing trailer first to prevent message-content spoofing.
    """
    clean_msg = strip_notification_metadata(message or "")
    if not metadata:
        return clean_msg
    sanitized = build_notification_metadata(
        entity_type=metadata.get("entity_type"),
        entity_id=metadata.get("entity_id"),
        destination=metadata.get("destination"),
        destination_params=metadata.get("destination_params"),
    )
    if not sanitized:
        return clean_msg
    encoded = json.dumps(sanitized, sort_keys=True, separators=(",", ":"))
    return f"{clean_msg}{META_PREFIX}{encoded}{META_SUFFIX}"


def parse_notification_message(raw_message: str | None) -> tuple[str, dict[str, Any] | None]:
    """
    Extract ``(display_message, structured_metadata_or_None)`` from ``Notification.message``.
    Handles legacy plain-text notifications and corrupted trailers safely.
    """
    if not raw_message:
        return "", None
    idx = raw_message.rfind(META_PREFIX)
    if idx == -1 or not raw_message.endswith(META_SUFFIX):
        return raw_message, None

    clean_msg = raw_message[:idx]
    json_part = raw_message[idx + len(META_PREFIX) : -len(META_SUFFIX)]
    try:
        parsed = json.loads(json_part)
        if not isinstance(parsed, dict):
            return clean_msg, None
        sanitized = build_notification_metadata(
            entity_type=parsed.get("entity_type"),
            entity_id=parsed.get("entity_id"),
            destination=parsed.get("destination"),
            destination_params=parsed.get("destination_params"),
        )
        return clean_msg, sanitized
    except (ValueError, TypeError):
        return clean_msg, None


def _build_url(base_path: str, params: dict[str, Any] | None = None) -> str:
    if not params:
        return base_path
    clean = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
    if not clean:
        return base_path
    return f"{base_path}?{urlencode(clean)}"


# ── Database-Backed Ownership & Existence Validators ─────────────────────────

def _get_parent_linked_students(user: User, school_id: int | None) -> list[Student]:
    """Return all students strictly linked to ``user`` in ``school_id`` via FK or junction table."""
    if not school_id or not user or user.role != "parent":
        return []
    parent_records = Parent.query.filter_by(user_id=user.id, school_id=school_id).all()
    if not parent_records:
        return []
    parent_ids = [p.id for p in parent_records]

    student_ids: set[int] = set()
    for stu in Student.query.filter(
        Student.school_id == school_id,
        Student.parent_id.in_(parent_ids),
    ).all():
        student_ids.add(stu.id)

    for link in ParentStudent.query.filter(
        ParentStudent.school_id == school_id,
        ParentStudent.parent_id.in_(parent_ids),
    ).all():
        student_ids.add(link.student_id)

    if not student_ids:
        return []
    return (
        Student.query.filter(
            Student.school_id == school_id,
            Student.id.in_(student_ids),
        )
        .order_by(Student.id.asc())
        .all()
    )


def _validate_parent_child_id(
    user: User,
    school_id: int | None,
    candidate_child_id: int | None,
) -> Student | None:
    if not candidate_child_id:
        return None
    for stu in _get_parent_linked_students(user, school_id):
        if stu.id == candidate_child_id:
            return stu
    return None


def _match_parent_child_from_text(
    user: User,
    school_id: int | None,
    message: str | None,
) -> Student | None:
    linked = _get_parent_linked_students(user, school_id)
    if not linked:
        return None
    if not message:
        return linked[0] if len(linked) == 1 else None

    msg_lower = message.lower()
    for stu in linked:
        full_name = (getattr(stu, "full_name", None) or f"{stu.first_name} {stu.last_name}").strip().lower()
        if full_name and full_name in msg_lower:
            return stu
    first_matches = [
        stu
        for stu in linked
        if (stu.first_name or "").strip() and stu.first_name.strip().lower() in msg_lower
    ]
    if len(first_matches) == 1:
        return first_matches[0]
    return linked[0] if len(linked) == 1 else None


def _validate_assignment_access(
    assignment_id: int | None,
    school_id: int | None,
    user: User,
    *,
    student: Student | None = None,
) -> Assignment | None:
    if not assignment_id or not school_id:
        return None
    assignment = Assignment.query.filter_by(id=assignment_id, school_id=school_id).first()
    if not assignment:
        return None
    role = (user.role or "").lower()
    if role == "student":
        if not student or not student.class_id or assignment.class_id != student.class_id:
            return None
    elif role == "parent":
        linked = _get_parent_linked_students(user, school_id)
        if student:
            if assignment.class_id != student.class_id:
                return None
        elif not any(s.class_id and s.class_id == assignment.class_id for s in linked):
            return None
    return assignment


def _validate_announcement_access(announcement_id: int | None, school_id: int | None) -> Announcement | None:
    if not announcement_id or not school_id:
        return None
    return Announcement.query.filter_by(id=announcement_id, school_id=school_id).first()


def _validate_exam_access(exam_id: int | None, school_id: int | None) -> Exam | None:
    if not exam_id or not school_id:
        return None
    return Exam.query.filter_by(id=exam_id, school_id=school_id).first()


def _validate_payment_access(
    payment_id: int | None,
    school_id: int | None,
    user: User,
    *,
    student: Student | None = None,
) -> Payment | None:
    if not payment_id or not school_id:
        return None
    payment = Payment.query.filter_by(id=payment_id, school_id=school_id).first()
    if not payment:
        return None
    role = (user.role or "").lower()
    if role == "student":
        if not student or payment.student_id != student.id:
            return None
    elif role == "parent":
        linked_ids = {s.id for s in _get_parent_linked_students(user, school_id)}
        if payment.student_id not in linked_ids:
            return None
    return payment


def _validate_library_loan_access(
    loan_id: int | None,
    school_id: int | None,
    user: User,
    *,
    student: Student | None = None,
) -> LibraryLoan | None:
    if not loan_id or not school_id:
        return None
    loan = LibraryLoan.query.filter_by(id=loan_id, school_id=school_id).first()
    if not loan:
        return None
    role = (user.role or "").lower()
    if role == "student":
        if not student or loan.student_id != student.id:
            return None
    elif role == "parent":
        linked_ids = {s.id for s in _get_parent_linked_students(user, school_id)}
        if loan.student_id not in linked_ids:
            return None
    return loan


def _validate_calendar_event_access(event_id: int | None, school_id: int | None) -> CalendarEvent | None:
    if not event_id or not school_id:
        return None
    return CalendarEvent.query.filter_by(id=event_id, school_id=school_id).first()


def _validate_material_access(
    material_id: int | None,
    school_id: int | None,
    user: User,
    *,
    student: Student | None = None,
) -> Material | None:
    if not material_id or not school_id:
        return None
    mat = Material.query.filter_by(id=material_id, school_id=school_id).first()
    if not mat:
        return None
    role = (user.role or "").lower()
    if role == "student":
        if not student or (mat.class_id and mat.class_id != student.class_id):
            return None
    elif role == "parent":
        linked = _get_parent_linked_students(user, school_id)
        if mat.class_id and not any(s.class_id == mat.class_id for s in linked):
            return None
    return mat


def _validate_school_exists(school_id: int | None) -> School | None:
    if not school_id:
        return None
    return School.query.filter_by(id=school_id).first()


# ── Legacy Message-Text Fallback Matchers ────────────────────────────────────

def _extract_quoted_title(message: str | None) -> str | None:
    if not message:
        return None
    match = _SINGLE_QUOTED_RE.search(message)
    return match.group(1).strip() if match else None


def _extract_announcement_title(message: str | None) -> str | None:
    if not message:
        return None
    prefix = "New announcement:"
    if message.startswith(prefix):
        title = message[len(prefix) :].strip()
        return title or None
    return _extract_quoted_title(message)


def _match_announcement_id_from_text(school_id: int | None, message: str | None) -> int | None:
    if not school_id:
        return None
    title = _extract_announcement_title(message)
    if not title:
        return None
    ann = (
        Announcement.query.filter_by(school_id=school_id, title=title)
        .order_by(Announcement.id.desc())
        .first()
    )
    return ann.id if ann else None


def _match_assignment_for_student_from_text(
    school_id: int | None,
    student: Student | None,
    message: str | None,
) -> int | None:
    if not school_id or not student or not student.class_id:
        return None
    title = _extract_quoted_title(message)
    if not title:
        return None
    assignment = (
        Assignment.query.filter_by(
            school_id=school_id,
            class_id=student.class_id,
            title=title,
        )
        .order_by(Assignment.id.desc())
        .first()
    )
    return assignment.id if assignment else None


def _match_assignment_for_teacher_from_text(
    school_id: int | None,
    user: User,
    message: str | None,
) -> int | None:
    if not school_id or not user:
        return None
    title = _extract_quoted_title(message)
    if not title:
        return None
    teacher = Teacher.query.filter_by(user_id=user.id, school_id=school_id).first()
    query = Assignment.query.filter_by(school_id=school_id, title=title)
    if teacher:
        owned = query.filter_by(teacher_id=teacher.id).order_by(Assignment.id.desc()).first()
        if owned:
            return owned.id
    assignment = query.order_by(Assignment.id.desc()).first()
    return assignment.id if assignment else None


def _category_label(notif_type: str, entity_type: str | None = None) -> str:
    t = (notif_type or entity_type or "").strip().lower()
    if t.startswith("assignment") or t == "submission":
        return "Assignment"
    if t in {"exam", "result", "report_card", "exam_approval"}:
        return "Exam Results"
    if t == "exam_reminder":
        return "Examination"
    if t in {"calendar_reminder", "calendar", "calendar_event"}:
        return "Academic Calendar"
    if t in {"fee", "payment", "fee_reminder"}:
        return "Fees & Payments"
    if t == "announcement":
        return "Announcement"
    if t == "attendance":
        return "Attendance"
    if t.startswith("library"):
        return "Library"
    if t == "material":
        return "Study Materials"
    if t in {"subscription_expiry_warning", "subscription", "billing"}:
        return "Subscription"
    if t in {"reconciliation", "sms_reconciliation", "email_reconciliation"}:
        return "Reconciliation"
    if t in {"readiness", "system", "config"}:
        return "System Readiness"
    if t in {"activity", "audit", "security"}:
        return "Audit & Activity"
    if t in {"school", "onboarding", "school_status"}:
        return "School Management"
    if t == "sms":
        return "SMS Communication"
    return "Notification"


# ── Structured Destination Resolution ────────────────────────────────────────

def _resolve_from_structured_metadata(
    meta: dict[str, Any],
    note: Notification,
    user: User,
    clean_message: str,
) -> dict[str, Any] | None:
    """
    Resolve a validated internal destination strictly from structured metadata.
    Every referenced entity ID is verified against the database for existence,
    tenant ownership, and role/parent-child authorization.
    """
    role = (user.role or "").strip().lower()
    school_id = note.school_id
    entity_type = meta.get("entity_type")
    entity_id = _parse_positive_int(meta.get("entity_id"))
    dest_hint = meta.get("destination")
    params = meta.get("destination_params") if isinstance(meta.get("destination_params"), dict) else {}

    # ── 1. SUPERADMIN ────────────────────────────────────────────────────────
    if role == "superadmin":
        if dest_hint and is_safe_internal_url(dest_hint, role="superadmin"):
            if entity_type == "school":
                sid = entity_id or _parse_positive_int(params.get("school_id")) or school_id
                if _validate_school_exists(sid):
                    return {
                        "target_url": f"/superadmin/schools/{sid}",
                        "target_type": "school",
                        "target_id": sid,
                        "destination_params": {"school_id": sid},
                        "fallback_used": False,
                    }
                return {
                    "target_url": "/superadmin/schools",
                    "target_type": "school",
                    "target_id": None,
                    "destination_params": {},
                    "fallback_used": True,
                }
            return {
                "target_url": dest_hint,
                "target_type": entity_type or "dashboard",
                "target_id": entity_id,
                "destination_params": {},
                "fallback_used": False,
            }
        if entity_type == "school":
            sid = entity_id or _parse_positive_int(params.get("school_id")) or school_id
            if _validate_school_exists(sid):
                return {
                    "target_url": f"/superadmin/schools/{sid}",
                    "target_type": "school",
                    "target_id": sid,
                    "destination_params": {"school_id": sid},
                    "fallback_used": False,
                }
            return {
                "target_url": "/superadmin/schools",
                "target_type": "school",
                "target_id": None,
                "destination_params": {},
                "fallback_used": True,
            }
        if entity_type == "subscription":
            return {
                "target_url": "/superadmin/subscriptions",
                "target_type": "subscription",
                "target_id": entity_id or school_id,
                "destination_params": {},
                "fallback_used": False,
            }
        if entity_type == "reconciliation":
            return {
                "target_url": "/superadmin/reconciliation",
                "target_type": "reconciliation",
                "target_id": entity_id,
                "destination_params": {},
                "fallback_used": False,
            }
        if entity_type == "readiness":
            return {
                "target_url": "/superadmin/readiness",
                "target_type": "readiness",
                "target_id": None,
                "destination_params": {},
                "fallback_used": False,
            }
        if entity_type == "activity":
            return {
                "target_url": "/superadmin/activity",
                "target_type": "activity",
                "target_id": entity_id,
                "destination_params": {},
                "fallback_used": False,
            }
        return None

    # ── 2. SCHOOL ADMIN ──────────────────────────────────────────────────────
    if role == "admin":
        if entity_type == "subscription":
            return {
                "target_url": "/billing/plans",
                "target_type": "subscription",
                "target_id": entity_id,
                "destination_params": {},
                "fallback_used": False,
            }
        if entity_type == "announcement":
            ann = _validate_announcement_access(entity_id, school_id)
            out_params = {"tab": "announcements"}
            if ann:
                out_params["announcement_id"] = ann.id
            return {
                "target_url": _build_url("/admin/dashboard", out_params),
                "target_type": "announcement",
                "target_id": ann.id if ann else None,
                "destination_params": out_params,
                "fallback_used": ann is None,
            }
        if entity_type in {"exam", "result"}:
            ex = _validate_exam_access(entity_id, school_id)
            tab = "report-cards" if "report card" in clean_message.lower() else "approvals"
            out_params: dict[str, Any] = {"tab": tab}
            if ex:
                out_params["exam_id"] = ex.id
            return {
                "target_url": _build_url("/admin/dashboard", out_params),
                "target_type": "exam",
                "target_id": ex.id if ex else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and ex is None,
            }
        if entity_type == "report_card":
            out_params = {"tab": "report-cards"}
            return {
                "target_url": _build_url("/admin/dashboard", out_params),
                "target_type": "report_card",
                "target_id": entity_id,
                "destination_params": out_params,
                "fallback_used": False,
            }
        if entity_type in {"payment", "fee"}:
            pay = _validate_payment_access(entity_id, school_id, user) if entity_type == "payment" else None
            out_params = {"tab": "fees"}
            if pay:
                out_params["payment_id"] = pay.id
            return {
                "target_url": _build_url("/admin/dashboard", out_params),
                "target_type": entity_type,
                "target_id": pay.id if pay else None,
                "destination_params": out_params,
                "fallback_used": entity_type == "payment" and entity_id is not None and pay is None,
            }
        if entity_type == "library_loan":
            loan = _validate_library_loan_access(entity_id, school_id, user)
            out_params = {"tab": "library"}
            if loan:
                out_params["loan_id"] = loan.id
            return {
                "target_url": _build_url("/admin/dashboard", out_params),
                "target_type": "library_loan",
                "target_id": loan.id if loan else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and loan is None,
            }
        if entity_type == "calendar_event":
            ev = _validate_calendar_event_access(entity_id, school_id)
            out_params = {"tab": "calendar"}
            if ev:
                out_params["event_id"] = ev.id
            return {
                "target_url": _build_url("/admin/dashboard", out_params),
                "target_type": "calendar_event",
                "target_id": ev.id if ev else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and ev is None,
            }
        if entity_type == "attendance":
            out_params = {"tab": "attendance"}
            return {
                "target_url": _build_url("/admin/dashboard", out_params),
                "target_type": "attendance",
                "target_id": None,
                "destination_params": out_params,
                "fallback_used": False,
            }
        if entity_type == "sms":
            out_params = {"tab": "sms"}
            return {
                "target_url": _build_url("/admin/dashboard", out_params),
                "target_type": "sms",
                "target_id": None,
                "destination_params": out_params,
                "fallback_used": False,
            }
        if entity_type in {"assignment", "submission"}:
            out_params = {"tab": "academics"}
            return {
                "target_url": _build_url("/admin/dashboard", out_params),
                "target_type": "assignment",
                "target_id": None,
                "destination_params": out_params,
                "fallback_used": False,
            }
        if dest_hint and is_safe_internal_url(dest_hint, role="admin"):
            return {
                "target_url": dest_hint,
                "target_type": entity_type or "dashboard",
                "target_id": entity_id,
                "destination_params": {},
                "fallback_used": False,
            }
        return None

    # ── 3. TEACHER ───────────────────────────────────────────────────────────
    if role == "teacher":
        if entity_type in {"assignment", "submission"}:
            aid = entity_id if entity_type == "assignment" else _parse_positive_int(params.get("assignment_id"))
            assignment = _validate_assignment_access(aid, school_id, user)
            out_params = {"tab": "assignments"}
            if assignment:
                out_params["assignment_id"] = assignment.id
            return {
                "target_url": _build_url("/teacher/dashboard", out_params),
                "target_type": "assignment",
                "target_id": assignment.id if assignment else None,
                "destination_params": out_params,
                "fallback_used": aid is not None and assignment is None,
            }
        if entity_type == "announcement":
            ann = _validate_announcement_access(entity_id, school_id)
            out_params = {"tab": "announcements"}
            if ann:
                out_params["announcement_id"] = ann.id
            return {
                "target_url": _build_url("/teacher/dashboard", out_params),
                "target_type": "announcement",
                "target_id": ann.id if ann else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and ann is None,
            }
        if entity_type in {"exam", "result"}:
            ex = _validate_exam_access(entity_id, school_id)
            out_params = {"tab": "results"}
            if ex:
                out_params["exam_id"] = ex.id
            return {
                "target_url": _build_url("/teacher/dashboard", out_params),
                "target_type": "exam",
                "target_id": ex.id if ex else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and ex is None,
            }
        if entity_type == "calendar_event":
            ev = _validate_calendar_event_access(entity_id, school_id)
            out_params = {"tab": "calendar"}
            if ev:
                out_params["event_id"] = ev.id
            return {
                "target_url": _build_url("/teacher/dashboard", out_params),
                "target_type": "calendar_event",
                "target_id": ev.id if ev else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and ev is None,
            }
        if entity_type == "material":
            mat = _validate_material_access(entity_id, school_id, user)
            out_params = {"tab": "materials"}
            if mat:
                out_params["material_id"] = mat.id
            return {
                "target_url": _build_url("/teacher/dashboard", out_params),
                "target_type": "material",
                "target_id": mat.id if mat else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and mat is None,
            }
        if entity_type == "library_loan":
            loan = _validate_library_loan_access(entity_id, school_id, user)
            out_params = {"tab": "library"}
            if loan:
                out_params["loan_id"] = loan.id
            return {
                "target_url": _build_url("/teacher/dashboard", out_params),
                "target_type": "library_loan",
                "target_id": loan.id if loan else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and loan is None,
            }
        if entity_type == "attendance":
            out_params = {"tab": "attendance"}
            return {
                "target_url": _build_url("/teacher/dashboard", out_params),
                "target_type": "attendance",
                "target_id": None,
                "destination_params": out_params,
                "fallback_used": False,
            }
        return None

    # ── 4. STUDENT ───────────────────────────────────────────────────────────
    if role == "student":
        student = (
            Student.query.filter_by(user_id=user.id, school_id=school_id).first()
            if school_id
            else None
        )
        if entity_type in {"assignment", "submission"}:
            aid = entity_id if entity_type == "assignment" else _parse_positive_int(params.get("assignment_id"))
            assignment = _validate_assignment_access(aid, school_id, user, student=student)
            out_params = {"tab": "assignments"}
            if assignment:
                out_params["assignment_id"] = assignment.id
            return {
                "target_url": _build_url("/student/dashboard", out_params),
                "target_type": "assignment",
                "target_id": assignment.id if assignment else None,
                "destination_params": out_params,
                "fallback_used": aid is not None and assignment is None,
            }
        if entity_type == "announcement":
            ann = _validate_announcement_access(entity_id, school_id)
            out_params = {"tab": "announcements"}
            if ann:
                out_params["announcement_id"] = ann.id
            return {
                "target_url": _build_url("/student/dashboard", out_params),
                "target_type": "announcement",
                "target_id": ann.id if ann else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and ann is None,
            }
        if entity_type in {"exam", "result", "report_card"}:
            ex = _validate_exam_access(entity_id, school_id) if entity_type in {"exam", "result"} else None
            tab = "calendar" if (note.type or "").lower() == "exam_reminder" else "results"
            out_params = {"tab": tab}
            if ex:
                out_params["exam_id"] = ex.id
            return {
                "target_url": _build_url("/student/dashboard", out_params),
                "target_type": entity_type,
                "target_id": ex.id if ex else None,
                "destination_params": out_params,
                "fallback_used": entity_type in {"exam", "result"} and entity_id is not None and ex is None,
            }
        if entity_type in {"payment", "fee"}:
            pay = (
                _validate_payment_access(entity_id, school_id, user, student=student)
                if entity_type == "payment"
                else None
            )
            out_params = {"tab": "fees"}
            if pay:
                out_params["payment_id"] = pay.id
            elif entity_type == "fee" and _parse_positive_int(params.get("term_id")):
                out_params["term_id"] = _parse_positive_int(params.get("term_id"))
            return {
                "target_url": _build_url("/student/dashboard", out_params),
                "target_type": entity_type,
                "target_id": pay.id if pay else None,
                "destination_params": out_params,
                "fallback_used": entity_type == "payment" and entity_id is not None and pay is None,
            }
        if entity_type == "library_loan":
            loan = _validate_library_loan_access(entity_id, school_id, user, student=student)
            out_params = {"tab": "library"}
            if loan:
                out_params["loan_id"] = loan.id
            return {
                "target_url": _build_url("/student/dashboard", out_params),
                "target_type": "library_loan",
                "target_id": loan.id if loan else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and loan is None,
            }
        if entity_type == "material":
            mat = _validate_material_access(entity_id, school_id, user, student=student)
            out_params = {"tab": "materials"}
            if mat:
                out_params["material_id"] = mat.id
            return {
                "target_url": _build_url("/student/dashboard", out_params),
                "target_type": "material",
                "target_id": mat.id if mat else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and mat is None,
            }
        if entity_type == "calendar_event":
            ev = _validate_calendar_event_access(entity_id, school_id)
            out_params = {"tab": "calendar"}
            if ev:
                out_params["event_id"] = ev.id
            return {
                "target_url": _build_url("/student/dashboard", out_params),
                "target_type": "calendar_event",
                "target_id": ev.id if ev else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and ev is None,
            }
        if entity_type == "attendance":
            out_params = {"tab": "attendance"}
            return {
                "target_url": _build_url("/student/dashboard", out_params),
                "target_type": "attendance",
                "target_id": None,
                "destination_params": out_params,
                "fallback_used": False,
            }
        return None

    # ── 5. PARENT ────────────────────────────────────────────────────────────
    if role == "parent":
        raw_child_id = _parse_positive_int(params.get("child_id"))
        if raw_child_id is None and entity_type == "attendance":
            raw_child_id = entity_id
        child = _validate_parent_child_id(user, school_id, raw_child_id)
        if child is None and raw_child_id is None:
            child = _match_parent_child_from_text(user, school_id, clean_message)
        child_id = child.id if child else None
        unauthorized_child = raw_child_id is not None and child is None

        if entity_type in {"assignment", "submission"}:
            aid = entity_id if entity_type == "assignment" else _parse_positive_int(params.get("assignment_id"))
            assignment = (
                _validate_assignment_access(aid, school_id, user, student=child)
                if not unauthorized_child
                else None
            )
            out_params = {"tab": "assignments"}
            if child_id:
                out_params["child_id"] = child_id
            if assignment:
                out_params["assignment_id"] = assignment.id
            return {
                "target_url": _build_url("/parent/dashboard", out_params),
                "target_type": "assignment",
                "target_id": assignment.id if assignment else child_id,
                "destination_params": out_params,
                "fallback_used": unauthorized_child or (aid is not None and assignment is None),
            }
        if entity_type == "announcement":
            ann = _validate_announcement_access(entity_id, school_id)
            out_params = {"tab": "announcements"}
            if ann:
                out_params["announcement_id"] = ann.id
            return {
                "target_url": _build_url("/parent/dashboard", out_params),
                "target_type": "announcement",
                "target_id": ann.id if ann else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and ann is None,
            }
        if entity_type in {"exam", "result", "report_card"}:
            ex = _validate_exam_access(entity_id, school_id) if entity_type in {"exam", "result"} else None
            tab = "exams" if (note.type or "").lower() == "exam_reminder" else "results"
            out_params = {"tab": tab}
            if child_id:
                out_params["child_id"] = child_id
            if ex:
                out_params["exam_id"] = ex.id
            return {
                "target_url": _build_url("/parent/dashboard", out_params),
                "target_type": entity_type,
                "target_id": ex.id if ex else child_id,
                "destination_params": out_params,
                "fallback_used": unauthorized_child or (entity_type in {"exam", "result"} and entity_id is not None and ex is None),
            }
        if entity_type in {"payment", "fee"}:
            pay = (
                _validate_payment_access(entity_id, school_id, user, student=child)
                if entity_type == "payment" and not unauthorized_child
                else None
            )
            if pay and not child_id:
                child_id = pay.student_id
            out_params = {"tab": "fees"}
            if child_id:
                out_params["child_id"] = child_id
            if pay:
                out_params["payment_id"] = pay.id
            return {
                "target_url": _build_url("/parent/dashboard", out_params),
                "target_type": entity_type,
                "target_id": pay.id if pay else child_id,
                "destination_params": out_params,
                "fallback_used": unauthorized_child or (entity_type == "payment" and entity_id is not None and pay is None),
            }
        if entity_type == "library_loan":
            loan = (
                _validate_library_loan_access(entity_id, school_id, user, student=child)
                if not unauthorized_child
                else None
            )
            if loan and not child_id:
                child_id = loan.student_id
            out_params = {"tab": "library"}
            if child_id:
                out_params["child_id"] = child_id
            if loan:
                out_params["loan_id"] = loan.id
            return {
                "target_url": _build_url("/parent/dashboard", out_params),
                "target_type": "library_loan",
                "target_id": loan.id if loan else child_id,
                "destination_params": out_params,
                "fallback_used": unauthorized_child or (entity_id is not None and loan is None),
            }
        if entity_type == "attendance":
            out_params = {"tab": "attendance"}
            if child_id:
                out_params["child_id"] = child_id
            return {
                "target_url": _build_url("/parent/dashboard", out_params),
                "target_type": "attendance",
                "target_id": child_id,
                "destination_params": out_params,
                "fallback_used": unauthorized_child,
            }
        if entity_type == "calendar_event":
            ev = _validate_calendar_event_access(entity_id, school_id)
            out_params = {"tab": "calendar"}
            if ev:
                out_params["event_id"] = ev.id
            return {
                "target_url": _build_url("/parent/dashboard", out_params),
                "target_type": "calendar_event",
                "target_id": ev.id if ev else None,
                "destination_params": out_params,
                "fallback_used": entity_id is not None and ev is None,
            }
        if entity_type == "material":
            mat = _validate_material_access(entity_id, school_id, user, student=child)
            out_params = {"tab": "materials"}
            if child_id:
                out_params["child_id"] = child_id
            if mat:
                out_params["material_id"] = mat.id
            return {
                "target_url": _build_url("/parent/dashboard", out_params),
                "target_type": "material",
                "target_id": mat.id if mat else child_id,
                "destination_params": out_params,
                "fallback_used": unauthorized_child or (entity_id is not None and mat is None),
            }
        return None

    return None


# ── Main Public Resolver & Serializer ────────────────────────────────────────

def resolve_notification_destination(note: Notification, user: User) -> dict[str, Any]:
    """
    Resolve a validated, role- and tenant-safe internal destination URL for ``note``.
    Prefers structured metadata when present; falls back seamlessly to legacy
    type/text resolution and finally to the user's role dashboard.
    """
    role = (getattr(user, "role", None) or "").strip().lower()
    notif_type = (note.type or "").strip().lower()
    clean_message, meta = parse_notification_message(note.message)
    msg_lower = clean_message.lower()
    school_id = note.school_id

    # 1. Structured metadata resolution (preferred)
    if meta:
        resolved = _resolve_from_structured_metadata(meta, note, user, clean_message)
        if resolved is not None:
            safe_url, sanitized_fallback = sanitize_internal_url(resolved["target_url"], role=role)
            fallback_used = bool(resolved.get("fallback_used")) or sanitized_fallback
            return {
                "target_url": safe_url,
                "target_type": resolved["target_type"] if not sanitized_fallback else "dashboard",
                "target_id": resolved["target_id"] if not sanitized_fallback else None,
                "entity_type": meta.get("entity_type"),
                "entity_id": resolved["target_id"] if not sanitized_fallback else None,
                "destination": safe_url,
                "destination_params": resolved.get("destination_params", {}) if not sanitized_fallback else {},
                "category": _category_label(notif_type, meta.get("entity_type")),
                "fallback_used": fallback_used,
                "resolution_source": "structured",
            }

    # 2. Legacy plain-text / type-based resolution (full backward compatibility)
    raw_url: str | None = None
    target_type = "dashboard"
    target_id: int | None = None
    out_params: dict[str, Any] = {}

    if role == "superadmin":
        if notif_type in {"subscription", "subscription_expiry_warning", "billing", "fee", "payment"}:
            raw_url = "/superadmin/subscriptions"
            target_type = "subscription"
            target_id = school_id
        elif notif_type in {"reconciliation", "sms_reconciliation", "email_reconciliation"}:
            raw_url = "/superadmin/reconciliation"
            target_type = "reconciliation"
        elif notif_type in {"readiness", "system", "config"}:
            raw_url = "/superadmin/readiness"
            target_type = "readiness"
        elif notif_type in {"activity", "audit", "security"}:
            raw_url = "/superadmin/activity"
            target_type = "activity"
        elif school_id and notif_type and _validate_school_exists(school_id):
            raw_url = f"/superadmin/schools/{school_id}"
            target_type = "school"
            target_id = school_id
        else:
            raw_url = "/superadmin"
            target_type = "dashboard"

    elif role == "admin":
        if notif_type in {"subscription_expiry_warning", "subscription", "billing"}:
            raw_url = "/billing/plans"
            target_type = "subscription"
        elif notif_type in {"exam", "result", "exam_approval"}:
            tab = "report-cards" if "report card" in msg_lower else "approvals"
            out_params = {"tab": tab}
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "exam"
        elif notif_type in {"exam_reminder", "calendar_reminder", "calendar"}:
            out_params = {"tab": "calendar"}
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "calendar"
        elif notif_type in {"fee", "payment", "fee_reminder"}:
            out_params = {"tab": "fees"}
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "fee"
        elif notif_type == "announcement":
            ann_id = _match_announcement_id_from_text(school_id, clean_message)
            out_params = {"tab": "announcements"}
            if ann_id:
                out_params["announcement_id"] = ann_id
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "announcement"
            target_id = ann_id
        elif notif_type == "attendance":
            out_params = {"tab": "attendance"}
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "attendance"
        elif notif_type.startswith("library"):
            out_params = {"tab": "library"}
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "library"
        elif notif_type == "sms":
            out_params = {"tab": "sms"}
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "sms"
        elif notif_type.startswith("assignment"):
            out_params = {"tab": "academics"}
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "assignment"
        elif notif_type in {"student", "enrollment"}:
            out_params = {"tab": "students"}
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "student"
        elif notif_type in {"teacher", "staff"}:
            out_params = {"tab": "teachers"}
            raw_url = _build_url("/admin/dashboard", out_params)
            target_type = "teacher"

    elif role == "teacher":
        if notif_type.startswith("assignment"):
            assignment_id = _match_assignment_for_teacher_from_text(school_id, user, clean_message)
            out_params = {"tab": "assignments"}
            if assignment_id:
                out_params["assignment_id"] = assignment_id
            raw_url = _build_url("/teacher/dashboard", out_params)
            target_type = "assignment"
            target_id = assignment_id
        elif notif_type in {"exam", "result", "exam_approval"}:
            out_params = {"tab": "results"}
            raw_url = _build_url("/teacher/dashboard", out_params)
            target_type = "exam"
        elif notif_type in {"exam_reminder", "calendar_reminder", "calendar"}:
            out_params = {"tab": "calendar"}
            raw_url = _build_url("/teacher/dashboard", out_params)
            target_type = "calendar"
        elif notif_type == "attendance":
            out_params = {"tab": "attendance"}
            raw_url = _build_url("/teacher/dashboard", out_params)
            target_type = "attendance"
        elif notif_type == "announcement":
            ann_id = _match_announcement_id_from_text(school_id, clean_message)
            out_params = {"tab": "announcements"}
            if ann_id:
                out_params["announcement_id"] = ann_id
            raw_url = _build_url("/teacher/dashboard", out_params)
            target_type = "announcement"
            target_id = ann_id
        elif notif_type == "material":
            out_params = {"tab": "materials"}
            raw_url = _build_url("/teacher/dashboard", out_params)
            target_type = "material"
        elif notif_type.startswith("library"):
            out_params = {"tab": "library"}
            raw_url = _build_url("/teacher/dashboard", out_params)
            target_type = "library"

    elif role == "student":
        student = (
            Student.query.filter_by(user_id=user.id, school_id=school_id).first()
            if school_id
            else None
        )
        if notif_type.startswith("assignment"):
            assignment_id = _match_assignment_for_student_from_text(school_id, student, clean_message)
            out_params = {"tab": "assignments"}
            if assignment_id:
                out_params["assignment_id"] = assignment_id
            raw_url = _build_url("/student/dashboard", out_params)
            target_type = "assignment"
            target_id = assignment_id
        elif notif_type in {"exam", "result", "report_card"}:
            out_params = {"tab": "results"}
            raw_url = _build_url("/student/dashboard", out_params)
            target_type = "exam"
        elif notif_type in {"exam_reminder", "calendar_reminder", "calendar"}:
            out_params = {"tab": "calendar"}
            raw_url = _build_url("/student/dashboard", out_params)
            target_type = "calendar"
        elif notif_type in {"fee", "payment", "fee_reminder"}:
            out_params = {"tab": "fees"}
            raw_url = _build_url("/student/dashboard", out_params)
            target_type = "fee"
        elif notif_type == "announcement":
            ann_id = _match_announcement_id_from_text(school_id, clean_message)
            out_params = {"tab": "announcements"}
            if ann_id:
                out_params["announcement_id"] = ann_id
            raw_url = _build_url("/student/dashboard", out_params)
            target_type = "announcement"
            target_id = ann_id
        elif notif_type == "attendance":
            out_params = {"tab": "attendance"}
            raw_url = _build_url("/student/dashboard", out_params)
            target_type = "attendance"
        elif notif_type == "material":
            out_params = {"tab": "materials"}
            raw_url = _build_url("/student/dashboard", out_params)
            target_type = "material"
        elif notif_type.startswith("library"):
            out_params = {"tab": "library"}
            raw_url = _build_url("/student/dashboard", out_params)
            target_type = "library"

    elif role == "parent":
        matched_child = _match_parent_child_from_text(user, school_id, clean_message)
        child_id = matched_child.id if matched_child else None

        if notif_type.startswith("assignment"):
            assignment_id = _match_assignment_for_student_from_text(school_id, matched_child, clean_message)
            out_params = {"tab": "assignments"}
            if child_id:
                out_params["child_id"] = child_id
            if assignment_id:
                out_params["assignment_id"] = assignment_id
            raw_url = _build_url("/parent/dashboard", out_params)
            target_type = "assignment"
            target_id = assignment_id or child_id
        elif notif_type in {"exam", "result", "report_card"}:
            out_params = {"tab": "results"}
            if child_id:
                out_params["child_id"] = child_id
            raw_url = _build_url("/parent/dashboard", out_params)
            target_type = "exam"
            target_id = child_id
        elif notif_type == "exam_reminder":
            out_params = {"tab": "exams"}
            if child_id:
                out_params["child_id"] = child_id
            raw_url = _build_url("/parent/dashboard", out_params)
            target_type = "exam"
            target_id = child_id
        elif notif_type in {"calendar_reminder", "calendar"}:
            out_params = {"tab": "calendar"}
            raw_url = _build_url("/parent/dashboard", out_params)
            target_type = "calendar"
        elif notif_type in {"fee", "payment", "fee_reminder"}:
            out_params = {"tab": "fees"}
            if child_id:
                out_params["child_id"] = child_id
            raw_url = _build_url("/parent/dashboard", out_params)
            target_type = "fee"
            target_id = child_id
        elif notif_type == "announcement":
            ann_id = _match_announcement_id_from_text(school_id, clean_message)
            out_params = {"tab": "announcements"}
            if ann_id:
                out_params["announcement_id"] = ann_id
            raw_url = _build_url("/parent/dashboard", out_params)
            target_type = "announcement"
            target_id = ann_id
        elif notif_type == "attendance":
            out_params = {"tab": "attendance"}
            if child_id:
                out_params["child_id"] = child_id
            raw_url = _build_url("/parent/dashboard", out_params)
            target_type = "attendance"
            target_id = child_id
        elif notif_type == "material":
            out_params = {"tab": "materials"}
            if child_id:
                out_params["child_id"] = child_id
            raw_url = _build_url("/parent/dashboard", out_params)
            target_type = "material"
            target_id = child_id
        elif notif_type.startswith("library"):
            out_params = {"tab": "library"}
            if child_id:
                out_params["child_id"] = child_id
            raw_url = _build_url("/parent/dashboard", out_params)
            target_type = "library"
            target_id = child_id

    safe_url, fallback_used = sanitize_internal_url(raw_url, role=role)
    return {
        "target_url": safe_url,
        "target_type": target_type if not fallback_used else "dashboard",
        "target_id": target_id if not fallback_used else None,
        "entity_type": target_type if not fallback_used else None,
        "entity_id": target_id if not fallback_used else None,
        "destination": safe_url,
        "destination_params": out_params if not fallback_used else {},
        "category": _category_label(notif_type),
        "fallback_used": fallback_used,
        "resolution_source": "fallback" if fallback_used else "legacy_text",
    }


def serialize_notification(note: Notification, user: User) -> dict[str, Any]:
    """Serialize a Notification row with clean display message and validated destination metadata."""
    clean_message, _ = parse_notification_message(note.message)
    dest = resolve_notification_destination(note, user)
    return {
        "id": note.id,
        "message": clean_message,
        "type": note.type,
        "is_read": bool(note.is_read),
        "created_at": note.created_at.isoformat() if note.created_at else None,
        "target_url": dest["target_url"],
        "target_type": dest["target_type"],
        "target_id": dest["target_id"],
        "entity_type": dest["entity_type"],
        "entity_id": dest["entity_id"],
        "destination": dest["destination"],
        "destination_params": dest["destination_params"],
        "category": dest["category"],
        "fallback_used": dest["fallback_used"],
        "resolution_source": dest["resolution_source"],
    }


# ── Tenant-Scoped Recipient Resolution Helpers (Phase 0016.1 Remediation) ───

_INACTIVE_ACCOUNT_STATUSES = frozenset({"inactive", "suspended", "disabled", "archived"})


def _is_active_user(user: User | None) -> bool:
    if not user:
        return False
    status = (getattr(user, "account_status", None) or "active").strip().lower()
    return status not in _INACTIVE_ACCOUNT_STATUSES


def resolve_teacher_user_id(teacher: Teacher | None, school_id: int) -> int | None:
    """
    Resolve an active User.id for a Teacher strictly within ``school_id``.
    Prefers ``teacher.user_id``, falling back to ``User(username=teacher.staff_no)``.
    """
    if not teacher or not school_id or teacher.school_id != school_id:
        return None
    if teacher.is_active is False:
        return None
    if teacher.user_id:
        u = User.query.filter_by(id=teacher.user_id, school_id=school_id).first()
        if _is_active_user(u):
            return u.id
    if teacher.staff_no:
        u = User.query.filter_by(
            school_id=school_id,
            username=teacher.staff_no,
            role="teacher",
        ).first()
        if _is_active_user(u):
            return u.id
    return None


def resolve_student_user_id(student: Student | None, school_id: int) -> int | None:
    """Resolve an active User.id for a Student strictly within ``school_id``."""
    if not student or not school_id or student.school_id != school_id:
        return None
    if student.user_id:
        u = User.query.filter_by(id=student.user_id, school_id=school_id).first()
        if _is_active_user(u):
            return u.id
    if student.admission_no:
        u = User.query.filter_by(
            school_id=school_id,
            username=student.admission_no,
        ).first()
        if _is_active_user(u):
            return u.id
    return None


def resolve_student_linked_parent_user_ids(student: Student | None, school_id: int) -> list[int]:
    """
    Resolve deduplicated active parent User.ids linked to ``student`` in ``school_id``
    via both ``ParentStudent`` and legacy ``Student.parent_id``.
    """
    if not student or not school_id or student.school_id != school_id:
        return []
    parent_ids: list[int] = []
    seen_pids: set[int] = set()

    for lk in ParentStudent.query.filter_by(school_id=school_id, student_id=student.id).all():
        if lk.parent_id and lk.parent_id not in seen_pids:
            seen_pids.add(lk.parent_id)
            parent_ids.append(lk.parent_id)
    if student.parent_id and student.parent_id not in seen_pids:
        seen_pids.add(student.parent_id)
        parent_ids.append(student.parent_id)

    uids: list[int] = []
    seen_uids: set[int] = set()
    for pid in parent_ids:
        p = Parent.query.filter_by(id=pid, school_id=school_id).first()
        if not p or not p.user_id:
            continue
        u = User.query.filter_by(id=p.user_id, school_id=school_id).first()
        if _is_active_user(u) and u.id not in seen_uids:
            seen_uids.add(u.id)
            uids.append(u.id)
    return uids


def resolve_active_school_admin_user_ids(
    school_id: int,
    *,
    exclude_user_id: int | None = None,
) -> list[int]:
    """Return deduplicated active school admin User.ids strictly within ``school_id``."""
    if not school_id:
        return []
    uids: list[int] = []
    seen: set[int] = set()
    for u in (
        User.query.filter_by(school_id=school_id, role="admin")
        .order_by(User.id.asc())
        .all()
    ):
        if exclude_user_id is not None and u.id == exclude_user_id:
            continue
        if _is_active_user(u) and u.id not in seen:
            seen.add(u.id)
            uids.append(u.id)
    return uids


def resolve_class_subject_teacher_user_ids(
    school_id: int,
    class_ids: set[int] | list[int],
    *,
    subject_id: int | None = None,
    include_class_teachers: bool = False,
) -> list[int]:
    """
    Resolve deduplicated active teacher User.ids responsible for ``class_ids``
    (and optional ``subject_id``) strictly within ``school_id``.
    """
    if not school_id:
        return []
    clean_cids = [cid for cid in class_ids if isinstance(cid, int) and cid > 0]
    uids: list[int] = []
    seen: set[int] = set()

    if clean_cids:
        ta_q = TeacherAssignment.query.filter(
            TeacherAssignment.school_id == school_id,
            TeacherAssignment.class_id.in_(clean_cids),
        )
        if subject_id is not None:
            ta_q = ta_q.filter(TeacherAssignment.subject_id == subject_id)
        for ta in ta_q.all():
            t = Teacher.query.filter_by(id=ta.teacher_id, school_id=school_id).first()
            uid = resolve_teacher_user_id(t, school_id)
            if uid and uid not in seen:
                seen.add(uid)
                uids.append(uid)

        if include_class_teachers or subject_id is None:
            for alloc in ClassTeacherAllocation.query.filter(
                ClassTeacherAllocation.school_id == school_id,
                ClassTeacherAllocation.class_id.in_(clean_cids),
                ClassTeacherAllocation.status == "active",
            ).all():
                t = Teacher.query.filter_by(id=alloc.teacher_id, school_id=school_id).first()
                uid = resolve_teacher_user_id(t, school_id)
                if uid and uid not in seen:
                    seen.add(uid)
                    uids.append(uid)
    elif subject_id is not None:
        for ta in TeacherAssignment.query.filter_by(
            school_id=school_id,
            subject_id=subject_id,
        ).all():
            t = Teacher.query.filter_by(id=ta.teacher_id, school_id=school_id).first()
            uid = resolve_teacher_user_id(t, school_id)
            if uid and uid not in seen:
                seen.add(uid)
                uids.append(uid)

    return uids


def resolve_announcement_recipient_user_ids(
    school_id: int,
    *,
    target_class_id: int | None = None,
    exclude_user_id: int | None = None,
) -> list[int]:
    """
    Resolve deduplicated recipient User.ids for an announcement in ``school_id``:
    - Students (active in school or target class; prefers Student.user_id with admission_no fallback)
    - Linked Parents of affected students (both ParentStudent and Student.parent_id)
    - Teachers (all active school teachers for school-wide; assigned class teachers for class-specific)
    - Other active School Admins for school-wide announcements
    Always excludes ``exclude_user_id`` (creator) and enforces strict ``school_id`` isolation.
    """
    if not school_id:
        return []

    uids: list[int] = []
    seen: set[int] = set()

    def _add(uid: int | None) -> None:
        if uid and uid != exclude_user_id and uid not in seen:
            seen.add(uid)
            uids.append(uid)

    # 1. Affected students & their linked parents
    student_q = Student.query.filter_by(school_id=school_id)
    if target_class_id is not None:
        student_q = student_q.filter_by(class_id=target_class_id)
    for stu in student_q.all():
        if (getattr(stu, "status", None) or "active").lower() in _INACTIVE_ACCOUNT_STATUSES:
            continue
        _add(resolve_student_user_id(stu, school_id))
        for p_uid in resolve_student_linked_parent_user_ids(stu, school_id):
            _add(p_uid)

    # 2. Teachers (class-assigned or school-wide)
    if target_class_id is not None:
        for t_uid in resolve_class_subject_teacher_user_ids(
            school_id,
            {target_class_id},
            subject_id=None,
            include_class_teachers=True,
        ):
            _add(t_uid)
    else:
        for t in Teacher.query.filter_by(school_id=school_id, is_active=True).all():
            _add(resolve_teacher_user_id(t, school_id))
        for u in User.query.filter_by(school_id=school_id, role="teacher").all():
            if _is_active_user(u):
                _add(u.id)
        # 3. Other active school admins for school-wide announcements
        for a_uid in resolve_active_school_admin_user_ids(school_id, exclude_user_id=exclude_user_id):
            _add(a_uid)

    return uids
