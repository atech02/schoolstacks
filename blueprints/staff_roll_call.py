"""
blueprints/staff_roll_call.py — Phase 0014 Full-Time Staff Directory & Daily Roll Call API.

Admin-only, school-isolated workflow covering all eligible full-time school employees
(teachers, librarians, administration, accounts/finance, support staff) while excluding
part-time, temporary, casual, on-leave, and departed employees from daily roll call.
"""
from __future__ import annotations

import csv
import datetime
import io
import re

from flask import Blueprint, Response, jsonify, request
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from extensions import csrf, db, limiter
from models import (
    LibraryStaffPermission,
    School,
    StaffAttendanceAuditLog,
    StaffAttendanceRecord,
    StaffMember,
    StaffRollCallSession,
    Teacher,
    User,
    utc_now,
)
from utils import get_current_school_id, record_activity, sanitize_csv_cell

staff_roll_call = Blueprint("staff_roll_call", __name__, url_prefix="/api/staff-roll-call")
csrf.exempt(staff_roll_call)

ALLOWED_STAFF_CATEGORIES = ("teaching", "librarian", "administration", "accounts_finance", "support")
ALLOWED_EMPLOYMENT_TYPES = ("full_time", "part_time", "temporary", "casual")
ALLOWED_EMPLOYMENT_STATUSES = ("active", "on_leave", "resigned", "terminated", "retired")
DEPARTED_STATUSES = ("resigned", "terminated", "retired")
ALLOWED_ATTENDANCE_STATUSES = ("Present", "Absent", "Late", "Excused", "Sick")
TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _require_staff_admin():
    """Only School Admins (or Superadmin with school context) can manage staff roll call."""
    if not current_user.is_authenticated:
        return None, (jsonify({"error": "Authentication required.", "code": "UNAUTHORIZED"}), 401)
    if current_user.role == "superadmin":
        sid = request.args.get("school_id", type=int) or current_user.school_id
        if not sid:
            first_school = School.query.order_by(School.id.asc()).first()
            sid = first_school.id if first_school else None
        if not sid:
            return None, (jsonify({"error": "School context required.", "code": "SCHOOL_REQUIRED"}), 400)
        return sid, None
    if current_user.role != "admin":
        return None, (
            jsonify({
                "error": "Only authorized School Administrators can manage Staff Roll Call.",
                "code": "ADMIN_REQUIRED",
            }),
            403,
        )
    sid = get_current_school_id(required=False)
    if not sid:
        return None, (jsonify({"error": "School context required."}), 403)
    return sid, None


def _parse_date(raw, field_name: str = "date") -> datetime.date | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        return datetime.datetime.strptime(str(raw).strip()[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{field_name} must be in YYYY-MM-DD format.") from exc


def _parse_arrival_time(raw) -> str | None:
    if raw is None or not str(raw).strip():
        return None
    val = str(raw).strip()[:5]
    if not TIME_HHMM_RE.match(val):
        raise ValueError("arrival_time must be in 24-hour HH:MM format (e.g. 07:45).")
    return val


def _csv_response(filename: str, headers: list[str], rows: list[list]) -> Response:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([sanitize_csv_cell(v) for v in row])
    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _is_eligible_for_roll_call(sm: StaffMember) -> bool:
    return (
        sm.employment_type == "full_time"
        and sm.employment_status == "active"
        and bool(sm.roll_call_eligible)
        and bool(sm.is_active)
        and sm.left_at is None
    )


def _eligible_staff_query(school_id: int):
    return StaffMember.query.filter(
        StaffMember.school_id == school_id,
        StaffMember.employment_type == "full_time",
        StaffMember.employment_status == "active",
        StaffMember.roll_call_eligible.is_(True),
        StaffMember.is_active.is_(True),
        StaffMember.left_at.is_(None),
    )


def _active_librarian_user_ids(school_id: int) -> set[int]:
    return {
        r[0]
        for r in db.session.query(LibraryStaffPermission.user_id)
        .filter_by(school_id=school_id, is_active=True)
        .all()
    }


def _serialize_staff(sm: StaffMember, lib_user_ids: set[int] | None = None) -> dict:
    is_lib = bool(sm.user_id and lib_user_ids and sm.user_id in lib_user_ids) or sm.staff_category == "librarian"
    return {
        "id": sm.id,
        "school_id": sm.school_id,
        "user_id": sm.user_id,
        "teacher_id": sm.teacher_id,
        "staff_no": sm.staff_no,
        "first_name": sm.first_name,
        "middle_name": sm.middle_name or "",
        "last_name": sm.last_name,
        "full_name": sm.full_name,
        "email": sm.email or "",
        "phone": sm.phone or "",
        "staff_category": sm.staff_category,
        "job_title": sm.job_title or "",
        "employment_type": sm.employment_type,
        "employment_status": sm.employment_status,
        "roll_call_eligible": bool(sm.roll_call_eligible),
        "currently_eligible": _is_eligible_for_roll_call(sm),
        "is_librarian": is_lib,
        "hire_date": sm.hire_date.isoformat() if sm.hire_date else None,
        "left_at": sm.left_at.isoformat() if sm.left_at else None,
        "is_active": bool(sm.is_active),
        "created_at": sm.created_at.isoformat() if sm.created_at else None,
    }


def _serialize_record(rec: StaffAttendanceRecord) -> dict:
    sm = rec.staff_member
    return {
        "id": rec.id,
        "school_id": rec.school_id,
        "session_id": rec.session_id,
        "staff_member_id": rec.staff_member_id,
        "staff_no": sm.staff_no if sm else "",
        "staff_name": sm.full_name if sm else "",
        "staff_category": sm.staff_category if sm else "",
        "job_title": sm.job_title or "" if sm else "",
        "attendance_date": rec.attendance_date.isoformat() if rec.attendance_date else None,
        "status": rec.status,
        "arrival_time": rec.arrival_time or "",
        "remarks": rec.remarks or "",
        "marked_by_user_id": rec.marked_by_user_id,
        "marked_by_name": rec.marked_by.username if rec.marked_by else "—",
        "updated_by_user_id": rec.updated_by_user_id,
        "updated_by_name": rec.updated_by.username if rec.updated_by else None,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
    }


def _serialize_audit(lg: StaffAttendanceAuditLog) -> dict:
    return {
        "id": lg.id,
        "attendance_record_id": lg.attendance_record_id,
        "staff_member_id": lg.staff_member_id,
        "staff_name": lg.staff_member.full_name if lg.staff_member else "",
        "staff_no": lg.staff_member.staff_no if lg.staff_member else "",
        "attendance_date": lg.attendance_date.isoformat() if lg.attendance_date else None,
        "previous_status": lg.previous_status,
        "new_status": lg.new_status,
        "previous_arrival_time": lg.previous_arrival_time or "",
        "new_arrival_time": lg.new_arrival_time or "",
        "previous_remarks": lg.previous_remarks or "",
        "new_remarks": lg.new_remarks or "",
        "reason": lg.reason,
        "changed_by_user_id": lg.changed_by_user_id,
        "changed_by_name": lg.changed_by.username if lg.changed_by else "—",
        "changed_at": lg.changed_at.isoformat() if lg.changed_at else None,
    }


def _recalculate_session_counts(school_id: int, session_obj: StaffRollCallSession) -> None:
    """Recompute roll-call session totals transactionally from live attendance records & eligible staff."""
    eligible_ids = {r[0] for r in _eligible_staff_query(school_id).with_entities(StaffMember.id).all()}
    recs = StaffAttendanceRecord.query.filter_by(
        school_id=school_id, attendance_date=session_obj.attendance_date
    ).all()
    counts = {"Present": 0, "Absent": 0, "Late": 0, "Excused": 0, "Sick": 0}
    marked_eligible = set()
    for rec in recs:
        if rec.status in counts:
            counts[rec.status] += 1
        if rec.staff_member_id in eligible_ids:
            marked_eligible.add(rec.staff_member_id)

    session_obj.eligible_count = len(eligible_ids)
    session_obj.present_count = counts["Present"]
    session_obj.absent_count = counts["Absent"]
    session_obj.late_count = counts["Late"]
    session_obj.excused_count = counts["Excused"]
    session_obj.sick_count = counts["Sick"]
    session_obj.unmarked_count = max(0, len(eligible_ids) - len(marked_eligible))
    db.session.flush()


# ══════════════════════════════════════════════════════════════════════════════
#  1. STAFF DIRECTORY & IDEMPOTENT SYNC
# ══════════════════════════════════════════════════════════════════════════════

@staff_roll_call.route("/staff", methods=["GET", "POST"])
@login_required
def api_staff_directory():
    school_id, err = _require_staff_admin()
    if err:
        return err

    lib_user_ids = _active_librarian_user_ids(school_id)

    if request.method == "GET":
        category = (request.args.get("staff_category") or "").strip().lower()
        emp_type = (request.args.get("employment_type") or "").strip().lower()
        emp_status = (request.args.get("employment_status") or "").strip().lower()
        eligible_only = request.args.get("eligible_only") in ("1", "true")
        q_str = (request.args.get("q") or "").strip()

        q = StaffMember.query.filter_by(school_id=school_id)
        if category:
            q = q.filter_by(staff_category=category)
        if emp_type:
            q = q.filter_by(employment_type=emp_type)
        if emp_status:
            q = q.filter_by(employment_status=emp_status)
        if eligible_only:
            q = _eligible_staff_query(school_id)
        if q_str:
            like = f"%{q_str}%"
            q = q.filter(
                StaffMember.first_name.ilike(like)
                | StaffMember.last_name.ilike(like)
                | StaffMember.staff_no.ilike(like)
                | StaffMember.job_title.ilike(like)
            )
        page = request.args.get("page", type=int)
        per_page = request.args.get("per_page", type=int)
        ordered = q.order_by(StaffMember.last_name.asc(), StaffMember.first_name.asc())
        total = ordered.count()
        if page is not None or per_page is not None:
            pg = max(1, page or 1)
            pp = max(1, min(100, per_page or 20))
            members = ordered.offset((pg - 1) * pp).limit(pp).all()
            return jsonify({
                "staff": [_serialize_staff(m, lib_user_ids) for m in members],
                "pagination": {
                    "page": pg,
                    "per_page": pp,
                    "total": total,
                    "pages": max(1, (total + pp - 1) // pp),
                },
            })
        members = ordered.all()
        return jsonify({
            "staff": [_serialize_staff(m, lib_user_ids) for m in members],
            "pagination": {"page": 1, "per_page": max(total, 1), "total": total, "pages": 1},
        })

    data = request.get_json(silent=True) or {}
    staff_no = (data.get("staff_no") or "").strip().upper()[:40]
    first_name = (data.get("first_name") or "").strip()[:50]
    middle_name = (data.get("middle_name") or "").strip()[:50] or None
    last_name = (data.get("last_name") or "").strip()[:50]
    email = (data.get("email") or "").strip()[:150] or None
    phone = (data.get("phone") or "").strip()[:30] or None
    staff_category = (data.get("staff_category") or "support").strip().lower()
    job_title = (data.get("job_title") or "").strip()[:100] or None
    employment_type = (data.get("employment_type") or "").strip().lower()
    employment_status = (data.get("employment_status") or "active").strip().lower()
    teacher_id = data.get("teacher_id") or None
    user_id = data.get("user_id") or None

    if not employment_type:
        return jsonify({
            "error": "employment_type must be explicitly specified (full_time, part_time, temporary, or casual).",
            "code": "EMPLOYMENT_TYPE_REQUIRED",
        }), 400
    if employment_type not in ALLOWED_EMPLOYMENT_TYPES:
        return jsonify({"error": f"Invalid employment_type. Allowed: {', '.join(ALLOWED_EMPLOYMENT_TYPES)}."}), 400
    if staff_category not in ALLOWED_STAFF_CATEGORIES:
        return jsonify({"error": f"Invalid staff_category. Allowed: {', '.join(ALLOWED_STAFF_CATEGORIES)}."}), 400
    if employment_status not in ALLOWED_EMPLOYMENT_STATUSES:
        return jsonify({"error": f"Invalid employment_status. Allowed: {', '.join(ALLOWED_EMPLOYMENT_STATUSES)}."}), 400

    # Link optional teacher / user within same school
    if teacher_id is not None:
        t_obj = Teacher.query.filter_by(id=int(teacher_id), school_id=school_id).first()
        if not t_obj:
            return jsonify({"error": "Teacher record not found in this school."}), 404
        if StaffMember.query.filter_by(school_id=school_id, teacher_id=t_obj.id).first():
            return jsonify({"error": "This teacher is already linked to a staff record.", "code": "TEACHER_ALREADY_LINKED"}), 409
        teacher_id = t_obj.id
        if user_id is None and t_obj.user_id:
            user_id = t_obj.user_id
        if not staff_no:
            staff_no = t_obj.staff_no
        if not first_name:
            first_name = t_obj.first_name
        if not last_name:
            last_name = t_obj.last_name
        if not email:
            email = t_obj.email
        if not phone:
            phone = t_obj.phone

    if user_id is not None:
        u_obj = User.query.filter_by(id=int(user_id), school_id=school_id).first()
        if not u_obj:
            return jsonify({"error": "User account not found in this school."}), 404
        if u_obj.role in ("student", "parent"):
            return jsonify({"error": "Student and parent accounts cannot be registered as school staff."}), 400
        if StaffMember.query.filter_by(school_id=school_id, user_id=u_obj.id).first():
            return jsonify({"error": "This user account is already linked to a staff record.", "code": "USER_ALREADY_LINKED"}), 409
        user_id = u_obj.id

    if not staff_no or not first_name or not last_name:
        return jsonify({"error": "staff_no, first_name, and last_name are required."}), 400

    try:
        hire_date = _parse_date(data.get("hire_date"), "hire_date")
        left_at = _parse_date(data.get("left_at"), "left_at")
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    # Part-time, temporary, casual, on_leave, and departed staff are excluded from roll call by default
    requested_eligible = data.get("roll_call_eligible")
    if employment_status in DEPARTED_STATUSES:
        left_at = left_at or datetime.date.today()
        roll_call_eligible = False
        is_active = False
    elif employment_type != "full_time" or employment_status != "active" or left_at is not None:
        roll_call_eligible = False
        is_active = bool(data.get("is_active", True)) if left_at is None else False
    else:
        roll_call_eligible = bool(requested_eligible) if requested_eligible is not None else False
        is_active = bool(data.get("is_active", True))

    if StaffMember.query.filter(
        StaffMember.school_id == school_id,
        func.lower(StaffMember.staff_no) == staff_no.lower(),
    ).first():
        return jsonify({"error": f"Staff number '{staff_no}' already exists in this school.", "code": "DUPLICATE_STAFF_NO"}), 409

    sm = StaffMember(
        school_id=school_id,
        user_id=user_id,
        teacher_id=teacher_id,
        staff_no=staff_no,
        first_name=first_name,
        middle_name=middle_name,
        last_name=last_name,
        email=email,
        phone=phone,
        staff_category=staff_category,
        job_title=job_title,
        employment_type=employment_type,
        employment_status=employment_status,
        roll_call_eligible=roll_call_eligible,
        hire_date=hire_date,
        left_at=left_at,
        is_active=is_active,
        created_by_user_id=current_user.id,
    )
    db.session.add(sm)
    record_activity(
        "staff_roll_call",
        "staff_registered",
        f"Registered staff member {sm.full_name} ({staff_no}, {staff_category}, {employment_type}).",
        school_id=school_id,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Staff member '{sm.full_name}' registered.", "staff": _serialize_staff(sm, lib_user_ids)}), 201


@staff_roll_call.route("/staff/<int:staff_id>", methods=["PUT"])
@login_required
def api_staff_member_update(staff_id: int):
    school_id, err = _require_staff_admin()
    if err:
        return err

    sm = StaffMember.query.filter_by(id=staff_id, school_id=school_id).first()
    if not sm:
        return jsonify({"error": "Staff member not found."}), 404

    data = request.get_json(silent=True) or {}
    if "staff_no" in data:
        new_no = (data.get("staff_no") or "").strip().upper()[:40]
        if not new_no:
            return jsonify({"error": "staff_no cannot be empty."}), 400
        dup = StaffMember.query.filter(
            StaffMember.school_id == school_id,
            StaffMember.id != sm.id,
            func.lower(StaffMember.staff_no) == new_no.lower(),
        ).first()
        if dup:
            return jsonify({"error": f"Staff number '{new_no}' already exists."}), 409
        sm.staff_no = new_no
    if "first_name" in data and (data.get("first_name") or "").strip():
        sm.first_name = data["first_name"].strip()[:50]
    if "middle_name" in data:
        sm.middle_name = (data.get("middle_name") or "").strip()[:50] or None
    if "last_name" in data and (data.get("last_name") or "").strip():
        sm.last_name = data["last_name"].strip()[:50]
    if "email" in data:
        sm.email = (data.get("email") or "").strip()[:150] or None
    if "phone" in data:
        sm.phone = (data.get("phone") or "").strip()[:30] or None
    if "job_title" in data:
        sm.job_title = (data.get("job_title") or "").strip()[:100] or None
    if "staff_category" in data:
        cat = (data.get("staff_category") or "").strip().lower()
        if cat not in ALLOWED_STAFF_CATEGORIES:
            return jsonify({"error": f"Invalid staff_category. Allowed: {', '.join(ALLOWED_STAFF_CATEGORIES)}."}), 400
        sm.staff_category = cat
    if "employment_type" in data:
        et = (data.get("employment_type") or "").strip().lower()
        if et not in ALLOWED_EMPLOYMENT_TYPES:
            return jsonify({"error": f"Invalid employment_type. Allowed: {', '.join(ALLOWED_EMPLOYMENT_TYPES)}."}), 400
        sm.employment_type = et
    if "employment_status" in data:
        es = (data.get("employment_status") or "").strip().lower()
        if es not in ALLOWED_EMPLOYMENT_STATUSES:
            return jsonify({"error": f"Invalid employment_status. Allowed: {', '.join(ALLOWED_EMPLOYMENT_STATUSES)}."}), 400
        sm.employment_status = es
    if "hire_date" in data:
        try:
            sm.hire_date = _parse_date(data.get("hire_date"), "hire_date")
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
    if "left_at" in data:
        try:
            sm.left_at = _parse_date(data.get("left_at"), "left_at")
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
    if "is_active" in data:
        sm.is_active = bool(data.get("is_active"))
    if "roll_call_eligible" in data:
        sm.roll_call_eligible = bool(data.get("roll_call_eligible"))

    # Enforce separation & non-full-time eligibility invariants without deleting any history
    if sm.employment_status in DEPARTED_STATUSES:
        if sm.left_at is None:
            sm.left_at = datetime.date.today()
        sm.roll_call_eligible = False
        sm.is_active = False
    elif sm.employment_type != "full_time" or sm.employment_status != "active" or sm.left_at is not None:
        sm.roll_call_eligible = False

    record_activity(
        "staff_roll_call",
        "staff_updated",
        f"Updated staff member {sm.full_name} ({sm.employment_type}, {sm.employment_status}, eligible={sm.roll_call_eligible}).",
        school_id=school_id,
        commit=False,
    )
    db.session.commit()
    lib_user_ids = _active_librarian_user_ids(school_id)
    return jsonify({"message": "Staff member updated.", "staff": _serialize_staff(sm, lib_user_ids)})


@staff_roll_call.route("/staff/sync-existing", methods=["POST"])
@login_required
def api_staff_sync_existing():
    """
    Idempotent Teacher -> StaffMember synchronisation.
    - Preview mode (no `confirm: true` or no `items`): returns unlinked Teacher candidates for
      Admin review without auto-classifying anyone as full-time.
    - Confirm mode (`confirm: true` with `items` containing explicit `teacher_id`, `employment_type`,
      `roll_call_eligible`, optional `staff_category`/`job_title`): links & creates StaffMember rows
      idempotently without duplicating existing links or altering Teacher/User accounts.
    """
    school_id, err = _require_staff_admin()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    lib_user_ids = _active_librarian_user_ids(school_id)
    linked_teacher_ids = {
        r[0]
        for r in db.session.query(StaffMember.teacher_id)
        .filter(StaffMember.school_id == school_id, StaffMember.teacher_id.isnot(None))
        .all()
    }
    linked_user_ids = {
        r[0]
        for r in db.session.query(StaffMember.user_id)
        .filter(StaffMember.school_id == school_id, StaffMember.user_id.isnot(None))
        .all()
    }

    if not data.get("confirm"):
        teachers = Teacher.query.filter_by(school_id=school_id, is_active=True).order_by(Teacher.last_name.asc()).all()
        candidates = []
        for t in teachers:
            if t.id in linked_teacher_ids or (t.user_id and t.user_id in linked_user_ids):
                continue
            is_lib = bool(t.user_id and t.user_id in lib_user_ids)
            candidates.append({
                "teacher_id": t.id,
                "user_id": t.user_id,
                "staff_no": t.staff_no,
                "first_name": t.first_name,
                "middle_name": t.middle_name or "",
                "last_name": t.last_name,
                "full_name": t.full_name,
                "email": t.email or "",
                "phone": t.phone or "",
                "hire_date": t.hire_date.isoformat() if t.hire_date else None,
                "is_librarian": is_lib,
                "suggested_category": "librarian" if is_lib else "teaching",
                "suggested_job_title": "School Librarian" if is_lib else (t.subject_specialization or "Teacher"),
            })
        return jsonify({
            "mode": "preview",
            "candidate_count": len(candidates),
            "candidates": candidates,
            "message": "Review candidates and confirm each employee's employment_type and roll_call_eligible status before importing.",
        })

    items = data.get("items")
    if not isinstance(items, list) or not items:
        return jsonify({"error": "Provide a non-empty 'items' list with explicit employment_type for each confirmed candidate."}), 400

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    created_staff: list[StaffMember] = []
    skipped_ids: list[int] = []
    try:
        db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()

        linked_teacher_ids = {
            r[0]
            for r in db.session.query(StaffMember.teacher_id)
            .filter(StaffMember.school_id == school_id, StaffMember.teacher_id.isnot(None))
            .all()
        }
        linked_user_ids = {
            r[0]
            for r in db.session.query(StaffMember.user_id)
            .filter(StaffMember.school_id == school_id, StaffMember.user_id.isnot(None))
            .all()
        }

        for item in items:
            if not isinstance(item, dict) or not item.get("teacher_id"):
                db.session.rollback()
                return jsonify({"error": "Each sync item requires teacher_id."}), 400
            emp_type = (item.get("employment_type") or "").strip().lower()
            if emp_type not in ALLOWED_EMPLOYMENT_TYPES:
                db.session.rollback()
                return jsonify({
                    "error": f"Explicit valid employment_type is required for teacher #{item.get('teacher_id')} (no automatic full-time classification).",
                    "code": "EMPLOYMENT_TYPE_REQUIRED",
                }), 400
            t = Teacher.query.filter_by(id=int(item["teacher_id"]), school_id=school_id).first()
            if not t:
                db.session.rollback()
                return jsonify({"error": f"Teacher #{item.get('teacher_id')} not found in this school."}), 404
            if t.id in linked_teacher_ids or (t.user_id and t.user_id in linked_user_ids):
                skipped_ids.append(t.id)
                continue

            is_lib = bool(t.user_id and t.user_id in lib_user_ids)
            cat = (item.get("staff_category") or ("librarian" if is_lib else "teaching")).strip().lower()
            if cat not in ALLOWED_STAFF_CATEGORIES:
                db.session.rollback()
                return jsonify({"error": f"Invalid staff_category '{cat}'."}), 400

            eligible = bool(item.get("roll_call_eligible", False)) if emp_type == "full_time" else False
            staff_no = (item.get("staff_no") or t.staff_no or f"STF-{t.id}").strip().upper()[:40]
            if StaffMember.query.filter(
                StaffMember.school_id == school_id,
                func.lower(StaffMember.staff_no) == staff_no.lower(),
            ).first():
                staff_no = f"{staff_no}-{t.id}"[:40]

            sm = StaffMember(
                school_id=school_id,
                user_id=t.user_id,
                teacher_id=t.id,
                staff_no=staff_no,
                first_name=t.first_name,
                middle_name=t.middle_name,
                last_name=t.last_name,
                email=t.email,
                phone=t.phone,
                staff_category=cat,
                job_title=(item.get("job_title") or ("School Librarian" if is_lib else t.subject_specialization or "Teacher"))[:100],
                employment_type=emp_type,
                employment_status="active",
                roll_call_eligible=eligible,
                hire_date=t.hire_date,
                is_active=True,
                created_by_user_id=current_user.id,
            )
            db.session.add(sm)
            db.session.flush()
            linked_teacher_ids.add(t.id)
            if t.user_id:
                linked_user_ids.add(t.user_id)
            created_staff.append(sm)

        if created_staff:
            record_activity(
                "staff_roll_call",
                "staff_synced",
                f"Linked {len(created_staff)} existing teacher record(s) into the staff roll-call directory.",
                school_id=school_id,
                commit=False,
            )
            db.session.commit()
        else:
            db.session.rollback()
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "error": "Staff synchronisation conflict: one or more teachers/users were already linked concurrently.",
            "code": "STAFF_SYNC_CONFLICT",
        }), 409
    except Exception:
        db.session.rollback()
        raise

    return jsonify({
        "mode": "confirmed",
        "created_count": len(created_staff),
        "skipped_count": len(skipped_ids),
        "staff": [_serialize_staff(s, lib_user_ids) for s in created_staff],
    }), 201


# ══════════════════════════════════════════════════════════════════════════════
#  2. DAILY ROLL CALL & CORRECTIONS
# ══════════════════════════════════════════════════════════════════════════════

@staff_roll_call.route("/daily", methods=["GET", "POST"])
@login_required
@limiter.limit("60 per minute")
def api_staff_roll_call_daily():
    school_id, err = _require_staff_admin()
    if err:
        return err

    if request.method == "GET":
        try:
            att_date = _parse_date(request.args.get("date"), "date") or datetime.date.today()
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

        lib_user_ids = _active_librarian_user_ids(school_id)
        eligible = (
            _eligible_staff_query(school_id)
            .order_by(StaffMember.last_name.asc(), StaffMember.first_name.asc())
            .all()
        )
        records = StaffAttendanceRecord.query.filter_by(
            school_id=school_id, attendance_date=att_date
        ).all()
        rec_map = {r.staff_member_id: r for r in records}

        rows = []
        counts = {"Present": 0, "Absent": 0, "Late": 0, "Excused": 0, "Sick": 0}
        unmarked = []
        for sm in eligible:
            rec = rec_map.get(sm.id)
            if rec:
                if rec.status in counts:
                    counts[rec.status] += 1
            else:
                unmarked.append(sm.id)
            rows.append({
                "staff": _serialize_staff(sm, lib_user_ids),
                "is_self": bool(sm.user_id and sm.user_id == current_user.id),
                "record": _serialize_record(rec) if rec else None,
            })

        return jsonify({
            "attendance_date": att_date.isoformat(),
            "summary": {
                "eligible_count": len(eligible),
                "present_count": counts["Present"],
                "absent_count": counts["Absent"],
                "late_count": counts["Late"],
                "excused_count": counts["Excused"],
                "sick_count": counts["Sick"],
                "marked_count": len(eligible) - len(unmarked),
                "unmarked_count": len(unmarked),
            },
            "rows": rows,
        })

    data = request.get_json(silent=True) or {}
    try:
        att_date = _parse_date(data.get("attendance_date") or data.get("date"), "attendance_date") or datetime.date.today()
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    entries = data.get("entries") or data.get("records")
    if not isinstance(entries, list) or not entries:
        return jsonify({"error": "Provide a non-empty 'entries' list of staff attendance marks."}), 400
    notes = (data.get("notes") or "").strip()[:1000] or None

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()

        session_obj = (
            db.session.query(StaffRollCallSession)
            .filter_by(school_id=school_id, attendance_date=att_date)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not session_obj:
            session_obj = StaffRollCallSession(
                school_id=school_id,
                attendance_date=att_date,
                marked_by_user_id=current_user.id,
                notes=notes,
            )
            db.session.add(session_obj)
            db.session.flush()
        elif notes is not None:
            session_obj.notes = notes

        created_count = 0
        updated_count = 0
        seen_staff_ids: set[int] = set()

        for item in entries:
            if not isinstance(item, dict) or not item.get("staff_member_id"):
                db.session.rollback()
                return jsonify({"error": "Each entry must specify staff_member_id and status."}), 400
            sm_id = int(item["staff_member_id"])
            if sm_id in seen_staff_ids:
                db.session.rollback()
                return jsonify({"error": f"Duplicate entry for staff_member_id {sm_id} in the same request."}), 400
            seen_staff_ids.add(sm_id)

            status_val = (item.get("status") or "").strip()
            if status_val not in ALLOWED_ATTENDANCE_STATUSES:
                db.session.rollback()
                return jsonify({"error": f"Invalid status '{status_val}'. Allowed: {', '.join(ALLOWED_ATTENDANCE_STATUSES)}."}), 400
            try:
                arrival_time = _parse_arrival_time(item.get("arrival_time"))
            except ValueError as ve:
                db.session.rollback()
                return jsonify({"error": str(ve)}), 400
            remarks = (item.get("remarks") or "").strip()[:255] or None
            reason = (item.get("reason") or "").strip()[:255]

            sm = StaffMember.query.filter_by(id=sm_id, school_id=school_id).first()
            if not sm:
                db.session.rollback()
                return jsonify({"error": f"Staff member #{sm_id} not found in this school."}), 404
            if not _is_eligible_for_roll_call(sm):
                db.session.rollback()
                return jsonify({
                    "error": f"Staff member '{sm.full_name}' is not eligible for full-time daily roll call.",
                    "code": "STAFF_NOT_ELIGIBLE",
                }), 400
            if sm.user_id and sm.user_id == current_user.id:
                db.session.rollback()
                return jsonify({
                    "error": "Administrators cannot mark their own attendance. Another authorized administrator must mark it.",
                    "code": "SELF_ATTENDANCE_FORBIDDEN",
                }), 403

            existing = (
                db.session.query(StaffAttendanceRecord)
                .filter_by(school_id=school_id, staff_member_id=sm.id, attendance_date=att_date)
                .populate_existing()
                .first()
            )
            if existing:
                changed = (
                    existing.status != status_val
                    or (existing.arrival_time or None) != arrival_time
                    or (existing.remarks or None) != remarks
                )
                if changed:
                    if not reason:
                        db.session.rollback()
                        return jsonify({
                            "error": f"A non-empty correction reason is required to modify existing attendance for '{sm.full_name}'.",
                            "code": "CORRECTION_REASON_REQUIRED",
                        }), 400
                    audit = StaffAttendanceAuditLog(
                        school_id=school_id,
                        attendance_record_id=existing.id,
                        staff_member_id=sm.id,
                        attendance_date=att_date,
                        previous_status=existing.status,
                        new_status=status_val,
                        previous_arrival_time=existing.arrival_time,
                        new_arrival_time=arrival_time,
                        previous_remarks=existing.remarks,
                        new_remarks=remarks,
                        reason=reason,
                        changed_by_user_id=current_user.id,
                    )
                    db.session.add(audit)
                    existing.status = status_val
                    existing.arrival_time = arrival_time
                    existing.remarks = remarks
                    existing.updated_by_user_id = current_user.id
                    updated_count += 1
            else:
                rec = StaffAttendanceRecord(
                    school_id=school_id,
                    session_id=session_obj.id,
                    staff_member_id=sm.id,
                    attendance_date=att_date,
                    status=status_val,
                    arrival_time=arrival_time,
                    remarks=remarks,
                    marked_by_user_id=current_user.id,
                )
                db.session.add(rec)
                created_count += 1

        db.session.flush()
        _recalculate_session_counts(school_id, session_obj)
        record_activity(
            "staff_roll_call",
            "daily_roll_call_saved",
            f"Saved staff roll call for {att_date.isoformat()} ({created_count} marked, {updated_count} corrected).",
            school_id=school_id,
            target_type="staff_roll_call_session",
            target_id=str(session_obj.id),
            commit=False,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "Concurrent attendance update conflict. Please retry.", "code": "ATTENDANCE_CONFLICT"}), 409
    except Exception:
        db.session.rollback()
        raise

    return jsonify({
        "message": f"Staff roll call saved for {att_date.isoformat()}.",
        "attendance_date": att_date.isoformat(),
        "created_count": created_count,
        "updated_count": updated_count,
        "summary": {
            "eligible_count": session_obj.eligible_count,
            "present_count": session_obj.present_count,
            "absent_count": session_obj.absent_count,
            "late_count": session_obj.late_count,
            "excused_count": session_obj.excused_count,
            "sick_count": session_obj.sick_count,
            "unmarked_count": session_obj.unmarked_count,
        },
    }), 201


@staff_roll_call.route("/records/<int:record_id>", methods=["PUT"])
@login_required
def api_staff_attendance_correct(record_id: int):
    school_id, err = _require_staff_admin()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip()[:255]
    if not reason:
        return jsonify({
            "error": "A non-empty correction reason is required when updating staff attendance.",
            "code": "CORRECTION_REASON_REQUIRED",
        }), 400

    new_status = (data.get("status") or "").strip()
    if new_status not in ALLOWED_ATTENDANCE_STATUSES:
        return jsonify({"error": f"Invalid status. Allowed: {', '.join(ALLOWED_ATTENDANCE_STATUSES)}."}), 400
    try:
        new_arrival = _parse_arrival_time(data.get("arrival_time")) if "arrival_time" in data else None
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    new_remarks = (data.get("remarks") or "").strip()[:255] or None

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        rec = (
            db.session.query(StaffAttendanceRecord)
            .filter_by(id=record_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not rec:
            db.session.rollback()
            return jsonify({"error": "Attendance record not found."}), 404

        sm = db.session.get(StaffMember, rec.staff_member_id)
        if sm and sm.user_id and sm.user_id == current_user.id:
            db.session.rollback()
            return jsonify({
                "error": "Administrators cannot modify their own attendance record.",
                "code": "SELF_ATTENDANCE_FORBIDDEN",
            }), 403

        resolved_arrival = new_arrival if "arrival_time" in data else rec.arrival_time
        resolved_remarks = new_remarks if "remarks" in data else rec.remarks

        audit = StaffAttendanceAuditLog(
            school_id=school_id,
            attendance_record_id=rec.id,
            staff_member_id=rec.staff_member_id,
            attendance_date=rec.attendance_date,
            previous_status=rec.status,
            new_status=new_status,
            previous_arrival_time=rec.arrival_time,
            new_arrival_time=resolved_arrival,
            previous_remarks=rec.remarks,
            new_remarks=resolved_remarks,
            reason=reason,
            changed_by_user_id=current_user.id,
        )
        db.session.add(audit)
        rec.status = new_status
        rec.arrival_time = resolved_arrival
        rec.remarks = resolved_remarks
        rec.updated_by_user_id = current_user.id
        db.session.flush()

        session_obj = db.session.get(StaffRollCallSession, rec.session_id)
        if session_obj:
            _recalculate_session_counts(school_id, session_obj)

        record_activity(
            "staff_roll_call",
            "attendance_corrected",
            f"Corrected attendance #{rec.id} for {sm.full_name if sm else rec.staff_member_id} on {rec.attendance_date.isoformat()} ({audit.previous_status} -> {new_status}).",
            school_id=school_id,
            target_type="staff_attendance_record",
            target_id=str(rec.id),
            commit=False,
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return jsonify({
        "message": "Attendance record corrected and logged.",
        "record": _serialize_record(rec),
        "audit": _serialize_audit(audit),
    })


# ══════════════════════════════════════════════════════════════════════════════
#  3. SUMMARIES, HISTORY, AUDIT TRAIL & CSV REPORTS
# ══════════════════════════════════════════════════════════════════════════════

def _period_range(period: str, ref_date: datetime.date) -> tuple[datetime.date, datetime.date]:
    if period == "daily":
        return ref_date, ref_date
    if period == "weekly":
        start = ref_date - datetime.timedelta(days=ref_date.weekday())
        return start, start + datetime.timedelta(days=6)
    if period == "monthly":
        start = ref_date.replace(day=1)
        if start.month == 12:
            end = datetime.date(start.year + 1, 1, 1) - datetime.timedelta(days=1)
        else:
            end = datetime.date(start.year, start.month + 1, 1) - datetime.timedelta(days=1)
        return start, end
    raise ValueError("period must be 'daily', 'weekly', or 'monthly'.")


def _build_period_summary(school_id: int, start_date: datetime.date, end_date: datetime.date) -> dict:
    recs = StaffAttendanceRecord.query.filter(
        StaffAttendanceRecord.school_id == school_id,
        StaffAttendanceRecord.attendance_date >= start_date,
        StaffAttendanceRecord.attendance_date <= end_date,
    ).all()

    totals = {"Present": 0, "Absent": 0, "Late": 0, "Excused": 0, "Sick": 0}
    per_staff: dict[int, dict] = {}
    for r in recs:
        if r.status in totals:
            totals[r.status] += 1
        sm = r.staff_member
        entry = per_staff.setdefault(
            r.staff_member_id,
            {
                "staff_member_id": r.staff_member_id,
                "staff_no": sm.staff_no if sm else "",
                "staff_name": sm.full_name if sm else "",
                "staff_category": sm.staff_category if sm else "",
                "Present": 0,
                "Absent": 0,
                "Late": 0,
                "Excused": 0,
                "Sick": 0,
                "total_days": 0,
            },
        )
        if r.status in ("Present", "Absent", "Late", "Excused", "Sick"):
            entry[r.status] += 1
        entry["total_days"] += 1

    staff_breakdown = sorted(per_staff.values(), key=lambda x: x["staff_name"])
    return {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "totals": totals,
        "total_marks": sum(totals.values()),
        "staff_breakdown": staff_breakdown,
    }


@staff_roll_call.route("/summary", methods=["GET"])
@login_required
def api_staff_roll_call_summary():
    school_id, err = _require_staff_admin()
    if err:
        return err

    period = (request.args.get("period") or "daily").strip().lower()
    try:
        ref_date = _parse_date(request.args.get("date"), "date") or datetime.date.today()
        start_d, end_d = _period_range(period, ref_date)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    summary = _build_period_summary(school_id, start_d, end_d)
    summary["period"] = period
    return jsonify(summary)


@staff_roll_call.route("/history", methods=["GET"])
@login_required
def api_staff_roll_call_history():
    school_id, err = _require_staff_admin()
    if err:
        return err

    staff_id = request.args.get("staff_member_id", type=int)
    status_filter = (request.args.get("status") or "").strip()
    try:
        date_from = _parse_date(request.args.get("date_from"), "date_from")
        date_to = _parse_date(request.args.get("date_to"), "date_to")
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    q = StaffAttendanceRecord.query.filter_by(school_id=school_id)
    if staff_id:
        q = q.filter_by(staff_member_id=staff_id)
    if status_filter:
        q = q.filter_by(status=status_filter)
    if date_from:
        q = q.filter(StaffAttendanceRecord.attendance_date >= date_from)
    if date_to:
        q = q.filter(StaffAttendanceRecord.attendance_date <= date_to)

    recs = q.order_by(StaffAttendanceRecord.attendance_date.desc(), StaffAttendanceRecord.id.desc()).limit(500).all()
    return jsonify({"records": [_serialize_record(r) for r in recs]})


@staff_roll_call.route("/audit", methods=["GET"])
@login_required
def api_staff_roll_call_audit():
    school_id, err = _require_staff_admin()
    if err:
        return err

    staff_id = request.args.get("staff_member_id", type=int)
    q = StaffAttendanceAuditLog.query.filter_by(school_id=school_id)
    if staff_id:
        q = q.filter_by(staff_member_id=staff_id)
    logs = q.order_by(StaffAttendanceAuditLog.changed_at.desc(), StaffAttendanceAuditLog.id.desc()).limit(250).all()
    return jsonify({"audit_logs": [_serialize_audit(lg) for lg in logs]})


@staff_roll_call.route("/reports/<string:report_type>", methods=["GET"])
@login_required
def api_staff_roll_call_reports(report_type: str):
    school_id, err = _require_staff_admin()
    if err:
        return err

    rt = report_type.strip().lower()
    export_fmt = (request.args.get("format") or "json").strip().lower()
    try:
        ref_date = _parse_date(request.args.get("date"), "date") or datetime.date.today()
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    if rt == "daily_register":
        recs = (
            StaffAttendanceRecord.query.filter_by(school_id=school_id, attendance_date=ref_date)
            .order_by(StaffAttendanceRecord.id.asc())
            .all()
        )
        headers = ["Date", "Staff No", "Staff Name", "Category", "Job Title", "Status", "Arrival Time", "Remarks", "Marked By"]
        rows = [
            [
                r.attendance_date.isoformat(),
                r.staff_member.staff_no if r.staff_member else "",
                r.staff_member.full_name if r.staff_member else "",
                r.staff_member.staff_category if r.staff_member else "",
                r.staff_member.job_title or "" if r.staff_member else "",
                r.status,
                r.arrival_time or "",
                r.remarks or "",
                r.marked_by.username if r.marked_by else "",
            ]
            for r in recs
        ]
    elif rt in ("weekly_summary", "monthly_summary"):
        period = "weekly" if rt == "weekly_summary" else "monthly"
        start_d, end_d = _period_range(period, ref_date)
        summary = _build_period_summary(school_id, start_d, end_d)
        headers = ["Staff No", "Staff Name", "Category", "Present", "Absent", "Late", "Excused", "Sick", "Total Marks"]
        rows = [
            [
                b["staff_no"],
                b["staff_name"],
                b["staff_category"],
                b["Present"],
                b["Absent"],
                b["Late"],
                b["Excused"],
                b["Sick"],
                b["total_days"],
            ]
            for b in summary["staff_breakdown"]
        ]
    elif rt == "staff_history":
        staff_id = request.args.get("staff_member_id", type=int)
        q = StaffAttendanceRecord.query.filter_by(school_id=school_id)
        if staff_id:
            q = q.filter_by(staff_member_id=staff_id)
        recs = q.order_by(StaffAttendanceRecord.attendance_date.desc()).all()
        headers = ["Date", "Staff No", "Staff Name", "Category", "Status", "Arrival Time", "Remarks", "Marked By"]
        rows = [
            [
                r.attendance_date.isoformat(),
                r.staff_member.staff_no if r.staff_member else "",
                r.staff_member.full_name if r.staff_member else "",
                r.staff_member.staff_category if r.staff_member else "",
                r.status,
                r.arrival_time or "",
                r.remarks or "",
                r.marked_by.username if r.marked_by else "",
            ]
            for r in recs
        ]
    else:
        return jsonify({"error": f"Unsupported staff roll-call report '{report_type}'."}), 400

    if export_fmt == "csv":
        return _csv_response(f"staff_roll_call_{rt}_{ref_date.isoformat()}.csv", headers, rows)

    return jsonify({
        "report_type": rt,
        "reference_date": ref_date.isoformat(),
        "generated_at": utc_now().isoformat(),
        "headers": headers,
        "rows": rows,
        "row_count": len(rows),
    })
