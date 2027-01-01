"""
blueprints/api.py — Comprehensive JSON API layer for the React + TypeScript frontend.
Preserves all Flask business logic, SQLAlchemy models, multi-tenant school isolation,
role/ownership authorization, and Lipila payment workflows.
"""
import csv
import hashlib
import hmac
import io
import json
import os
import random
import re
import secrets
import datetime
from flask import Blueprint, jsonify, request, current_app, session, g, abort, send_file, Response
from flask_login import login_user, logout_user, login_required, current_user
from flask_wtf.csrf import generate_csrf, validate_csrf
from wtforms.validators import ValidationError as CsrfValidationError
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

from extensions import db, csrf, limiter
from models import (
    School,
    Subscription,
    User,
    Student,
    Teacher,
    Parent,
    ParentStudent,
    SchoolClass,
    Subject,
    TeacherAssignment,
    AcademicYear,
    Term,
    Exam,
    Result,
    ReportCardRemark,
    FeeStructure,
    Payment,
    Attendance,
    AttendanceSession,
    SubjectAttendance,
    ClassroomNote,
    Timetable,
    Announcement,
    Notification,
    Material,
    Assignment,
    CalendarEvent,
    Submission,
    SubmissionAttachment,
    ActivityLog,
    ClassTeacherAllocation,
    SubstituteAllocation,
    SMSSettings,
    SMSMessage,
    SMSDeliveryEvent,
    ParentCommunicationLog,
    AbsenteeismIntervention,
    BoardingAllocation,
    utc_now,
)
from utils import (
    SCALE_ECZ_CBC,
    SCALE_ECZ_GCE,
    STANDARD_FEE_CATEGORIES,
    SUPPORTED_GRADING_SCALES,
    get_current_school_id,
    get_school_today,
    validate_teacher_attendance_date,
    calculate_balance,
    calculate_grade,
    calculate_overall_performance,
    evaluate_grade,
    get_class_term_fee_structures,
    get_grading_scale_legend,
    get_grading_scale_note,
    get_student_term_fee_summary,
    normalize_fee_category,
    normalize_grading_scale,
    resolve_grading_scale,
    sanitize_school_logo_url_for_display,
    validate_exam_score,
    validate_school_logo_url,
    parse_zmw_amount,
    amounts_match_zmw,
    send_notification,
    generate_unique_reference,
    allowed_file,
    check_plan_limit,
    plan_feature_required,
    record_activity,
    find_user_for_login,
    handle_superadmin_recovery,
)
from services.lipila import LipilaClient, LipilaError, normalize_zambia_phone
from services import storage_service
from services.notifications import (
    build_notification_metadata,
    encode_notification_message,
    resolve_active_school_admin_user_ids,
    resolve_announcement_recipient_user_ids,
    resolve_class_subject_teacher_user_ids,
    resolve_teacher_user_id,
    serialize_notification,
)
from services.sms_service import (
    send_school_sms,
    send_sms,
    send_test_sms,
    normalise_phone_number,
    normalize_phone_number,
    phone_lookup_variants,
    render_sms_template,
    SpindleSMSClient,
    get_sms_client,
    get_sms_balance,
    get_sms_account_info,
    validate_sender_id,
    SPINDLE_MAX_CHARS,
)
from blueprints.billing import (
    _authorize_student_fee_access,
    _settle_subscription,
    _settle_fee_payment,
)
import re
from blueprints.onboarding import RESERVED

def _clean_subdomain(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9\-]", "", (raw or "").strip().lower()).strip("-")
    if slug in RESERVED:
        return ""
    return slug


def validate_and_normalize_phone(raw_phone: str, required: bool = True) -> str:
    r"""
    Validate and normalize Zambian phone numbers.
    Accepts numbers with spaces, hyphens, dots, or parentheses (e.g. '097 712 3456', '+260 97 712 3456').
    Strips harmless whitespace/characters and validates against ^(\+?260|0)[79]\d{8}$.
    Returns standardized format (e.g. 0977123456).
    """
    if raw_phone is None:
        raw_phone = ""
    cleaned = re.sub(r"[\s\-\.\(\)]+", "", str(raw_phone).strip())
    if not cleaned:
        if required:
            raise ValueError("Phone number is required.")
        return ""

    # Validate against Zambian mobile phone pattern
    if re.match(r"^(\+?260|0)[79]\d{8}$", cleaned):
        if cleaned.startswith("+260"):
            return "0" + cleaned[4:]
        return cleaned
    elif re.match(r"^260[79]\d{8}$", cleaned):
        return "0" + cleaned[3:]
    elif re.match(r"^[79]\d{8}$", cleaned):
        return "0" + cleaned

    raise ValueError("Invalid phone number. Please enter the number without spaces, for example 0977123456.")


api = Blueprint("api", __name__, url_prefix="/api")

# Exempt JSON API routes from HTML form CSRF redirect; session + same-origin + role checks apply
csrf.exempt(api)


def _serialize_school(school: School | None):
    if not school:
        return None
    return {
        "id": school.id,
        "name": school.name,
        "subdomain": school.subdomain,
        "email": school.email,
        "phone": school.phone,
        "address": school.address,
        "plan": school.plan,
        "billing_cycle": school.billing_cycle,
        "currency": getattr(school, "currency", "ZMW") or "ZMW",
        "boarding_enabled": bool(getattr(school, "boarding_enabled", False)),
        "is_active": school.is_active,
        "on_trial": school.is_on_trial(),
        "subscription_active": school.subscription_active(),
        "trial_ends_at": school.trial_ends_at.isoformat() if school.trial_ends_at else None,
        "subscription_ends_at": school.subscription_ends_at.isoformat() if school.subscription_ends_at else None,
    }


def _get_record_user(rec) -> User | None:
    if not rec:
        return None
    uid = getattr(rec, "user_id", None)
    if uid:
        return db.session.get(User, uid)
    return getattr(rec, "user", None)


def _record_avatar_path(rec) -> str | None:
    if not rec:
        return None
    if getattr(rec, "avatar_path", None):
        return rec.avatar_path
    u = _get_record_user(rec)
    return getattr(u, "avatar_path", None) if u else None


def _record_user_email(rec) -> str:
    if not rec:
        return ""
    if getattr(rec, "email", None):
        return rec.email
    u = _get_record_user(rec)
    return (u.email or "") if u else ""


def _avatar_url_for(target_type: str, target_id: int | None, avatar_path: str | None) -> str | None:
    if not target_id or not avatar_path:
        return None
    ver = hashlib.sha1(str(avatar_path).encode("utf-8")).hexdigest()[:10]
    return f"/api/avatars/{target_type}/{int(target_id)}?v={ver}"


def _parse_optional_date(val, field_label: str = "Date", *, disallow_future: bool = False) -> datetime.date | None:
    if val is None:
        return None
    if isinstance(val, datetime.date) and not isinstance(val, datetime.datetime):
        parsed = val
    else:
        s = str(val).strip()
        if not s:
            return None
        try:
            parsed = datetime.datetime.strptime(s[:10], "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"Invalid {field_label} format (expected YYYY-MM-DD).") from exc
    if disallow_future and parsed > datetime.date.today():
        raise ValueError(f"{field_label} cannot be in the future.")
    return parsed


def _compose_legacy_address(street_address: str | None, city: str | None, country: str | None, fallback: str | None = None) -> str | None:
    parts = [p.strip() for p in (street_address, city, country) if p and p.strip()]
    if parts:
        return ", ".join(parts)
    return (fallback or "").strip() or None


def _extract_personal_fields(data, *, existing=None, max_gender_len: int = 20) -> dict:
    """
    Parse and validate optional unified personal fields from a JSON/form payload.
    If a key is omitted (`None`), preserves `existing`'s value; if explicitly empty `""`, clears optional fields.
    """
    def _str_field(key: str, max_len: int) -> str | None:
        if key not in data:
            return getattr(existing, key, None) if existing is not None else None
        raw = (data.get(key) or "").strip()
        if not raw:
            return None
        if len(raw) > max_len:
            raise ValueError(f"{key.replace('_', ' ').title()} must be {max_len} characters or fewer.")
        return raw

    if "dob" in data:
        dob = _parse_optional_date(data.get("dob"), "Date of birth", disallow_future=True)
    else:
        dob = getattr(existing, "dob", None) if existing is not None else None

    if "date_of_entry" in data:
        date_of_entry = _parse_optional_date(data.get("date_of_entry"), "Date of entry", disallow_future=False)
    else:
        date_of_entry = getattr(existing, "date_of_entry", None) if existing is not None else None

    gender_val = _str_field("gender", max_gender_len)
    allowed_genders = {"Female", "Male", "Other"}
    if gender_val:
        normalized_g = gender_val.strip().capitalize()
        if normalized_g not in allowed_genders:
            raise ValueError("Gender must be Female, Male, or Other.")
        gender_val = normalized_g

    return {
        "middle_name": _str_field("middle_name", 50),
        "dob": dob,
        "gender": gender_val,
        "street_address": _str_field("street_address", 255),
        "city": _str_field("city", 100),
        "country": _str_field("country", 100),
        "date_of_entry": date_of_entry,
    }


def _serialize_student_guardians(student: Student, school_id: int) -> list[dict]:
    links = ParentStudent.query.filter_by(school_id=school_id, student_id=student.id).all()
    seen_pids = set()
    guardians = []
    for lk in links:
        p = lk.parent
        if not p or p.school_id != school_id or p.id in seen_pids:
            continue
        seen_pids.add(p.id)
        av_path = p.avatar_path or (p.user.avatar_path if p.user else None)
        guardians.append({
            "id": p.id,
            "first_name": p.first_name,
            "middle_name": p.middle_name or "",
            "last_name": p.last_name,
            "full_name": p.full_name,
            "phone": p.phone or "",
            "email": p.email or "",
            "username": p.user.username if p.user else "",
            "relationship_type": lk.relationship_type or "Parent / Guardian",
            "avatar_url": _avatar_url_for("parent", p.id, av_path),
        })

    # Legacy fallback if student.parent_id was set without a ParentStudent link
    if student.parent_id and student.parent_id not in seen_pids:
        p = Parent.query.filter_by(id=student.parent_id, school_id=school_id).first()
        if p:
            av_path = p.avatar_path or (p.user.avatar_path if p.user else None)
            guardians.append({
                "id": p.id,
                "first_name": p.first_name,
                "middle_name": p.middle_name or "",
                "last_name": p.last_name,
                "full_name": p.full_name,
                "phone": p.phone or "",
                "email": p.email or "",
                "username": p.user.username if p.user else "",
                "relationship_type": "Parent / Guardian",
                "avatar_url": _avatar_url_for("parent", p.id, av_path),
            })
    return guardians


def _serialize_user(user: User | None):
    if not user or not user.is_authenticated:
        return None
    first_name = getattr(user, "first_name", None) or ""
    middle_name = getattr(user, "middle_name", None) or ""
    last_name = getattr(user, "last_name", None) or ""
    full_name = " ".join(p for p in (first_name, middle_name, last_name) if p).strip() or user.username
    identifier = user.username
    phone = getattr(user, "phone", None)
    dob = user.dob.isoformat() if getattr(user, "dob", None) else None
    gender = getattr(user, "gender", None) or ""
    street_address = getattr(user, "street_address", None) or ""
    city = getattr(user, "city", None) or ""
    country = getattr(user, "country", None) or ""
    date_of_entry = user.date_of_entry.isoformat() if getattr(user, "date_of_entry", None) else None
    avatar_path = getattr(user, "avatar_path", None)
    avatar_url = _avatar_url_for("user", user.id, avatar_path)
    account_status = "active"
    school_name = None

    if user.school_id:
        sch = db.session.get(School, user.school_id)
        if sch:
            school_name = sch.name

    if user.role == "teacher" and user.school_id:
        t = Teacher.query.filter_by(school_id=user.school_id, user_id=user.id).first()
        if t:
            first_name = t.first_name or first_name
            middle_name = t.middle_name or middle_name
            last_name = t.last_name or last_name
            full_name = t.full_name or user.username
            identifier = t.staff_no or user.username
            phone = t.phone or phone
            dob = t.dob.isoformat() if t.dob else dob
            gender = t.gender or gender
            street_address = t.street_address or street_address
            city = t.city or city
            country = t.country or country
            date_of_entry = (t.date_of_entry or t.hire_date).isoformat() if (t.date_of_entry or t.hire_date) else date_of_entry
            av = t.avatar_path or avatar_path
            avatar_url = _avatar_url_for("teacher", t.id, av)
            avatar_path = av
            account_status = "active" if t.is_active else "inactive"
    elif user.role == "student" and user.school_id:
        s = _resolve_current_student(user.school_id, user_obj=user)
        if s:
            first_name = s.first_name or first_name
            middle_name = s.middle_name or middle_name
            last_name = s.last_name or last_name
            full_name = s.full_name or user.username
            identifier = s.admission_no or user.username
            phone = s.phone or phone
            dob = s.dob.isoformat() if s.dob else dob
            gender = s.gender or gender
            street_address = s.street_address or street_address
            city = s.city or city
            country = s.country or country
            date_of_entry = s.date_of_entry.isoformat() if s.date_of_entry else date_of_entry
            av = s.avatar_path or avatar_path
            avatar_url = _avatar_url_for("student", s.id, av)
            avatar_path = av
            account_status = s.status or "active"
    elif user.role == "parent" and user.school_id:
        p = Parent.query.filter_by(school_id=user.school_id, user_id=user.id).first()
        if p:
            first_name = p.first_name or first_name
            middle_name = p.middle_name or middle_name
            last_name = p.last_name or last_name
            full_name = p.full_name or user.username
            phone = p.phone or phone
            dob = p.dob.isoformat() if p.dob else dob
            gender = p.gender or gender
            street_address = p.street_address or street_address
            city = p.city or city
            country = p.country or country
            date_of_entry = p.date_of_entry.isoformat() if p.date_of_entry else date_of_entry
            av = p.avatar_path or avatar_path
            avatar_url = _avatar_url_for("parent", p.id, av)
            avatar_path = av
    elif user.role == "superadmin":
        full_name = " ".join(p for p in (first_name, middle_name, last_name) if p).strip() or "Platform Superadmin"
        school_name = "SchoolStacks Platform"
    elif user.role == "admin":
        full_name = " ".join(p for p in (first_name, middle_name, last_name) if p).strip() or user.username

    is_librarian = False
    if user.school_id and user.role not in ("student", "parent"):
        try:
            from models import LibraryStaffPermission
            is_librarian = (
                LibraryStaffPermission.query.filter_by(
                    school_id=user.school_id, user_id=user.id, is_active=True
                ).first()
                is not None
            )
        except Exception:
            is_librarian = False
    has_library_access = bool(user.role in ("admin", "superadmin") or is_librarian)

    return {
        "id": user.id,
        "username": user.username,
        "first_name": first_name,
        "middle_name": middle_name,
        "last_name": last_name,
        "full_name": full_name,
        "identifier": identifier,
        "email": user.email,
        "phone": phone,
        "dob": dob,
        "gender": gender,
        "street_address": street_address,
        "city": city,
        "country": country,
        "date_of_entry": date_of_entry,
        "has_avatar": bool(avatar_path),
        "avatar_url": avatar_url,
        "role": user.role,
        "is_librarian": is_librarian,
        "has_library_access": has_library_access,
        "school_id": user.school_id,
        "school_name": school_name,
        "student_id": user.student_id,
        "account_status": account_status,
        "is_verified": user.is_verified,
        "must_change_password": bool(getattr(user, "must_change_password", False)),
    }


def _resolve_current_student(school_id: int, user_obj=None) -> Student | None:
    """
    Resolve the Student record linked to the authenticated student user.
    Checks:
      1. user.student_id (direct FK on User)
      2. Student.user_id == user.id (direct FK on Student)
      3. Case-insensitive Student.admission_no == user.username
    Always scoped strictly to school_id for tenant isolation.
    """
    u = user_obj or current_user
    if not u or not getattr(u, "is_authenticated", False):
        return None
    stu = None
    if getattr(u, "student_id", None):
        stu = Student.query.filter_by(id=u.student_id, school_id=school_id).first()
    if not stu:
        stu = Student.query.filter_by(school_id=school_id, user_id=u.id).first()
    if not stu and getattr(u, "username", None):
        stu = Student.query.filter(
            Student.school_id == school_id,
            func.lower(Student.admission_no) == u.username.strip().lower(),
        ).first()
    return stu


def _require_role(*roles):
    if not current_user.is_authenticated:
        return jsonify({"error": "Authentication required"}), 401
    if current_user.role not in roles:
        return jsonify({"error": "Insufficient permissions for this resource"}), 403
    return None


def get_teacher_assigned_classes_and_subjects(teacher_id: int | None, school_id: int):
    """
    Computes classes and subjects assigned to a teacher via:
    1. TeacherAssignment records
    2. Timetable records (active entries)
    3. SchoolClass records where class_teacher_id == teacher_id
    Returns:
      (assigned_class_ids: set[int], assigned_subject_ids: set[int], class_subject_map: dict[int, list[int]])
    """
    assigned_class_ids = set()
    assigned_subject_ids = set()
    class_subject_map = {}

    if not teacher_id:
        return assigned_class_ids, assigned_subject_ids, class_subject_map

    # From TeacherAssignment
    tas = TeacherAssignment.query.filter_by(school_id=school_id, teacher_id=teacher_id).all()
    for ta in tas:
        if ta.class_id:
            assigned_class_ids.add(ta.class_id)
            class_subject_map.setdefault(ta.class_id, set())
            if ta.subject_id:
                assigned_subject_ids.add(ta.subject_id)
                class_subject_map[ta.class_id].add(ta.subject_id)

    # From Timetable
    timetables = Timetable.query.filter_by(school_id=school_id, teacher_id=teacher_id, is_active=True).all()
    for tt in timetables:
        if tt.class_id:
            assigned_class_ids.add(tt.class_id)
            class_subject_map.setdefault(tt.class_id, set())
            if tt.subject_id:
                assigned_subject_ids.add(tt.subject_id)
                class_subject_map[tt.class_id].add(tt.subject_id)

    # From SchoolClass (home room / class teacher)
    class_teacher_classes = SchoolClass.query.filter_by(school_id=school_id, class_teacher_id=teacher_id).all()
    for sc in class_teacher_classes:
        assigned_class_ids.add(sc.id)
        class_subject_map.setdefault(sc.id, set())

    converted_map = {cid: sorted(list(sids)) for cid, sids in class_subject_map.items()}
    return assigned_class_ids, assigned_subject_ids, converted_map


@api.route("/bootstrap", methods=["GET"])
def bootstrap():
    schools = School.query.filter_by(is_active=True).order_by(School.name.asc()).all()
    current_school = getattr(g, "school", None)
    if not current_school and current_user.is_authenticated and current_user.school_id:
        current_school = db.session.get(School, current_user.school_id)

    unread_count = 0
    if current_user.is_authenticated:
        if current_user.school_id:
            unread_count = Notification.query.filter_by(
                school_id=current_user.school_id, user_id=current_user.id, is_read=False
            ).count()
        elif current_user.role == "superadmin":
            unread_count = Notification.query.filter_by(
                user_id=current_user.id, is_read=False
            ).count()

    client = LipilaClient()
    return jsonify({
        "authenticated": current_user.is_authenticated,
        "csrf_token": generate_csrf(),
        "user": _serialize_user(current_user),
        "school": _serialize_school(current_school),
        "schools": [
            {"id": s.id, "name": s.name, "subdomain": s.subdomain}
            for s in schools
        ],
        "unread_notifications": unread_count,
        "pricing": {
            "prices": current_app.config["PLAN_PRICES"],
            "limits": current_app.config["PLAN_LIMITS"],
            "features": current_app.config["PLAN_FEATURES"],
            "simulator_enabled": client.simulator_enabled,
        },
    })


# ══════════════════════════════════════════════════════════════════
#  AUTHENTICATION & ONBOARDING
# ══════════════════════════════════════════════════════════════════

@api.route("/auth/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or request.form
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    school_subdomain = (data.get("school_subdomain") or "").strip().lower()

    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400

    target_school = getattr(g, "school", None)
    if school_subdomain:
        target_school = School.query.filter_by(
            subdomain=school_subdomain
        ).first()

    user = find_user_for_login(
        identifier=username,
        school_subdomain=school_subdomain,
        target_school=target_school,
    )

    if not user or not check_password_hash(user.password_hash, password):
        return jsonify({"error": "Invalid username, school selection, or password."}), 401

    user_school = None
    if user.school_id:
        user_school = db.session.get(School, user.school_id)
        if not user_school or not user_school.is_active:
            record_activity(
                "auth",
                "login_blocked_suspended",
                f"Blocked login attempt for {user.role} '{user.username}' while school is suspended.",
                school_id=user.school_id,
                actor_user=user,
                status="warning",
                commit=True,
            )
            return jsonify({
                "error": "This school account is currently suspended. Please contact platform support.",
                "school_suspended": True,
            }), 403
        session["selected_school_subdomain"] = user_school.subdomain
        session["school_id"] = user_school.id

    if not user.is_verified and user.role == "admin":
        return jsonify({"error": "Please verify your email address before logging in."}), 403

    user.last_login_at = utc_now()
    record_activity(
        "auth",
        "admin_login" if user.role == "admin" else "user_login",
        f"{user.role.title()} '{user.username}' signed in.",
        school_id=user.school_id,
        actor_user=user,
        status="success",
        commit=True,
    )
    login_user(user)
    return jsonify({
        "message": "Signed in successfully.",
        "user": _serialize_user(user),
        "school": _serialize_school(user_school),
    })


@api.route("/auth/logout", methods=["POST"])
def api_logout():
    logout_user()
    return jsonify({"message": "Signed out successfully."})


@api.route("/auth/change-password", methods=["POST"])
@login_required
def api_change_password():
    data = request.get_json(silent=True) or request.form
    current_pw = data.get("current_password") or ""
    new_pw = data.get("new_password") or ""
    confirm_pw = data.get("confirm_password") or ""

    if not all([current_pw, new_pw, confirm_pw]):
        return jsonify({"error": "All password fields are required."}), 400
    if not check_password_hash(current_user.password_hash, current_pw):
        return jsonify({"error": "Current password is incorrect."}), 400
    if new_pw != confirm_pw:
        return jsonify({"error": "New passwords do not match."}), 400
    if len(new_pw) < 8:
        return jsonify({"error": "New password must be at least 8 characters."}), 400

    current_user.set_password(new_pw)
    current_user.must_change_password = False
    db.session.commit()
    return jsonify({"message": "Password changed successfully."})


@api.route("/auth/superadmin/recover", methods=["POST"])
def api_superadmin_recover():
    data = request.get_json(silent=True) or (request.form.to_dict() if request.form else {})
    header_token = request.headers.get("X-Recovery-Token")
    result, code = handle_superadmin_recovery(data=data, header_token=header_token)
    return jsonify(result), code


@api.route("/onboarding/register", methods=["POST"])
def api_register_school():
    data = request.get_json(silent=True) or request.form
    school_name = (data.get("school_name") or "").strip()
    subdomain = _clean_subdomain(data.get("subdomain") or "")
    email = (data.get("email") or "").strip().lower()
    phone = (data.get("phone") or "").strip()
    password = data.get("password") or ""
    confirm_pw = data.get("confirm_password") or ""

    errors = []
    if not school_name or len(school_name) < 3:
        errors.append("School name must be at least 3 characters.")
    if not subdomain:
        errors.append("Subdomain must be 3-50 lowercase letters, numbers, or hyphens.")
    elif School.query.filter_by(subdomain=subdomain).first():
        errors.append(f"'{subdomain}' is already taken. Please choose another identifier.")
    if not email or "@" not in email:
        errors.append("A valid admin email is required.")
    elif School.query.filter_by(email=email).first():
        errors.append("An account with this email already exists.")
    if len(password) < 8:
        errors.append("Password must be at least 8 characters.")
    elif password != confirm_pw:
        errors.append("Passwords do not match.")

    if errors:
        return jsonify({"error": " ".join(errors), "errors": errors}), 400

    school = School(
        name=school_name,
        subdomain=subdomain,
        email=email,
        phone=phone or None,
        plan="free",
        trial_ends_at=utc_now() + datetime.timedelta(days=14),
    )
    db.session.add(school)
    db.session.flush()

    admin_user = User(
        school_id=school.id,
        username="admin",
        email=email,
        password_hash=generate_password_hash(password),
        role="admin",
        is_verified=True,
        last_login_at=utc_now(),
    )
    db.session.add(admin_user)
    db.session.flush()
    record_activity(
        "onboarding",
        "school_registered",
        f"School '{school.name}' ({school.subdomain}) registered with administrator '{admin_user.username}'.",
        school_id=school.id,
        actor_user=admin_user,
        target_type="school",
        target_id=school.id,
        commit=False,
    )
    db.session.commit()

    session["school_id"] = school.id
    session["selected_school_subdomain"] = school.subdomain
    login_user(admin_user)

    return jsonify({
        "message": f"Welcome! '{school.name}' is registered with a 14-day free trial.",
        "user": _serialize_user(admin_user),
        "school": _serialize_school(school),
    }), 201


# ══════════════════════════════════════════════════════════════════
#  SCHOOL ADMIN PORTAL
# ══════════════════════════════════════════════════════════════════

@api.route("/admin/overview", methods=["GET"])
@login_required
def api_admin_overview():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()

    classes = SchoolClass.query.filter_by(school_id=school_id).order_by(SchoolClass.name.asc()).all()
    subjects = Subject.query.filter_by(school_id=school_id).order_by(Subject.name.asc()).all()
    terms = Term.query.filter_by(school_id=school_id).order_by(Term.start_date.desc()).all()
    exams = Exam.query.filter_by(school_id=school_id).all()
    teachers = Teacher.query.filter_by(school_id=school_id).all()
    students = Student.query.filter_by(school_id=school_id).all()
    fees = (
        FeeStructure.query.filter(
            FeeStructure.school_id == school_id,
            db.or_(FeeStructure.is_active.is_(True), FeeStructure.is_active.is_(None)),
        )
        .order_by(FeeStructure.term_id.asc(), FeeStructure.class_id.asc(), FeeStructure.id.asc())
        .all()
    )
    payments = (
        Payment.query.filter_by(school_id=school_id)
        .order_by(Payment.payment_date.desc())
        .limit(25)
        .all()
    )
    announcements = (
        Announcement.query.filter_by(school_id=school_id)
        .order_by(Announcement.created_at.desc())
        .limit(20)
        .all()
    )
    timetables = Timetable.query.filter_by(school_id=school_id).all()

    total_collected = (
        db.session.query(func.coalesce(func.sum(Payment.amount_paid), 0.0))
        .filter(Payment.school_id == school_id, Payment.status == "completed")
        .scalar()
        or 0.0
    )

    subject_stats = []
    for subj in subjects:
        res_list = Result.query.filter_by(school_id=school_id, subject_id=subj.id).all()
        avg = round(sum(r.marks for r in res_list) / len(res_list), 1) if res_list else 0.0
        subject_stats.append({
            "id": subj.id,
            "name": subj.name,
            "code": subj.code,
            "description": subj.description or "",
            "is_active": subj.is_active if subj.is_active is not None else True,
            "average": avg,
            "count": len(res_list),
        })

    all_results = Result.query.filter_by(school_id=school_id).all()
    pass_count = sum(1 for r in all_results if r.marks >= 50)
    fail_count = sum(1 for r in all_results if r.marks < 50)
    pending_results_count = sum(1 for r in all_results if getattr(r, "status", None) == "submitted")

    attendance_all = Attendance.query.filter_by(school_id=school_id).all()
    present_count = sum(1 for a in attendance_all if a.status in ("Present", "Late"))
    absent_count = sum(1 for a in attendance_all if a.status in ("Absent", "Sick", "Excused"))

    # Today's attendance analytics & absent students list
    today_date = datetime.date.today()
    today_attendance = Attendance.query.filter_by(school_id=school_id, date=today_date).all()
    today_present = sum(1 for a in today_attendance if a.status in ("Present", "Late"))
    today_absent = sum(1 for a in today_attendance if a.status in ("Absent", "Sick", "Excused"))
    today_marked = len(today_attendance)
    today_rate = round((today_present / today_marked) * 100, 1) if today_marked > 0 else 0.0

    active_term = terms[0] if terms else None
    class_map = {c.id: c.name for c in classes}
    term_map = {t.id: t.name for t in terms}
    subj_map = {s.id: s.name for s in subjects}
    teacher_map = {t.id: f"{t.first_name} {t.last_name}" for t in teachers}
    student_map = {s.id: f"{s.first_name} {s.last_name} ({s.admission_no})" for s in students}
    parent_map = {p.id: p.phone for p in Parent.query.filter_by(school_id=school_id).all()}
    student_lookup = {s.id: s for s in students}

    absent_today_students = []
    for a in today_attendance:
        if a.status in ("Absent", "Sick", "Excused"):
            s_obj = student_lookup.get(a.student_id)
            if s_obj:
                absent_today_students.append({
                    "id": s_obj.id,
                    "admission_no": s_obj.admission_no,
                    "name": f"{s_obj.first_name} {s_obj.last_name}",
                    "class_name": class_map.get(s_obj.class_id, "—"),
                    "status": a.status,
                    "remarks": getattr(a, "remarks", "") or "",
                    "guardian_phone": parent_map.get(s_obj.parent_id, "No contact on file"),
                })

    # Outstanding fee balances for current active term
    total_outstanding_zmw = 0.0
    if active_term:
        for s in students:
            bal = calculate_balance(s.id, active_term.id, school_id)
            if bal > 0:
                total_outstanding_zmw += bal
    total_outstanding_zmw = round(total_outstanding_zmw, 2)

    current_school_rec = db.session.get(School, school_id)
    school_scale = resolve_grading_scale(school=current_school_rec)
    school_profile = {
        "id": current_school_rec.id,
        "name": current_school_rec.name,
        "subdomain": current_school_rec.subdomain,
        "email": current_school_rec.email,
        "phone": current_school_rec.phone or "",
        "address": current_school_rec.address or "",
        "logo_url": sanitize_school_logo_url_for_display(current_school_rec.logo_url),
        "currency": getattr(current_school_rec, "currency", "ZMW") or "ZMW",
        "grading_scale": school_scale,
        "unpinned_exam_count": sum(1 for ex in exams if not normalize_grading_scale(getattr(ex, "grading_scale", None), allow_none=True)),
        "plan": current_school_rec.plan,
    }

    teacher_assigned_classes_map = _build_teacher_assigned_classes_map(school_id, classes=classes)
    parent_links_map = _build_parent_linked_students_map(school_id, class_map=class_map)

    return jsonify({
        "metrics": {
            "total_students": len(students),
            "total_teachers": len(teachers),
            "total_parents": Parent.query.filter_by(school_id=school_id).count(),
            "total_classes": len(classes),
            "total_subjects": len(subjects),
            "total_collected_zmw": round(float(total_collected), 2),
            "total_outstanding_zmw": total_outstanding_zmw,
            "pass_count": pass_count,
            "fail_count": fail_count,
            "present_count": present_count,
            "absent_count": absent_count,
            "today_present": today_present,
            "today_absent": today_absent,
            "today_marked": today_marked,
            "today_rate": today_rate,
            "pending_results_count": pending_results_count,
        },
        "absent_today": absent_today_students,
        "school": school_profile,
        "classes": [
            {
                "id": c.id,
                "name": c.name,
                "capacity": c.capacity,
                "grade_level": c.grade_level or "",
                "academic_year": c.academic_year or "",
                "grading_scale": normalize_grading_scale(getattr(c, "grading_scale", None), allow_none=True),
                "effective_grading_scale": resolve_grading_scale(school_class=c, school=current_school_rec),
                "class_teacher_id": c.class_teacher_id,
                "class_teacher_name": teacher_map.get(c.class_teacher_id, "—"),
                "is_active": c.is_active if c.is_active is not None else True,
                "student_count": sum(1 for s in students if s.class_id == c.id),
            }
            for c in classes
        ],
        "subjects": subject_stats,
        "terms": [
            {
                "id": t.id,
                "name": t.name,
                "start_date": t.start_date.isoformat() if t.start_date else None,
                "end_date": t.end_date.isoformat() if t.end_date else None,
                "is_active": t.is_active if t.is_active is not None else True,
            }
            for t in terms
        ],
        "exams": [
            {
                "id": e.id,
                "name": e.name,
                "term_id": e.term_id,
                "term_name": term_map.get(e.term_id, "—"),
                "class_id": e.class_id,
                "class_name": class_map.get(e.class_id, "All / Unspecified"),
                "subject_id": e.subject_id,
                "subject_name": subj_map.get(e.subject_id, "General"),
                "date": e.date.isoformat() if e.date else (e.start_date.isoformat() if e.start_date else None),
                "start_date": e.start_date.isoformat() if e.start_date else (e.date.isoformat() if e.date else None),
                "end_date": e.end_date.isoformat() if e.end_date else (e.start_date.isoformat() if e.start_date else (e.date.isoformat() if e.date else None)),
                "start_time": e.start_time or "",
                "end_time": e.end_time or "",
                "venue": e.venue or "",
                "exam_type": e.exam_type or "Main",
                "grading_scale": normalize_grading_scale(getattr(e, "grading_scale", None), allow_none=True),
                "grading_scale_pinned": bool(normalize_grading_scale(getattr(e, "grading_scale", None), allow_none=True)),
                "effective_grading_scale": resolve_grading_scale(exam=e, school_class=e.school_class, school=current_school_rec),
                "status": e.status or "scheduled",
            }
            for e in exams
        ],
        "students": [
            {
                "id": s.id,
                "admission_no": s.admission_no,
                "first_name": s.first_name,
                "middle_name": s.middle_name or "",
                "last_name": s.last_name,
                "full_name": s.full_name,
                "dob": s.dob.isoformat() if s.dob else "",
                "gender": s.gender or "",
                "phone": s.phone or "",
                "email": _record_user_email(s),
                "street_address": s.street_address or "",
                "city": s.city or "",
                "country": s.country or "",
                "address": s.address or "",
                "date_of_entry": s.date_of_entry.isoformat() if s.date_of_entry else "",
                "status": s.status or "active",
                "class_id": s.class_id,
                "class_name": class_map.get(s.class_id, "Unassigned"),
                "parent_id": s.parent_id,
                "parent_phone": parent_map.get(s.parent_id, "") or "",
                "guardians": _serialize_student_guardians(s, school_id),
                "avatar_url": _avatar_url_for("student", s.id, _record_avatar_path(s)),
                "has_avatar": bool(_record_avatar_path(s)),
                "balance": calculate_balance(s.id, active_term.id, school_id) if active_term else 0.0,
            }
            for s in students
        ],
        "teachers": [
            {
                "id": t.id,
                "staff_no": t.staff_no,
                "first_name": t.first_name,
                "middle_name": t.middle_name or "",
                "last_name": t.last_name,
                "full_name": t.full_name,
                "dob": t.dob.isoformat() if t.dob else "",
                "gender": t.gender or "",
                "email": t.email or "",
                "phone": t.phone or "",
                "street_address": t.street_address or "",
                "city": t.city or "",
                "country": t.country or "",
                "date_of_entry": (t.date_of_entry or t.hire_date).isoformat() if (t.date_of_entry or t.hire_date) else "",
                "hire_date": t.hire_date.isoformat() if t.hire_date else "",
                "subject_specialization": t.subject_specialization or "General",
                "assigned_classes": teacher_assigned_classes_map.get(t.id, []),
                "avatar_url": _avatar_url_for("teacher", t.id, _record_avatar_path(t)),
                "has_avatar": bool(_record_avatar_path(t)),
                "is_active": t.is_active if t.is_active is not None else True,
            }
            for t in teachers
        ],
        "fees": [
            {
                "id": f.id,
                "class_id": f.class_id,
                "class_name": class_map.get(f.class_id, "—"),
                "term_id": f.term_id,
                "term_name": term_map.get(f.term_id, "—"),
                "amount": round(float(f.amount or 0.0), 2),
                "name": getattr(f, "name", None) or f"{normalize_fee_category(getattr(f, 'category', None))} Fee",
                "category": normalize_fee_category(getattr(f, "category", None)),
                "description": getattr(f, "description", None) or "",
                "due_date": f.due_date.isoformat() if getattr(f, "due_date", None) else None,
                "is_active": True if getattr(f, "is_active", None) is None else bool(f.is_active),
            }
            for f in fees
        ],
        "supported_fee_categories": list(STANDARD_FEE_CATEGORIES),
        "payments": [
            {
                "id": p.id,
                "student_id": p.student_id,
                "student_name": student_map.get(p.student_id, "—"),
                "term_id": p.term_id,
                "term_name": term_map.get(p.term_id, "—"),
                "amount_paid": p.amount_paid,
                "currency": p.currency or "ZMW",
                "reference": p.reference,
                "lipila_reference_id": p.lipila_reference_id,
                "payment_method": p.payment_method or "manual",
                "status": p.status or "completed",
                "payment_date": p.payment_date.isoformat() if p.payment_date else None,
            }
            for p in payments
        ],
        "announcements": [
            {
                "id": a.id,
                "title": a.title,
                "message": a.message,
                "class_id": a.class_id,
                "class_name": class_map.get(a.class_id, "All Classes") if a.class_id else "All Classes",
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in announcements
        ],
        "timetable": [
            {
                "id": tt.id,
                "class_id": tt.class_id,
                "class_name": class_map.get(tt.class_id, "—"),
                "subject_id": tt.subject_id,
                "subject_name": subj_map.get(tt.subject_id, "—"),
                "teacher_id": tt.teacher_id,
                "teacher_name": teacher_map.get(tt.teacher_id, "—"),
                "term_id": tt.term_id,
                "term_name": term_map.get(tt.term_id, "—"),
                "day": tt.day,
                "start_time": tt.start_time,
                "end_time": tt.end_time,
                "room": tt.room or "",
                "is_active": tt.is_active if tt.is_active is not None else True,
            }
            for tt in timetables
        ],
        "parents": [
            {
                "id": p.id,
                "first_name": p.first_name,
                "middle_name": p.middle_name or "",
                "last_name": p.last_name,
                "full_name": p.full_name,
                "dob": p.dob.isoformat() if p.dob else "",
                "gender": p.gender or "",
                "phone": p.phone or "",
                "email": p.email or "",
                "street_address": p.street_address or "",
                "city": p.city or "",
                "country": p.country or "",
                "address": p.address or "",
                "date_of_entry": p.date_of_entry.isoformat() if p.date_of_entry else "",
                "avatar_url": _avatar_url_for("parent", p.id, p.avatar_path or (p.user.avatar_path if p.user else None)),
                "has_avatar": bool(p.avatar_path or (p.user.avatar_path if p.user else None)),
                "user_id": p.user_id,
                "username": p.user.username if p.user else "",
                "linked_students": [
                    {
                        "id": stu.id,
                        "name": stu.full_name,
                        "full_name": stu.full_name,
                        "first_name": stu.first_name,
                        "last_name": stu.last_name,
                        "admission_no": stu.admission_no,
                        "class_name": class_map.get(stu.class_id, "—"),
                        "relationship_type": rel_type,
                    }
                    for stu, rel_type in parent_links_map.get(p.id, [])
                ],
            }
            for p in Parent.query.options(joinedload(Parent.user)).filter_by(school_id=school_id).all()
        ],
    })


def _validate_and_prepare_inline_parent(new_parent_data: dict, school_id: int) -> dict:
    """Validate an inline `new_parent` payload and guard against duplicate parent accounts in `school_id`."""
    if not isinstance(new_parent_data, dict):
        raise ValueError("Invalid new_parent payload.")

    np_first = (new_parent_data.get("first_name") or "").strip()
    np_last = (new_parent_data.get("last_name") or "").strip()
    if not np_first or not np_last:
        raise ValueError("Parent/guardian first name and last name are required when registering a new parent.")

    np_personal = _extract_personal_fields(new_parent_data)

    np_raw_phone = (new_parent_data.get("phone") or "").strip()
    np_phone = None
    if np_raw_phone:
        np_phone = validate_and_normalize_phone(np_raw_phone, required=False) or None

    np_email_raw = (new_parent_data.get("email") or "").strip()
    np_email = np_email_raw.lower() if np_email_raw else None
    if np_email and "@" not in np_email:
        raise ValueError("Please enter a valid email address for the parent/guardian.")

    if np_phone and Parent.query.filter_by(school_id=school_id, phone=np_phone).first():
        raise ValueError(
            "A parent/guardian with this phone number already exists in your school. Please select the existing parent."
        )
    if np_email and Parent.query.filter(Parent.school_id == school_id, func.lower(Parent.email) == np_email).first():
        raise ValueError(
            "A parent/guardian with this email address already exists in your school. Please select the existing parent."
        )

    np_username = (new_parent_data.get("username") or "").strip()
    if np_username:
        if User.query.filter_by(school_id=school_id, username=np_username).first():
            raise ValueError(f"Parent username '{np_username}' is already taken in this school.")
    else:
        base_username = re.sub(r"[^a-z0-9_.\-]", "", (np_phone or f"{np_first.lower()}{np_last.lower()}")) or "parent"
        np_username = base_username
        suffix = 1
        while User.query.filter_by(school_id=school_id, username=np_username).first():
            np_username = f"{base_username}{suffix}"
            suffix += 1

    np_password = (new_parent_data.get("password") or "parent123").strip() or "parent123"
    if len(np_password) < 6:
        raise ValueError("Parent password must be at least 6 characters.")

    np_rel = (new_parent_data.get("relationship_type") or "").strip()[:50] or None
    np_address = _compose_legacy_address(
        np_personal["street_address"],
        np_personal["city"],
        np_personal["country"],
        new_parent_data.get("address"),
    )

    return {
        "first_name": np_first,
        "last_name": np_last,
        "phone": np_phone,
        "email": np_email,
        "username": np_username,
        "password": np_password,
        "relationship_type": np_rel,
        "address": np_address,
        "personal": np_personal,
    }


def _create_inline_parent_records(prepared: dict, school_id: int) -> Parent:
    p_personal = prepared["personal"]
    p_user = User(
        school_id=school_id,
        username=prepared["username"],
        role="parent",
        email=prepared["email"],
        first_name=prepared["first_name"],
        middle_name=p_personal["middle_name"],
        last_name=prepared["last_name"],
        phone=prepared["phone"],
        dob=p_personal["dob"],
        gender=p_personal["gender"],
        street_address=p_personal["street_address"],
        city=p_personal["city"],
        country=p_personal["country"],
        date_of_entry=p_personal["date_of_entry"],
        is_verified=True,
    )
    p_user.set_password(prepared["password"])
    db.session.add(p_user)
    db.session.flush()

    parent_rec = Parent(
        school_id=school_id,
        user_id=p_user.id,
        first_name=prepared["first_name"],
        middle_name=p_personal["middle_name"],
        last_name=prepared["last_name"],
        dob=p_personal["dob"],
        gender=p_personal["gender"],
        phone=prepared["phone"],
        email=prepared["email"],
        street_address=p_personal["street_address"],
        city=p_personal["city"],
        country=p_personal["country"],
        address=prepared["address"],
        date_of_entry=p_personal["date_of_entry"],
    )
    db.session.add(parent_rec)
    db.session.flush()
    return parent_rec


def _resolve_school_parents_list(raw_parent_ids, school_id: int) -> tuple[list[Parent] | None, tuple | None]:
    """Resolve and tenant-verify a list of existing Parent IDs. Returns (parents_list, error_response)."""
    if raw_parent_ids is None:
        return None, None
    if isinstance(raw_parent_ids, (int, str)):
        raw_list = [raw_parent_ids] if str(raw_parent_ids).strip() else []
    elif isinstance(raw_parent_ids, (list, tuple)):
        raw_list = list(raw_parent_ids)
    else:
        return None, (jsonify({"error": "parent_ids must be a list of parent IDs."}), 400)

    resolved: list[Parent] = []
    seen = set()
    for raw_pid in raw_list:
        if raw_pid in (None, ""):
            continue
        try:
            pid = int(raw_pid)
        except (ValueError, TypeError):
            return None, (jsonify({"error": "Invalid parent/guardian ID provided."}), 400)
        if pid in seen:
            continue
        seen.add(pid)
        p_obj = db.session.get(Parent, pid)
        if not p_obj:
            return None, (jsonify({"error": f"Selected parent/guardian (ID {pid}) was not found."}), 404)
        if p_obj.school_id != school_id:
            return None, (jsonify({"error": "Selected parent/guardian does not belong to your school."}), 403)
        resolved.append(p_obj)
    return resolved, None


@api.route("/admin/students", methods=["POST"])
@login_required
def api_admin_create_student():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    if not check_plan_limit("students"):
        return jsonify({"error": "Your school has reached its plan's student limit. Please upgrade your plan."}), 403

    data = request.get_json(silent=True) or request.form
    first_name = (data.get("first_name") or "").strip()
    last_name = (data.get("last_name") or "").strip()
    admission_no = (data.get("admission_no") or "").strip()
    gender = (data.get("gender") or "").strip()
    class_id = data.get("class_id")
    raw_phone = data.get("phone")
    email_raw = (data.get("email") or "").strip()
    email = email_raw.lower() if email_raw else None
    parent_username = (data.get("parent_username") or "").strip()
    raw_parent_phone = data.get("parent_phone")
    default_rel_type = (data.get("relationship_type") or "").strip()[:50] or None

    if not all([first_name, last_name, admission_no, gender, class_id]):
        return jsonify({"error": "First name, last name, admission number, gender, and class are required."}), 400

    if email and "@" not in email:
        return jsonify({"error": "Please enter a valid student email address."}), 400

    try:
        personal = _extract_personal_fields(data, max_gender_len=10)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    phone = None
    if raw_phone:
        try:
            phone = validate_and_normalize_phone(raw_phone, required=False)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    parent_phone = None
    if raw_parent_phone:
        try:
            parent_phone = validate_and_normalize_phone(raw_parent_phone, required=False)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    try:
        class_id = int(class_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid class selected."}), 400

    if not SchoolClass.query.filter_by(id=class_id, school_id=school_id).first():
        return jsonify({"error": "Selected class does not belong to your school."}), 403

    if Student.query.filter_by(school_id=school_id, admission_no=admission_no).first():
        return jsonify({"error": "Admission number already exists in your school."}), 400

    if User.query.filter_by(school_id=school_id, username=admission_no).first():
        return jsonify({"error": f"Username/admission number '{admission_no}' is already in use in your school."}), 400

    raw_parent_ids = data.get("parent_ids")
    if raw_parent_ids is None and data.get("parent_id") not in (None, ""):
        raw_parent_ids = [data.get("parent_id")]
    existing_parents, parent_err = _resolve_school_parents_list(raw_parent_ids, school_id)
    if parent_err:
        return parent_err

    new_parent_payload = data.get("new_parent")
    prepared_new_parent = None
    if new_parent_payload:
        try:
            prepared_new_parent = _validate_and_prepare_inline_parent(new_parent_payload, school_id)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    composed_address = _compose_legacy_address(
        personal["street_address"],
        personal["city"],
        personal["country"],
        data.get("address"),
    )

    student = Student(
        school_id=school_id,
        first_name=first_name,
        middle_name=personal["middle_name"],
        last_name=last_name,
        admission_no=admission_no,
        dob=personal["dob"],
        gender=personal["gender"] or gender,
        phone=phone or None,
        street_address=personal["street_address"],
        city=personal["city"],
        country=personal["country"],
        address=composed_address,
        date_of_entry=personal["date_of_entry"],
        status="active",
        class_id=class_id,
    )
    db.session.add(student)
    db.session.flush()

    user = User(
        school_id=school_id,
        username=admission_no,
        email=email,
        first_name=first_name,
        middle_name=personal["middle_name"],
        last_name=last_name,
        phone=phone or None,
        dob=personal["dob"],
        gender=personal["gender"] or gender,
        street_address=personal["street_address"],
        city=personal["city"],
        country=personal["country"],
        date_of_entry=personal["date_of_entry"],
        role="student",
        student_id=student.id,
        password_hash=generate_password_hash("student123"),
        is_verified=True,
    )
    db.session.add(user)
    db.session.flush()
    student.user_id = user.id

    linked_parent_ids: list[int] = []
    rel_map = data.get("guardian_relationships") if isinstance(data.get("guardian_relationships"), dict) else {}

    if existing_parents:
        for p_obj in existing_parents:
            if p_obj.id in linked_parent_ids:
                continue
            rel_val = (rel_map.get(str(p_obj.id)) or default_rel_type or "").strip()[:50] or None
            db.session.add(
                ParentStudent(
                    school_id=school_id,
                    parent_id=p_obj.id,
                    student_id=student.id,
                    relationship_type=rel_val,
                )
            )
            linked_parent_ids.append(p_obj.id)

    created_parent_info = None
    if prepared_new_parent:
        new_p = _create_inline_parent_records(prepared_new_parent, school_id)
        if new_p.id not in linked_parent_ids:
            db.session.add(
                ParentStudent(
                    school_id=school_id,
                    parent_id=new_p.id,
                    student_id=student.id,
                    relationship_type=prepared_new_parent["relationship_type"] or default_rel_type,
                )
            )
            linked_parent_ids.append(new_p.id)
        created_parent_info = {
            "parent_id": new_p.id,
            "username": prepared_new_parent["username"],
            "full_name": new_p.full_name,
        }

    if linked_parent_ids:
        student.parent_id = linked_parent_ids[0]
    elif parent_username:
        parent_user = User.query.filter_by(
            school_id=school_id, username=parent_username, role="parent"
        ).first()
        if not parent_user:
            parent_user = User(
                school_id=school_id,
                username=parent_username,
                role="parent",
                password_hash=generate_password_hash("parent123"),
                is_verified=True,
            )
            db.session.add(parent_user)
            db.session.flush()

        parent_rec = Parent.query.filter_by(
            school_id=school_id, user_id=parent_user.id
        ).first()
        if not parent_rec:
            parent_rec = Parent(
                school_id=school_id,
                user_id=parent_user.id,
                first_name=f"Parent of {first_name}",
                last_name=last_name,
                phone=parent_phone or None,
            )
            db.session.add(parent_rec)
            db.session.flush()
        elif parent_phone:
            parent_rec.phone = parent_phone

        student.parent_id = parent_rec.id
        db.session.add(
            ParentStudent(
                school_id=school_id,
                parent_id=parent_rec.id,
                student_id=student.id,
                relationship_type=default_rel_type,
            )
        )
        linked_parent_ids.append(parent_rec.id)

    record_activity(
        "student",
        "student_created",
        f"Student account created ({admission_no}) in class ID {class_id}.",
        school_id=school_id,
        target_type="student",
        target_id=admission_no,
        commit=False,
    )
    db.session.commit()
    resp_payload = {
        "message": f"Student {student.full_name} ({admission_no}) registered! Default password: student123",
        "student_id": student.id,
        "parent_ids": linked_parent_ids,
    }
    if created_parent_info:
        resp_payload["created_parent"] = created_parent_info
    return jsonify(resp_payload), 201


@api.route("/admin/students/<int:student_id>", methods=["PUT"])
@login_required
def api_admin_update_student(student_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    student = Student.query.filter_by(id=student_id, school_id=school_id).first_or_404()

    data = request.get_json(silent=True) or request.form
    first_name = (data.get("first_name") or student.first_name).strip()
    last_name = (data.get("last_name") or student.last_name).strip()
    admission_no = (data.get("admission_no") or student.admission_no).strip()
    gender = (data.get("gender") or student.gender or "").strip()
    status = (data.get("status") or student.status or "active").strip().lower()
    class_id_val = data.get("class_id")
    default_rel_type = (data.get("relationship_type") or "").strip()[:50] or None

    try:
        personal = _extract_personal_fields(data, existing=student, max_gender_len=10)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    email_Provided = "email" in data
    email_val = None
    if email_Provided:
        raw_em = (data.get("email") or "").strip()
        email_val = raw_em.lower() if raw_em else None
        if email_val and "@" not in email_val:
            return jsonify({"error": "Please enter a valid student email address."}), 400

    raw_phone = data.get("phone")
    phone = student.phone
    if raw_phone is not None:
        try:
            phone = validate_and_normalize_phone(raw_phone, required=False)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    raw_parent_phone = data.get("parent_phone")
    parent_phone = None
    if raw_parent_phone is not None:
        try:
            parent_phone = validate_and_normalize_phone(raw_parent_phone, required=False)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    if not all([first_name, last_name, admission_no]):
        return jsonify({"error": "First name, last name, and admission number are required."}), 400

    # Check admission number uniqueness if changed
    if admission_no != student.admission_no:
        existing = Student.query.filter(
            Student.school_id == school_id,
            Student.admission_no == admission_no,
            Student.id != student.id,
        ).first()
        if existing:
            return jsonify({"error": f"Admission number '{admission_no}' is already used by another student."}), 400

    # Pre-validate guardian updates if provided
    has_parent_ids_update = "parent_ids" in data
    resolved_parents = None
    if has_parent_ids_update:
        resolved_parents, p_err = _resolve_school_parents_list(data.get("parent_ids"), school_id)
        if p_err:
            return p_err

    prepared_new_parent = None
    if data.get("new_parent"):
        try:
            prepared_new_parent = _validate_and_prepare_inline_parent(data.get("new_parent"), school_id)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    # Handle class change / transfer
    old_class_name = student.school_class.name if student.school_class else "Unassigned"
    if class_id_val is not None:
        try:
            new_class_id = int(class_id_val)
            target_class = SchoolClass.query.filter_by(id=new_class_id, school_id=school_id).first()
            if not target_class:
                return jsonify({"error": "Selected class does not exist in your school."}), 400
            if student.class_id != new_class_id:
                record_activity(
                    "student",
                    "student_transferred",
                    f"Student {student.admission_no} ({first_name} {last_name}) transferred from {old_class_name} to {target_class.name}.",
                    school_id=school_id,
                    target_type="student",
                    target_id=student.admission_no,
                    commit=False,
                )
                student.class_id = new_class_id
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid class selected."}), 400

    student.first_name = first_name
    student.middle_name = personal["middle_name"]
    student.last_name = last_name
    student.admission_no = admission_no
    student.dob = personal["dob"]
    student.gender = personal["gender"] or gender or student.gender
    student.phone = phone or None
    student.street_address = personal["street_address"]
    student.city = personal["city"]
    student.country = personal["country"]
    student.address = _compose_legacy_address(
        personal["street_address"],
        personal["city"],
        personal["country"],
        data.get("address") if "address" in data else student.address,
    )
    student.date_of_entry = personal["date_of_entry"]
    student.status = status

    # Synchronize multi-guardian links if requested
    if has_parent_ids_update or prepared_new_parent:
        existing_links = ParentStudent.query.filter_by(school_id=school_id, student_id=student.id).all()
        existing_by_pid = {lk.parent_id: lk for lk in existing_links}
        rel_map = data.get("guardian_relationships") if isinstance(data.get("guardian_relationships"), dict) else {}

        desired_pids: list[int] = (
            [p.id for p in (resolved_parents or [])]
            if has_parent_ids_update
            else list(existing_by_pid.keys())
        )

        if prepared_new_parent:
            new_p = _create_inline_parent_records(prepared_new_parent, school_id)
            if new_p.id not in desired_pids:
                desired_pids.append(new_p.id)
            if prepared_new_parent["relationship_type"]:
                rel_map[str(new_p.id)] = prepared_new_parent["relationship_type"]

        for pid, lk in list(existing_by_pid.items()):
            if pid not in desired_pids:
                db.session.delete(lk)
            elif str(pid) in rel_map:
                lk.relationship_type = (rel_map[str(pid)] or "").strip()[:50] or lk.relationship_type

        for pid in desired_pids:
            if pid not in existing_by_pid:
                rel_val = (rel_map.get(str(pid)) or default_rel_type or "").strip()[:50] or None
                db.session.add(
                    ParentStudent(
                        school_id=school_id,
                        parent_id=pid,
                        student_id=student.id,
                        relationship_type=rel_val,
                    )
                )

        student.parent_id = desired_pids[0] if desired_pids else None

    # Update parent phone if provided (legacy payload support)
    if parent_phone is not None and student.parent_id:
        parent = Parent.query.filter_by(id=student.parent_id, school_id=school_id).first()
        if parent:
            parent.phone = parent_phone or None

    # Mirror personal info & admission_no onto linked User
    if student.user_id:
        user = db.session.get(User, student.user_id)
        if user:
            if user.username != admission_no:
                user.username = admission_no
            if email_Provided:
                user.email = email_val
            user.first_name = student.first_name
            user.middle_name = student.middle_name
            user.last_name = student.last_name
            user.phone = student.phone
            user.dob = student.dob
            user.gender = student.gender
            user.street_address = student.street_address
            user.city = student.city
            user.country = student.country
            user.date_of_entry = student.date_of_entry

    record_activity(
        "student",
        "student_updated",
        f"Student record updated for {admission_no} ({student.full_name}).",
        school_id=school_id,
        target_type="student",
        target_id=admission_no,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Student '{student.full_name}' updated successfully."})


@api.route("/admin/students/<int:student_id>/status", methods=["POST"])
@login_required
def api_admin_set_student_status(student_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    student = Student.query.filter_by(id=student_id, school_id=school_id).first_or_404()

    data = request.get_json(silent=True) or request.form
    new_status = (data.get("status") or "").strip().lower()
    allowed = ["active", "transferred", "graduated", "archived"]
    if new_status not in allowed:
        return jsonify({"error": f"Invalid status. Must be one of: {', '.join(allowed)}."}), 400

    old_status = student.status or "active"
    student.status = new_status
    record_activity(
        "student",
        "student_status_changed",
        f"Student {student.admission_no} status changed from {old_status} to {new_status}.",
        school_id=school_id,
        target_type="student",
        target_id=student.admission_no,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Student {student.admission_no} status updated to '{new_status}'."})


@api.route("/admin/students/<int:student_id>", methods=["DELETE"])
@login_required
def api_admin_delete_student(student_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    student = Student.query.filter_by(id=student_id, school_id=school_id).first_or_404()

    # Block deletion if dependent records exist
    pay_count = Payment.query.filter_by(school_id=school_id, student_id=student.id).count()
    res_count = Result.query.filter_by(school_id=school_id, student_id=student.id).count()
    att_count = Attendance.query.filter_by(school_id=school_id, student_id=student.id).count()

    if pay_count > 0 or res_count > 0 or att_count > 0:
        return jsonify({
            "error": (
                f"Cannot delete student with historical records ({pay_count} payment(s), "
                f"{res_count} exam mark(s), {att_count} attendance day(s)). "
                f"Please update their status to 'Archived' or 'Transferred' instead to preserve audit logs."
            )
        }), 400

    # Delete ParentStudent links
    ParentStudent.query.filter_by(school_id=school_id, student_id=student.id).delete()

    # Delete User account
    if student.user_id:
        User.query.filter_by(id=student.user_id, school_id=school_id).delete()

    adm = student.admission_no
    name = f"{student.first_name} {student.last_name}"
    db.session.delete(student)
    record_activity(
        "student",
        "student_deleted",
        f"Student record deleted ({adm}, {name}).",
        school_id=school_id,
        target_type="student",
        target_id=adm,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Student record for {name} ({adm}) deleted successfully."})


@api.route("/admin/teachers", methods=["POST"])
@login_required
def api_admin_create_teacher():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    if not check_plan_limit("teachers"):
        return jsonify({"error": "Your school has reached its plan's teacher limit. Please upgrade your plan."}), 403

    data = request.get_json(silent=True) or request.form
    first_name = (data.get("first_name") or "").strip()
    last_name = (data.get("last_name") or "").strip()
    raw_phone = (data.get("phone") or "").strip()
    specialization = (data.get("subject_specialization") or data.get("specialization") or "").strip()
    email_raw = (data.get("email") or "").strip()
    email = email_raw.lower() if email_raw else ""

    if not all([first_name, last_name, raw_phone]):
        return jsonify({"error": "First name, last name, and phone number are required."}), 400

    if email and "@" not in email:
        return jsonify({"error": "Please enter a valid teacher email address."}), 400

    try:
        personal = _extract_personal_fields(data)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    try:
        phone = validate_and_normalize_phone(raw_phone, required=True)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    if Teacher.query.filter_by(school_id=school_id, phone=phone).first():
        return jsonify({"error": "A teacher with this phone number already exists in your school."}), 400

    if email and Teacher.query.filter(Teacher.school_id == school_id, func.lower(Teacher.email) == email).first():
        return jsonify({"error": "A teacher with this email address already exists in your school."}), 400

    staff_no = "ST" + str(random.randint(1000, 9999))
    while Teacher.query.filter_by(school_id=school_id, staff_no=staff_no).first():
        staff_no = "ST" + str(random.randint(1000, 9999))

    user = User(
        school_id=school_id,
        username=staff_no,
        email=email or None,
        first_name=first_name,
        middle_name=personal["middle_name"],
        last_name=last_name,
        phone=phone,
        dob=personal["dob"],
        gender=personal["gender"],
        street_address=personal["street_address"],
        city=personal["city"],
        country=personal["country"],
        date_of_entry=personal["date_of_entry"],
        role="teacher",
        password_hash=generate_password_hash("teacher123"),
        is_verified=True,
    )
    db.session.add(user)
    db.session.flush()

    teacher = Teacher(
        school_id=school_id,
        user_id=user.id,
        first_name=first_name,
        middle_name=personal["middle_name"],
        last_name=last_name,
        dob=personal["dob"],
        gender=personal["gender"],
        phone=phone,
        email=email or None,
        street_address=personal["street_address"],
        city=personal["city"],
        country=personal["country"],
        date_of_entry=personal["date_of_entry"],
        hire_date=personal["date_of_entry"] or datetime.date.today(),
        subject_specialization=specialization or None,
        staff_no=staff_no,
        is_active=True,
    )
    db.session.add(teacher)
    record_activity(
        "staff",
        "teacher_created",
        f"Teacher staff account created ({staff_no}, {specialization or 'General'}).",
        school_id=school_id,
        target_type="teacher",
        target_id=staff_no,
        commit=False,
    )
    db.session.commit()

    return jsonify({
        "message": f"Teacher registered! Staff Username: {staff_no} (Default password: teacher123)",
        "staff_no": staff_no,
        "id": teacher.id,
    }), 201


@api.route("/admin/teachers/<int:teacher_id>", methods=["PUT"])
@login_required
def api_admin_update_teacher(teacher_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    teacher = Teacher.query.filter_by(id=teacher_id, school_id=school_id).first_or_404()

    data = request.get_json(silent=True) or request.form
    first_name = (data.get("first_name") or teacher.first_name).strip()
    last_name = (data.get("last_name") or teacher.last_name).strip()
    specialization = (
        data.get("subject_specialization")
        if "subject_specialization" in data
        else (data.get("specialization") if "specialization" in data else (teacher.subject_specialization or ""))
    )
    specialization = (specialization or "").strip()

    if "email" in data:
        email_raw = (data.get("email") or "").strip()
        email = email_raw.lower() if email_raw else ""
    else:
        email = (teacher.email or "").strip().lower()

    if email and "@" not in email:
        return jsonify({"error": "Please enter a valid teacher email address."}), 400

    try:
        personal = _extract_personal_fields(data, existing=teacher)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    raw_phone = data.get("phone")
    phone = teacher.phone
    if raw_phone:
        try:
            phone = validate_and_normalize_phone(raw_phone, required=True)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    if not all([first_name, last_name, phone]):
        return jsonify({"error": "First name, last name, and phone number are required."}), 400

    if Teacher.query.filter(Teacher.school_id == school_id, Teacher.phone == phone, Teacher.id != teacher.id).first():
        return jsonify({"error": "Another teacher in your school already uses this phone number."}), 400

    if email and Teacher.query.filter(
        Teacher.school_id == school_id,
        func.lower(Teacher.email) == email,
        Teacher.id != teacher.id,
    ).first():
        return jsonify({"error": "Another teacher in your school already uses this email address."}), 400

    teacher.first_name = first_name
    teacher.middle_name = personal["middle_name"]
    teacher.last_name = last_name
    teacher.dob = personal["dob"]
    teacher.gender = personal["gender"]
    teacher.phone = phone
    teacher.email = email or None
    teacher.street_address = personal["street_address"]
    teacher.city = personal["city"]
    teacher.country = personal["country"]
    teacher.date_of_entry = personal["date_of_entry"]
    if personal["date_of_entry"]:
        teacher.hire_date = personal["date_of_entry"]
    teacher.subject_specialization = specialization or None

    if teacher.user_id:
        user = db.session.get(User, teacher.user_id)
        if user:
            user.email = email or None
            user.first_name = teacher.first_name
            user.middle_name = teacher.middle_name
            user.last_name = teacher.last_name
            user.phone = teacher.phone
            user.dob = teacher.dob
            user.gender = teacher.gender
            user.street_address = teacher.street_address
            user.city = teacher.city
            user.country = teacher.country
            user.date_of_entry = teacher.date_of_entry

    record_activity(
        "staff",
        "teacher_updated",
        f"Teacher record updated for {teacher.staff_no} ({teacher.full_name}).",
        school_id=school_id,
        target_type="teacher",
        target_id=teacher.staff_no,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Teacher {teacher.full_name} ({teacher.staff_no}) updated successfully."})


@api.route("/admin/teachers/<int:teacher_id>/toggle-status", methods=["POST"])
@login_required
def api_admin_toggle_teacher_status(teacher_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    teacher = Teacher.query.filter_by(id=teacher_id, school_id=school_id).first_or_404()

    new_active = not (teacher.is_active if teacher.is_active is not None else True)
    teacher.is_active = new_active

    notice = ""
    if not new_active:
        active_slots = Timetable.query.filter_by(school_id=school_id, teacher_id=teacher.id).count()
        notice = f" Deactivated. Note: teacher has {active_slots} existing timetable assignment(s) that may require reassignment."
    else:
        notice = " Reactivated successfully."

    record_activity(
        "staff",
        "teacher_status_toggled",
        f"Teacher {teacher.staff_no} active state changed to {new_active}.",
        school_id=school_id,
        target_type="teacher",
        target_id=teacher.staff_no,
        commit=False,
    )
    db.session.commit()
    return jsonify({
        "message": f"Teacher {teacher.first_name} {teacher.last_name}{notice}",
        "is_active": teacher.is_active,
    })


@api.route("/admin/teachers/<int:teacher_id>", methods=["DELETE"])
@login_required
def api_admin_delete_teacher(teacher_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    teacher = Teacher.query.filter_by(id=teacher_id, school_id=school_id).first_or_404()

    # Check dependencies across all related models
    tt_count = Timetable.query.filter_by(school_id=school_id, teacher_id=teacher.id).count()
    class_count = SchoolClass.query.filter_by(school_id=school_id, class_teacher_id=teacher.id).count()
    allocation_count = ClassTeacherAllocation.query.filter(
        (ClassTeacherAllocation.school_id == school_id) &
        ((ClassTeacherAllocation.teacher_id == teacher.id) | (ClassTeacherAllocation.previous_teacher_id == teacher.id))
    ).count()
    substitute_count = SubstituteAllocation.query.filter(
        (SubstituteAllocation.school_id == school_id) &
        ((SubstituteAllocation.primary_teacher_id == teacher.id) | (SubstituteAllocation.substitute_teacher_id == teacher.id))
    ).count()
    assignment_count = Assignment.query.filter_by(school_id=school_id, teacher_id=teacher.id).count()
    material_count = Material.query.filter_by(school_id=school_id, teacher_id=teacher.id).count()
    attendance_count = Attendance.query.filter_by(school_id=school_id, recorded_by_id=teacher.id).count()
    subj_attendance_count = SubjectAttendance.query.filter_by(school_id=school_id, recorded_by_id=teacher.user_id).count() if teacher.user_id else 0

    blocking_reasons = []
    if tt_count > 0:
        blocking_reasons.append(f"{tt_count} timetable slot(s)")
    if class_count > 0:
        blocking_reasons.append(f"{class_count} class teacher role(s)")
    if allocation_count > 0:
        blocking_reasons.append(f"{allocation_count} class teacher allocation(s)")
    if substitute_count > 0:
        blocking_reasons.append(f"{substitute_count} substitute assignment(s)")
    if assignment_count > 0:
        blocking_reasons.append(f"{assignment_count} homework assignment(s)")
    if material_count > 0:
        blocking_reasons.append(f"{material_count} study material(s)")
    if attendance_count > 0:
        blocking_reasons.append(f"{attendance_count} attendance roll-call record(s)")
    if subj_attendance_count > 0:
        blocking_reasons.append(f"{subj_attendance_count} subject attendance record(s)")

    if blocking_reasons:
        return jsonify({
            "success": False,
            "error": (
                f"Cannot permanently delete teacher with existing records ({', '.join(blocking_reasons)}). "
                f"Please deactivate this teacher instead to retain academic audit trails and historical records."
            ),
            "code": "TEACHER_HAS_DEPENDENCIES",
            "dependencies": {
                "timetable": tt_count,
                "classes": class_count,
                "allocations": allocation_count,
                "substitutes": substitute_count,
                "assignments": assignment_count,
                "materials": material_count,
                "attendance": attendance_count,
                "subject_attendance": subj_attendance_count,
            },
            "recommendation": "deactivate",
        }), 400

    staff_no = teacher.staff_no
    name = f"{teacher.first_name} {teacher.last_name}"
    user_id = teacher.user_id

    try:
        # Safely remove empty subject-teacher assignments before deleting teacher
        TeacherAssignment.query.filter_by(school_id=school_id, teacher_id=teacher.id).delete(synchronize_session=False)

        # Delete teacher record first to satisfy foreign key constraints referencing users.id
        db.session.delete(teacher)
        db.session.flush()

        # If a linked user exists, remove user account afterwards
        if user_id:
            User.query.filter_by(id=user_id, school_id=school_id).delete(synchronize_session=False)

        record_activity(
            "staff",
            "teacher_deleted",
            f"Teacher record deleted ({staff_no}, {name}).",
            school_id=school_id,
            target_type="teacher",
            target_id=staff_no,
            commit=False,
        )
        db.session.commit()
        return jsonify({
            "success": True,
            "message": f"Teacher {name} ({staff_no}) was deleted successfully.",
        })
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Failed to delete teacher %s: %s", teacher_id, exc)
        return jsonify({
            "success": False,
            "error": "Failed to delete teacher record due to a database constraint. Please deactivate the teacher instead.",
            "code": "DATABASE_ERROR",
        }), 500


class ClassTeacherAssignmentError(Exception):
    """Structured error raised by assign_class_teacher() for consistent API responses."""

    def __init__(self, message: str, status_code: int = 400, payload: dict | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.payload = payload or {}

    def to_response(self):
        body = {"error": self.message}
        body.update(self.payload)
        return jsonify(body), self.status_code


def assign_class_teacher(
    school_id: int,
    school_class: SchoolClass,
    teacher_id,
    assigned_by_user_id: int | None,
    academic_year: str | None = None,
    is_override: bool = False,
    override_reason: str | None = None,
    *,
    reject_same_teacher: bool = False,
    unassign_status: str = "revoked",
    record_activity_log: bool = True,
) -> dict:
    """
    Transactional helper that synchronizes SchoolClass.class_teacher_id and
    ClassTeacherAllocation records for a class without committing the session.
    The caller is responsible for db.session.commit() / db.session.rollback().
    """
    today = datetime.date.today()
    active_class_allocs = (
        ClassTeacherAllocation.query.filter_by(
            school_id=school_id,
            class_id=school_class.id,
            status="active",
        )
        .order_by(ClassTeacherAllocation.id.desc())
        .all()
    )

    # Case 1: Clear / unassign class teacher
    if teacher_id in (None, "", 0, "0"):
        had_teacher = bool(active_class_allocs or school_class.class_teacher_id is not None)
        for alloc in active_class_allocs:
            alloc.status = unassign_status
            alloc.ended_date = today
        school_class.class_teacher_id = None
        if had_teacher and record_activity_log:
            record_activity(
                "class_teacher_allocation",
                "revoked",
                f"Class Teacher unassigned from {school_class.name}",
                school_id=school_id,
                metadata={"class_id": school_class.id},
                commit=False,
            )
        return {"changed": had_teacher, "allocation": None, "action": "unassigned"}

    # Case 2: Parse & validate teacher in same school and active
    try:
        tid = int(teacher_id)
        if tid <= 0:
            raise ValueError
    except (ValueError, TypeError):
        raise ClassTeacherAssignmentError(
            "Invalid class teacher ID.",
            400,
            {"code": "INVALID_TEACHER_ID"},
        )

    teacher = Teacher.query.filter_by(id=tid, school_id=school_id).first()
    if not teacher:
        raise ClassTeacherAssignmentError(
            "Selected teacher was not found in your school.",
            404,
            {"code": "TEACHER_NOT_FOUND"},
        )
    if not bool(teacher.is_active):
        raise ClassTeacherAssignmentError(
            f"{teacher.first_name} {teacher.last_name} is inactive and cannot be assigned as a Class Teacher.",
            400,
            {"code": "INACTIVE_TEACHER"},
        )

    # Case 3: Prevent unnecessary same-teacher reassignment
    matching_active = [a for a in active_class_allocs if a.teacher_id == tid]
    if matching_active:
        keeper = matching_active[0]
        # Clean up any stale duplicate active rows if they exist
        for extra in active_class_allocs:
            if extra.id != keeper.id:
                extra.status = "reassigned"
                extra.ended_date = today
        school_class.class_teacher_id = tid
        if reject_same_teacher:
            raise ClassTeacherAssignmentError(
                f"{teacher.first_name} {teacher.last_name} is already the active Class Teacher for {school_class.name}.",
                400,
                {"code": "ALREADY_ASSIGNED"},
            )
        return {"changed": False, "allocation": keeper, "action": "unchanged"}

    resolved_year = (academic_year or school_class.academic_year or "2025/2026").strip() or "2025/2026"
    clean_override_reason = (override_reason or "").strip()

    # Case 4: Enforce 1-class-per-teacher policy across active allocations
    existing_teacher_alloc = ClassTeacherAllocation.query.filter(
        ClassTeacherAllocation.school_id == school_id,
        ClassTeacherAllocation.teacher_id == tid,
        ClassTeacherAllocation.status == "active",
        ClassTeacherAllocation.class_id != school_class.id,
    ).first()

    if existing_teacher_alloc:
        other_class = SchoolClass.query.filter_by(
            id=existing_teacher_alloc.class_id,
            school_id=school_id,
        ).first()
        other_class_name = other_class.name if other_class else "another class"
        if not is_override:
            raise ClassTeacherAssignmentError(
                f"{teacher.first_name} {teacher.last_name} is already assigned as Class Teacher for {other_class_name}.",
                409,
                {
                    "conflict_class": other_class_name,
                    "conflict_class_id": existing_teacher_alloc.class_id,
                    "requires_override": True,
                    "code": "CLASS_TEACHER_CONFLICT",
                },
            )
        if not clean_override_reason:
            raise ClassTeacherAssignmentError(
                "An administrative override reason is required when assigning a teacher to more than one class.",
                400,
                {
                    "conflict_class": other_class_name,
                    "conflict_class_id": existing_teacher_alloc.class_id,
                    "requires_override": True,
                    "code": "OVERRIDE_REASON_REQUIRED",
                },
            )

    # Case 5: Retire ALL previous active allocations for this class with ended_date
    previous_tid = None
    for alloc in active_class_allocs:
        if previous_tid is None:
            previous_tid = alloc.teacher_id
        alloc.status = "reassigned"
        alloc.ended_date = today

    if previous_tid is None and school_class.class_teacher_id and school_class.class_teacher_id != tid:
        previous_tid = school_class.class_teacher_id

    effective_override_reason = clean_override_reason if (is_override and existing_teacher_alloc) else None
    new_alloc = ClassTeacherAllocation(
        school_id=school_id,
        class_id=school_class.id,
        teacher_id=tid,
        academic_year=resolved_year,
        assignment_date=today,
        status="active",
        previous_teacher_id=previous_tid,
        override_reason=effective_override_reason,
        created_by_id=assigned_by_user_id,
    )
    db.session.add(new_alloc)
    school_class.class_teacher_id = tid

    action_name = "reassigned" if previous_tid else "assigned"
    if record_activity_log:
        record_activity(
            "class_teacher_allocation",
            action_name,
            f"Class Teacher {action_name} for {school_class.name}",
            school_id=school_id,
            metadata={
                "class_id": school_class.id,
                "teacher_id": tid,
                "previous_teacher_id": previous_tid,
                "is_override": bool(effective_override_reason),
            },
            commit=False,
        )

    return {"changed": True, "allocation": new_alloc, "action": action_name}


@api.route("/admin/classes", methods=["POST"])
@login_required
def api_admin_create_class():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or "").strip()
    capacity = data.get("capacity")
    grade_level = (data.get("grade_level") or "").strip()
    academic_year = (data.get("academic_year") or "").strip()
    class_teacher_id = data.get("class_teacher_id")
    is_override = bool(data.get("is_override", False))
    override_reason = (data.get("override_reason") or "").strip()

    if not name or not capacity:
        return jsonify({"error": "Class name and capacity are required."}), 400
    try:
        capacity = int(capacity)
        if capacity <= 0:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify({"error": "Capacity must be a positive integer."}), 400

    if SchoolClass.query.filter_by(school_id=school_id, name=name).first():
        return jsonify({"error": f"A class with name '{name}' already exists in your school."}), 400

    try:
        cls_scale = normalize_grading_scale(data.get("grading_scale"), allow_none=True, strict=True)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    c = SchoolClass(
        school_id=school_id,
        name=name,
        capacity=capacity,
        grade_level=grade_level or None,
        academic_year=academic_year or None,
        grading_scale=cls_scale,
        class_teacher_id=None,
        is_active=True,
    )
    db.session.add(c)
    db.session.flush()

    if class_teacher_id not in (None, "", 0, "0"):
        try:
            assign_class_teacher(
                school_id=school_id,
                school_class=c,
                teacher_id=class_teacher_id,
                assigned_by_user_id=current_user.id,
                academic_year=academic_year or None,
                is_override=is_override,
                override_reason=override_reason,
                reject_same_teacher=False,
            )
        except ClassTeacherAssignmentError as cte:
            db.session.rollback()
            return cte.to_response()

    record_activity(
        "academic",
        "class_created",
        f"Class '{name}' created (capacity: {capacity}).",
        school_id=school_id,
        target_type="class",
        target_id=name,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Class '{name}' created.", "id": c.id}), 201


@api.route("/admin/classes/<int:class_id>", methods=["PUT"])
@login_required
def api_admin_update_class(class_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    c = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first_or_404()

    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or c.name).strip()
    capacity_val = data.get("capacity")
    grade_level = (data.get("grade_level") or c.grade_level or "").strip()
    academic_year = (data.get("academic_year") or c.academic_year or "").strip()
    has_class_teacher_field = "class_teacher_id" in data
    class_teacher_id = data.get("class_teacher_id")
    is_override = bool(data.get("is_override", False))
    override_reason = (data.get("override_reason") or "").strip()

    if not name:
        return jsonify({"error": "Class name is required."}), 400

    # Check duplicate name
    existing = SchoolClass.query.filter(
        SchoolClass.school_id == school_id,
        SchoolClass.name == name,
        SchoolClass.id != c.id,
    ).first()
    if existing:
        return jsonify({"error": f"Another class named '{name}' already exists."}), 400

    if capacity_val is not None:
        try:
            cap = int(capacity_val)
            if cap <= 0:
                raise ValueError
            c.capacity = cap
        except (ValueError, TypeError):
            return jsonify({"error": "Capacity must be a positive number."}), 400

    if "grading_scale" in data:
        try:
            c.grading_scale = normalize_grading_scale(data.get("grading_scale"), allow_none=True, strict=True)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    c.name = name
    c.grade_level = grade_level or None
    c.academic_year = academic_year or None

    if has_class_teacher_field:
        try:
            assign_class_teacher(
                school_id=school_id,
                school_class=c,
                teacher_id=class_teacher_id,
                assigned_by_user_id=current_user.id,
                academic_year=academic_year or None,
                is_override=is_override,
                override_reason=override_reason,
                reject_same_teacher=False,
            )
        except ClassTeacherAssignmentError as cte:
            db.session.rollback()
            return cte.to_response()

    record_activity(
        "academic",
        "class_updated",
        f"Class '{name}' updated.",
        school_id=school_id,
        target_type="class",
        target_id=name,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Class '{name}' updated successfully."})


@api.route("/admin/classes/<int:class_id>", methods=["DELETE"])
@login_required
def api_admin_delete_class(class_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    c = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first_or_404()

    stu_count = Student.query.filter_by(school_id=school_id, class_id=c.id).count()
    tt_count = Timetable.query.filter_by(school_id=school_id, class_id=c.id).count()

    if stu_count > 0 or tt_count > 0:
        return jsonify({
            "error": (
                f"Cannot delete class '{c.name}' because it contains {stu_count} student(s) and {tt_count} timetable slot(s). "
                f"Please transfer the students to another class or clear their schedules first."
            )
        }), 400

    name = c.name
    db.session.delete(c)
    record_activity(
        "academic",
        "class_deleted",
        f"Class '{name}' deleted.",
        school_id=school_id,
        target_type="class",
        target_id=name,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Class '{name}' deleted successfully."})


@api.route("/admin/subjects", methods=["POST"])
@login_required
def api_admin_create_subject():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or "").strip()
    code = (data.get("code") or "").strip().upper()
    description = (data.get("description") or "").strip()

    if not name or not code:
        return jsonify({"error": "Subject name and code are required."}), 400
    if Subject.query.filter_by(school_id=school_id, code=code).first():
        return jsonify({"error": "Subject code already exists in your school."}), 400

    s = Subject(school_id=school_id, name=name, code=code, description=description or None, is_active=True)
    db.session.add(s)
    db.session.commit()
    return jsonify({"message": f"Subject '{name} ({code})' added.", "id": s.id}), 201


@api.route("/admin/subjects/<int:subject_id>", methods=["PUT"])
@login_required
def api_admin_update_subject(subject_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    s = Subject.query.filter_by(id=subject_id, school_id=school_id).first_or_404()

    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or s.name).strip()
    code = (data.get("code") or s.code).strip().upper()
    description = (data.get("description") or s.description or "").strip()

    if not name or not code:
        return jsonify({"error": "Subject name and code are required."}), 400

    existing = Subject.query.filter(
        Subject.school_id == school_id,
        Subject.code == code,
        Subject.id != s.id,
    ).first()
    if existing:
        return jsonify({"error": f"Subject code '{code}' is already used by another subject."}), 400

    s.name = name
    s.code = code
    s.description = description or None
    db.session.commit()
    return jsonify({"message": f"Subject '{name} ({code})' updated successfully."})


@api.route("/admin/subjects/<int:subject_id>/toggle-status", methods=["POST"])
@login_required
def api_admin_toggle_subject_status(subject_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    s = Subject.query.filter_by(id=subject_id, school_id=school_id).first_or_404()

    s.is_active = not (s.is_active if s.is_active is not None else True)
    db.session.commit()
    status_str = "active" if s.is_active else "inactive/archived"
    return jsonify({"message": f"Subject '{s.name}' marked as {status_str}.", "is_active": s.is_active})


@api.route("/admin/subjects/<int:subject_id>", methods=["DELETE"])
@login_required
def api_admin_delete_subject(subject_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    s = Subject.query.filter_by(id=subject_id, school_id=school_id).first_or_404()

    res_count = Result.query.filter_by(school_id=school_id, subject_id=s.id).count()
    tt_count = Timetable.query.filter_by(school_id=school_id, subject_id=s.id).count()

    if res_count > 0 or tt_count > 0:
        return jsonify({
            "error": (
                f"Cannot delete subject '{s.name}' because it has {res_count} student grade(s) and {tt_count} timetable slot(s). "
                f"Please toggle the subject to inactive/archived instead to preserve historical records."
            )
        }), 400

    name = s.name
    code = s.code
    db.session.delete(s)
    db.session.commit()
    return jsonify({"message": f"Subject '{name} ({code})' deleted successfully."})


@api.route("/admin/terms", methods=["POST"])
@login_required
def api_admin_create_term():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or "").strip()
    start_str = data.get("start_date")
    end_str = data.get("end_date")

    if not all([name, start_str, end_str]):
        return jsonify({"error": "Term name, start date, and end date are required."}), 400
    try:
        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return jsonify({"error": "Dates must be in YYYY-MM-DD format."}), 400

    if end_date <= start_date:
        return jsonify({"error": "Term end date must be after start date."}), 400

    t = Term(school_id=school_id, name=name, start_date=start_date, end_date=end_date, is_active=True)
    db.session.add(t)
    record_activity(
        "academic",
        "term_created",
        f"Academic term '{name}' created ({start_date.isoformat()} to {end_date.isoformat()}).",
        school_id=school_id,
        target_type="term",
        target_id=name,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Term '{name}' created.", "id": t.id}), 201


@api.route("/admin/terms/<int:term_id>", methods=["PUT"])
@login_required
def api_admin_update_term(term_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    t = Term.query.filter_by(id=term_id, school_id=school_id).first_or_404()

    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or t.name).strip()
    start_str = data.get("start_date")
    end_str = data.get("end_date")
    is_active_val = data.get("is_active")

    if not name:
        return jsonify({"error": "Term name is required."}), 400

    start_date = t.start_date
    end_date = t.end_date

    if start_str:
        try:
            start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return jsonify({"error": "Start date must be in YYYY-MM-DD format."}), 400

    if end_str:
        try:
            end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return jsonify({"error": "End date must be in YYYY-MM-DD format."}), 400

    if end_date <= start_date:
        return jsonify({"error": "Term end date must be after start date."}), 400

    t.name = name
    t.start_date = start_date
    t.end_date = end_date
    if is_active_val is not None:
        t.is_active = bool(is_active_val)

    record_activity(
        "academic",
        "term_updated",
        f"Academic term '{name}' updated.",
        school_id=school_id,
        target_type="term",
        target_id=name,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Term '{name}' updated successfully."})


@api.route("/admin/terms/<int:term_id>", methods=["DELETE"])
@login_required
def api_admin_delete_term(term_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    t = Term.query.filter_by(id=term_id, school_id=school_id).first_or_404()

    exam_count = Exam.query.filter_by(school_id=school_id, term_id=t.id).count()
    fee_count = FeeStructure.query.filter_by(school_id=school_id, term_id=t.id).count()
    pay_count = Payment.query.filter_by(school_id=school_id, term_id=t.id).count()

    if exam_count > 0 or fee_count > 0 or pay_count > 0:
        return jsonify({
            "error": (
                f"Cannot delete term '{t.name}' because it has {exam_count} exam(s), {fee_count} fee structure(s), "
                f"and {pay_count} payment record(s). Please edit the term or set it to inactive instead."
            )
        }), 400

    name = t.name
    db.session.delete(t)
    db.session.commit()
    return jsonify({"message": f"Term '{name}' deleted successfully."})


@api.route("/admin/exams", methods=["POST"])
@login_required
def api_admin_create_exam():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or "").strip()
    term_id = data.get("term_id")
    class_id = data.get("class_id")
    subject_id = data.get("subject_id")
    start_date_str = data.get("start_date") or data.get("date")
    end_date_str = data.get("end_date") or start_date_str
    start_time = (data.get("start_time") or "").strip()
    end_time = (data.get("end_time") or "").strip()
    venue = (data.get("venue") or "").strip()
    exam_type = (data.get("exam_type") or "Main").strip()

    if not name or not term_id:
        return jsonify({"error": "Exam name and term are required."}), 400
    try:
        term_id = int(term_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid term selected."}), 400

    target_term = Term.query.filter_by(id=term_id, school_id=school_id).first()
    if not target_term:
        return jsonify({"error": "Selected term does not belong to your school."}), 403

    start_date = None
    if start_date_str:
        try:
            start_date = datetime.datetime.strptime(start_date_str, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return jsonify({"error": "Exam start date must be in YYYY-MM-DD format."}), 400

    end_date = None
    if end_date_str:
        try:
            end_date = datetime.datetime.strptime(end_date_str, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return jsonify({"error": "Exam end date must be in YYYY-MM-DD format."}), 400
    elif start_date:
        end_date = start_date

    if start_date and end_date and end_date < start_date:
        return jsonify({"error": "Exam end date cannot be earlier than start date."}), 400

    if target_term.start_date and start_date and start_date < target_term.start_date:
        return jsonify({"error": f"Exam start date ({start_date.isoformat()}) cannot be before term start date ({target_term.start_date.isoformat()})."}), 400
    if target_term.end_date and end_date and end_date > target_term.end_date:
        return jsonify({"error": f"Exam end date ({end_date.isoformat()}) cannot be after term end date ({target_term.end_date.isoformat()})."}), 400

    if start_time and end_time:
        if end_time <= start_time:
            return jsonify({"error": "Exam end time must be after start time."}), 400

    cid = None
    if class_id:
        try:
            cid = int(class_id)
        except (ValueError, TypeError):
            pass

    sid = None
    if subject_id:
        try:
            sid = int(subject_id)
        except (ValueError, TypeError):
            pass

    try:
        explicit_exam_scale = normalize_grading_scale(data.get("grading_scale"), allow_none=True, strict=True)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    exam_cls = SchoolClass.query.filter_by(id=cid, school_id=school_id).first() if cid else None
    pinned_exam_scale = explicit_exam_scale or resolve_grading_scale(
        school_class=exam_cls,
        school_id=school_id,
    )

    e = Exam(
        school_id=school_id,
        name=name,
        term_id=term_id,
        class_id=cid,
        subject_id=sid,
        date=start_date,
        start_date=start_date,
        end_date=end_date,
        start_time=start_time or None,
        end_time=end_time or None,
        venue=venue or None,
        exam_type=exam_type or "Main",
        grading_scale=pinned_exam_scale,
        status="scheduled",
    )
    db.session.add(e)
    record_activity(
        "exam",
        "exam_created",
        f"Examination '{name}' scheduled for term ID {term_id} (grading scale pinned: {pinned_exam_scale}).",
        school_id=school_id,
        target_type="exam",
        target_id=name,
        commit=False,
    )
    db.session.commit()
    return jsonify({
        "message": f"Exam '{name}' created.",
        "id": e.id,
        "grading_scale": e.grading_scale,
        "grading_scale_pinned": True,
    }), 201


@api.route("/admin/exams/<int:exam_id>", methods=["PUT"])
@login_required
def api_admin_update_exam(exam_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    e = Exam.query.filter_by(id=exam_id, school_id=school_id).first_or_404()

    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or e.name).strip()
    term_id = data.get("term_id")
    class_id = data.get("class_id")
    subject_id = data.get("subject_id")
    start_date_str = data.get("start_date") or data.get("date")
    end_date_str = data.get("end_date")
    start_time = data.get("start_time")
    end_time = data.get("end_time")
    venue = data.get("venue")
    exam_type = data.get("exam_type")
    status = data.get("status")

    if not name:
        return jsonify({"error": "Exam name is required."}), 400

    if term_id:
        try:
            tid = int(term_id)
            if Term.query.filter_by(id=tid, school_id=school_id).first():
                e.term_id = tid
        except (ValueError, TypeError):
            pass

    if start_date_str:
        try:
            parsed_start = datetime.datetime.strptime(start_date_str, "%Y-%m-%d").date()
            e.start_date = parsed_start
            e.date = parsed_start
        except (ValueError, TypeError):
            return jsonify({"error": "Start date must be in YYYY-MM-DD format."}), 400
    elif start_date_str == "":
        e.start_date = None
        e.date = None

    if end_date_str:
        try:
            e.end_date = datetime.datetime.strptime(end_date_str, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return jsonify({"error": "End date must be in YYYY-MM-DD format."}), 400
    elif end_date_str == "":
        e.end_date = e.start_date
    elif e.start_date and not e.end_date:
        e.end_date = e.start_date

    if e.start_date and e.end_date and e.end_date < e.start_date:
        return jsonify({"error": "Exam end date cannot be earlier than start date."}), 400

    target_term = Term.query.filter_by(id=e.term_id, school_id=school_id).first()
    if target_term:
        if target_term.start_date and e.start_date and e.start_date < target_term.start_date:
            return jsonify({"error": f"Exam start date cannot be before term start date ({target_term.start_date.isoformat()})."}), 400
        if target_term.end_date and e.end_date and e.end_date > target_term.end_date:
            return jsonify({"error": f"Exam end date cannot be after term end date ({target_term.end_date.isoformat()})."}), 400

    new_start = (start_time if start_time is not None else (e.start_time or "")).strip()
    new_end = (end_time if end_time is not None else (e.end_time or "")).strip()
    if new_start and new_end and new_end <= new_start:
        return jsonify({"error": "Exam end time must be after start time."}), 400

    e.name = name
    e.start_time = new_start or None
    e.end_time = new_end or None
    if venue is not None:
        e.venue = venue.strip() or None
    if exam_type is not None:
        e.exam_type = exam_type.strip() or "Main"
    if status is not None:
        e.status = status.strip().lower() or "scheduled"
    if "grading_scale" in data:
        raw_es = data.get("grading_scale")
        if raw_es is not None and str(raw_es).strip() != "":
            try:
                e.grading_scale = normalize_grading_scale(raw_es, allow_none=False, strict=True)
            except ValueError as ve:
                return jsonify({"error": str(ve)}), 400

    if class_id is not None:
        if class_id == "" or class_id == 0 or class_id == "0":
            e.class_id = None
        else:
            try:
                cid = int(class_id)
                if SchoolClass.query.filter_by(id=cid, school_id=school_id).first():
                    e.class_id = cid
            except (ValueError, TypeError):
                pass

    if subject_id is not None:
        if subject_id == "" or subject_id == 0 or subject_id == "0":
            e.subject_id = None
        else:
            try:
                sid = int(subject_id)
                if Subject.query.filter_by(id=sid, school_id=school_id).first():
                    e.subject_id = sid
            except (ValueError, TypeError):
                pass

    record_activity(
        "exam",
        "exam_updated",
        f"Examination '{name}' rescheduled/updated.",
        school_id=school_id,
        target_type="exam",
        target_id=name,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Exam '{name}' updated successfully."})


@api.route("/admin/exams/<int:exam_id>", methods=["DELETE"])
@login_required
def api_admin_delete_exam(exam_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    e = Exam.query.filter_by(id=exam_id, school_id=school_id).first_or_404()

    res_count = Result.query.filter_by(school_id=school_id, exam_id=e.id).count()
    if res_count > 0:
        return jsonify({
            "error": (
                f"Cannot delete exam '{e.name}' because {res_count} student grade(s) have already been entered. "
                f"Please update the exam status to 'cancelled' instead to keep student records intact."
            )
        }), 400

    name = e.name
    db.session.delete(e)
    record_activity(
        "exam",
        "exam_deleted",
        f"Examination '{name}' deleted.",
        school_id=school_id,
        target_type="exam",
        target_id=name,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Exam '{name}' deleted successfully."})


@api.route("/admin/fees", methods=["POST"])
@login_required
def api_admin_set_fees():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form

    term_id = data.get("term_id")
    amount_raw = data.get("amount")
    scope = (data.get("scope") or data.get("assignment_scope") or "").strip().lower()
    raw_category = data.get("category")
    raw_name = (data.get("name") or "").strip()
    description = (data.get("description") or "").strip() or None
    due_date_str = (data.get("due_date") or "").strip()
    update_existing = _parse_bool_flag(data.get("update_existing"), False)

    try:
        category = normalize_fee_category(raw_category)
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve), "code": "INVALID_FEE_CATEGORY"}), 400

    if not raw_name or (raw_name == "Tuition Fee" and category != "Tuition"):
        name = f"{category} Fee"
    else:
        name = raw_name[:100]

    try:
        term_id = int(term_id)
        amount_dec = parse_zmw_amount(amount_raw, allow_zero=False)
        amount = float(amount_dec)
    except (ValueError, TypeError):
        return jsonify({
            "success": False,
            "error": "A valid term and a positive ZMW fee amount (up to 2 decimal places) are required.",
            "code": "INVALID_FEE_AMOUNT"
        }), 400

    term = Term.query.filter_by(id=term_id, school_id=school_id).first()
    if not term:
        return jsonify({
            "success": False,
            "error": "The selected academic term does not exist for your school.",
            "code": "TERM_NOT_FOUND"
        }), 404

    due_date = None
    if due_date_str:
        try:
            due_date = datetime.datetime.strptime(due_date_str, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({
                "success": False,
                "error": "Invalid due date format. Expected YYYY-MM-DD.",
                "code": "INVALID_DATE"
            }), 400

    # Determine target classes based on scope
    target_classes = []
    if scope == "all":
        target_classes = SchoolClass.query.filter_by(school_id=school_id).all()
        if not target_classes:
            return jsonify({
                "success": False,
                "error": "No classes exist in this school to assign fees to.",
                "code": "NO_CLASSES_FOUND"
            }), 400
    elif scope == "grade":
        grade_level = (data.get("grade_level") or "").strip()
        if not grade_level:
            return jsonify({
                "success": False,
                "error": "Please specify a grade level.",
                "code": "MISSING_GRADE_LEVEL"
            }), 400
        target_classes = SchoolClass.query.filter(
            SchoolClass.school_id == school_id,
            func.lower(SchoolClass.grade_level) == grade_level.lower()
        ).all()
        if not target_classes:
            # Fallback check if class name starts with or contains grade_level
            target_classes = SchoolClass.query.filter(
                SchoolClass.school_id == school_id,
                SchoolClass.name.ilike(f"%{grade_level}%")
            ).all()
        if not target_classes:
            return jsonify({
                "success": False,
                "error": f"No classes found for grade '{grade_level}'.",
                "code": "NO_CLASSES_FOR_GRADE"
            }), 400
    elif scope == "selected":
        class_ids = data.get("class_ids") or []
        if isinstance(class_ids, str):
            class_ids = [int(x.strip()) for x in class_ids.split(",") if x.strip().isdigit()]
        elif isinstance(class_ids, list):
            try:
                class_ids = [int(x) for x in class_ids]
            except (ValueError, TypeError):
                class_ids = []
        if not class_ids:
            return jsonify({
                "success": False,
                "error": "Please select at least one class.",
                "code": "MISSING_SELECTED_CLASSES"
            }), 400
        target_classes = SchoolClass.query.filter(
            SchoolClass.school_id == school_id,
            SchoolClass.id.in_(class_ids)
        ).all()
        if not target_classes:
            return jsonify({
                "success": False,
                "error": "None of the selected classes were found for your school.",
                "code": "CLASSES_NOT_FOUND"
            }), 400
    else:
        # Default or 'individual' scope
        class_id = data.get("class_id")
        try:
            class_id = int(class_id)
        except (ValueError, TypeError):
            return jsonify({
                "success": False,
                "error": "A valid class is required.",
                "code": "MISSING_CLASS_ID"
            }), 400
        single_class = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first()
        if not single_class:
            return jsonify({
                "success": False,
                "error": "The specified class does not exist in your school.",
                "code": "CLASS_NOT_FOUND"
            }), 404
        target_classes = [single_class]

    created_count = 0
    updated_count = 0
    created_ids = []
    target_class_ids = [c.id for c in target_classes]

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        locked_school = (
            db.session.query(School)
            .filter_by(id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not locked_school:
            db.session.rollback()
            return jsonify({"success": False, "error": "School not found.", "code": "SCHOOL_NOT_FOUND"}), 404

        target_classes = (
            SchoolClass.query.filter(
                SchoolClass.school_id == school_id,
                SchoolClass.id.in_(target_class_ids),
            )
            .order_by(SchoolClass.id.asc())
            .all()
        )
        term = Term.query.filter_by(id=term_id, school_id=school_id).first()
        if not term or not target_classes:
            db.session.rollback()
            return jsonify({"success": False, "error": "Target class or term not found.", "code": "NOT_FOUND"}), 404

        # Pre-check duplicates across target classes inside the locked transaction
        existing_by_class: dict[int, FeeStructure] = {}
        duplicate_classes: list[str] = []
        norm_cat_col = func.lower(func.coalesce(func.nullif(func.trim(FeeStructure.category), ""), "tuition"))
        for c in target_classes:
            existing = (
                FeeStructure.query.filter(
                    FeeStructure.school_id == school_id,
                    FeeStructure.class_id == c.id,
                    FeeStructure.term_id == term_id,
                    db.or_(FeeStructure.is_active.is_(True), FeeStructure.is_active.is_(None)),
                    norm_cat_col == category.lower(),
                )
                .first()
            )
            if existing:
                existing_by_class[c.id] = existing
                duplicate_classes.append(c.name)

        if duplicate_classes and not update_existing:
            db.session.rollback()
            cls_list = ", ".join(duplicate_classes)
            return jsonify({
                "success": False,
                "error": (
                    f"A '{category}' fee structure already exists for {cls_list} in {term.name}. "
                    "Use Edit on the existing fee category to update its amount."
                ),
                "code": "DUPLICATE_FEE_CATEGORY",
                "duplicate_classes": duplicate_classes,
                "category": category,
            }), 409

        for c in target_classes:
            existing = existing_by_class.get(c.id)
            if existing:
                existing.amount = amount
                existing.name = name
                existing.category = category
                existing.description = description
                existing.due_date = due_date
                existing.is_active = True
                updated_count += 1
            else:
                new_fee = FeeStructure(
                    school_id=school_id,
                    class_id=c.id,
                    term_id=term_id,
                    amount=amount,
                    name=name,
                    category=category,
                    description=description,
                    due_date=due_date,
                    is_active=True,
                )
                db.session.add(new_fee)
                db.session.flush()
                created_ids.append(new_fee.id)
                created_count += 1

        record_activity(
            "finance",
            "fee_structure_saved",
            f"Configured '{category}' fee (K{amount:.2f}) for {len(target_classes)} class(es) in {term.name}.",
            school_id=school_id,
            target_type="fee_structure",
            target_id=str(term_id),
            commit=False,
        )
        db.session.commit()

        msg = (
            f"'{category}' fee structure saved for {len(target_classes)} class(es) "
            f"({created_count} created, {updated_count} updated)."
        )
        return jsonify({
            "success": True,
            "message": msg,
            "category": category,
            "classes_affected": len(target_classes),
            "created_count": created_count,
            "updated_count": updated_count,
            "created_ids": created_ids,
        }), 201
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "success": False,
            "error": f"A '{category}' fee structure already exists for this class and term.",
            "code": "DUPLICATE_FEE_CATEGORY",
            "category": category,
        }), 409
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error saving fee structure: %s", exc)
        return jsonify({
            "success": False,
            "error": "A database error occurred while saving fee structures. Please try again.",
            "code": "DATABASE_ERROR"
        }), 500


@api.route("/admin/fees/<int:fee_id>", methods=["PUT"])
@login_required
def api_admin_update_fee(fee_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    fee = FeeStructure.query.filter_by(id=fee_id, school_id=school_id).first_or_404()
    data = request.get_json(silent=True) or request.form

    if "amount" in data:
        try:
            amount_dec = parse_zmw_amount(data.get("amount"), allow_zero=False)
            new_amount = float(amount_dec)
        except (ValueError, TypeError):
            return jsonify({
                "success": False,
                "error": "A valid positive ZMW fee amount (up to 2 decimal places) is required.",
                "code": "INVALID_FEE_AMOUNT",
            }), 400
    else:
        new_amount = float(fee.amount)

    try:
        new_category = (
            normalize_fee_category(data.get("category"))
            if "category" in data
            else normalize_fee_category(fee.category)
        )
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve), "code": "INVALID_FEE_CATEGORY"}), 400

    # Prevent colliding with another active fee row for the same (school, class, term, category)
    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()
        fee = FeeStructure.query.filter_by(id=fee_id, school_id=school_id).first()
        if not fee:
            db.session.rollback()
            return jsonify({"success": False, "error": "Fee structure not found.", "code": "NOT_FOUND"}), 404

        if "amount" not in data:
            new_amount = float(fee.amount)
        if "category" not in data:
            new_category = normalize_fee_category(fee.category)

        norm_cat_col = func.lower(func.coalesce(func.nullif(func.trim(FeeStructure.category), ""), "tuition"))
        collision = (
            FeeStructure.query.filter(
                FeeStructure.school_id == school_id,
                FeeStructure.class_id == fee.class_id,
                FeeStructure.term_id == fee.term_id,
                FeeStructure.id != fee.id,
                db.or_(FeeStructure.is_active.is_(True), FeeStructure.is_active.is_(None)),
                norm_cat_col == new_category.lower(),
            )
            .first()
        )
        if collision:
            db.session.rollback()
            return jsonify({
                "success": False,
                "error": f"Another active '{new_category}' fee structure already exists for this class and term.",
                "code": "DUPLICATE_FEE_CATEGORY",
            }), 409

        if "name" in data:
            raw_name = (data.get("name") or "").strip()
            fee.name = raw_name[:100] if raw_name else f"{new_category} Fee"
        elif new_category != normalize_fee_category(fee.category):
            fee.name = f"{new_category} Fee"

        if "description" in data:
            fee.description = (data.get("description") or "").strip() or None

        if "due_date" in data:
            due_str = (data.get("due_date") or "").strip()
            if due_str:
                try:
                    fee.due_date = datetime.datetime.strptime(due_str, "%Y-%m-%d").date()
                except ValueError:
                    db.session.rollback()
                    return jsonify({
                        "success": False,
                        "error": "Invalid due date format. Expected YYYY-MM-DD.",
                        "code": "INVALID_DATE",
                    }), 400
            else:
                fee.due_date = None

        if "is_active" in data:
            fee.is_active = _parse_bool_flag(data.get("is_active"), True)

        old_amount = float(fee.amount or 0.0)
        fee.amount = new_amount
        fee.category = new_category

        record_activity(
            "finance",
            "fee_structure_updated",
            f"Updated '{new_category}' fee ID {fee.id} from K{old_amount:.2f} to K{new_amount:.2f}.",
            school_id=school_id,
            target_type="fee_structure",
            target_id=str(fee.id),
            commit=False,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "success": False,
            "error": f"Another active '{new_category}' fee structure already exists for this class and term.",
            "code": "DUPLICATE_FEE_CATEGORY",
        }), 409
    except Exception:
        db.session.rollback()
        raise

    return jsonify({
        "success": True,
        "message": f"'{new_category}' fee structure updated to K{new_amount:.2f}.",
        "fee": {
            "id": fee.id,
            "class_id": fee.class_id,
            "term_id": fee.term_id,
            "category": fee.category,
            "name": fee.name,
            "amount": round(float(fee.amount), 2),
            "description": fee.description or "",
            "due_date": fee.due_date.isoformat() if fee.due_date else None,
            "is_active": True if fee.is_active is None else bool(fee.is_active),
        },
    })


@api.route("/admin/fees/<int:fee_id>", methods=["DELETE"])
@login_required
def api_admin_delete_fee(fee_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    fee = FeeStructure.query.filter_by(id=fee_id, school_id=school_id).first_or_404()
    cat = normalize_fee_category(fee.category)
    fee.is_active = False

    record_activity(
        "finance",
        "fee_structure_archived",
        f"Archived '{cat}' fee structure ID {fee.id} (K{float(fee.amount or 0.0):.2f}).",
        school_id=school_id,
        target_type="fee_structure",
        target_id=str(fee.id),
        commit=False,
    )
    db.session.commit()
    return jsonify({"success": True, "message": f"'{cat}' fee category removed from active fees."})


@api.route("/admin/manual-payment", methods=["POST"])
@login_required
def api_admin_manual_payment():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form

    from decimal import Decimal

    student_id_raw = data.get("student_id")
    term_id_raw = data.get("term_id")
    amount_raw = data.get("amount")
    bank_reference = (data.get("bank_reference") or "").strip()
    payment_date_str = data.get("payment_date") or datetime.date.today().isoformat()
    currency = (data.get("currency") or "ZMW").strip().upper()

    if not all([student_id_raw, term_id_raw, amount_raw is not None and str(amount_raw).strip() != "", bank_reference]):
        return jsonify({"error": "Student, term, amount, and bank reference are required."}), 400

    try:
        student_id = int(student_id_raw)
        term_id = int(term_id_raw)
        payment_date = datetime.datetime.strptime(payment_date_str, "%Y-%m-%d")
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid payment input values."}), 400

    try:
        amount_dec = parse_zmw_amount(amount_raw, allow_zero=False)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # Start a clean, short write transaction and serialize per-school & per-student
    # (no external network requests occur while row locks are held).
    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        school_obj = (
            db.session.query(School)
            .filter_by(id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not school_obj:
            db.session.rollback()
            return jsonify({"error": "School not found."}), 404

        expected_currency = (school_obj.currency or "ZMW").upper()
        if currency != expected_currency:
            db.session.rollback()
            return jsonify({"error": f"Invalid currency '{currency}'. Expected '{expected_currency}'."}), 400

        student = (
            db.session.query(Student)
            .filter_by(id=student_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        term = db.session.query(Term).filter_by(id=term_id, school_id=school_id).first()
        if not student or not term:
            db.session.rollback()
            return jsonify({"error": "Student or term does not belong to your school."}), 404

        if Payment.query.filter_by(school_id=school_id, bank_reference=bank_reference).first():
            db.session.rollback()
            return jsonify({"error": "This bank reference has already been recorded."}), 400

        balance_dec = Decimal(str(calculate_balance(student.id, term.id, school_id))).quantize(Decimal("0.01"))
        if balance_dec <= Decimal("0.00"):
            db.session.rollback()
            return jsonify({"error": "This student has no outstanding fee balance for the selected term."}), 400
        if amount_dec > balance_dec:
            db.session.rollback()
            return jsonify({
                "error": f"Payment amount K{amount_dec:.2f} cannot exceed outstanding balance of K{balance_dec:.2f}."
            }), 400

        amount = float(amount_dec)
        reference = generate_unique_reference(school_id)
        payment = Payment(
            school_id=school_id,
            student_id=student.id,
            term_id=term.id,
            amount_paid=amount,
            currency=expected_currency,
            reference=reference,
            bank_reference=bank_reference,
            payment_method="manual",
            status="completed",
            payment_date=payment_date,
        )
        db.session.add(payment)
        db.session.flush()

        # FIX 4: Notify student and linked parents transactionally inside the same commit
        stu_uid, parent_uids = _get_student_and_parent_user_ids(student, school_id)
        if stu_uid:
            _send_notification_dedup(
                stu_uid,
                school_id,
                f"Fee payment of K{amount:.2f} received (Receipt: {reference}).",
                "fee",
                entity_type="payment",
                entity_id=payment.id,
            )
        student_name = f"{student.first_name} {student.last_name}".strip()
        for p_uid in parent_uids:
            _send_notification_dedup(
                p_uid,
                school_id,
                f"Fee payment of K{amount:.2f} confirmed for {student_name} (Receipt: {reference}).",
                "fee",
                entity_type="payment",
                entity_id=payment.id,
                destination_params={"child_id": student.id},
            )

        record_activity(
            "payment",
            "fee_payment_confirmed",
            f"Manual fee payment recorded ({student.admission_no}) — K{amount:.2f} (Receipt: {reference}).",
            school_id=school_id,
            status="success",
            target_type="payment",
            target_id=reference,
            commit=False,
        )
        db.session.commit()
        return jsonify({
            "message": f"Payment recorded! Receipt: {reference}",
            "payment_id": payment.id,
            "reference": reference,
        }), 201
    except Exception:
        db.session.rollback()
        raise


@api.route("/admin/timetable", methods=["POST"])
@login_required
def api_admin_create_timetable():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form

    try:
        class_id = int(data.get("class_id"))
        subject_id = int(data.get("subject_id"))
        teacher_id = int(data.get("teacher_id"))
    except (ValueError, TypeError):
        return jsonify({"error": "Class, subject, and teacher are required."}), 400

    day = (data.get("day") or "").strip()
    start_time = (data.get("start_time") or "").strip()
    end_time = (data.get("end_time") or "").strip()
    room = (data.get("room") or "").strip()
    term_id_val = data.get("term_id")

    if not all([day, start_time, end_time]):
        return jsonify({"error": "Day, start time, and end time are required."}), 400

    if end_time <= start_time:
        return jsonify({"error": "End time must be after start time."}), 400

    target_class = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first()
    target_subject = Subject.query.filter_by(id=subject_id, school_id=school_id).first()
    target_teacher = Teacher.query.filter_by(id=teacher_id, school_id=school_id).first()

    if not target_class:
        return jsonify({"error": "Selected class does not belong to your school."}), 403
    if not target_subject:
        return jsonify({"error": "Selected subject does not belong to your school."}), 403
    if not target_teacher:
        return jsonify({"error": "Selected teacher does not belong to your school."}), 403

    # Check if teacher is active
    if not (target_teacher.is_active if target_teacher.is_active is not None else True):
        return jsonify({
            "error": f"Teacher {target_teacher.first_name} {target_teacher.last_name} is marked as inactive and cannot receive new timetable assignments."
        }), 400

    # 1. Teacher Clash Check
    teacher_clash = Timetable.query.filter(
        Timetable.school_id == school_id,
        Timetable.teacher_id == teacher_id,
        Timetable.day == day,
        Timetable.start_time < end_time,
        Timetable.end_time > start_time,
    ).first()
    if teacher_clash:
        clash_class = db.session.get(SchoolClass, teacher_clash.class_id)
        c_name = clash_class.name if clash_class else "another class"
        return jsonify({
            "error": (
                f"Teacher schedule clash: {target_teacher.first_name} {target_teacher.last_name} is already teaching "
                f"{c_name} on {day} from {teacher_clash.start_time} to {teacher_clash.end_time}."
            )
        }), 400

    # 2. Class Clash Check
    class_clash = Timetable.query.filter(
        Timetable.school_id == school_id,
        Timetable.class_id == class_id,
        Timetable.day == day,
        Timetable.start_time < end_time,
        Timetable.end_time > start_time,
    ).first()
    if class_clash:
        clash_subj = db.session.get(Subject, class_clash.subject_id)
        s_name = clash_subj.name if clash_subj else "another subject"
        return jsonify({
            "error": (
                f"Class schedule clash: {target_class.name} is already scheduled for {s_name} "
                f"on {day} from {class_clash.start_time} to {class_clash.end_time}."
            )
        }), 400

    # 3. Room Clash Check
    if room:
        room_clash = Timetable.query.filter(
            Timetable.school_id == school_id,
            Timetable.room == room,
            Timetable.day == day,
            Timetable.start_time < end_time,
            Timetable.end_time > start_time,
        ).first()
        if room_clash:
            clash_class = db.session.get(SchoolClass, room_clash.class_id)
            c_name = clash_class.name if clash_class else "another class"
            return jsonify({
                "error": (
                    f"Room clash: Room '{room}' is already booked for {c_name} "
                    f"on {day} from {room_clash.start_time} to {room_clash.end_time}."
                )
            }), 400

    term_fk = None
    if term_id_val:
        try:
            term_fk = int(term_id_val)
        except (ValueError, TypeError):
            pass

    tt = Timetable(
        school_id=school_id,
        class_id=class_id,
        subject_id=subject_id,
        teacher_id=teacher_id,
        term_id=term_fk,
        day=day,
        start_time=start_time,
        end_time=end_time,
        room=room or None,
        is_active=True,
    )
    db.session.add(tt)
    db.session.commit()
    return jsonify({"message": f"Timetable slot added: {target_class.name} - {target_subject.name} on {day}.", "id": tt.id}), 201


@api.route("/admin/timetable/<int:timetable_id>", methods=["PUT"])
@login_required
def api_admin_update_timetable(timetable_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    tt = Timetable.query.filter_by(id=timetable_id, school_id=school_id).first_or_404()

    data = request.get_json(silent=True) or request.form
    try:
        class_id = int(data.get("class_id") or tt.class_id)
        subject_id = int(data.get("subject_id") or tt.subject_id)
        teacher_id = int(data.get("teacher_id") or tt.teacher_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Class, subject, and teacher are required."}), 400

    day = (data.get("day") or tt.day).strip()
    start_time = (data.get("start_time") or tt.start_time).strip()
    end_time = (data.get("end_time") or tt.end_time).strip()
    room = data.get("room")
    room_val = (room if room is not None else (tt.room or "")).strip()

    if not all([day, start_time, end_time]):
        return jsonify({"error": "Day, start time, and end time are required."}), 400

    if end_time <= start_time:
        return jsonify({"error": "End time must be after start time."}), 400

    target_class = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first()
    target_subject = Subject.query.filter_by(id=subject_id, school_id=school_id).first()
    target_teacher = Teacher.query.filter_by(id=teacher_id, school_id=school_id).first()

    if not target_class or not target_subject or not target_teacher:
        return jsonify({"error": "Invalid class, subject, or teacher."}), 400

    # 1. Teacher Clash Check (excluding this slot)
    teacher_clash = Timetable.query.filter(
        Timetable.school_id == school_id,
        Timetable.teacher_id == teacher_id,
        Timetable.day == day,
        Timetable.id != tt.id,
        Timetable.start_time < end_time,
        Timetable.end_time > start_time,
    ).first()
    if teacher_clash:
        clash_class = db.session.get(SchoolClass, teacher_clash.class_id)
        c_name = clash_class.name if clash_class else "another class"
        return jsonify({
            "error": (
                f"Teacher schedule clash: {target_teacher.first_name} {target_teacher.last_name} is already teaching "
                f"{c_name} on {day} from {teacher_clash.start_time} to {teacher_clash.end_time}."
            )
        }), 400

    # 2. Class Clash Check (excluding this slot)
    class_clash = Timetable.query.filter(
        Timetable.school_id == school_id,
        Timetable.class_id == class_id,
        Timetable.day == day,
        Timetable.id != tt.id,
        Timetable.start_time < end_time,
        Timetable.end_time > start_time,
    ).first()
    if class_clash:
        clash_subj = db.session.get(Subject, class_clash.subject_id)
        s_name = clash_subj.name if clash_subj else "another subject"
        return jsonify({
            "error": (
                f"Class schedule clash: {target_class.name} is already scheduled for {s_name} "
                f"on {day} from {class_clash.start_time} to {class_clash.end_time}."
            )
        }), 400

    # 3. Room Clash Check (excluding this slot)
    if room_val:
        room_clash = Timetable.query.filter(
            Timetable.school_id == school_id,
            Timetable.room == room_val,
            Timetable.day == day,
            Timetable.id != tt.id,
            Timetable.start_time < end_time,
            Timetable.end_time > start_time,
        ).first()
        if room_clash:
            clash_class = db.session.get(SchoolClass, room_clash.class_id)
            c_name = clash_class.name if clash_class else "another class"
            return jsonify({
                "error": (
                    f"Room clash: Room '{room_val}' is already booked for {c_name} "
                    f"on {day} from {room_clash.start_time} to {room_clash.end_time}."
                )
            }), 400

    tt.class_id = class_id
    tt.subject_id = subject_id
    tt.teacher_id = teacher_id
    tt.day = day
    tt.start_time = start_time
    tt.end_time = end_time
    tt.room = room_val or None

    db.session.commit()
    return jsonify({"message": f"Timetable slot updated: {target_class.name} - {target_subject.name} on {day}."})


@api.route("/admin/timetable/<int:timetable_id>", methods=["DELETE"])
@login_required
def api_admin_delete_timetable(timetable_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    tt = Timetable.query.filter_by(id=timetable_id, school_id=school_id).first_or_404()

    db.session.delete(tt)
    db.session.commit()
    return jsonify({"message": "Timetable slot deleted successfully."})
    db.session.add(tt)
    db.session.commit()
    return jsonify({"message": "Timetable slot added.", "id": tt.id}), 201


@api.route("/admin/announcements", methods=["POST"])
@login_required
def api_admin_create_announcement():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form
    title = (data.get("title") or "").strip()
    content = (data.get("content") or "").strip()
    class_id_raw = data.get("class_id")

    if not title or not content:
        return jsonify({"error": "Announcement title and content are required."}), 400

    target_class_id = None
    if class_id_raw:
        try:
            target_class_id = int(class_id_raw)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid class selection."}), 400
        if not SchoolClass.query.filter_by(id=target_class_id, school_id=school_id).first():
            return jsonify({"error": "Invalid class selection."}), 403

    ann = Announcement(
        school_id=school_id,
        title=title,
        message=content,
        class_id=target_class_id,
        user_id=current_user.id,
    )
    db.session.add(ann)
    db.session.flush()

    # FIX 1: Notify affected students, linked parents, teachers, and other school admins (deduplicated)
    recipient_uids = resolve_announcement_recipient_user_ids(
        school_id,
        target_class_id=target_class_id,
        exclude_user_id=current_user.id,
    )
    for uid in recipient_uids:
        send_notification(
            uid,
            school_id,
            f"New announcement: {title}",
            "announcement",
            entity_type="announcement",
            entity_id=ann.id,
        )

    record_activity(
        "announcement",
        "announcement_published",
        f"Announcement published: '{title}'.",
        school_id=school_id,
        target_type="announcement",
        target_id=title,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": "Announcement published.", "id": ann.id}), 201


@api.route("/admin/announcements/<int:ann_id>", methods=["DELETE"])
@login_required
def api_admin_delete_announcement(ann_id):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    ann = Announcement.query.filter_by(id=ann_id, school_id=school_id).first_or_404()
    db.session.delete(ann)
    db.session.commit()
    return jsonify({"message": "Announcement deleted."})


# ──────────────────────────────────────────────────────────────────
#  ADMIN PARENT PROVISIONING & STUDENT LINKING
# ──────────────────────────────────────────────────────────────────

@api.route("/admin/parents", methods=["GET"])
@login_required
def api_admin_list_parents():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    parents = Parent.query.options(joinedload(Parent.user)).filter_by(school_id=school_id).order_by(Parent.id.desc()).all()
    class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}
    parent_links_map = _build_parent_linked_students_map(school_id, class_map=class_map)

    payload = []
    for p in parents:
        av_path = p.avatar_path or (p.user.avatar_path if p.user else None)
        payload.append({
            "id": p.id,
            "first_name": p.first_name,
            "middle_name": p.middle_name or "",
            "last_name": p.last_name,
            "full_name": p.full_name,
            "dob": p.dob.isoformat() if p.dob else "",
            "gender": p.gender or "",
            "phone": p.phone or "",
            "email": p.email or "",
            "street_address": p.street_address or "",
            "city": p.city or "",
            "country": p.country or "",
            "address": p.address or "",
            "date_of_entry": p.date_of_entry.isoformat() if p.date_of_entry else "",
            "avatar_url": _avatar_url_for("parent", p.id, av_path),
            "has_avatar": bool(av_path),
            "user_id": p.user_id,
            "username": p.user.username if p.user else "",
            "linked_students": [
                {
                    "id": stu.id,
                    "first_name": stu.first_name,
                    "last_name": stu.last_name,
                    "full_name": stu.full_name,
                    "admission_no": stu.admission_no,
                    "class_name": class_map.get(stu.class_id, "—"),
                    "relationship_type": rel_type,
                }
                for stu, rel_type in parent_links_map.get(p.id, [])
            ],
        })
    return jsonify({"parents": payload})


@api.route("/admin/parents", methods=["POST"])
@login_required
def api_admin_create_parent():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form

    first_name = (data.get("first_name") or "").strip()
    last_name = (data.get("last_name") or "").strip()
    phone_raw = (data.get("phone") or "").strip()
    email_raw = (data.get("email") or "").strip()
    email = email_raw.lower() if email_raw else ""
    username = (data.get("username") or "").strip()
    password = (data.get("password") or "parent123").strip()
    student_ids = data.get("student_ids") or []
    relationship_type = (data.get("relationship_type") or "").strip()[:50] or None

    if not first_name or not last_name:
        return jsonify({"error": "First name and last name are required."}), 400

    if email and "@" not in email:
        return jsonify({"error": "Please enter a valid email address."}), 400

    try:
        personal = _extract_personal_fields(data)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    phone = None
    if phone_raw:
        try:
            phone = validate_and_normalize_phone(phone_raw, required=False) or None
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    if phone and Parent.query.filter_by(school_id=school_id, phone=phone).first():
        return jsonify({"error": "A parent/guardian with this phone number already exists in your school."}), 400

    if email and Parent.query.filter(Parent.school_id == school_id, func.lower(Parent.email) == email).first():
        return jsonify({"error": "A parent/guardian with this email address already exists in your school."}), 400

    # Pre-validate student_ids belong to this school
    validated_students: list[Student] = []
    if isinstance(student_ids, (list, tuple)):
        seen_sids = set()
        for sid in student_ids:
            if sid in (None, ""):
                continue
            try:
                sid_int = int(sid)
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid student ID provided."}), 400
            if sid_int in seen_sids:
                continue
            seen_sids.add(sid_int)
            stu = db.session.get(Student, sid_int)
            if not stu:
                return jsonify({"error": f"Selected student (ID {sid_int}) was not found."}), 404
            if stu.school_id != school_id:
                return jsonify({"error": "Selected student does not belong to your school."}), 403
            validated_students.append(stu)

    if not username:
        base_username = re.sub(r"[^a-z0-9_.\-]", "", (phone or f"{first_name.lower()}{last_name.lower()}")) or "parent"
        username = base_username
        suffix = 1
        while User.query.filter_by(school_id=school_id, username=username).first():
            username = f"{base_username}{suffix}"
            suffix += 1
    else:
        if User.query.filter_by(school_id=school_id, username=username).first():
            return jsonify({"error": f"Username '{username}' is already taken in this school."}), 400

    composed_address = _compose_legacy_address(
        personal["street_address"],
        personal["city"],
        personal["country"],
        data.get("address"),
    )

    user = User(
        school_id=school_id,
        username=username,
        role="parent",
        email=email or None,
        first_name=first_name,
        middle_name=personal["middle_name"],
        last_name=last_name,
        phone=phone,
        dob=personal["dob"],
        gender=personal["gender"],
        street_address=personal["street_address"],
        city=personal["city"],
        country=personal["country"],
        date_of_entry=personal["date_of_entry"],
        is_verified=True,
    )
    user.set_password(password or "parent123")
    db.session.add(user)
    db.session.flush()

    parent = Parent(
        school_id=school_id,
        user_id=user.id,
        first_name=first_name,
        middle_name=personal["middle_name"],
        last_name=last_name,
        dob=personal["dob"],
        gender=personal["gender"],
        phone=phone,
        email=email or None,
        street_address=personal["street_address"],
        city=personal["city"],
        country=personal["country"],
        address=composed_address,
        date_of_entry=personal["date_of_entry"],
    )
    db.session.add(parent)
    db.session.flush()

    linked_count = 0
    for stu in validated_students:
        db.session.add(ParentStudent(
            school_id=school_id,
            parent_id=parent.id,
            student_id=stu.id,
            relationship_type=relationship_type,
        ))
        if not stu.parent_id:
            stu.parent_id = parent.id
        linked_count += 1

    record_activity(
        "parent",
        "parent_created",
        f"Parent '{parent.full_name}' provisioned ({username}) with {linked_count} linked child(ren).",
        school_id=school_id,
        target_type="parent",
        target_id=str(parent.id),
        commit=False,
    )
    db.session.commit()
    return jsonify({
        "message": f"Parent '{parent.full_name}' provisioned successfully.",
        "parent_id": parent.id,
        "username": username,
    }), 201


@api.route("/admin/parents/<int:parent_id>", methods=["PUT"])
@login_required
def api_admin_update_parent(parent_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    parent = Parent.query.filter_by(id=parent_id, school_id=school_id).first_or_404()
    data = request.get_json(silent=True) or request.form

    first_name = (data.get("first_name") or parent.first_name).strip()
    last_name = (data.get("last_name") or parent.last_name).strip()
    if not first_name or not last_name:
        return jsonify({"error": "First name and last name are required."}), 400

    try:
        personal = _extract_personal_fields(data, existing=parent)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    if "phone" in data:
        raw_phone = (data.get("phone") or "").strip()
        try:
            phone = validate_and_normalize_phone(raw_phone, required=False) or None if raw_phone else None
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
    else:
        phone = parent.phone

    if "email" in data:
        email_raw = (data.get("email") or "").strip()
        email = email_raw.lower() if email_raw else None
    else:
        email = (parent.email or "").strip().lower() or None

    if email and "@" not in email:
        return jsonify({"error": "Please enter a valid email address."}), 400

    if phone and Parent.query.filter(Parent.school_id == school_id, Parent.phone == phone, Parent.id != parent.id).first():
        return jsonify({"error": "Another parent/guardian in your school already uses this phone number."}), 400

    if email and Parent.query.filter(
        Parent.school_id == school_id,
        func.lower(Parent.email) == email,
        Parent.id != parent.id,
    ).first():
        return jsonify({"error": "Another parent/guardian in your school already uses this email address."}), 400

    # Optional multi-student link synchronization
    has_student_ids = "student_ids" in data and isinstance(data.get("student_ids"), (list, tuple))
    validated_students: list[Student] = []
    if has_student_ids:
        seen_sids = set()
        for sid in data.get("student_ids") or []:
            if sid in (None, ""):
                continue
            try:
                sid_int = int(sid)
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid student ID provided."}), 400
            if sid_int in seen_sids:
                continue
            seen_sids.add(sid_int)
            stu = db.session.get(Student, sid_int)
            if not stu:
                return jsonify({"error": f"Selected student (ID {sid_int}) was not found."}), 404
            if stu.school_id != school_id:
                return jsonify({"error": "Selected student does not belong to your school."}), 403
            validated_students.append(stu)

    parent.first_name = first_name
    parent.middle_name = personal["middle_name"]
    parent.last_name = last_name
    parent.dob = personal["dob"]
    parent.gender = personal["gender"]
    parent.phone = phone
    parent.email = email
    parent.street_address = personal["street_address"]
    parent.city = personal["city"]
    parent.country = personal["country"]
    parent.address = _compose_legacy_address(
        personal["street_address"],
        personal["city"],
        personal["country"],
        data.get("address") if "address" in data else parent.address,
    )
    parent.date_of_entry = personal["date_of_entry"]

    if parent.user_id:
        u = db.session.get(User, parent.user_id)
        if u:
            u.email = email
            u.first_name = parent.first_name
            u.middle_name = parent.middle_name
            u.last_name = parent.last_name
            u.phone = parent.phone
            u.dob = parent.dob
            u.gender = parent.gender
            u.street_address = parent.street_address
            u.city = parent.city
            u.country = parent.country
            u.date_of_entry = parent.date_of_entry

    if has_student_ids:
        rel_type = (data.get("relationship_type") or "").strip()[:50] or None
        existing_links = ParentStudent.query.filter_by(school_id=school_id, parent_id=parent.id).all()
        existing_by_sid = {lk.student_id: lk for lk in existing_links}
        desired_sids = [s.id for s in validated_students]

        for sid, lk in list(existing_by_sid.items()):
            if sid not in desired_sids:
                db.session.delete(lk)
                stu_obj = db.session.get(Student, sid)
                if stu_obj and stu_obj.parent_id == parent.id:
                    other = ParentStudent.query.filter(
                        ParentStudent.school_id == school_id,
                        ParentStudent.student_id == sid,
                        ParentStudent.parent_id != parent.id,
                    ).first()
                    stu_obj.parent_id = other.parent_id if other else None

        for stu in validated_students:
            if stu.id not in existing_by_sid:
                db.session.add(ParentStudent(
                    school_id=school_id,
                    parent_id=parent.id,
                    student_id=stu.id,
                    relationship_type=rel_type,
                ))
                if not stu.parent_id:
                    stu.parent_id = parent.id

    record_activity(
        "parent",
        "parent_updated",
        f"Parent record updated for '{parent.full_name}'.",
        school_id=school_id,
        target_type="parent",
        target_id=str(parent.id),
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Parent '{parent.full_name}' updated successfully."})


@api.route("/admin/parents/<int:parent_id>/link-student", methods=["POST"])
@login_required
def api_admin_link_parent_student(parent_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    parent = Parent.query.filter_by(id=parent_id, school_id=school_id).first_or_404()
    data = request.get_json(silent=True) or request.form

    student_id = data.get("student_id")
    action = data.get("action", "link")

    try:
        sid_int = int(student_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid student ID."}), 400

    student = Student.query.filter_by(id=sid_int, school_id=school_id).first_or_404()

    existing = ParentStudent.query.filter_by(
        school_id=school_id, parent_id=parent.id, student_id=student.id
    ).first()

    if action == "unlink":
        if existing:
            db.session.delete(existing)
            if student.parent_id == parent.id:
                student.parent_id = None
            db.session.commit()
            return jsonify({"message": f"Student {student.first_name} unlinked from parent."})
        return jsonify({"message": "Student was not linked."})
    else:
        if not existing:
            db.session.add(ParentStudent(
                school_id=school_id,
                parent_id=parent.id,
                student_id=student.id,
            ))
            student.parent_id = parent.id
            db.session.commit()
            return jsonify({"message": f"Student {student.first_name} successfully linked to parent."})
        return jsonify({"message": "Student already linked to this parent."})


@api.route("/admin/parents/<int:parent_id>/reset-password", methods=["POST"])
@login_required
def api_admin_reset_parent_password(parent_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    parent = Parent.query.filter_by(id=parent_id, school_id=school_id).first_or_404()
    data = request.get_json(silent=True) or request.form

    new_password = (data.get("password") or "parent123").strip()
    if len(new_password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400

    if not parent.user:
        return jsonify({"error": "Parent has no associated user account."}), 400

    parent.user.set_password(new_password)
    db.session.commit()
    return jsonify({"message": f"Password reset successfully for {parent.first_name} {parent.last_name}."})


# ══════════════════════════════════════════════════════════════════
#  TEACHER PORTAL
# ══════════════════════════════════════════════════════════════════

@api.route("/teacher/overview", methods=["GET"])
@login_required
def api_teacher_overview():
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()

    teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
    all_classes = SchoolClass.query.filter_by(school_id=school_id).all()
    all_subjects = Subject.query.filter_by(school_id=school_id).all()
    all_exams = Exam.query.filter_by(school_id=school_id).all()

    class_map = {c.id: c.name for c in all_classes}
    subj_map = {s.id: s.name for s in all_subjects}

    today_date = datetime.date.today()
    assigned_class_info = None

    if teacher_rec:
        active_alloc = ClassTeacherAllocation.query.filter_by(
            school_id=school_id, teacher_id=teacher_rec.id, status="active"
        ).first()

        assigned_class_obj = None
        is_substitute = False
        sub_reason = None

        if active_alloc:
            assigned_class_obj = db.session.get(SchoolClass, active_alloc.class_id)

        if not assigned_class_obj:
            assigned_class_obj = SchoolClass.query.filter_by(
                school_id=school_id, class_teacher_id=teacher_rec.id, is_active=True
            ).first()

        sub_alloc = SubstituteAllocation.query.filter(
            SubstituteAllocation.school_id == school_id,
            SubstituteAllocation.substitute_teacher_id == teacher_rec.id,
            SubstituteAllocation.is_active.is_(True),
            SubstituteAllocation.start_date <= today_date,
            SubstituteAllocation.end_date >= today_date,
        ).first()

        if sub_alloc and not assigned_class_obj:
            assigned_class_obj = db.session.get(SchoolClass, sub_alloc.class_id)
            is_substitute = True
            sub_reason = sub_alloc.reason

        if assigned_class_obj:
            c_students = Student.query.filter_by(
                school_id=school_id, class_id=assigned_class_obj.id, status="active"
            ).all()
            total_students_c = len(c_students)
            boys_count = sum(1 for s in c_students if (s.gender or "").lower() == "male")
            girls_count = sum(1 for s in c_students if (s.gender or "").lower() == "female")

            today_att = Attendance.query.filter_by(
                school_id=school_id, class_id=assigned_class_obj.id, date=today_date
            ).all()
            att_marked = len(today_att) > 0
            att_status = "submitted" if att_marked else "not_started"
            first_att = today_att[0] if att_marked else None
            submitted_at = first_att.updated_at.isoformat() if (first_att and first_att.updated_at) else None

            pres_c = sum(1 for a in today_att if a.status in ("Present", "Late"))
            abs_c = sum(1 for a in today_att if a.status in ("Absent", "Sick"))
            late_c = sum(1 for a in today_att if a.status == "Late")
            exc_c = sum(1 for a in today_att if a.status == "Excused")

            c_timetables = Timetable.query.filter_by(
                school_id=school_id, class_id=assigned_class_obj.id, is_active=True
            ).order_by(Timetable.start_time.asc()).all()

            assigned_class_info = {
                "id": assigned_class_obj.id,
                "name": assigned_class_obj.name,
                "grade_level": getattr(assigned_class_obj, "grade_level", None) or getattr(assigned_class_obj, "grade", None) or assigned_class_obj.name,
                "section": getattr(assigned_class_obj, "section", None) or "",
                "is_substitute": is_substitute,
                "substitute_reason": sub_reason,
                "total_students": total_students_c,
                "boys_count": boys_count,
                "girls_count": girls_count,
                "attendance_status": att_status,
                "attendance_submitted": att_marked,
                "submitted_at": submitted_at,
                "present_count": pres_c,
                "absent_count": abs_c,
                "late_count": late_c,
                "excused_count": exc_c,
                "timetable": [
                    {
                        "id": tt.id,
                        "day": tt.day,
                        "start_time": tt.start_time,
                        "end_time": tt.end_time,
                        "subject_name": subj_map.get(tt.subject_id, "—"),
                        "room": tt.room or "Main Classroom",
                    }
                    for tt in c_timetables
                ],
            }

    if current_user.role == "teacher":
        if not teacher_rec:
            assigned_cids, assigned_sids, class_subj_map = set(), set(), {}
        else:
            assigned_cids, assigned_sids, class_subj_map = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)

        visible_classes = [c for c in all_classes if c.id in assigned_cids]
        visible_subjects = [s for s in all_subjects if s.id in assigned_sids]

        # Strict creator-based ownership: teachers only see and manage their own created content
        tid = teacher_rec.id if teacher_rec else -1
        materials = (
            Material.query.filter_by(school_id=school_id, teacher_id=tid)
            .order_by(Material.id.desc())
            .all()
        )
        assignments = (
            Assignment.query.filter_by(school_id=school_id, teacher_id=tid)
            .order_by(Assignment.created_at.desc())
            .all()
        )
        classroom_notes = (
            ClassroomNote.query.filter_by(school_id=school_id, teacher_id=tid)
            .order_by(ClassroomNote.created_at.desc())
            .all()
        )

        announcement_filters = [Announcement.class_id.is_(None)]
        if assigned_cids:
            announcement_filters.append(Announcement.class_id.in_(assigned_cids))
        announcements = (
            Announcement.query.filter(
                Announcement.school_id == school_id,
                db.or_(*announcement_filters),
            )
            .order_by(Announcement.created_at.desc())
            .limit(20)
            .all()
        )
    else:
        visible_classes = all_classes
        visible_subjects = all_subjects
        class_subj_map = {c.id: [s.id for s in all_subjects] for c in all_classes}
        materials = Material.query.filter_by(school_id=school_id).order_by(Material.id.desc()).all()
        assignments = Assignment.query.filter_by(school_id=school_id).order_by(Assignment.created_at.desc()).all()
        classroom_notes = ClassroomNote.query.filter_by(school_id=school_id).order_by(ClassroomNote.created_at.desc()).all()
        announcements = Announcement.query.filter_by(school_id=school_id).order_by(Announcement.created_at.desc()).limit(20).all()

    all_teachers = Teacher.query.filter_by(school_id=school_id).all()
    teacher_name_map = {t.id: f"{t.first_name} {t.last_name}".strip() for t in all_teachers}

    school_today = get_school_today(db.session.get(School, school_id))

    return jsonify({
        "school_today": school_today.isoformat(),
        "teacher": {
            "id": teacher_rec.id if teacher_rec else None,
            "staff_no": teacher_rec.staff_no if teacher_rec else current_user.username,
            "first_name": teacher_rec.first_name if teacher_rec else "Teacher",
            "middle_name": (teacher_rec.middle_name or "") if teacher_rec else "",
            "last_name": teacher_rec.last_name if teacher_rec else "",
            "full_name": teacher_rec.full_name if teacher_rec else current_user.username,
            "dob": teacher_rec.dob.isoformat() if (teacher_rec and teacher_rec.dob) else "",
            "gender": (teacher_rec.gender or "") if teacher_rec else "",
            "email": (teacher_rec.email or current_user.email or "") if teacher_rec else (current_user.email or ""),
            "phone": (teacher_rec.phone or "") if teacher_rec else "",
            "street_address": (teacher_rec.street_address or "") if teacher_rec else "",
            "city": (teacher_rec.city or "") if teacher_rec else "",
            "country": (teacher_rec.country or "") if teacher_rec else "",
            "date_of_entry": (teacher_rec.date_of_entry or teacher_rec.hire_date).isoformat() if (teacher_rec and (teacher_rec.date_of_entry or teacher_rec.hire_date)) else "",
            "specialization": teacher_rec.subject_specialization if teacher_rec else None,
            "avatar_url": _avatar_url_for("teacher", teacher_rec.id, teacher_rec.avatar_path or current_user.avatar_path) if teacher_rec else _avatar_url_for("user", current_user.id, current_user.avatar_path),
            "has_avatar": bool((teacher_rec.avatar_path if teacher_rec else None) or current_user.avatar_path),
        },
        "assigned_class": assigned_class_info,
        "classes": [{"id": c.id, "name": c.name, "capacity": c.capacity} for c in visible_classes],
        "subjects": [{"id": s.id, "name": s.name, "code": s.code} for s in visible_subjects],
        "class_subject_map": class_subj_map,
        "exams": [
            {
                "id": e.id,
                "name": e.name,
                "term_id": e.term_id,
                "start_date": e.start_date.isoformat() if e.start_date else (e.date.isoformat() if e.date else None),
                "end_date": e.end_date.isoformat() if e.end_date else (e.start_date.isoformat() if e.start_date else (e.date.isoformat() if e.date else None)),
                "date": e.date.isoformat() if e.date else (e.start_date.isoformat() if e.start_date else None),
                "venue": e.venue or "",
            }
            for e in all_exams
        ],
        "materials": [
            {
                "id": m.id,
                "title": m.title,
                "description": m.description,
                "filename": m.filename,
                "class_id": m.class_id,
                "class_name": class_map.get(m.class_id, "—"),
                "subject_id": m.subject_id,
                "subject_name": subj_map.get(m.subject_id, "—"),
                "teacher_id": m.teacher_id,
                "teacher_name": teacher_name_map.get(m.teacher_id, "School Staff"),
                "file_size": getattr(m, "file_size", None),
                "upload_date": m.upload_date.isoformat() if getattr(m, "upload_date", None) else None,
                "is_archived": bool(getattr(m, "is_archived", False)),
                "is_author": bool(teacher_rec and m.teacher_id == teacher_rec.id),
            }
            for m in materials
        ],
        "assignments": [
            {
                "id": a.id,
                "title": a.title,
                "description": a.description,
                "class_id": a.class_id,
                "class_name": class_map.get(a.class_id, "—"),
                "subject_id": a.subject_id,
                "subject_name": subj_map.get(a.subject_id, "—"),
                "teacher_id": a.teacher_id,
                "teacher_name": teacher_name_map.get(a.teacher_id, "School Staff"),
                "assignment_date": a.assignment_date.isoformat() if getattr(a, "assignment_date", None) else None,
                "deadline": a.deadline.isoformat() if a.deadline else None,
                "created_at": a.created_at.isoformat() if getattr(a, "created_at", None) else None,
                "has_attachment": bool(getattr(a, "attachment_path", None)),
                "attachment_name": getattr(a, "attachment_name", None),
                "attachment_type": getattr(a, "attachment_type", None),
                "allow_resubmission": bool(a.allow_resubmission if a.allow_resubmission is not None else True),
                "allow_late_submission": bool(a.allow_late_submission if a.allow_late_submission is not None else True),
                "allow_zip": bool(getattr(a, "allow_zip", False)),
                "max_marks": float(getattr(a, "max_marks", None) or 100.0),
                "max_file_size_mb": int(getattr(a, "max_file_size_mb", None) or 15),
                "max_attachments": int(getattr(a, "max_attachments", None) or 5),
                **_assignment_counts_for_teacher(a, school_id),
                "is_author": bool(teacher_rec and a.teacher_id == teacher_rec.id),
            }
            for a in assignments
        ],
        "classroom_notes": [
            {
                "id": n.id,
                "title": n.title,
                "description": n.description or "",
                "topic": n.topic or "",
                "class_id": n.class_id,
                "class_name": class_map.get(n.class_id, "—"),
                "subject_id": n.subject_id,
                "subject_name": subj_map.get(n.subject_id, "—"),
                "teacher_id": n.teacher_id,
                "teacher_name": teacher_name_map.get(n.teacher_id, "School Staff"),
                "has_attachment": bool(n.attachment_path),
                "attachment_name": n.attachment_name,
                "attachment_type": n.attachment_type,
                "file_size": n.file_size,
                "publication_date": n.publication_date.isoformat() if n.publication_date else None,
                "is_published": bool(n.is_published),
                "is_archived": bool(n.is_archived),
                "created_at": n.created_at.isoformat() if n.created_at else None,
                "is_author": bool(teacher_rec and n.teacher_id == teacher_rec.id),
            }
            for n in classroom_notes
        ],
        "announcements": [
            {
                "id": ann.id,
                "title": ann.title,
                "message": ann.message,
                "priority": getattr(ann, "priority", "Normal"),
                "created_at": ann.created_at.isoformat() if ann.created_at else None,
            }
            for ann in announcements
        ],
    })


@api.route("/teacher/attendance/<int:class_id>", methods=["GET", "POST"])
@login_required
def api_teacher_attendance(class_id):
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()
    school = db.session.get(School, school_id)
    school_today = get_school_today(school)
    school_class = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first_or_404()

    post_data = (request.get_json(silent=True) or {}) if request.method == "POST" else None
    if request.method == "POST":
        raw_date_str = post_data.get("date")
        if raw_date_str is None or str(raw_date_str).strip() == "":
            target_date = school_today
        else:
            try:
                target_date = datetime.datetime.strptime(str(raw_date_str).strip(), "%Y-%m-%d").date()
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid date format.", "code": "INVALID_ATTENDANCE_DATE"}), 400
    else:
        req_date_str = request.args.get("date")
        try:
            target_date = datetime.datetime.strptime(req_date_str, "%Y-%m-%d").date() if req_date_str else school_today
        except (ValueError, TypeError):
            target_date = school_today

    teacher_rec = None
    is_designated = False
    is_substitute = False
    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec:
            return jsonify({"error": "No teacher profile found for your account."}), 403

        designated_alloc = ClassTeacherAllocation.query.filter_by(
            school_id=school_id, class_id=class_id, status="active"
        ).first()
        designated_tid = designated_alloc.teacher_id if designated_alloc else school_class.class_teacher_id
        is_designated = bool(designated_tid is not None and designated_tid == teacher_rec.id)

        sub = SubstituteAllocation.query.filter(
            SubstituteAllocation.school_id == school_id,
            SubstituteAllocation.class_id == class_id,
            SubstituteAllocation.substitute_teacher_id == teacher_rec.id,
            SubstituteAllocation.is_active.is_(True),
            SubstituteAllocation.start_date <= target_date,
            SubstituteAllocation.end_date >= target_date,
        ).first()
        if sub:
            is_substitute = True

        if designated_tid is not None:
            if teacher_rec.id != designated_tid and not is_substitute:
                return jsonify({"error": "You are not the designated class teacher or active substitute for this class."}), 403
        else:
            assigned_cids, _, _ = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
            if class_id not in assigned_cids and not is_substitute:
                return jsonify({"error": "You are not the designated class teacher or active substitute for this class."}), 403

        if request.method == "POST":
            allowed, err_code, err_msg, err_status, effective_today = validate_teacher_attendance_date(
                target_date, school=school
            )
            if not allowed:
                return jsonify({
                    "error": err_msg,
                    "code": err_code,
                    "school_today": effective_today.isoformat(),
                }), err_status

    students = Student.query.filter_by(school_id=school_id, class_id=class_id).order_by(Student.first_name.asc()).all()

    if request.method == "GET":
        date_obj = target_date

        att_session = AttendanceSession.query.filter_by(
            school_id=school_id, class_id=class_id, date=date_obj
        ).first()
        existing_records = Attendance.query.filter_by(school_id=school_id, class_id=class_id, date=date_obj).all()
        already_recorded = bool(att_session is not None or len(existing_records) > 0)
        existing = {a.student_id: a.status for a in existing_records}
        existing_remarks = {a.student_id: (a.remarks or "") for a in existing_records}
        present_count = sum(1 for a in existing_records if a.status in ("Present", "Late"))
        absent_count = sum(1 for a in existing_records if a.status in ("Absent", "Sick", "Excused"))

        recorded_by_name = None
        updated_at_str = None
        recorder_uid = att_session.recorded_by_user_id if att_session else None
        if not recorder_uid and existing_records:
            recorder_uid = existing_records[0].recorded_by_id
        if recorder_uid:
            rec_teacher = Teacher.query.filter_by(school_id=school_id, user_id=recorder_uid).first()
            if rec_teacher:
                recorded_by_name = f"{rec_teacher.first_name} {rec_teacher.last_name}".strip()
            else:
                u = db.session.get(User, recorder_uid)
                if u:
                    recorded_by_name = u.username
        if att_session and att_session.updated_at:
            updated_at_str = att_session.updated_at.isoformat()
        elif existing_records and existing_records[0].updated_at:
            updated_at_str = existing_records[0].updated_at.isoformat()

        can_mark_date = bool(current_user.role != "teacher" or date_obj == school_today)

        return jsonify({
            "class_id": school_class.id,
            "class_name": school_class.name,
            "date": date_obj.isoformat(),
            "school_today": school_today.isoformat(),
            "can_mark_date": can_mark_date,
            "already_recorded": already_recorded,
            "session_id": att_session.id if att_session else None,
            "present_count": present_count,
            "absent_count": absent_count,
            "recorded_by_name": recorded_by_name,
            "updated_at": updated_at_str,
            "students": [
                {
                    "id": s.id,
                    "admission_no": s.admission_no,
                    "first_name": s.first_name,
                    "last_name": s.last_name,
                    "status": existing.get(s.id, "Present"),
                    "remarks": existing_remarks.get(s.id, ""),
                }
                for s in students
            ],
        })

    data = post_data or {}
    date_obj = target_date
    records = data.get("records") or data.get("attendance") or {}
    allow_edit = bool(data.get("allow_edit", False))

    att_session = AttendanceSession.query.filter_by(
        school_id=school_id, class_id=class_id, date=date_obj
    ).first()
    existing_records = Attendance.query.filter_by(
        school_id=school_id, class_id=class_id, date=date_obj
    ).all()
    already_exists = bool(att_session is not None or len(existing_records) > 0)

    def _already_saved_response():
        saved_present = sum(1 for a in existing_records if a.status in ("Present", "Late"))
        saved_absent = sum(1 for a in existing_records if a.status in ("Absent", "Sick", "Excused"))
        saved_at = (
            att_session.updated_at.isoformat()
            if (att_session and att_session.updated_at)
            else (existing_records[0].updated_at.isoformat() if (existing_records and existing_records[0].updated_at) else None)
        )
        return jsonify({
            "success": False,
            "code": "ATTENDANCE_ALREADY_SAVED",
            "error": "Daily attendance for this class and date has already been saved.",
            "message": "Daily attendance for this class and date has already been saved.",
            "already_recorded": True,
            "data": {
                "already_saved": True,
                "class_id": school_class.id,
                "class_name": school_class.name,
                "date": date_obj.isoformat(),
                "present_count": saved_present,
                "absent_count": saved_absent,
                "saved_at": saved_at,
            },
        }), 409

    if already_exists:
        if not allow_edit:
            return _already_saved_response()
        # Authorised correction check: teachers must be the designated class teacher, active substitute, or original recorder
        if current_user.role == "teacher" and teacher_rec:
            recorder_uid = att_session.recorded_by_user_id if att_session else (existing_records[0].recorded_by_id if existing_records else None)
            if recorder_uid and recorder_uid != current_user.id:
                if not is_designated and not is_substitute:
                    return jsonify({
                        "success": False,
                        "code": "ATTENDANCE_EDIT_FORBIDDEN",
                        "error": "This attendance register was recorded by another teacher. Only the original teacher, designated class teacher, active substitute, or an administrator may modify it.",
                    }), 403

    now_utc = utc_now()
    active_term = Term.query.filter_by(school_id=school_id, is_active=True).first()

    # Acquire DB-level unique session lock for new daily attendance submissions
    if not att_session:
        att_session = AttendanceSession(
            school_id=school_id,
            class_id=class_id,
            date=date_obj,
            academic_year_id=active_term.academic_year_id if active_term else None,
            term_id=active_term.id if active_term else None,
            recorded_by_user_id=current_user.id,
            total_students=len(students),
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.session.add(att_session)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            # Concurrent simultaneous submission hit uq_attendance_session_school_class_date
            att_session = AttendanceSession.query.filter_by(
                school_id=school_id, class_id=class_id, date=date_obj
            ).first()
            existing_records = Attendance.query.filter_by(
                school_id=school_id, class_id=class_id, date=date_obj
            ).all()
            return _already_saved_response()

    present_c = 0
    absent_c = 0
    remarks_map = data.get("remarks") or {}
    for s in students:
        status = records.get(str(s.id)) or records.get(s.id) or "Present"
        if status not in ("Present", "Absent", "Late", "Excused", "Sick"):
            status = "Present"
        if status in ("Present", "Late"):
            present_c += 1
        else:
            absent_c += 1

        student_remark = remarks_map.get(str(s.id)) or remarks_map.get(s.id)

        rec = Attendance.query.filter_by(school_id=school_id, student_id=s.id, date=date_obj).first()
        was_already_alerted = bool(rec and rec.status == status)

        if rec:
            rec.status = status
            if student_remark is not None:
                rec.remarks = student_remark
            rec.recorded_by_id = current_user.id
            rec.updated_at = now_utc
        else:
            db.session.add(
                Attendance(
                    school_id=school_id,
                    student_id=s.id,
                    class_id=class_id,
                    date=date_obj,
                    status=status,
                    remarks=student_remark,
                    recorded_by_id=current_user.id,
                    updated_at=now_utc,
                )
            )

        # Avoid duplicate alerts: only dispatch if entering Absent/Sick status anew
        if status in ("Absent", "Sick") and not was_already_alerted:
            parent_ids = set()
            if s.parent_id:
                parent_ids.add(s.parent_id)
            ps_links = ParentStudent.query.filter_by(school_id=school_id, student_id=s.id).all()
            for psl in ps_links:
                parent_ids.add(psl.parent_id)
            for pid in parent_ids:
                parent = db.session.get(Parent, pid)
                if parent and parent.user_id:
                    send_notification(
                        parent.user_id,
                        school_id,
                        f"Attendance Alert: {s.first_name} {s.last_name} was marked {status.lower()} on {date_obj.isoformat()}.",
                        "attendance",
                        entity_type="attendance",
                        entity_id=s.id,
                        destination_params={"child_id": s.id, "date": date_obj.isoformat()},
                    )

    att_session.present_count = present_c
    att_session.absent_count = absent_c
    att_session.total_students = len(students)
    att_session.updated_at = now_utc

    action_label = "updated" if already_exists else "saved"
    record_activity(
        "attendance",
        "attendance_corrected" if already_exists else "attendance_recorded",
        f"Attendance register {action_label} for {school_class.name} ({date_obj.isoformat()}) — {present_c} present, {absent_c} absent.",
        school_id=school_id,
        target_type="class",
        target_id=school_class.name,
        commit=False,
    )
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing_records = Attendance.query.filter_by(
            school_id=school_id, class_id=class_id, date=date_obj
        ).all()
        return _already_saved_response()

    return jsonify({
        "success": True,
        "message": f"Attendance register {action_label} for {school_class.name} ({date_obj.isoformat()}).",
        "already_recorded": True,
        "session_id": att_session.id,
        "saved": len(students),
        "present_count": present_c,
        "absent_count": absent_c,
    })


# ══════════════════════════════════════════════════════════════════
#  PHASE 0009 — ASSIGNMENT SUBMISSION, GRADING & NOTIFICATION HELPERS
# ══════════════════════════════════════════════════════════════════

_PREVIEWABLE_SUBMISSION_EXTS = {"pdf", "png", "jpg", "jpeg"}


def _send_notification_dedup(
    user_id: int | None,
    school_id: int,
    message: str,
    notif_type: str,
    *,
    entity_type: str | None = None,
    entity_id: int | None = None,
    destination: str | None = None,
    destination_params: dict | None = None,
) -> bool:
    """Queue a notification only if an identical (school_id, user_id, type, message) does not already exist."""
    if not user_id or not school_id or not message:
        return False
    metadata = build_notification_metadata(
        entity_type=entity_type,
        entity_id=entity_id,
        destination=destination,
        destination_params=destination_params,
    )
    encoded_msg = encode_notification_message(message, metadata)
    candidates = [encoded_msg] if encoded_msg == message else [encoded_msg, message]
    exists = Notification.query.filter(
        Notification.school_id == school_id,
        Notification.user_id == user_id,
        Notification.type == notif_type,
        Notification.message.in_(candidates),
    ).first()
    if exists:
        return False
    send_notification(
        user_id,
        school_id,
        message,
        notif_type,
        entity_type=entity_type,
        entity_id=entity_id,
        destination=destination,
        destination_params=destination_params,
    )
    return True


def _parse_bool_flag(val, default: bool) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _assignment_allowed_extensions(assignment: Assignment | None) -> set[str]:
    base = set(
        current_app.config.get(
            "SUBMISSION_ALLOWED_EXTENSIONS",
            {"pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "jpg", "jpeg", "png"},
        )
    )
    allow_zip = bool(getattr(assignment, "allow_zip", False)) or bool(
        current_app.config.get("SUBMISSION_ALLOW_ZIP", False)
    )
    if allow_zip:
        base.add("zip")
    return base


def _assignment_max_file_bytes(assignment: Assignment | None) -> int:
    cfg_max = int(current_app.config.get("SUBMISSION_MAX_BYTES", 15 * 1024 * 1024))
    mb = getattr(assignment, "max_file_size_mb", None) if assignment else None
    if mb and int(mb) > 0:
        return min(int(mb) * 1024 * 1024, max(cfg_max, int(mb) * 1024 * 1024))
    return cfg_max


def _assignment_deadline_dt(assignment: Assignment | None) -> datetime.datetime | None:
    if not assignment or not assignment.deadline:
        return None
    dl = assignment.deadline
    if dl.tzinfo is not None:
        dl = dl.replace(tzinfo=None)
    # Treat date-only midnight deadlines as end-of-day (23:59:59)
    if dl.hour == 0 and dl.minute == 0 and dl.second == 0:
        dl = dl.replace(hour=23, minute=59, second=59)
    return dl


def _now_naive_utc() -> datetime.datetime:
    now = utc_now()
    return now.replace(tzinfo=None) if now.tzinfo is not None else now


def _can_student_resubmit(assignment: Assignment, latest_sub: Submission | None) -> bool:
    now = _now_naive_utc()
    dl = _assignment_deadline_dt(assignment)
    is_past_due = bool(dl and now > dl)
    allow_late = bool(assignment.allow_late_submission if assignment.allow_late_submission is not None else True)

    if latest_sub is None:
        return (not is_past_due) or allow_late

    sub_status = (latest_sub.status or "submitted").lower()
    if sub_status == "returned" or bool(latest_sub.allow_resubmit):
        return True
    if sub_status == "graded" or latest_sub.marks is not None:
        return False
    allow_resub = bool(assignment.allow_resubmission if assignment.allow_resubmission is not None else True)
    if not allow_resub:
        return False
    return (not is_past_due) or allow_late


def _compute_student_assignment_category(assignment: Assignment, latest_sub: Submission | None) -> str:
    now = _now_naive_utc()
    dl = _assignment_deadline_dt(assignment)
    if latest_sub is not None:
        sub_status = (latest_sub.status or "submitted").lower()
        if sub_status == "graded" or latest_sub.marks is not None:
            return "graded"
        if sub_status == "returned":
            return "pending"
        return "submitted"
    if dl and now > dl:
        return "overdue"
    if dl and (dl - now) <= datetime.timedelta(hours=72):
        return "pending"
    return "upcoming"


def _serialize_submission(sub: Submission, assignment: Assignment | None = None) -> dict:
    a = assignment or sub.assignment
    max_marks = float(getattr(a, "max_marks", None) or 100.0) if a else 100.0
    grade_val = None
    grade_desc = None
    if sub.marks is not None and max_marks > 0:
        pct = max(0.0, min(100.0, (float(sub.marks) / max_marks) * 100.0))
        sub_scale = resolve_grading_scale(
            school_class=(a.school_class if a else None),
            school_id=sub.school_id,
        )
        g_info = evaluate_grade(pct, scale=sub_scale)
        grade_val = g_info["grade"]
        grade_desc = g_info["description"]

    attachments_payload = []
    if sub.attachments:
        for att in sub.attachments:
            ext = (att.file_type or "").lower()
            previewable = ext in _PREVIEWABLE_SUBMISSION_EXTS
            attachments_payload.append({
                "id": att.id,
                "file_name": att.file_name,
                "file_type": ext,
                "content_type": att.content_type or "application/octet-stream",
                "file_size": att.file_size,
                "previewable": previewable,
                "download_url": f"/api/submissions/{sub.id}/files/{att.id}",
                "preview_url": f"/api/submissions/{sub.id}/files/{att.id}?inline=1" if previewable else None,
            })
    elif sub.file_path:
        fname = sub.file_name or os.path.basename(sub.file_path.split("?")[0])
        ext = (sub.file_type or (fname.rsplit(".", 1)[1].lower() if "." in fname else "")).lower()
        previewable = ext in _PREVIEWABLE_SUBMISSION_EXTS
        attachments_payload.append({
            "id": None,
            "file_name": fname,
            "file_type": ext,
            "content_type": "application/octet-stream",
            "file_size": sub.file_size,
            "previewable": previewable,
            "download_url": f"/api/submissions/{sub.id}/download",
            "preview_url": f"/api/submissions/{sub.id}/download?inline=1" if previewable else None,
        })

    return {
        "id": sub.id,
        "assignment_id": sub.assignment_id,
        "student_id": sub.student_id,
        "file_path": sub.file_path,
        "file_name": sub.file_name or (attachments_payload[0]["file_name"] if attachments_payload else None),
        "comment": sub.comment or "",
        "status": sub.status or ("graded" if sub.marks is not None else "submitted"),
        "is_late": bool(sub.is_late),
        "version_number": int(sub.version_number or 1),
        "is_latest": bool(sub.is_latest if sub.is_latest is not None else True),
        "allow_resubmit": bool(sub.allow_resubmit),
        "submitted_at": sub.submitted_at.isoformat() if sub.submitted_at else None,
        "marks": sub.marks,
        "max_marks": max_marks,
        "grade": grade_val,
        "grade_description": grade_desc,
        "feedback": sub.feedback or "",
        "graded_at": sub.graded_at.isoformat() if sub.graded_at else None,
        "returned_at": sub.returned_at.isoformat() if sub.returned_at else None,
        "receipt_code": sub.receipt_code or f"SUB-{sub.school_id}-{sub.assignment_id}-{sub.id}",
        "receipt_url": f"/api/submissions/{sub.id}/receipt",
        "attachments": attachments_payload,
    }


def _get_student_and_parent_user_ids(student: Student, school_id: int) -> tuple[int | None, list[int]]:
    stu_user = _get_record_user(student)
    if not stu_user:
        stu_user = User.query.filter_by(school_id=school_id, username=student.admission_no, role="student").first()
    stu_uid = stu_user.id if stu_user else None

    parent_uids: list[int] = []
    seen_p = set()
    links = ParentStudent.query.filter_by(school_id=school_id, student_id=student.id).all()
    for lk in links:
        if lk.parent and lk.parent.school_id == school_id and lk.parent.user_id and lk.parent.user_id not in seen_p:
            seen_p.add(lk.parent.user_id)
            parent_uids.append(lk.parent.user_id)
    if student.parent_id:
        p = Parent.query.filter_by(id=student.parent_id, school_id=school_id).first()
        if p and p.user_id and p.user_id not in seen_p:
            seen_p.add(p.user_id)
            parent_uids.append(p.user_id)
    return stu_uid, parent_uids


def _emit_deadline_notifications_for_student(
    student: Student,
    assignments: list[Assignment],
    latest_by_aid: dict[int, Submission],
    school_id: int,
) -> bool:
    """Emit deduplicated upcoming-deadline (<=48h) and overdue/missing-submission notifications."""
    now = _now_naive_utc()
    stu_uid, parent_uids = _get_student_and_parent_user_ids(student, school_id)
    created_any = False

    for a in assignments:
        if a.id in latest_by_aid:
            continue
        dl = _assignment_deadline_dt(a)
        if not dl:
            continue
        dl_label = a.deadline.strftime("%Y-%m-%d") if a.deadline else ""
        if now > dl:
            if stu_uid:
                if _send_notification_dedup(
                    stu_uid,
                    school_id,
                    f"Overdue assignment: '{a.title}' (due {dl_label}) has not been submitted yet.",
                    "assignment_overdue",
                    entity_type="assignment",
                    entity_id=a.id,
                ):
                    created_any = True
            for p_uid in parent_uids:
                if _send_notification_dedup(
                    p_uid,
                    school_id,
                    f"Missing assignment submission: {student.full_name} has not submitted '{a.title}' (due {dl_label}).",
                    "assignment_missing",
                    entity_type="assignment",
                    entity_id=a.id,
                    destination_params={"child_id": student.id},
                ):
                    created_any = True
        elif (dl - now) <= datetime.timedelta(hours=48):
            if stu_uid:
                if _send_notification_dedup(
                    stu_uid,
                    school_id,
                    f"Upcoming assignment deadline: '{a.title}' is due on {dl_label}.",
                    "assignment_deadline",
                    entity_type="assignment",
                    entity_id=a.id,
                ):
                    created_any = True
            for p_uid in parent_uids:
                if _send_notification_dedup(
                    p_uid,
                    school_id,
                    f"Upcoming deadline for {student.full_name}: '{a.title}' is due on {dl_label}.",
                    "assignment_deadline",
                    entity_type="assignment",
                    entity_id=a.id,
                    destination_params={"child_id": student.id},
                ):
                    created_any = True

    return created_any


def _assignment_counts_for_teacher(assignment: Assignment, school_id: int) -> dict:
    class_students = Student.query.filter_by(
        school_id=school_id, class_id=assignment.class_id, status="active"
    ).all()
    total_students = len(class_students)
    all_subs = (
        Submission.query.filter_by(school_id=school_id, assignment_id=assignment.id)
        .order_by(Submission.version_number.desc(), Submission.id.desc())
        .all()
    )
    latest_by_sid: dict[int, Submission] = {}
    for sub in all_subs:
        if sub.student_id not in latest_by_sid:
            latest_by_sid[sub.student_id] = sub

    submitted_count = len(latest_by_sid)
    pending_count = max(0, total_students - submitted_count)
    graded_count = sum(1 for s in latest_by_sid.values() if (s.status == "graded" or s.marks is not None))
    late_count = sum(1 for s in latest_by_sid.values() if bool(s.is_late))
    returned_count = sum(1 for s in latest_by_sid.values() if s.status == "returned")
    return {
        "total_students": total_students,
        "submissions_count": submitted_count,
        "pending_count": pending_count,
        "graded_count": graded_count,
        "late_count": late_count,
        "returned_count": returned_count,
    }


@api.route("/teacher/assignments", methods=["POST"])
@login_required
def api_teacher_create_assignment():
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.form if request.form else (request.get_json(silent=True) or {})

    title = (data.get("title") or "").strip()
    description = (data.get("description") or "").strip()
    class_id = data.get("class_id")
    subject_id = data.get("subject_id")
    assignment_date_str = data.get("assignment_date")
    due_date = data.get("due_date") or data.get("deadline")

    if not all([title, description, class_id, subject_id, due_date]):
        return jsonify({"error": "Title, description, class, subject, and due date are required."}), 400

    try:
        class_id = int(class_id)
        subject_id = int(subject_id)
        due_str = str(due_date).strip()
        if len(due_str) > 10:
            due_dt = datetime.datetime.fromisoformat(due_str.replace("Z", ""))
        else:
            due_dt = datetime.datetime.strptime(due_str, "%Y-%m-%d")
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid class, subject, or due date."}), 400

    assignment_date = datetime.date.today()
    if assignment_date_str:
        try:
            assignment_date = datetime.datetime.strptime(str(assignment_date_str)[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            pass

    allow_resubmission = _parse_bool_flag(data.get("allow_resubmission"), True)
    allow_late_submission = _parse_bool_flag(data.get("allow_late_submission"), True)
    allow_zip = _parse_bool_flag(data.get("allow_zip"), False)
    try:
        max_marks = float(data.get("max_marks") or 100.0)
        if max_marks <= 0 or max_marks > 1000:
            return jsonify({"error": "Maximum marks must be between 1 and 1000."}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid maximum marks value."}), 400
    try:
        max_file_size_mb = int(data.get("max_file_size_mb") or 15)
        max_file_size_mb = max(1, min(50, max_file_size_mb))
    except (ValueError, TypeError):
        max_file_size_mb = 15
    try:
        max_attachments = int(data.get("max_attachments") or 5)
        max_attachments = max(1, min(10, max_attachments))
    except (ValueError, TypeError):
        max_attachments = 5

    if not SchoolClass.query.filter_by(id=class_id, school_id=school_id).first():
        return jsonify({"error": "Invalid class."}), 404
    subj_obj = Subject.query.filter_by(id=subject_id, school_id=school_id).first()
    if not subj_obj:
        return jsonify({"error": "Invalid subject."}), 404

    teacher_rec = None
    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec:
            return jsonify({"error": "No teacher profile found for your account."}), 403
        assigned_cids, assigned_sids, class_subj_map = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
        if class_id not in assigned_cids:
            return jsonify({"error": "You are not authorized to create assignments for this class."}), 403
        class_subjects = class_subj_map.get(class_id, [])
        if class_subjects and subject_id not in class_subjects:
            return jsonify({"error": "You are not assigned to teach this subject in this class."}), 403

    # File attachment processing (up to 10MB via direct server upload OR verified client upload for >4MB)
    attachment_path = None
    attachment_name = None
    attachment_type = None

    uploaded_blob_url = (data.get("uploaded_blob_url") or "").strip()
    uploaded_file = request.files.get("file") or request.files.get("attachment")
    if uploaded_blob_url:
        orig_name = (data.get("uploaded_file_name") or "").strip() or os.path.basename(uploaded_blob_url.split("?")[0])
        try:
            ext, _ = storage_service.validate_upload_metadata(orig_name, None, max_bytes=10 * 1024 * 1024)
            verified = storage_service.verify_private_blob(
                uploaded_blob_url,
                school_id=school_id,
                category="assignments",
                max_bytes=10 * 1024 * 1024,
            )
            attachment_path = verified["stored_ref"]
            attachment_name = orig_name
            attachment_type = ext
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        except storage_service.StorageFileNotFoundError as fnf:
            return jsonify({"error": str(fnf)}), 404
        except storage_service.StorageConfigurationError as sce:
            return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
        except storage_service.StorageError as se:
            return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502
    elif uploaded_file and uploaded_file.filename:
        try:
            stored = storage_service.upload_file(
                uploaded_file,
                school_id=school_id,
                category="assignments",
                max_bytes=10 * 1024 * 1024,
                local_dir=current_app.config.get("ASSIGNMENT_UPLOAD") or current_app.config.get("UPLOAD_FOLDER"),
            )
            attachment_path = stored["stored_ref"]
            attachment_name = stored["original_name"]
            attachment_type = stored["ext"]
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        except storage_service.StorageConfigurationError as sce:
            return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
        except storage_service.StorageError as se:
            return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502

    a = Assignment(
        school_id=school_id,
        title=title,
        description=description,
        class_id=class_id,
        subject_id=subject_id,
        teacher_id=teacher_rec.id if teacher_rec else None,
        assignment_date=assignment_date,
        deadline=due_dt,
        attachment_path=attachment_path,
        attachment_name=attachment_name,
        attachment_type=attachment_type,
        allow_resubmission=allow_resubmission,
        allow_late_submission=allow_late_submission,
        allow_zip=allow_zip,
        max_marks=max_marks,
        max_file_size_mb=max_file_size_mb,
        max_attachments=max_attachments,
    )
    try:
        db.session.add(a)
        db.session.flush()

        # Notify all active students in the class and their linked parents (deduplicated)
        due_label = due_dt.strftime("%Y-%m-%d")
        class_students = Student.query.filter_by(school_id=school_id, class_id=class_id, status="active").all()
        notified_parents = set()
        for stu in class_students:
            stu_uid, p_uids = _get_student_and_parent_user_ids(stu, school_id)
            if stu_uid:
                _send_notification_dedup(
                    stu_uid,
                    school_id,
                    f"New {subj_obj.name} assignment: '{title}' (Due: {due_label}).",
                    "assignment",
                    entity_type="assignment",
                    entity_id=a.id,
                )
            for p_uid in p_uids:
                key = (p_uid, stu.id)
                if key not in notified_parents:
                    notified_parents.add(key)
                    _send_notification_dedup(
                        p_uid,
                        school_id,
                        f"New {subj_obj.name} assignment for {stu.full_name}: '{title}' (Due: {due_label}).",
                        "assignment",
                        entity_type="assignment",
                        entity_id=a.id,
                        destination_params={"child_id": stu.id},
                    )

        record_activity(
            "assignment",
            "assignment_created",
            f"Assignment '{title}' created for class ID {class_id}.",
            school_id=school_id,
            target_type="assignment",
            target_id=title,
            commit=False,
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        if attachment_path:
            storage_service.delete_file(
                attachment_path,
                local_dirs=[current_app.config.get("ASSIGNMENT_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
            )
        current_app.logger.exception("Failed to save assignment record: %s", exc)
        return jsonify({"error": "Failed to save assignment. Please try again."}), 500
    return jsonify({"message": "Assignment created successfully.", "id": a.id}), 201


@api.route("/teacher/assignments/<int:assignment_id>/settings", methods=["PATCH", "PUT"])
@login_required
def api_teacher_update_assignment_settings(assignment_id: int):
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()
    a = Assignment.query.filter_by(id=assignment_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec or a.teacher_id != teacher_rec.id:
            return jsonify({"error": "Only the authoring teacher or administrator can update assignment settings."}), 403

    data = request.get_json(silent=True) or request.form
    if "allow_resubmission" in data:
        a.allow_resubmission = _parse_bool_flag(data.get("allow_resubmission"), True)
    if "allow_late_submission" in data:
        a.allow_late_submission = _parse_bool_flag(data.get("allow_late_submission"), True)
    if "allow_zip" in data:
        a.allow_zip = _parse_bool_flag(data.get("allow_zip"), False)
    if "max_marks" in data and data.get("max_marks") not in (None, ""):
        try:
            mm = float(data.get("max_marks"))
            if mm <= 0 or mm > 1000:
                return jsonify({"error": "Maximum marks must be between 1 and 1000."}), 400
            a.max_marks = mm
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid maximum marks."}), 400
    if "max_file_size_mb" in data and data.get("max_file_size_mb") not in (None, ""):
        try:
            a.max_file_size_mb = max(1, min(50, int(data.get("max_file_size_mb"))))
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid file size limit."}), 400
    if "due_date" in data or "deadline" in data:
        raw_dl = (data.get("due_date") or data.get("deadline") or "").strip()
        if raw_dl:
            try:
                a.deadline = (
                    datetime.datetime.fromisoformat(raw_dl.replace("Z", ""))
                    if len(raw_dl) > 10
                    else datetime.datetime.strptime(raw_dl, "%Y-%m-%d")
                )
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid deadline date format."}), 400

    db.session.commit()
    return jsonify({
        "message": "Assignment settings updated.",
        "assignment": {
            "id": a.id,
            "allow_resubmission": bool(a.allow_resubmission),
            "allow_late_submission": bool(a.allow_late_submission),
            "allow_zip": bool(a.allow_zip),
            "max_marks": float(a.max_marks or 100.0),
            "max_file_size_mb": int(a.max_file_size_mb or 15),
            "deadline": a.deadline.isoformat() if a.deadline else None,
        },
    })


@api.route("/assignments/<int:assignment_id>/attachment", methods=["GET"])
@login_required
def api_download_assignment_attachment(assignment_id: int):
    school_id = get_current_school_id()
    assignment = Assignment.query.filter_by(id=assignment_id, school_id=school_id).first_or_404()
    if not assignment.attachment_path:
        return jsonify({"error": "No attachment for this assignment."}), 404

    authorized = False
    if current_user.role == "admin":
        authorized = True
    elif current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if teacher_rec and assignment.teacher_id == teacher_rec.id:
            authorized = True
    elif current_user.role == "student":
        student_rec = _resolve_current_student(school_id)
        if student_rec and student_rec.class_id == assignment.class_id:
            authorized = True
    elif current_user.role == "parent":
        parent_rec = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if parent_rec:
            links = ParentStudent.query.filter_by(school_id=school_id, parent_id=parent_rec.id).all()
            for lk in links:
                if lk.student and lk.student.school_id == school_id and lk.student.class_id == assignment.class_id:
                    authorized = True
                    break

    if not authorized:
        return jsonify({"error": "You are not authorized to download this assignment attachment."}), 403

    try:
        file_buf, content_type = storage_service.download_file(
            assignment.attachment_path,
            local_dirs=[current_app.config.get("ASSIGNMENT_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
        )
    except storage_service.StorageFileNotFoundError:
        return jsonify({"error": "Attachment file not found in storage."}), 404
    except storage_service.StorageError as se:
        return jsonify({"error": str(se)}), 502

    inline = request.args.get("inline") in ("1", "true")
    return send_file(
        file_buf,
        mimetype=content_type,
        as_attachment=not inline,
        download_name=assignment.attachment_name or os.path.basename(assignment.attachment_path),
    )


@api.route("/teacher/submissions/<int:assignment_id>", methods=["GET"])
@login_required
def api_teacher_submissions(assignment_id):
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()
    assignment = Assignment.query.filter_by(id=assignment_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec or (assignment.teacher_id and assignment.teacher_id != teacher_rec.id):
            return jsonify({"error": "You are not authorized to view submissions for this assignment."}), 403

    all_subs = (
        Submission.query.filter_by(school_id=school_id, assignment_id=assignment_id)
        .order_by(Submission.version_number.desc(), Submission.id.desc())
        .all()
    )
    class_students = (
        Student.query.filter_by(school_id=school_id, class_id=assignment.class_id, status="active")
        .order_by(Student.last_name.asc(), Student.first_name.asc())
        .all()
    )
    student_map = {s.id: s for s in Student.query.filter_by(school_id=school_id).all()}

    history_by_sid: dict[int, list[Submission]] = {}
    for sub in all_subs:
        history_by_sid.setdefault(sub.student_id, []).append(sub)

    latest_subs: list[dict] = []
    for sid, subs_list in history_by_sid.items():
        latest = subs_list[0]
        stu = student_map.get(sid)
        item = _serialize_submission(latest, assignment)
        item["student_name"] = f"{stu.full_name} ({stu.admission_no})" if stu else "—"
        item["admission_no"] = stu.admission_no if stu else ""
        item["history_count"] = len(subs_list)
        item["history"] = [_serialize_submission(h, assignment) for h in subs_list]
        latest_subs.append(item)

    student_roster = []
    for stu in class_students:
        stu_hist = history_by_sid.get(stu.id, [])
        latest = stu_hist[0] if stu_hist else None
        student_roster.append({
            "student_id": stu.id,
            "student_name": stu.full_name,
            "admission_no": stu.admission_no,
            "avatar_url": _avatar_url_for("student", stu.id, _record_avatar_path(stu)),
            "status": (latest.status or ("graded" if latest.marks is not None else "submitted")) if latest else "not_submitted",
            "is_late": bool(latest.is_late) if latest else False,
            "latest_submission": _serialize_submission(latest, assignment) if latest else None,
            "history": [_serialize_submission(h, assignment) for h in stu_hist],
        })

    counts = _assignment_counts_for_teacher(assignment, school_id)
    return jsonify({
        "assignment": {
            "id": assignment.id,
            "title": assignment.title,
            "description": assignment.description or "",
            "deadline": assignment.deadline.isoformat() if assignment.deadline else None,
            "max_marks": float(assignment.max_marks or 100.0),
            "allow_resubmission": bool(assignment.allow_resubmission if assignment.allow_resubmission is not None else True),
            "allow_late_submission": bool(assignment.allow_late_submission if assignment.allow_late_submission is not None else True),
            "allow_zip": bool(assignment.allow_zip),
            "max_file_size_mb": int(assignment.max_file_size_mb or 15),
            "max_attachments": int(assignment.max_attachments or 5),
            **counts,
        },
        "submissions": latest_subs,
        "student_roster": student_roster,
    })


@api.route("/teacher/grade/<int:submission_id>", methods=["POST"])
@login_required
def api_teacher_grade_submission(submission_id):
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()
    sub = Submission.query.filter_by(id=submission_id, school_id=school_id).first_or_404()
    assignment = Assignment.query.filter_by(id=sub.assignment_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec:
            return jsonify({"error": "Only the authoring teacher or administrator can grade this submission."}), 403
        if assignment.teacher_id and assignment.teacher_id != teacher_rec.id:
            return jsonify({"error": "Only the authoring teacher or administrator can grade this submission."}), 403
        if not assignment.teacher_id:
            assigned_cids, _, _ = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
            if assignment.class_id not in assigned_cids:
                return jsonify({"error": "You are not assigned to teach this class."}), 403

    if sub.is_latest is False:
        return jsonify({"error": "Cannot grade or return a superseded submission version. Please grade the student's latest version."}), 400

    data = request.get_json(silent=True) or request.form
    action = (data.get("action") or "grade").strip().lower()
    feedback = (data.get("feedback") or "").strip()
    max_marks = float(assignment.max_marks or 100.0)

    if action == "return":
        sub.status = "returned"
        sub.feedback = feedback
        sub.allow_resubmit = True
        sub.returned_at = utc_now()
        if data.get("marks") not in (None, ""):
            try:
                m_val = float(data.get("marks"))
                if m_val < 0 or m_val > max_marks:
                    return jsonify({"error": f"Marks must be between 0 and {max_marks:g}."}), 400
                sub.marks = m_val
            except (ValueError, TypeError):
                return jsonify({"error": "Valid numeric marks are required."}), 400
        action_msg = "Submission returned to student for correction."
    else:
        try:
            marks = float(data.get("marks"))
        except (ValueError, TypeError):
            return jsonify({"error": "Valid numeric marks are required."}), 400
        if marks < 0 or marks > max_marks:
            return jsonify({"error": f"Marks must be between 0 and {max_marks:g}."}), 400
        sub.marks = marks
        sub.feedback = feedback
        sub.status = "graded"
        sub.graded_at = utc_now()
        sub.graded_by_user_id = current_user.id
        if "allow_resubmit" in data:
            sub.allow_resubmit = _parse_bool_flag(data.get("allow_resubmit"), False)
        action_msg = "Submission graded successfully."

    # Notify student and linked parents (deduplicated)
    stu = db.session.get(Student, sub.student_id)
    if stu and stu.school_id == school_id:
        stu_uid, parent_uids = _get_student_and_parent_user_ids(stu, school_id)
        if action == "return":
            stu_msg = f"Assignment '{assignment.title}' was returned for correction.{' Feedback: ' + feedback[:120] if feedback else ''}"
            par_msg = f"{stu.full_name}'s assignment '{assignment.title}' was returned for correction by the teacher."
            n_type = "assignment_returned"
        else:
            pct = max(0.0, min(100.0, (float(sub.marks) / max_marks) * 100.0))
            sub_scale = resolve_grading_scale(
                school_class=assignment.school_class,
                school_id=school_id,
            )
            g_info = evaluate_grade(pct, scale=sub_scale)
            grade_str = f"Grade {g_info['grade']} - {g_info['description']}"
            stu_msg = f"Assignment '{assignment.title}' graded: {sub.marks:g}/{max_marks:g} ({grade_str}).{' Feedback: ' + feedback[:100] if feedback else ''}"
            par_msg = f"{stu.full_name}'s assignment '{assignment.title}' has been graded: {sub.marks:g}/{max_marks:g} ({grade_str})."
            n_type = "assignment_graded"

        if stu_uid:
            _send_notification_dedup(
                stu_uid,
                school_id,
                stu_msg,
                n_type,
                entity_type="assignment",
                entity_id=assignment.id,
                destination_params={"submission_id": sub.id},
            )
        for p_uid in parent_uids:
            _send_notification_dedup(
                p_uid,
                school_id,
                par_msg,
                n_type,
                entity_type="assignment",
                entity_id=assignment.id,
                destination_params={"child_id": stu.id, "submission_id": sub.id},
            )

    record_activity(
        "academic",
        "submission_returned" if action == "return" else "submission_graded",
        f"Submission #{sub.id} for '{assignment.title}' {'returned for correction' if action == 'return' else f'graded ({sub.marks}/{max_marks})'}.",
        school_id=school_id,
        target_type="submission",
        target_id=str(sub.id),
        commit=False,
    )
    db.session.commit()
    return jsonify({
        "message": action_msg,
        "submission": _serialize_submission(sub, assignment),
    })


@api.route("/teacher/results/<int:class_id>/<int:subject_id>/<int:exam_id>", methods=["GET", "POST"])
@login_required
def api_teacher_results(class_id, subject_id, exam_id):
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()

    target_cls = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first()
    if not target_cls:
        return jsonify({"error": "Invalid class."}), 404
    subject = Subject.query.filter_by(id=subject_id, school_id=school_id).first_or_404()
    exam = Exam.query.filter_by(id=exam_id, school_id=school_id).first_or_404()
    sheet_scale = resolve_grading_scale(exam=exam, school_class=target_cls, school_id=school_id)
    sheet_scale_label = "ECZ GCE (1–9)" if sheet_scale == SCALE_ECZ_GCE else "ECZ CBC (1–5)"

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec:
            return jsonify({"error": "No teacher profile found for your account."}), 403
        assigned_cids, assigned_sids, class_subj_map = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
        if class_id not in assigned_cids:
            return jsonify({"error": "You are not authorized to enter marks for this class."}), 403
        class_subjects = class_subj_map.get(class_id, [])
        if class_subjects and subject_id not in class_subjects:
            return jsonify({"error": "You are not assigned to teach this subject in this class."}), 403

    students = Student.query.filter_by(school_id=school_id, class_id=class_id).order_by(Student.first_name.asc()).all()

    if request.method == "GET":
        existing = {
            r.student_id: {
                "marks": r.marks,
                "status": getattr(r, "status", "published") or "published",
                "remarks": getattr(r, "remarks", "") or "",
            }
            for r in Result.query.filter_by(school_id=school_id, subject_id=subject_id, exam_id=exam_id).all()
        }
        overall_status = "unrecorded"
        if existing:
            statuses = [v["status"] for v in existing.values()]
            if all(st == "published" for st in statuses):
                overall_status = "published"
            elif any(st == "submitted" for st in statuses):
                overall_status = "submitted"
            else:
                overall_status = "draft"

        return jsonify({
            "subject_name": subject.name,
            "exam_name": exam.name,
            "grading_scale": sheet_scale,
            "grading_scale_label": sheet_scale_label,
            "scale_legend": get_grading_scale_legend(sheet_scale),
            "overall_status": overall_status,
            "students": [
                (lambda g_eval: {
                    "id": s.id,
                    "admission_no": s.admission_no,
                    "first_name": s.first_name,
                    "last_name": s.last_name,
                    "marks": existing[s.id]["marks"] if s.id in existing else "",
                    "remarks": existing[s.id]["remarks"] if s.id in existing else "",
                    "status": existing[s.id]["status"] if s.id in existing else "draft",
                    "grade": g_eval["grade"] if g_eval else "—",
                    "grade_description": g_eval["description"] if g_eval else "—",
                })(evaluate_grade(existing[s.id]["marks"], scale=sheet_scale) if s.id in existing else None)
                for s in students
            ],
        })

    data = request.get_json(silent=True) or {}
    marks_map = data.get("marks") or {}
    remarks_map = data.get("remarks") or {}
    action = data.get("action") or "submit_for_approval"
    target_status = "draft" if action == "save_draft" else "submitted"
    saved_count = 0
    student_ids = [s.id for s in students]

    # Lock check: Teachers cannot modify batches that are currently under review or already published
    if current_user.role == "teacher":
        locked_res = Result.query.filter(
            Result.school_id == school_id,
            Result.subject_id == subject_id,
            Result.exam_id == exam_id,
            Result.student_id.in_(student_ids),
            Result.status.in_(["submitted", "published"]),
        ).first()
        if locked_res:
            if locked_res.status == "submitted":
                return jsonify({
                    "error": "This examination batch is currently submitted for administrator review and locked. Contact your school administrator to request revisions."
                }), 403
            elif locked_res.status == "published":
                return jsonify({
                    "error": "These examination marks have already been approved and published. Published results cannot be modified without administrator authorization."
                }), 403

    if not marks_map and target_status == "submitted":
        existing_res_list = Result.query.filter(
            Result.school_id == school_id,
            Result.subject_id == subject_id,
            Result.exam_id == exam_id,
            Result.student_id.in_(student_ids),
        ).all()
        for r in existing_res_list:
            r.status = "submitted"
            saved_count += 1

    for s in students:
        raw_val = marks_map.get(str(s.id), marks_map.get(s.id))
        if raw_val is None or raw_val == "":
            continue
        try:
            score = validate_exam_score(raw_val)
        except ValueError:
            return jsonify({"error": f"Marks for {s.first_name} must be a valid number between 0 and 100."}), 400

        student_remark = remarks_map.get(str(s.id)) or remarks_map.get(s.id)

        existing_res = Result.query.filter_by(
            school_id=school_id, student_id=s.id, subject_id=subject_id, exam_id=exam_id
        ).first()
        if existing_res:
            existing_res.marks = score
            existing_res.status = target_status
            if student_remark is not None:
                existing_res.remarks = student_remark
        else:
            db.session.add(
                Result(
                    school_id=school_id,
                    student_id=s.id,
                    subject_id=subject_id,
                    exam_id=exam_id,
                    marks=score,
                    status=target_status,
                    remarks=student_remark,
                )
            )
        saved_count += 1

    if target_status == "submitted" and saved_count == 0:
        return jsonify({"error": "Cannot submit an empty examination batch for approval. Please enter at least one mark."}), 400

    status_label = "draft saved" if target_status == "draft" else "submitted for administrator review"
    record_activity(
        "exam",
        "results_recorded",
        f"Examination marks ({status_label}) for {subject.name} ({exam.name}) — {saved_count} student record(s).",
        school_id=school_id,
        target_type="exam",
        target_id=exam.name,
        commit=False,
    )
    if target_status == "submitted":
        # FIX 2: Notify all active school administrators (deduplicated, school-scoped)
        admin_uids = resolve_active_school_admin_user_ids(
            school_id,
            exclude_user_id=current_user.id if current_user.role == "admin" else None,
        )
        for admin_uid in admin_uids:
            _send_notification_dedup(
                admin_uid,
                school_id,
                f"New exam marks submitted for approval: {subject.name} ({exam.name}) - {saved_count} student(s).",
                "exam",
                entity_type="exam",
                entity_id=exam.id,
            )
    db.session.commit()
    return jsonify({
        "message": f"Saved {saved_count} mark(s) as {target_status}.",
        "status": target_status,
    })


@api.route("/teacher/materials", methods=["POST"])
@login_required
def api_teacher_upload_material():
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.form if request.form else (request.get_json(silent=True) or {})
    title = (data.get("title") or "").strip()
    description = (data.get("description") or "").strip()
    class_id = data.get("class_id")
    subject_id = data.get("subject_id")
    term_id = data.get("term_id")
    file = request.files.get("file")
    uploaded_blob_url = (data.get("uploaded_blob_url") or "").strip()

    if not all([title, description, class_id, subject_id]) or (not uploaded_blob_url and (not file or not file.filename)):
        return jsonify({"error": "Title, description, class, subject, and file are required."}), 400
    if not uploaded_blob_url and not allowed_file(file.filename):
        return jsonify({"error": "File type not allowed."}), 400

    try:
        class_id = int(class_id)
        subject_id = int(subject_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid class or subject."}), 400

    term_id_int = None
    if term_id:
        try:
            term_id_int = int(term_id)
        except (ValueError, TypeError):
            pass

    if not SchoolClass.query.filter_by(id=class_id, school_id=school_id).first():
        return jsonify({"error": "Invalid class."}), 404
    if not Subject.query.filter_by(id=subject_id, school_id=school_id).first():
        return jsonify({"error": "Invalid subject."}), 404

    teacher_rec = None
    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec:
            return jsonify({"error": "No teacher profile found for your account."}), 403
        assigned_cids, assigned_sids, class_subj_map = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
        if class_id not in assigned_cids:
            return jsonify({"error": "You are not authorized to upload materials for this class."}), 403
        class_subjects = class_subj_map.get(class_id, [])
        if class_subjects and subject_id not in class_subjects:
            return jsonify({"error": "You are not assigned to teach this subject in this class."}), 403

    try:
        if uploaded_blob_url:
            orig_name = (data.get("uploaded_file_name") or "").strip() or os.path.basename(uploaded_blob_url.split("?")[0])
            storage_service.validate_upload_metadata(orig_name, None, max_bytes=15 * 1024 * 1024)
            stored = storage_service.verify_private_blob(
                uploaded_blob_url,
                school_id=school_id,
                category="materials",
                max_bytes=15 * 1024 * 1024,
            )
        else:
            stored = storage_service.upload_file(
                file,
                school_id=school_id,
                category="materials",
                max_bytes=15 * 1024 * 1024,
                local_dir=current_app.config.get("UPLOAD_FOLDER"),
            )
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except storage_service.StorageFileNotFoundError as fnf:
        return jsonify({"error": str(fnf)}), 404
    except storage_service.StorageConfigurationError as sce:
        return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
    except storage_service.StorageError as se:
        return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502

    try:
        mat = Material(
            school_id=school_id,
            title=title,
            description=description,
            filename=stored["stored_ref"],
            teacher_id=teacher_rec.id if teacher_rec else None,
            class_id=class_id,
            subject_id=subject_id,
            term_id=term_id_int,
            file_size=stored["file_size"],
            is_archived=False,
        )
        db.session.add(mat)
        db.session.flush()

        # FIX 5: Notify eligible students in the affected class and their linked parents
        class_students = Student.query.filter_by(
            school_id=school_id,
            class_id=class_id,
            status="active",
        ).all()
        notified_parent_keys: set[tuple[int, int]] = set()
        for stu in class_students:
            stu_uid, p_uids = _get_student_and_parent_user_ids(stu, school_id)
            if stu_uid:
                _send_notification_dedup(
                    stu_uid,
                    school_id,
                    f"New study material uploaded: '{title}'.",
                    "material",
                    entity_type="material",
                    entity_id=mat.id,
                )
            for p_uid in p_uids:
                key = (p_uid, stu.id)
                if key not in notified_parent_keys:
                    notified_parent_keys.add(key)
                    _send_notification_dedup(
                        p_uid,
                        school_id,
                        f"New study material for {stu.full_name}: '{title}'.",
                        "material",
                        entity_type="material",
                        entity_id=mat.id,
                        destination_params={"child_id": stu.id},
                    )

        db.session.commit()
        return jsonify({"message": "Study material uploaded successfully.", "id": mat.id}), 201
    except Exception as exc:
        db.session.rollback()
        storage_service.delete_file(
            stored["stored_ref"],
            local_dirs=[current_app.config.get("UPLOAD_FOLDER")],
        )
        current_app.logger.exception("Failed to save study material: %s", exc)
        return jsonify({"error": "Failed to upload study material. Please try again."}), 500


@api.route("/materials/<int:material_id>/download", methods=["GET"])
@login_required
def api_download_material(material_id: int):
    school_id = get_current_school_id()
    mat = Material.query.filter_by(id=material_id, school_id=school_id).first_or_404()

    authorized = False
    if current_user.role == "admin":
        authorized = True
    elif current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if teacher_rec and mat.teacher_id == teacher_rec.id:
            authorized = True
    elif current_user.role == "student":
        if not getattr(mat, "is_archived", False):
            student_rec = _resolve_current_student(school_id)
            if student_rec and student_rec.class_id == mat.class_id:
                authorized = True
    elif current_user.role == "parent":
        if not getattr(mat, "is_archived", False):
            parent_rec = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
            if parent_rec:
                links = ParentStudent.query.filter_by(school_id=school_id, parent_id=parent_rec.id).all()
                for lk in links:
                    if lk.student and lk.student.school_id == school_id and lk.student.class_id == mat.class_id:
                        authorized = True
                        break

    if not authorized:
        return jsonify({"error": "You are not authorized to download this study material."}), 403

    try:
        file_buf, content_type = storage_service.download_file(
            mat.filename,
            local_dirs=[current_app.config.get("UPLOAD_FOLDER")],
        )
    except storage_service.StorageFileNotFoundError:
        return jsonify({"error": "Material file not found in storage."}), 404
    except storage_service.StorageError as se:
        return jsonify({"error": str(se)}), 502

    download_name = os.path.basename(mat.filename.split("?")[0]) if mat.filename else f"material_{mat.id}"
    return send_file(file_buf, mimetype=content_type, as_attachment=True, download_name=download_name)


@api.route("/materials/<int:material_id>/archive", methods=["POST"])
@login_required
def api_archive_material(material_id: int):
    school_id = get_current_school_id()
    mat = Material.query.filter_by(id=material_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec or mat.teacher_id != teacher_rec.id:
            return jsonify({"error": "Only the authoring teacher or administrator can archive this material."}), 403
    elif current_user.role != "admin":
        return jsonify({"error": "Unauthorized."}), 403

    data = request.get_json(silent=True) or {}
    new_status = data.get("is_archived")
    if new_status is None:
        mat.is_archived = not bool(mat.is_archived)
    else:
        mat.is_archived = bool(new_status)

    db.session.commit()
    return jsonify({
        "message": f"Material '{mat.title}' has been {'archived' if mat.is_archived else 'restored'}.",
        "is_archived": mat.is_archived,
    })


@api.route("/materials/<int:material_id>", methods=["DELETE"])
@login_required
def api_delete_material(material_id: int):
    school_id = get_current_school_id()
    mat = Material.query.filter_by(id=material_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec or mat.teacher_id != teacher_rec.id:
            return jsonify({"error": "Only the authoring teacher or administrator can delete this material."}), 403
    elif current_user.role != "admin":
        return jsonify({"error": "Unauthorized."}), 403

    try:
        stored_ref = mat.filename
        title = mat.title
        db.session.delete(mat)
        db.session.commit()
        if stored_ref:
            storage_service.delete_file(
                stored_ref,
                local_dirs=[current_app.config.get("UPLOAD_FOLDER")],
            )
        return jsonify({"message": f"Material '{title}' deleted successfully."})
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Failed to delete study material %s: %s", material_id, exc)
        return jsonify({"error": "Failed to delete study material."}), 500


@api.route("/teacher/assignments/<int:assignment_id>", methods=["DELETE"])
@login_required
def api_delete_assignment(assignment_id: int):
    school_id = get_current_school_id()
    a = Assignment.query.filter_by(id=assignment_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec or a.teacher_id != teacher_rec.id:
            return jsonify({"error": "Only the authoring teacher or administrator can delete this assignment."}), 403
    elif current_user.role != "admin":
        return jsonify({"error": "Unauthorized."}), 403

    subs_count = Submission.query.filter_by(school_id=school_id, assignment_id=a.id).count()
    if subs_count > 0:
        return jsonify({
            "error": "This assignment already has student submissions and cannot be deleted to preserve grading history."
        }), 400

    title = a.title
    att_ref = a.attachment_path
    db.session.delete(a)
    db.session.commit()
    if att_ref:
        storage_service.delete_file(
            att_ref,
            local_dirs=[current_app.config.get("ASSIGNMENT_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
        )
    return jsonify({"message": f"Assignment '{title}' deleted successfully."})


# ══════════════════════════════════════════════════════════════════
#  CLASSROOM NOTES MODULE (Teacher / Student / Parent / Admin)
# ══════════════════════════════════════════════════════════════════

@api.route("/storage/client-upload-token", methods=["POST"])
@login_required
def api_storage_client_upload_token():
    """
    Issue a short-lived, narrowly scoped Vercel Blob client upload token for files
    larger than Vercel's 4.5 MB serverless request body limit.
    Enforces role, tenant isolation, teacher class/subject assignment (or student
    assignment class ownership for `submissions`), allowed file extensions, and
    per-category max file size. Never exposes BLOB_READ_WRITE_TOKEN.
    """
    err = _require_role("teacher", "admin", "student")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or {}

    category = (data.get("category") or "").strip().lower()
    if current_user.role == "student":
        if category != "submissions":
            return jsonify({"error": "Students may only request upload tokens for assignment submissions."}), 403
    elif category not in ("classroom_notes", "materials", "assignments", "submissions"):
        return jsonify({"error": "Invalid upload category."}), 400

    filename = (data.get("filename") or "").strip()
    content_type = (data.get("content_type") or "").strip() or None
    try:
        file_size = int(data.get("file_size") or 0)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid file size."}), 400

    allowed_exts = None
    upload_subpath = None
    if current_user.role == "student":
        stu = _resolve_current_student(school_id)
        if not stu:
            return jsonify({"error": "Student profile not found."}), 404
        raw_aid = data.get("assignment_id")
        try:
            aid = int(raw_aid)
        except (ValueError, TypeError):
            return jsonify({"error": "Valid assignment_id is required to initiate submission upload."}), 400
        assignment = Assignment.query.filter_by(id=aid, school_id=school_id).first()
        if not assignment or assignment.class_id != stu.class_id:
            return jsonify({"error": "You are not authorized to submit to this assignment."}), 403
        latest_sub = (
            Submission.query.filter_by(school_id=school_id, assignment_id=assignment.id, student_id=stu.id)
            .order_by(Submission.version_number.desc(), Submission.id.desc())
            .first()
        )
        if not _can_student_resubmit(assignment, latest_sub):
            return jsonify({"error": "Submissions or resubmissions are currently closed for this assignment."}), 403
        allowed_exts = _assignment_allowed_extensions(assignment)
        max_bytes = _assignment_max_file_bytes(assignment)
        upload_subpath = f"assignment_{assignment.id}/student_{stu.id}"
    else:
        class_id = data.get("class_id")
        subject_id = data.get("subject_id")
        if class_id is not None and str(class_id).strip() != "":
            try:
                class_id = int(class_id)
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid class selected."}), 400
            if not SchoolClass.query.filter_by(id=class_id, school_id=school_id).first():
                return jsonify({"error": "Invalid class."}), 404
        else:
            class_id = None

        if subject_id is not None and str(subject_id).strip() != "":
            try:
                subject_id = int(subject_id)
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid subject selected."}), 400
            if not Subject.query.filter_by(id=subject_id, school_id=school_id).first():
                return jsonify({"error": "Invalid subject."}), 404
        else:
            subject_id = None

        if current_user.role == "teacher":
            teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
            if not teacher_rec:
                return jsonify({"error": "No teacher profile found for your account."}), 403
            if class_id is None:
                return jsonify({"error": "Assigned class is required to initiate a file upload."}), 400
            assigned_cids, _, class_subj_map = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
            if class_id not in assigned_cids:
                return jsonify({"error": "You are not authorized to upload files for this class."}), 403
            class_subjects = class_subj_map.get(class_id, [])
            if subject_id is not None and class_subjects and subject_id not in class_subjects:
                return jsonify({"error": "You are not assigned to teach this subject in this class."}), 403

        max_bytes = 10 * 1024 * 1024 if category == "assignments" else 15 * 1024 * 1024

    try:
        token_info = storage_service.generate_client_upload_token(
            school_id=school_id,
            category=category,
            filename=filename,
            file_size=file_size,
            content_type=content_type,
            max_bytes=max_bytes,
            allowed_extensions=allowed_exts,
            subpath=upload_subpath,
        )
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except storage_service.StorageConfigurationError as sce:
        return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
    except storage_service.StorageError as se:
        return jsonify({"error": str(se), "code": "STORAGE_TOKEN_FAILED"}), 502

    return jsonify(token_info), 200


def _save_classroom_note_file(uploaded_file, school_id: int):
    if not uploaded_file or not uploaded_file.filename:
        return None, None, None, None
    stored = storage_service.upload_file(
        uploaded_file,
        school_id=school_id,
        category="classroom_notes",
        max_bytes=15 * 1024 * 1024,
        local_dir=current_app.config.get("CLASSROOM_NOTES_UPLOAD")
        or os.path.join(current_app.config.get("UPLOAD_FOLDER", "/tmp/uploads"), "classroom_notes"),
    )
    return stored["stored_ref"], stored["original_name"], stored["ext"], stored["file_size"]


@api.route("/teacher/notes", methods=["GET", "POST"])
@login_required
def api_teacher_notes():
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()
    teacher_rec = None
    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec:
            return jsonify({"error": "No teacher profile found for your account."}), 403

    if request.method == "GET":
        q = ClassroomNote.query.filter_by(school_id=school_id)
        if current_user.role == "teacher":
            q = q.filter_by(teacher_id=teacher_rec.id)
        notes = q.order_by(ClassroomNote.created_at.desc()).all()
        class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}
        subj_map = {s.id: s.name for s in Subject.query.filter_by(school_id=school_id).all()}
        teacher_map = {t.id: f"{t.first_name} {t.last_name}".strip() for t in Teacher.query.filter_by(school_id=school_id).all()}
        return jsonify({
            "notes": [
                {
                    "id": n.id,
                    "title": n.title,
                    "description": n.description or "",
                    "topic": n.topic or "",
                    "class_id": n.class_id,
                    "class_name": class_map.get(n.class_id, "—"),
                    "subject_id": n.subject_id,
                    "subject_name": subj_map.get(n.subject_id, "—"),
                    "teacher_id": n.teacher_id,
                    "teacher_name": teacher_map.get(n.teacher_id, "School Staff"),
                    "has_attachment": bool(n.attachment_path),
                    "attachment_name": n.attachment_name,
                    "attachment_type": n.attachment_type,
                    "file_size": n.file_size,
                    "publication_date": n.publication_date.isoformat() if n.publication_date else None,
                    "is_published": bool(n.is_published),
                    "is_archived": bool(n.is_archived),
                    "created_at": n.created_at.isoformat() if n.created_at else None,
                    "is_author": bool(teacher_rec and n.teacher_id == teacher_rec.id),
                }
                for n in notes
            ]
        })

    # POST: Create new classroom note
    data = request.form if request.form else (request.get_json(silent=True) or {})
    title = (data.get("title") or "").strip()
    description = (data.get("description") or "").strip()
    topic = (data.get("topic") or "").strip() or None
    class_id = data.get("class_id")
    subject_id = data.get("subject_id")
    pub_date_str = (data.get("publication_date") or "").strip()
    raw_pub = data.get("is_published", "true")
    is_published = str(raw_pub).lower() not in ("false", "0", "no", "draft")

    if not all([title, class_id, subject_id]):
        return jsonify({"error": "Title, class, and subject are required."}), 400

    try:
        class_id = int(class_id)
        subject_id = int(subject_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid class or subject."}), 400

    if not SchoolClass.query.filter_by(id=class_id, school_id=school_id).first():
        return jsonify({"error": "Invalid class."}), 404
    if not Subject.query.filter_by(id=subject_id, school_id=school_id).first():
        return jsonify({"error": "Invalid subject."}), 404

    if current_user.role == "teacher":
        assigned_cids, _, class_subj_map = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
        if class_id not in assigned_cids:
            return jsonify({"error": "You are not authorized to upload classroom notes for this class."}), 403
        class_subjects = class_subj_map.get(class_id, [])
        if class_subjects and subject_id not in class_subjects:
            return jsonify({"error": "You are not assigned to teach this subject in this class."}), 403

    publication_date = datetime.date.today()
    if pub_date_str:
        try:
            publication_date = datetime.datetime.strptime(pub_date_str, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"error": "Invalid publication date format (expected YYYY-MM-DD)."}), 400

    uploaded_blob_url = (data.get("uploaded_blob_url") or "").strip()
    uploaded_file = request.files.get("file") or request.files.get("attachment")
    try:
        if uploaded_blob_url:
            orig_name = (data.get("uploaded_file_name") or "").strip() or os.path.basename(uploaded_blob_url.split("?")[0])
            ext, _ = storage_service.validate_upload_metadata(orig_name, None, max_bytes=15 * 1024 * 1024)
            verified = storage_service.verify_private_blob(
                uploaded_blob_url,
                school_id=school_id,
                category="classroom_notes",
                max_bytes=15 * 1024 * 1024,
            )
            stored_name, file_size = verified["stored_ref"], verified["file_size"]
        else:
            stored_name, orig_name, ext, file_size = _save_classroom_note_file(uploaded_file, school_id)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except storage_service.StorageFileNotFoundError as fnf:
        return jsonify({"error": str(fnf)}), 404
    except storage_service.StorageConfigurationError as sce:
        return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
    except storage_service.StorageError as se:
        return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502

    note = ClassroomNote(
        school_id=school_id,
        teacher_id=teacher_rec.id if teacher_rec else None,
        created_by_id=current_user.id,
        class_id=class_id,
        subject_id=subject_id,
        title=title,
        description=description,
        topic=topic,
        attachment_path=stored_name,
        attachment_name=orig_name,
        attachment_type=ext,
        file_size=file_size,
        publication_date=publication_date,
        is_published=is_published,
        is_archived=False,
    )
    try:
        db.session.add(note)
        record_activity(
            "classroom_notes",
            "note_created",
            f"Classroom note '{title}' uploaded for class ID {class_id}.",
            school_id=school_id,
            target_type="classroom_note",
            target_id=title,
            commit=False,
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        if stored_name:
            storage_service.delete_file(
                stored_name,
                local_dirs=[current_app.config.get("CLASSROOM_NOTES_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
            )
        current_app.logger.exception("Failed to persist classroom note record: %s", exc)
        return jsonify({"error": "Failed to save classroom note. Please try again."}), 500
    return jsonify({"message": "Classroom note saved successfully.", "id": note.id}), 201


@api.route("/teacher/notes/<int:note_id>", methods=["PUT", "DELETE"])
@login_required
def api_teacher_note_detail(note_id: int):
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()
    note = ClassroomNote.query.filter_by(id=note_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec or note.teacher_id != teacher_rec.id:
            return jsonify({"error": "Only the authoring teacher or administrator can modify this classroom note."}), 403

    if request.method == "DELETE":
        stored_ref = note.attachment_path
        title = note.title
        try:
            db.session.delete(note)
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            current_app.logger.exception("Failed to delete classroom note %s: %s", note_id, exc)
            return jsonify({"error": "Failed to delete classroom note."}), 500
        if stored_ref:
            storage_service.delete_file(
                stored_ref,
                local_dirs=[current_app.config.get("CLASSROOM_NOTES_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
            )
        return jsonify({"message": f"Classroom note '{title}' deleted successfully."})

    # PUT: Update title, description, topic, publication_date, is_published, or replace attachment
    data = request.form if request.form else (request.get_json(silent=True) or {})
    if "title" in data and (data.get("title") or "").strip():
        note.title = data.get("title").strip()
    if "description" in data:
        note.description = (data.get("description") or "").strip()
    if "topic" in data:
        note.topic = (data.get("topic") or "").strip() or None
    if "publication_date" in data and (data.get("publication_date") or "").strip():
        try:
            note.publication_date = datetime.datetime.strptime(data.get("publication_date").strip(), "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"error": "Invalid publication date format."}), 400
    if "is_published" in data:
        note.is_published = str(data.get("is_published")).lower() not in ("false", "0", "no", "draft")

    old_attachment_ref = note.attachment_path
    new_attachment_ref = None
    uploaded_blob_url = (data.get("uploaded_blob_url") or "").strip()
    uploaded_file = request.files.get("file") or request.files.get("attachment")
    if uploaded_blob_url:
        orig_name = (data.get("uploaded_file_name") or "").strip() or os.path.basename(uploaded_blob_url.split("?")[0])
        try:
            ext, _ = storage_service.validate_upload_metadata(orig_name, None, max_bytes=15 * 1024 * 1024)
            verified = storage_service.verify_private_blob(
                uploaded_blob_url,
                school_id=school_id,
                category="classroom_notes",
                max_bytes=15 * 1024 * 1024,
            )
            stored_name, file_size = verified["stored_ref"], verified["file_size"]
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        except storage_service.StorageFileNotFoundError as fnf:
            return jsonify({"error": str(fnf)}), 404
        except storage_service.StorageConfigurationError as sce:
            return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
        except storage_service.StorageError as se:
            return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502
        new_attachment_ref = stored_name
        note.attachment_path = stored_name
        note.attachment_name = orig_name
        note.attachment_type = ext
        note.file_size = file_size
    elif uploaded_file and uploaded_file.filename:
        try:
            stored_name, orig_name, ext, file_size = _save_classroom_note_file(uploaded_file, school_id)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        except storage_service.StorageConfigurationError as sce:
            return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
        except storage_service.StorageError as se:
            return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502
        new_attachment_ref = stored_name
        note.attachment_path = stored_name
        note.attachment_name = orig_name
        note.attachment_type = ext
        note.file_size = file_size

    note.updated_at = utc_now()
    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        if new_attachment_ref:
            storage_service.delete_file(
                new_attachment_ref,
                local_dirs=[current_app.config.get("CLASSROOM_NOTES_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
            )
        current_app.logger.exception("Failed to update classroom note %s: %s", note_id, exc)
        return jsonify({"error": "Failed to update classroom note."}), 500

    # Clean up old attachment only AFTER DB commit succeeds
    if new_attachment_ref and old_attachment_ref and old_attachment_ref != new_attachment_ref:
        storage_service.delete_file(
            old_attachment_ref,
            local_dirs=[current_app.config.get("CLASSROOM_NOTES_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
        )

    return jsonify({"message": f"Classroom note '{note.title}' updated successfully.", "id": note.id})


@api.route("/teacher/notes/<int:note_id>/archive", methods=["POST"])
@login_required
def api_archive_classroom_note(note_id: int):
    err = _require_role("teacher", "admin")
    if err:
        return err
    school_id = get_current_school_id()
    note = ClassroomNote.query.filter_by(id=note_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec or note.teacher_id != teacher_rec.id:
            return jsonify({"error": "Only the authoring teacher or administrator can archive this classroom note."}), 403

    data = request.get_json(silent=True) or {}
    new_status = data.get("is_archived")
    note.is_archived = (not bool(note.is_archived)) if new_status is None else bool(new_status)
    note.updated_at = utc_now()
    db.session.commit()
    return jsonify({
        "message": f"Classroom note '{note.title}' has been {'archived' if note.is_archived else 'restored'}.",
        "is_archived": note.is_archived,
    })


@api.route("/notes/<int:note_id>/download", methods=["GET"])
@login_required
def api_download_classroom_note(note_id: int):
    school_id = get_current_school_id()
    note = ClassroomNote.query.filter_by(id=note_id, school_id=school_id).first_or_404()

    authorized = False
    if current_user.role == "admin":
        authorized = True
    elif current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if teacher_rec and note.teacher_id == teacher_rec.id:
            authorized = True
    elif current_user.role == "student":
        if note.is_published and not note.is_archived:
            stu = _resolve_current_student(school_id)
            if stu and stu.class_id == note.class_id:
                authorized = True
    elif current_user.role == "parent":
        if note.is_published and not note.is_archived:
            p = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
            if p:
                links = ParentStudent.query.filter_by(school_id=school_id, parent_id=p.id).all()
                for lk in links:
                    if lk.student and lk.student.school_id == school_id and lk.student.class_id == note.class_id:
                        authorized = True
                        break

    if not authorized:
        return jsonify({"error": "You are not authorized to download this classroom note."}), 403

    if not note.attachment_path:
        return jsonify({"error": "This classroom note does not have a file attachment."}), 404

    try:
        file_buf, content_type = storage_service.download_file(
            note.attachment_path,
            local_dirs=[current_app.config.get("CLASSROOM_NOTES_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
        )
    except storage_service.StorageFileNotFoundError:
        return jsonify({"error": "Attachment file not found in storage."}), 404
    except storage_service.StorageError as se:
        return jsonify({"error": str(se)}), 502

    return send_file(
        file_buf,
        mimetype=content_type,
        as_attachment=True,
        download_name=note.attachment_name or os.path.basename(note.attachment_path.split("?")[0]),
    )


# ══════════════════════════════════════════════════════════════════
#  STUDENT PORTAL
# ══════════════════════════════════════════════════════════════════

@api.route("/student/overview", methods=["GET"])
@login_required
def api_student_overview():
    err = _require_role("student")
    if err:
        return err
    school_id = get_current_school_id()
    stu = _resolve_current_student(school_id)
    if not stu:
        return jsonify({"error": "Student profile not found."}), 404

    school_obj = db.session.get(School, school_id)
    school_class = SchoolClass.query.filter_by(id=stu.class_id, school_id=school_id).first()
    terms = Term.query.filter_by(school_id=school_id).all()
    active_term_obj = next((t for t in terms if t.is_active), terms[0] if terms else None)
    active_ay = db.session.get(AcademicYear, active_term_obj.academic_year_id) if (active_term_obj and active_term_obj.academic_year_id) else None

    # Only show published / approved examination marks to students
    results = (
        Result.query.filter_by(school_id=school_id, student_id=stu.id)
        .filter(Result.status.in_(["published", "approved"]) | Result.status.is_(None))
        .all()
    )
    materials = Material.query.filter_by(school_id=school_id, class_id=stu.class_id).all()
    assignments = (
        Assignment.query.filter_by(school_id=school_id, class_id=stu.class_id)
        .order_by(Assignment.created_at.desc())
        .all()
    )
    classroom_notes = (
        ClassroomNote.query.filter_by(
            school_id=school_id,
            class_id=stu.class_id,
            is_published=True,
            is_archived=False,
        )
        .order_by(ClassroomNote.created_at.desc())
        .all()
    )
    all_stu_subs = (
        Submission.query.filter_by(school_id=school_id, student_id=stu.id)
        .order_by(Submission.version_number.desc(), Submission.id.desc())
        .all()
    )
    subs_history_by_aid: dict[int, list[Submission]] = {}
    for sub in all_stu_subs:
        subs_history_by_aid.setdefault(sub.assignment_id, []).append(sub)
    submissions = {aid: hist[0] for aid, hist in subs_history_by_aid.items()}
    payments = (
        Payment.query.filter_by(school_id=school_id, student_id=stu.id)
        .order_by(Payment.payment_date.desc())
        .all()
    )
    announcements = (
        Announcement.query.filter(
            Announcement.school_id == school_id,
            db.or_(Announcement.class_id == stu.class_id, Announcement.class_id.is_(None)),
        )
        .order_by(Announcement.created_at.desc())
        .limit(15)
        .all()
    )
    timetable = Timetable.query.filter_by(school_id=school_id, class_id=stu.class_id).all()
    teachers = Teacher.query.filter_by(school_id=school_id).all()
    teacher_map = {t.id: f"{t.first_name} {t.last_name}".strip() for t in teachers}
    subj_map = {s.id: s.name for s in Subject.query.filter_by(school_id=school_id).all()}
    term_map = {t.id: t.name for t in terms}

    class_teacher_name = None
    if school_class:
        active_alloc = ClassTeacherAllocation.query.filter_by(
            school_id=school_id, class_id=school_class.id, status="active"
        ).first()
        ct_id = active_alloc.teacher_id if active_alloc else school_class.class_teacher_id
        if ct_id and ct_id in teacher_map:
            class_teacher_name = teacher_map[ct_id]

    # Attendance statistics
    att_records = Attendance.query.filter_by(school_id=school_id, student_id=stu.id).order_by(Attendance.date.desc()).all()
    pres_c = sum(1 for a in att_records if a.status in ("Present", "Late"))
    abs_c = sum(1 for a in att_records if a.status in ("Absent", "Sick", "Excused"))
    tot_d = len(att_records)
    att_rate = round(pres_c / tot_d * 100, 1) if tot_d > 0 else 100.0

    class_name_str = school_class.name if school_class else "—"

    return jsonify({
        "student": {
            "id": stu.id,
            "admission_no": stu.admission_no,
            "first_name": stu.first_name,
            "middle_name": stu.middle_name or "",
            "last_name": stu.last_name,
            "full_name": stu.full_name,
            "dob": stu.dob.isoformat() if stu.dob else "",
            "gender": stu.gender or "",
            "phone": stu.phone or "",
            "email": current_user.email or "",
            "street_address": stu.street_address or "",
            "city": stu.city or "",
            "country": stu.country or "",
            "address": stu.address or "",
            "date_of_entry": stu.date_of_entry.isoformat() if stu.date_of_entry else "",
            "class_id": stu.class_id,
            "class_name": class_name_str,
            "class_teacher_name": class_teacher_name,
            "school_name": school_obj.name if school_obj else None,
            "guardians": _serialize_student_guardians(stu, school_id),
            "avatar_url": _avatar_url_for("student", stu.id, stu.avatar_path or current_user.avatar_path),
            "has_avatar": bool(stu.avatar_path or current_user.avatar_path),
        },
        "active_term": {
            "id": active_term_obj.id,
            "name": active_term_obj.name,
            "academic_year": active_ay.year if active_ay else str(datetime.date.today().year),
        } if active_term_obj else None,
        "fee_balances": [
            (lambda fs_sum: {
                "term_id": t.id,
                "term_name": t.name,
                "total_fees": fs_sum["total_fees"],
                "amount_paid": fs_sum["amount_paid"],
                "balance": fs_sum["balance"],
                "credit_amount": fs_sum["credit_amount"],
                "categories": fs_sum["categories"],
            })(get_student_term_fee_summary(stu.id, t.id, school_id))
            for t in terms
        ],
        "payments": [
            {
                "id": p.id,
                "term_name": term_map.get(p.term_id, "—"),
                "amount_paid": p.amount_paid,
                "currency": p.currency or "ZMW",
                "reference": p.reference,
                "lipila_reference_id": p.lipila_reference_id,
                "payment_method": p.payment_method or "manual",
                "status": p.status or "completed",
                "payment_date": p.payment_date.isoformat() if p.payment_date else None,
            }
            for p in payments
        ],
        "results": [
            (lambda g_info: {
                "id": r.id,
                "subject": r.subject.name if r.subject else subj_map.get(r.subject_id, "—"),
                "exam": r.exam.name if r.exam else "Exam",
                "term_id": r.exam.term_id if r.exam else None,
                "marks": r.marks,
                "grade": g_info["grade"],
                "grade_description": g_info["description"],
                "grading_scale": g_info["scale"],
                "remarks": getattr(r, "remarks", "") or "",
            })(evaluate_grade(r.marks, scale=resolve_grading_scale(exam=r.exam, school_class=stu.school_class, school_id=school_id)))
            for r in results
        ],
        "assignments": [
            (lambda a, latest, hist: {
                "id": a.id,
                "title": a.title,
                "description": a.description or "",
                "subject_name": subj_map.get(a.subject_id, "—"),
                "class_name": class_name_str,
                "teacher_name": teacher_map.get(a.teacher_id, "School Staff"),
                "assignment_date": a.assignment_date.isoformat() if getattr(a, "assignment_date", None) else None,
                "deadline": a.deadline.isoformat() if a.deadline else None,
                "created_at": a.created_at.isoformat() if getattr(a, "created_at", None) else None,
                "has_attachment": bool(getattr(a, "attachment_path", None)),
                "attachment_name": getattr(a, "attachment_name", None),
                "attachment_type": getattr(a, "attachment_type", None),
                "allow_resubmission": bool(a.allow_resubmission if a.allow_resubmission is not None else True),
                "allow_late_submission": bool(a.allow_late_submission if a.allow_late_submission is not None else True),
                "allow_zip": bool(getattr(a, "allow_zip", False)),
                "max_marks": float(getattr(a, "max_marks", None) or 100.0),
                "max_file_size_mb": int(getattr(a, "max_file_size_mb", None) or 15),
                "max_attachments": int(getattr(a, "max_attachments", None) or 5),
                "submitted": latest is not None,
                "category": _compute_student_assignment_category(a, latest),
                "submission_status": (latest.status or ("graded" if latest.marks is not None else "submitted")) if latest else "not_submitted",
                "is_late": bool(latest.is_late) if latest else False,
                "can_submit": _can_student_resubmit(a, latest),
                "can_resubmit": (latest is not None) and _can_student_resubmit(a, latest),
                "submitted_at": latest.submitted_at.isoformat() if (latest and latest.submitted_at) else None,
                "marks": latest.marks if latest else None,
                "grade": _serialize_submission(latest, a)["grade"] if latest else None,
                "feedback": latest.feedback if latest else None,
                "receipt_code": (latest.receipt_code or f"SUB-{school_id}-{a.id}-{latest.id}") if latest else None,
                "receipt_url": f"/api/submissions/{latest.id}/receipt" if latest else None,
                "latest_submission": _serialize_submission(latest, a) if latest else None,
                "submission_history": [_serialize_submission(h, a) for h in hist],
            })(a, submissions.get(a.id), subs_history_by_aid.get(a.id, []))
            for a in assignments
        ],
        "materials": [
            {
                "id": m.id,
                "title": m.title,
                "description": m.description or "",
                "filename": m.filename,
                "file_size": getattr(m, "file_size", None),
                "subject_name": subj_map.get(m.subject_id, "—"),
                "class_name": class_name_str,
                "teacher_name": teacher_map.get(m.teacher_id, "School Staff"),
                "upload_date": m.upload_date.isoformat() if getattr(m, "upload_date", None) else None,
            }
            for m in materials
            if not getattr(m, "is_archived", False)
        ],
        "classroom_notes": [
            {
                "id": n.id,
                "title": n.title,
                "description": n.description or "",
                "topic": n.topic or "",
                "subject_name": subj_map.get(n.subject_id, "—"),
                "class_name": class_name_str,
                "teacher_name": teacher_map.get(n.teacher_id, "School Staff"),
                "has_attachment": bool(n.attachment_path),
                "attachment_name": n.attachment_name,
                "attachment_type": n.attachment_type,
                "file_size": n.file_size,
                "publication_date": n.publication_date.isoformat() if n.publication_date else None,
                "created_at": n.created_at.isoformat() if n.created_at else None,
            }
            for n in classroom_notes
        ],
        "announcements": [
            {
                "id": ann.id,
                "title": ann.title,
                "message": ann.message,
                "created_at": ann.created_at.isoformat() if ann.created_at else None,
            }
            for ann in announcements
        ],
        "timetable": [
            {
                "id": tt.id,
                "day": tt.day,
                "start_time": tt.start_time,
                "end_time": tt.end_time,
                "subject_name": subj_map.get(tt.subject_id, "—"),
                "teacher_name": teacher_map.get(tt.teacher_id, "—"),
                "room": tt.room or "Main Classroom",
            }
            for tt in timetable
        ],
        "attendance": {
            "present": pres_c,
            "absent": abs_c,
            "total": tot_d,
            "rate": att_rate,
            "records": [
                {
                    "date": a.date.isoformat(),
                    "status": a.status,
                    "remarks": a.remarks or "",
                }
                for a in att_records[:30]
            ],
        },
        "terms": [
            {
                "id": t.id,
                "name": t.name,
                "is_active": t.is_active,
            }
            for t in terms
        ],
    })


@api.route("/student/submit/<int:assignment_id>", methods=["POST"])
@login_required
def api_student_submit_assignment(assignment_id):
    err = _require_role("student")
    if err:
        return err
    school_id = get_current_school_id()
    stu = _resolve_current_student(school_id)
    if not stu:
        return jsonify({"error": "Student profile not found."}), 404

    assignment = Assignment.query.filter_by(id=assignment_id, school_id=school_id).first_or_404()
    if assignment.class_id != stu.class_id:
        return jsonify({"error": "You are not enrolled in the class for this assignment."}), 403

    existing_subs = (
        Submission.query.filter_by(school_id=school_id, assignment_id=assignment.id, student_id=stu.id)
        .order_by(Submission.version_number.desc(), Submission.id.desc())
        .all()
    )
    latest_sub = existing_subs[0] if existing_subs else None
    is_resubmission = latest_sub is not None

    now = _now_naive_utc()
    dl = _assignment_deadline_dt(assignment)
    is_late = bool(dl and now > dl)
    allow_late = bool(assignment.allow_late_submission if assignment.allow_late_submission is not None else True)

    if not is_resubmission and is_late and not allow_late:
        return jsonify({"error": "The submission deadline has passed and late submissions are not allowed."}), 403
    if is_resubmission and not _can_student_resubmit(assignment, latest_sub):
        return jsonify({"error": "Resubmission is not permitted for this assignment."}), 403

    data = request.form if request.form else (request.get_json(silent=True) or {})
    comment = (data.get("comment") or "").strip()
    if len(comment) > 2000:
        return jsonify({"error": "Submission comment must be 2000 characters or fewer."}), 400

    allowed_exts = _assignment_allowed_extensions(assignment)
    max_bytes = _assignment_max_file_bytes(assignment)
    max_attachments = int(getattr(assignment, "max_attachments", None) or 5)

    # Collect multipart files (`files` and/or legacy `file`) AND direct client-uploaded blobs (`uploaded_blobs`)
    raw_files = []
    for f in request.files.getlist("files"):
        if f and f.filename:
            raw_files.append(f)
    single_f = request.files.get("file")
    if single_f and single_f.filename and single_f not in raw_files:
        raw_files.append(single_f)

    uploaded_blobs_raw = data.get("uploaded_blobs")
    uploaded_blobs: list[dict] = []
    if isinstance(uploaded_blobs_raw, str) and uploaded_blobs_raw.strip():
        try:
            parsed_blobs = json.loads(uploaded_blobs_raw)
            if isinstance(parsed_blobs, list):
                uploaded_blobs = [b for b in parsed_blobs if isinstance(b, dict) and b.get("url")]
        except ValueError:
            return jsonify({"error": "Invalid uploaded_blobs payload."}), 400
    elif isinstance(uploaded_blobs_raw, list):
        uploaded_blobs = [b for b in uploaded_blobs_raw if isinstance(b, dict) and b.get("url")]

    total_files = len(raw_files) + len(uploaded_blobs)
    if total_files == 0:
        return jsonify({"error": "Please attach at least one file to submit your assignment."}), 400
    if total_files > max_attachments:
        return jsonify({"error": f"You may upload at most {max_attachments} file(s) per submission."}), 400

    local_dir = (
        current_app.config.get("SUBMISSION_UPLOAD")
        or current_app.config.get("ASSIGNMENT_UPLOAD")
        or current_app.config.get("UPLOAD_FOLDER")
    )
    stored_items: list[dict] = []
    newly_uploaded_refs: list[str] = []

    def _cleanup_new_uploads():
        for ref in newly_uploaded_refs:
            storage_service.delete_file(
                ref,
                local_dirs=[
                    current_app.config.get("SUBMISSION_UPLOAD"),
                    current_app.config.get("ASSIGNMENT_UPLOAD"),
                    current_app.config.get("UPLOAD_FOLDER"),
                ],
            )

    submission_subpath = f"assignment_{assignment.id}/student_{stu.id}"
    max_total_bytes = int(current_app.config.get("SUBMISSION_MAX_TOTAL_BYTES", 25 * 1024 * 1024))
    total_uploaded_bytes = 0

    try:
        # 1. Verify any direct client-uploaded Private Blobs (>4 MB)
        for blob_item in uploaded_blobs:
            b_url = (blob_item.get("url") or "").strip()
            b_name = (blob_item.get("name") or "").strip() or os.path.basename(b_url.split("?")[0])
            ext, guessed_ctype = storage_service.validate_upload_metadata(
                b_name,
                None,
                max_bytes=max_bytes,
                allowed_extensions=allowed_exts,
            )
            # Prevent reusing/hijacking an existing blob URL belonging to another submission
            if SubmissionAttachment.query.filter_by(file_path=b_url).first():
                raise ValueError("This uploaded file reference has already been submitted.")
            verified = storage_service.verify_private_blob(
                b_url,
                school_id=school_id,
                category="submissions",
                max_bytes=max_bytes,
                expected_subpath=submission_subpath,
            )
            f_sz = int(verified.get("file_size") or blob_item.get("size") or 0)
            total_uploaded_bytes += f_sz
            if total_uploaded_bytes > max_total_bytes:
                limit_mb = round(max_total_bytes / (1024 * 1024))
                raise ValueError(f"Total submission attachment size exceeds the {limit_mb} MB aggregate limit.")
            stored_items.append({
                "stored_ref": verified["stored_ref"],
                "original_name": b_name,
                "ext": ext,
                "content_type": blob_item.get("content_type") or verified.get("content_type") or guessed_ctype,
                "file_size": f_sz,
            })

        # 2. Upload multipart files via Private Blob (or local fallback in dev/test)
        for f in raw_files:
            stored = storage_service.upload_file(
                f,
                school_id=school_id,
                category="submissions",
                max_bytes=max_bytes,
                local_dir=local_dir,
                allowed_extensions=allowed_exts,
                subpath=submission_subpath,
                validate_content=True,
            )
            newly_uploaded_refs.append(stored["stored_ref"])
            total_uploaded_bytes += int(stored.get("file_size") or 0)
            if total_uploaded_bytes > max_total_bytes:
                limit_mb = round(max_total_bytes / (1024 * 1024))
                raise ValueError(f"Total submission attachment size exceeds the {limit_mb} MB aggregate limit.")
            stored_items.append(stored)
    except ValueError as ve:
        _cleanup_new_uploads()
        return jsonify({"error": str(ve)}), 400
    except storage_service.StorageFileNotFoundError as fnf:
        _cleanup_new_uploads()
        return jsonify({"error": str(fnf)}), 404
    except storage_service.StorageConfigurationError as sce:
        _cleanup_new_uploads()
        return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
    except storage_service.StorageError as se:
        _cleanup_new_uploads()
        return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502

    # Compute next_version atomically and preserve full submission history
    if db.engine.dialect.name == "postgresql":
        db.session.query(Submission.id).filter_by(
            school_id=school_id, assignment_id=assignment.id, student_id=stu.id
        ).with_for_update().all()
    current_max_ver = (
        db.session.query(func.coalesce(func.max(Submission.version_number), 0))
        .filter_by(school_id=school_id, assignment_id=assignment.id, student_id=stu.id)
        .scalar()
        or 0
    )
    next_version = int(current_max_ver) + 1
    receipt_code = f"SUB-{school_id}-{assignment.id}-{stu.id}-V{next_version}-{secrets.token_hex(3).upper()}"
    primary = stored_items[0]

    try:
        # Atomically mark all previous versions for this (assignment, student) as not latest
        Submission.query.filter_by(
            school_id=school_id,
            assignment_id=assignment.id,
            student_id=stu.id,
            is_latest=True,
        ).update({"is_latest": False}, synchronize_session=False)

        sub = Submission(
            school_id=school_id,
            assignment_id=assignment.id,
            student_id=stu.id,
            file_path=primary["stored_ref"],
            file_name=primary["original_name"],
            file_type=primary["ext"],
            file_size=primary["file_size"],
            comment=comment or None,
            status="submitted",
            is_late=is_late,
            version_number=next_version,
            is_latest=True,
            allow_resubmit=False,
            submitted_at=utc_now(),
            receipt_code=receipt_code,
        )
        db.session.add(sub)
        db.session.flush()

        for item in stored_items:
            db.session.add(
                SubmissionAttachment(
                    school_id=school_id,
                    submission_id=sub.id,
                    file_path=item["stored_ref"],
                    file_name=item["original_name"],
                    file_type=item["ext"],
                    content_type=item["content_type"],
                    file_size=item["file_size"],
                )
            )

        # FIX 6: Notify authoring teacher (with staff_no fallback) or class/subject teachers if admin-created
        target_teacher_uids: list[int] = []
        if assignment.teacher_id:
            t_rec = Teacher.query.filter_by(id=assignment.teacher_id, school_id=school_id).first()
            t_uid = resolve_teacher_user_id(t_rec, school_id)
            if t_uid:
                target_teacher_uids.append(t_uid)
        if not target_teacher_uids:
            target_teacher_uids = resolve_class_subject_teacher_user_ids(
                school_id,
                {assignment.class_id} if assignment.class_id else set(),
                subject_id=assignment.subject_id,
            )
        if target_teacher_uids:
            verb = "resubmitted" if is_resubmission else "submitted"
            late_tag = " (Late)" if is_late else ""
            for t_uid in target_teacher_uids:
                _send_notification_dedup(
                    t_uid,
                    school_id,
                    f"{stu.full_name} ({stu.admission_no}) {verb} '{assignment.title}' (v{next_version}){late_tag}.",
                    "assignment_resubmission" if is_resubmission else "assignment_submission",
                    entity_type="assignment",
                    entity_id=assignment.id,
                    destination_params={"submission_id": sub.id},
                )

        record_activity(
            "academic",
            "assignment_resubmitted" if is_resubmission else "assignment_submitted",
            f"Assignment '{assignment.title}' {'resubmitted' if is_resubmission else 'submitted'} (v{next_version}) by {stu.admission_no}.",
            school_id=school_id,
            status="success",
            target_type="assignment",
            target_id=assignment.title,
            commit=False,
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        _cleanup_new_uploads()
        current_app.logger.exception("Failed to commit assignment submission: %s", exc)
        return jsonify({"error": "Failed to save your assignment submission. Please try again."}), 500

    return jsonify({
        "message": (
            f"Assignment resubmitted successfully (Version {next_version})."
            if is_resubmission
            else "Assignment submitted successfully."
        ),
        "submission": _serialize_submission(sub, assignment),
    }), 201


@api.route("/student/assignments/<int:assignment_id>/history", methods=["GET"])
@login_required
def api_student_assignment_history(assignment_id: int):
    err = _require_role("student")
    if err:
        return err
    school_id = get_current_school_id()
    stu = _resolve_current_student(school_id)
    if not stu:
        return jsonify({"error": "Student profile not found."}), 404
    assignment = Assignment.query.filter_by(id=assignment_id, school_id=school_id).first_or_404()
    if assignment.class_id != stu.class_id:
        return jsonify({"error": "You are not authorized to view this assignment."}), 403

    hist = (
        Submission.query.filter_by(school_id=school_id, assignment_id=assignment.id, student_id=stu.id)
        .order_by(Submission.version_number.desc(), Submission.id.desc())
        .all()
    )
    return jsonify({
        "assignment_id": assignment.id,
        "history": [_serialize_submission(h, assignment) for h in hist],
    })


def _authorize_submission_access(sub: Submission, school_id: int) -> bool:
    if sub.school_id != school_id:
        return False
    if current_user.role == "admin":
        return True
    if current_user.role == "teacher":
        t_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        assignment = db.session.get(Assignment, sub.assignment_id)
        return bool(t_rec and assignment and assignment.school_id == school_id and (assignment.teacher_id == t_rec.id or assignment.teacher_id is None))
    if current_user.role == "student":
        stu = _resolve_current_student(school_id)
        return bool(stu and sub.student_id == stu.id)
    if current_user.role == "parent":
        p_rec = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not p_rec:
            return False
        link = ParentStudent.query.filter_by(school_id=school_id, parent_id=p_rec.id, student_id=sub.student_id).first()
        if link:
            return True
        stu = db.session.get(Student, sub.student_id)
        return bool(stu and stu.school_id == school_id and stu.parent_id == p_rec.id)
    return False


@api.route("/submissions/<int:submission_id>/files/<int:attachment_id>", methods=["GET"])
@login_required
def api_download_submission_attachment(submission_id: int, attachment_id: int):
    school_id = get_current_school_id()
    sub = Submission.query.filter_by(id=submission_id, school_id=school_id).first_or_404()
    if not _authorize_submission_access(sub, school_id):
        return jsonify({"error": "You are not authorized to access this submission file."}), 403

    att = SubmissionAttachment.query.filter_by(id=attachment_id, submission_id=sub.id, school_id=school_id).first_or_404()
    try:
        file_buf, content_type = storage_service.download_file(
            att.file_path,
            local_dirs=[
                current_app.config.get("SUBMISSION_UPLOAD"),
                current_app.config.get("ASSIGNMENT_UPLOAD"),
                current_app.config.get("UPLOAD_FOLDER"),
            ],
        )
    except storage_service.StorageFileNotFoundError:
        return jsonify({"error": "Submission file not found in storage."}), 404
    except storage_service.StorageError as se:
        return jsonify({"error": str(se)}), 502

    inline = request.args.get("inline") in ("1", "true") and (att.file_type or "").lower() in _PREVIEWABLE_SUBMISSION_EXTS
    return send_file(
        file_buf,
        mimetype=att.content_type or content_type,
        as_attachment=not inline,
        download_name=att.file_name or os.path.basename(att.file_path.split("?")[0]),
    )


@api.route("/submissions/<int:submission_id>/download", methods=["GET"])
@login_required
def api_download_submission_primary(submission_id: int):
    school_id = get_current_school_id()
    sub = Submission.query.filter_by(id=submission_id, school_id=school_id).first_or_404()
    if not _authorize_submission_access(sub, school_id):
        return jsonify({"error": "You are not authorized to access this submission file."}), 403

    if not sub.file_path:
        return jsonify({"error": "No file attached to this submission."}), 404

    try:
        file_buf, content_type = storage_service.download_file(
            sub.file_path,
            local_dirs=[
                current_app.config.get("SUBMISSION_UPLOAD"),
                current_app.config.get("ASSIGNMENT_UPLOAD"),
                current_app.config.get("UPLOAD_FOLDER"),
            ],
        )
    except storage_service.StorageFileNotFoundError:
        return jsonify({"error": "Submission file not found in storage."}), 404
    except storage_service.StorageError as se:
        return jsonify({"error": str(se)}), 502

    fname = sub.file_name or os.path.basename(sub.file_path.split("?")[0])
    ext = (sub.file_type or (fname.rsplit(".", 1)[1].lower() if "." in fname else "")).lower()
    inline = request.args.get("inline") in ("1", "true") and ext in _PREVIEWABLE_SUBMISSION_EXTS
    return send_file(
        file_buf,
        mimetype=content_type,
        as_attachment=not inline,
        download_name=fname,
    )


@api.route("/submissions/<int:submission_id>/receipt", methods=["GET"])
@login_required
def api_submission_receipt(submission_id: int):
    school_id = get_current_school_id()
    sub = Submission.query.filter_by(id=submission_id, school_id=school_id).first_or_404()
    if not _authorize_submission_access(sub, school_id):
        return jsonify({"error": "You are not authorized to access this submission receipt."}), 403

    assignment = db.session.get(Assignment, sub.assignment_id)
    student = db.session.get(Student, sub.student_id)
    school = db.session.get(School, school_id)
    subject = db.session.get(Subject, assignment.subject_id) if assignment and assignment.subject_id else None
    serialized = _serialize_submission(sub, assignment)

    if request.args.get("format") == "json":
        return jsonify({
            "receipt_code": serialized["receipt_code"],
            "school_name": school.name if school else "SchoolStacks",
            "student_name": student.full_name if student else "—",
            "admission_no": student.admission_no if student else "—",
            "assignment_title": assignment.title if assignment else "—",
            "subject_name": subject.name if subject else "—",
            "submitted_at": serialized["submitted_at"],
            "version_number": serialized["version_number"],
            "is_late": serialized["is_late"],
            "status": serialized["status"],
            "files": [a["file_name"] for a in serialized["attachments"]],
        })

    files_lines = "\n".join(f"  - {a['file_name']}" for a in serialized["attachments"]) or "  - None"
    receipt_text = (
        f"====================================================\n"
        f"  {school.name if school else 'SchoolStacks'} — ASSIGNMENT SUBMISSION RECEIPT\n"
        f"====================================================\n"
        f"Receipt Code : {serialized['receipt_code']}\n"
        f"Student      : {student.full_name if student else '—'} ({student.admission_no if student else '—'})\n"
        f"Assignment   : {assignment.title if assignment else '—'}\n"
        f"Subject      : {subject.name if subject else '—'}\n"
        f"Version      : v{serialized['version_number']}\n"
        f"Submitted At : {serialized['submitted_at'] or '—'} UTC\n"
        f"Timeliness   : {'LATE SUBMISSION' if serialized['is_late'] else 'ON TIME'}\n"
        f"Status       : {serialized['status'].upper()}\n"
        f"Submitted Files:\n{files_lines}\n"
        f"====================================================\n"
    )
    return Response(
        receipt_text,
        mimetype="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="receipt_{serialized["receipt_code"]}.txt"',
            "Cache-Control": "private, no-store",
        },
    )


@api.route("/assignments/check-deadlines", methods=["POST"])
@login_required
def api_check_assignment_deadlines():
    """
    Explicit, idempotent endpoint to emit deduplicated upcoming-deadline (<=48h)
    and overdue/missing-submission notifications for the authenticated user's scope.
    Keeps GET overview endpoints completely read-only and side-effect-free.
    """
    school_id = get_current_school_id()
    target_students: list[Student] = []

    if current_user.role == "student":
        stu = _resolve_current_student(school_id)
        if stu:
            target_students = [stu]
    elif current_user.role == "parent":
        p = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if p:
            links = ParentStudent.query.filter_by(school_id=school_id, parent_id=p.id).all()
            target_students = [lk.student for lk in links if lk.student and lk.student.school_id == school_id]
    elif current_user.role in ("admin", "teacher"):
        target_students = Student.query.filter_by(school_id=school_id, status="active").all()

    emitted_count = 0
    for stu in target_students:
        if not stu.class_id:
            continue
        assigns = Assignment.query.filter_by(school_id=school_id, class_id=stu.class_id).all()
        subs = (
            Submission.query.filter_by(school_id=school_id, student_id=stu.id)
            .order_by(Submission.version_number.desc(), Submission.id.desc())
            .all()
        )
        latest_map: dict[int, Submission] = {}
        for s in subs:
            if s.assignment_id not in latest_map:
                latest_map[s.assignment_id] = s
        if _emit_deadline_notifications_for_student(stu, assigns, latest_map, school_id):
            emitted_count += 1

    if emitted_count > 0:
        db.session.commit()
    return jsonify({"status": "checked", "students_notified": emitted_count}), 200


# ══════════════════════════════════════════════════════════════════
#  PARENT PORTAL
# ══════════════════════════════════════════════════════════════════

@api.route("/parent/overview", methods=["GET"])
@login_required
def api_parent_overview():
    err = _require_role("parent")
    if err:
        return err
    school_id = get_current_school_id()
    p = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
    links = ParentStudent.query.filter_by(school_id=school_id, parent_id=p.id).all() if p else []
    children = [link.student for link in links if link.student and link.student.school_id == school_id]

    school_obj = db.session.get(School, school_id)
    terms = Term.query.filter_by(school_id=school_id).all()
    active_term_obj = next((t for t in terms if t.is_active), terms[0] if terms else None)
    active_ay = db.session.get(AcademicYear, active_term_obj.academic_year_id) if (active_term_obj and active_term_obj.academic_year_id) else None
    term_map = {t.id: t.name for t in terms}
    class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}
    subj_map = {s.id: s.name for s in Subject.query.filter_by(school_id=school_id).all()}
    teacher_map = {t.id: f"{t.first_name} {t.last_name}".strip() for t in Teacher.query.filter_by(school_id=school_id).all()}

    children_payload = []
    class_ids = []
    for child in children:
        if child.class_id:
            class_ids.append(child.class_id)
        # Only show published / approved examination marks to parents
        results = (
            Result.query.filter_by(school_id=school_id, student_id=child.id)
            .filter(Result.status.in_(["published", "approved"]) | Result.status.is_(None))
            .all()
        )
        att_records = (
            Attendance.query.filter_by(school_id=school_id, student_id=child.id)
            .order_by(Attendance.date.desc())
            .limit(30)
            .all()
        )
        pres_c = sum(1 for a in att_records if a.status in ("Present", "Late"))
        abs_c = sum(1 for a in att_records if a.status in ("Absent", "Sick", "Excused"))
        tot_d = len(att_records)
        att_rate = round(pres_c / tot_d * 100, 1) if tot_d > 0 else 100.0

        child_timetable = Timetable.query.filter_by(school_id=school_id, class_id=child.class_id).all()
        payments = (
            Payment.query.filter_by(school_id=school_id, student_id=child.id)
            .order_by(Payment.payment_date.desc())
            .all()
        )
        child_exams = (
            Exam.query.filter(
                Exam.school_id == school_id,
                db.or_(Exam.class_id == child.class_id, Exam.class_id.is_(None)),
            )
            .order_by(Exam.date.desc())
            .all()
        )
        child_assignments = (
            Assignment.query.filter_by(school_id=school_id, class_id=child.class_id)
            .order_by(Assignment.created_at.desc())
            .all()
        )
        child_all_subs = (
            Submission.query.filter_by(school_id=school_id, student_id=child.id)
            .order_by(Submission.version_number.desc(), Submission.id.desc())
            .all()
        )
        child_latest_by_aid: dict[int, Submission] = {}
        for csub in child_all_subs:
            if csub.assignment_id not in child_latest_by_aid:
                child_latest_by_aid[csub.assignment_id] = csub
        child_materials = (
            Material.query.filter_by(school_id=school_id, class_id=child.class_id)
            .order_by(Material.id.desc())
            .all()
        )
        child_notes = (
            ClassroomNote.query.filter_by(
                school_id=school_id,
                class_id=child.class_id,
                is_published=True,
                is_archived=False,
            )
            .order_by(ClassroomNote.created_at.desc())
            .all()
        )
        child_class_name = class_map.get(child.class_id, "—")
        children_payload.append({
            "id": child.id,
            "admission_no": child.admission_no,
            "first_name": child.first_name,
            "middle_name": child.middle_name or "",
            "last_name": child.last_name,
            "full_name": child.full_name,
            "dob": child.dob.isoformat() if child.dob else "",
            "gender": child.gender or "",
            "street_address": child.street_address or "",
            "city": child.city or "",
            "country": child.country or "",
            "date_of_entry": child.date_of_entry.isoformat() if child.date_of_entry else "",
            "avatar_url": _avatar_url_for("student", child.id, _record_avatar_path(child)),
            "has_avatar": bool(_record_avatar_path(child)),
            "class_id": child.class_id,
            "class_name": child_class_name,
            "school_name": school_obj.name if school_obj else None,
            "active_term": {
                "id": active_term_obj.id,
                "name": active_term_obj.name,
                "academic_year": active_ay.year if active_ay else str(datetime.date.today().year),
            } if active_term_obj else None,
            "exams": [
                {
                    "id": ex.id,
                    "name": ex.name,
                    "term_name": term_map.get(ex.term_id, "—"),
                    "start_date": ex.start_date.isoformat() if ex.start_date else (ex.date.isoformat() if ex.date else None),
                    "end_date": ex.end_date.isoformat() if ex.end_date else (ex.start_date.isoformat() if ex.start_date else (ex.date.isoformat() if ex.date else None)),
                    "date": ex.date.isoformat() if ex.date else (ex.start_date.isoformat() if ex.start_date else None),
                    "start_time": ex.start_time or "",
                    "end_time": ex.end_time or "",
                    "venue": ex.venue or "",
                    "exam_type": ex.exam_type or "Main",
                }
                for ex in child_exams
            ],
            "assignments": [
                (lambda a, csub: {
                    "id": a.id,
                    "title": a.title,
                    "description": a.description or "",
                    "subject_name": subj_map.get(a.subject_id, "—"),
                    "class_name": child_class_name,
                    "teacher_name": teacher_map.get(a.teacher_id, "School Staff"),
                    "assignment_date": a.assignment_date.isoformat() if getattr(a, "assignment_date", None) else None,
                    "deadline": a.deadline.isoformat() if a.deadline else None,
                    "created_at": a.created_at.isoformat() if getattr(a, "created_at", None) else None,
                    "has_attachment": bool(getattr(a, "attachment_path", None)),
                    "attachment_name": getattr(a, "attachment_name", None),
                    "attachment_type": getattr(a, "attachment_type", None),
                    "max_marks": float(getattr(a, "max_marks", None) or 100.0),
                    "submitted": csub is not None,
                    "category": _compute_student_assignment_category(a, csub),
                    "submission_status": (csub.status or ("graded" if csub.marks is not None else "submitted")) if csub else "not_submitted",
                    "is_late": bool(csub.is_late) if csub else False,
                    "submitted_at": csub.submitted_at.isoformat() if (csub and csub.submitted_at) else None,
                    "marks": csub.marks if csub else None,
                    "grade": _serialize_submission(csub, a)["grade"] if csub else None,
                    "feedback": csub.feedback if csub else None,
                    "latest_submission": _serialize_submission(csub, a) if csub else None,
                })(a, child_latest_by_aid.get(a.id))
                for a in child_assignments
            ],
            "materials": [
                {
                    "id": m.id,
                    "title": m.title,
                    "description": m.description or "",
                    "filename": m.filename,
                    "file_size": getattr(m, "file_size", None),
                    "subject_name": subj_map.get(m.subject_id, "—"),
                    "class_name": child_class_name,
                    "teacher_name": teacher_map.get(m.teacher_id, "School Staff"),
                    "upload_date": m.upload_date.isoformat() if getattr(m, "upload_date", None) else None,
                }
                for m in child_materials
                if not getattr(m, "is_archived", False)
            ],
            "classroom_notes": [
                {
                    "id": n.id,
                    "title": n.title,
                    "description": n.description or "",
                    "topic": n.topic or "",
                    "subject_name": subj_map.get(n.subject_id, "—"),
                    "class_name": child_class_name,
                    "teacher_name": teacher_map.get(n.teacher_id, "School Staff"),
                    "has_attachment": bool(n.attachment_path),
                    "attachment_name": n.attachment_name,
                    "attachment_type": n.attachment_type,
                    "file_size": n.file_size,
                    "publication_date": n.publication_date.isoformat() if n.publication_date else None,
                    "created_at": n.created_at.isoformat() if n.created_at else None,
                }
                for n in child_notes
            ],
            "fee_balances": [
                (lambda fs_sum: {
                    "term_id": t.id,
                    "term_name": t.name,
                    "total_fees": fs_sum["total_fees"],
                    "amount_paid": fs_sum["amount_paid"],
                    "balance": fs_sum["balance"],
                    "credit_amount": fs_sum["credit_amount"],
                    "categories": fs_sum["categories"],
                })(get_student_term_fee_summary(child.id, t.id, school_id))
                for t in terms
            ],
            "results": [
                (lambda g_info: {
                    "id": r.id,
                    "subject": r.subject.name if r.subject else subj_map.get(r.subject_id, "—"),
                    "exam": r.exam.name if r.exam else "Exam",
                    "term_id": r.exam.term_id if r.exam else None,
                    "marks": r.marks,
                    "grade": g_info["grade"],
                    "grade_description": g_info["description"],
                    "grading_scale": g_info["scale"],
                    "remarks": getattr(r, "remarks", "") or "",
                })(evaluate_grade(r.marks, scale=resolve_grading_scale(exam=r.exam, school_class=child.school_class, school_id=school_id)))
                for r in results
            ],
            "attendance": [
                {
                    "id": a.id,
                    "date": a.date.isoformat() if a.date else None,
                    "status": a.status,
                    "remarks": a.remarks or "",
                }
                for a in att_records
            ],
            "attendance_stats": {
                "present": pres_c,
                "absent": abs_c,
                "total": tot_d,
                "rate": att_rate,
            },
            "timetable": [
                {
                    "id": tt.id,
                    "day": tt.day,
                    "start_time": tt.start_time,
                    "end_time": tt.end_time,
                    "subject_name": subj_map.get(tt.subject_id, "—"),
                    "room": tt.room or "Main Classroom",
                }
                for tt in child_timetable
            ],
            "terms": [
                {
                    "id": t.id,
                    "name": t.name,
                }
                for t in terms
            ],
            "payments": [
                {
                    "id": pay.id,
                    "term_name": term_map.get(pay.term_id, "—"),
                    "amount_paid": pay.amount_paid,
                    "currency": pay.currency or "ZMW",
                    "reference": pay.reference,
                    "lipila_reference_id": pay.lipila_reference_id,
                    "payment_method": pay.payment_method or "manual",
                    "status": pay.status or "completed",
                    "payment_date": pay.payment_date.isoformat() if pay.payment_date else None,
                }
                for pay in payments
            ],
        })

    announcements = (
        Announcement.query.filter(
            Announcement.school_id == school_id,
            db.or_(
                Announcement.class_id.in_(class_ids) if class_ids else False,
                Announcement.class_id.is_(None),
            ),
        )
        .order_by(Announcement.created_at.desc())
        .limit(15)
        .all()
    )

    return jsonify({
        "parent": {
            "id": p.id if p else None,
            "first_name": p.first_name if p else current_user.username,
            "middle_name": (p.middle_name or "") if p else "",
            "last_name": p.last_name if p else "",
            "full_name": p.full_name if p else current_user.username,
            "dob": p.dob.isoformat() if (p and p.dob) else "",
            "gender": (p.gender or "") if p else "",
            "phone": p.phone if p else None,
            "email": (p.email or current_user.email or "") if p else (current_user.email or ""),
            "street_address": (p.street_address or "") if p else "",
            "city": (p.city or "") if p else "",
            "country": (p.country or "") if p else "",
            "address": (p.address or "") if p else "",
            "date_of_entry": p.date_of_entry.isoformat() if (p and p.date_of_entry) else "",
            "avatar_url": _avatar_url_for("parent", p.id, p.avatar_path or current_user.avatar_path) if p else _avatar_url_for("user", current_user.id, current_user.avatar_path),
            "has_avatar": bool((p.avatar_path if p else None) or current_user.avatar_path),
        },
        "children": children_payload,
        "announcements": [
            {
                "id": ann.id,
                "title": ann.title,
                "message": ann.message,
                "created_at": ann.created_at.isoformat() if ann.created_at else None,
            }
            for ann in announcements
        ],
    })


# ══════════════════════════════════════════════════════════════════
#  BILLING, LIPILA CHECKOUTS, SANDBOX SIMULATOR & RECEIPTS
# ══════════════════════════════════════════════════════════════════

@api.route("/billing/plans", methods=["GET"])
@login_required
def api_billing_plans():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    school = School.query.filter_by(id=school_id, is_active=True).first_or_404()
    subs = (
        Subscription.query.filter_by(school_id=school.id)
        .order_by(Subscription.created_at.desc())
        .limit(15)
        .all()
    )
    client = LipilaClient()
    return jsonify({
        "school": _serialize_school(school),
        "prices": current_app.config["PLAN_PRICES"],
        "limits": current_app.config["PLAN_LIMITS"],
        "features": current_app.config["PLAN_FEATURES"],
        "simulator_mode": client.simulator_enabled,
        "subscriptions": [
            {
                "id": s.id,
                "plan": s.plan,
                "billing_cycle": s.billing_cycle,
                "amount": s.amount,
                "currency": s.currency,
                "payment_method": s.payment_method,
                "lipila_reference_id": s.lipila_reference_id,
                "status": s.status,
                "is_sandbox_simulated": s.is_sandbox_simulated,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in subs
        ],
    })


@api.route("/billing/checkout-subscription", methods=["POST"])
@login_required
def api_checkout_subscription():
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    school = School.query.filter_by(id=school_id, is_active=True).first_or_404()
    data = request.get_json(silent=True) or request.form

    plan = (data.get("plan") or "").strip().lower()
    cycle = (data.get("cycle") or "monthly").strip().lower()
    payment_method = (data.get("payment_method") or "mobile_money").strip().lower()
    phone_number = (data.get("phone_number") or school.phone or "").strip()

    prices = current_app.config["PLAN_PRICES"]
    if plan not in prices or plan == "free" or cycle not in ("monthly", "yearly"):
        return jsonify({"error": "Invalid plan or billing cycle."}), 400
    if payment_method not in ("mobile_money", "card"):
        return jsonify({"error": "Please select Mobile Money or Card payment."}), 400

    amount_key = "amount_yearly" if cycle == "yearly" else "amount_monthly"
    amount = float(prices[plan].get(amount_key, 0))
    currency = prices[plan].get("currency", "ZMW")

    client = LipilaClient()
    reference_id = client.generate_reference("SUB")

    sub = Subscription(
        school_id=school.id,
        lipila_reference_id=reference_id,
        payment_method=payment_method,
        account_number=normalize_zambia_phone(phone_number) if phone_number else None,
        plan=plan,
        billing_cycle=cycle,
        amount=amount,
        currency=currency,
        status="pending",
        is_sandbox_simulated=client.simulator_enabled,
    )
    db.session.add(sub)
    record_activity(
        "subscription",
        "subscription_initiated",
        f"Subscription checkout initiated for {plan.title()} ({cycle}) — K{amount:.2f} via {payment_method} ({reference_id}).",
        school_id=school.id,
        status="pending",
        target_type="subscription",
        target_id=reference_id,
        commit=False,
    )
    db.session.commit()

    is_prod_lipila = bool(current_app.config.get("IS_PRODUCTION")) or (
        str(current_app.config.get("LIPILA_ENV") or "").strip().lower() == "production"
    )
    callback_url = str(current_app.config.get("LIPILA_CALLBACK_URL") or "").strip()
    if not callback_url and not is_prod_lipila:
        callback_url = request.host_url.rstrip("/") + "/billing/webhook/lipila"
    back_url = request.host_url.rstrip("/") + f"/billing/status/{reference_id}"
    narration = f"EduManage {plan.title()} ({cycle}) - {school.name}"

    try:
        if payment_method == "mobile_money":
            res = client.initiate_mobile_money_collection(
                reference_id=reference_id,
                amount=amount,
                phone_number=phone_number,
                narration=narration,
                email=school.email,
                callback_url=callback_url,
            )
        else:
            customer_first = (school.name or "").strip()[:50]
            customer_email = (school.email or current_user.email or "").strip()
            if not customer_first or not customer_email:
                sub.status = "failed"
                db.session.commit()
                return jsonify({"error": "School name and email are required for card checkout."}), 400
            res = client.initiate_card_collection(
                reference_id=reference_id,
                amount=amount,
                customer_info={
                    "first_name": customer_first,
                    "last_name": "School",
                    "email": customer_email,
                    "phone_number": phone_number or school.phone or "0977000000",
                    "country": "Zambia",
                    "city": "Lusaka",
                    "address": school.address or "Lusaka, Zambia",
                },
                narration=narration,
                back_url=back_url,
                callback_url=callback_url,
                reference_data=f"school_id={school.id};plan={plan};cycle={cycle}",
            )
    except LipilaError as exc:
        sub.status = "failed"
        db.session.commit()
        return jsonify({"error": str(exc)}), 400

    sub.lipila_transaction_id = res.get("transaction_id")
    sub.is_sandbox_simulated = bool(res.get("is_simulated"))
    db.session.commit()

    return jsonify({
        "reference_id": reference_id,
        "status": sub.status,
        "simulator": bool(res.get("is_simulated")),
        "redirect_url": res.get("redirect_url"),
    })


@api.route("/billing/checkout-fee", methods=["POST"])
@login_required
@plan_feature_required("starter")
def api_checkout_fee():
    from decimal import Decimal

    data = request.get_json(silent=True) or request.form
    try:
        student_id = int(data.get("student_id"))
        term_id = int(data.get("term_id"))
    except (ValueError, TypeError):
        return jsonify({"error": "Valid student, term, and ZMW amount are required."}), 400

    try:
        amount_dec = parse_zmw_amount(data.get("amount"), allow_zero=False)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    student, school = _authorize_student_fee_access(student_id)
    term = Term.query.filter_by(id=term_id, school_id=school.id).first_or_404()

    payment_method = (data.get("payment_method") or "mobile_money").strip().lower()
    phone_number = (data.get("phone_number") or "").strip()
    if payment_method not in ("mobile_money", "card"):
        return jsonify({"error": "Please select Mobile Money or Card payment."}), 400

    customer_first = (student.first_name or "").strip()[:50]
    customer_last = (student.last_name or "").strip()[:50]
    customer_email = (current_user.email or school.email or "").strip()
    if payment_method == "card" and (not customer_first or not customer_last or not customer_email):
        return jsonify({"error": "Student name and a valid contact email are required for card checkout."}), 400

    client = LipilaClient()
    reference_id = client.generate_reference("FEE")
    school_id_val = school.id
    school_currency = (school.currency or "ZMW").upper()
    school_phone = school.phone
    school_address = school.address
    term_name = term.name

    # Lock student row inside a short transaction before balance check & pending insert.
    # Commit completes BEFORE the outbound Lipila HTTP request so no DB lock is held over network I/O.
    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))
    try:
        locked_student = (
            db.session.query(Student)
            .filter_by(id=student_id, school_id=school_id_val)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not locked_student:
            db.session.rollback()
            return jsonify({"error": "Student not found."}), 404

        balance_dec = Decimal(str(calculate_balance(locked_student.id, term_id, school_id_val))).quantize(Decimal("0.01"))
        if balance_dec <= Decimal("0.00"):
            db.session.rollback()
            return jsonify({"error": "There is no outstanding fee balance for this term."}), 400
        if amount_dec > balance_dec:
            db.session.rollback()
            return jsonify({"error": f"Amount cannot exceed outstanding balance of K{balance_dec:.2f}."}), 400

        amount = float(amount_dec)
        narration_text = (
            f"School Fees - {locked_student.first_name} {locked_student.last_name} "
            f"({locked_student.admission_no}) - {term_name}"
        )
        student_address = locked_student.address
        payment = Payment(
            school_id=school_id_val,
            student_id=locked_student.id,
            term_id=term_id,
            amount_paid=amount,
            currency=school_currency,
            reference=None,
            bank_reference=None,
            lipila_reference_id=reference_id,
            payment_method=payment_method,
            account_number=normalize_zambia_phone(phone_number) if phone_number else None,
            status="pending",
            is_sandbox_simulated=client.simulator_enabled,
            narration=narration_text,
        )
        db.session.add(payment)
        record_activity(
            "payment",
            "fee_payment_initiated",
            f"School fee payment initiated ({locked_student.admission_no}) — K{amount:.2f} via {payment_method} ({reference_id}).",
            school_id=school_id_val,
            status="pending",
            target_type="payment",
            target_id=reference_id,
            commit=False,
        )
        db.session.commit()
        payment_id = payment.id
    except Exception:
        db.session.rollback()
        raise

    is_prod_lipila = bool(current_app.config.get("IS_PRODUCTION")) or (
        str(current_app.config.get("LIPILA_ENV") or "").strip().lower() == "production"
    )
    callback_url = str(current_app.config.get("LIPILA_CALLBACK_URL") or "").strip()
    if not callback_url and not is_prod_lipila:
        callback_url = request.host_url.rstrip("/") + "/billing/webhook/lipila"
    back_url = request.host_url.rstrip("/") + f"/billing/status/{reference_id}"

    try:
        if payment_method == "mobile_money":
            res = client.initiate_mobile_money_collection(
                reference_id=reference_id,
                amount=amount,
                phone_number=phone_number,
                narration=narration_text,
                email=customer_email,
                callback_url=callback_url,
            )
        else:
            res = client.initiate_card_collection(
                reference_id=reference_id,
                amount=amount,
                customer_info={
                    "first_name": customer_first,
                    "last_name": customer_last,
                    "email": customer_email,
                    "phone_number": phone_number or school_phone or "0977000000",
                    "country": "Zambia",
                    "city": "Lusaka",
                    "address": student_address or school_address or "Lusaka, Zambia",
                },
                narration=narration_text,
                back_url=back_url,
                callback_url=callback_url,
                reference_data=f"school_id={school_id_val};student_id={student_id};term_id={term_id}",
            )
    except LipilaError as exc:
        p_fail = db.session.get(Payment, payment_id)
        if p_fail and p_fail.status == "pending":
            p_fail.status = "failed"
            db.session.commit()
        return jsonify({"error": str(exc)}), 400

    p_upd = db.session.get(Payment, payment_id)
    if p_upd:
        p_upd.lipila_transaction_id = res.get("transaction_id")
        p_upd.is_sandbox_simulated = bool(res.get("is_simulated"))
        db.session.commit()

    return jsonify({
        "reference_id": reference_id,
        "status": p_upd.status if p_upd else "pending",
        "simulator": bool(res.get("is_simulated")),
        "redirect_url": res.get("redirect_url"),
    })


def _can_access_billing_record(sub: Subscription | None, payment: Payment | None) -> bool:
    """Strict record-level authorization for billing status, sandbox, and receipt endpoints."""
    if not sub and not payment:
        return False
    if current_user.is_superadmin:
        return True
    school_id = get_current_school_id(required=False)
    if not school_id:
        return False

    if sub:
        return current_user.role == "admin" and sub.school_id == school_id

    if payment.school_id != school_id:
        return False
    if current_user.role == "admin":
        return True
    if current_user.role == "student":
        stu = Student.query.filter_by(id=payment.student_id, school_id=school_id).first()
        if not stu:
            return False
        return bool(
            stu.user_id == current_user.id
            or current_user.student_id == stu.id
            or stu.admission_no == current_user.username
        )
    if current_user.role == "parent":
        p = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not p:
            return False
        if ParentStudent.query.filter_by(
            school_id=school_id, parent_id=p.id, student_id=payment.student_id
        ).first():
            return True
        stu = Student.query.filter_by(id=payment.student_id, school_id=school_id).first()
        return bool(stu and stu.parent_id == p.id)
    # Teachers and all other roles are strictly denied
    return False


def _lookup_authorized_billing_record(reference_id: str):
    """Look up a subscription or fee payment and enforce ownership without leaking existence."""
    if current_user.is_superadmin:
        sub = Subscription.query.filter_by(lipila_reference_id=reference_id).first()
        payment = None if sub else Payment.query.filter_by(lipila_reference_id=reference_id).first()
    else:
        school_id = get_current_school_id(required=False)
        if not school_id:
            return None, None
        sub = Subscription.query.filter_by(lipila_reference_id=reference_id, school_id=school_id).first()
        payment = None if sub else Payment.query.filter_by(lipila_reference_id=reference_id, school_id=school_id).first()

    if not _can_access_billing_record(sub, payment):
        return None, None
    return sub, payment


@api.route("/billing/status/<reference_id>", methods=["GET", "POST"])
@login_required
def api_billing_status(reference_id):
    # Step 1: Read record and authorize caller
    sub, payment = _lookup_authorized_billing_record(reference_id)
    if not sub and not payment:
        return jsonify({"error": "Transaction not found."}), 404

    client = LipilaClient()
    record = sub or payment
    should_poll = record.status == "pending" and not client.simulator_enabled

    if should_poll:
        # Step 2: End open DB transaction BEFORE waiting on outbound Lipila HTTP request
        db.session.rollback()
        status_res = None
        try:
            status_res = client.check_transaction_status(reference_id)
        except LipilaError:
            status_res = None

        if status_res is not None:
            remote_status = status_res.get("status", "pending")
            remote_amount = status_res.get("amount")
            remote_currency = (status_res.get("currency") or "").strip().upper()

            if remote_status in ("completed", "failed"):
                # Steps 3-8: Start fresh transaction, re-read & re-authorize, lock row, validate, settle once
                if db.engine.dialect.name == "sqlite":
                    db.session.execute(db.text("BEGIN IMMEDIATE"))
                try:
                    sub, payment = _lookup_authorized_billing_record(reference_id)
                    if not sub and not payment:
                        db.session.rollback()
                        return jsonify({"error": "Transaction not found."}), 404

                    record = sub or payment
                    expected_amount = record.amount if sub else record.amount_paid
                    expected_currency = (record.currency or "ZMW").upper()

                    if remote_status == "completed":
                        currency_ok = (not remote_currency) or (remote_currency == expected_currency)
                        amount_ok = amounts_match_zmw(remote_amount, expected_amount)
                        if currency_ok and amount_ok:
                            if sub:
                                sub = _settle_subscription(sub, "completed", status_res.get("transaction_id"), is_simulated=False)
                            else:
                                payment = _settle_fee_payment(payment, "completed", status_res.get("transaction_id"), is_simulated=False)
                        else:
                            db.session.rollback()
                            current_app.logger.warning(
                                "Rejected live status settlement for ref=%s: amount_ok=%s currency_ok=%s",
                                reference_id,
                                amount_ok,
                                currency_ok,
                            )
                    elif remote_status == "failed":
                        if sub:
                            sub = _settle_subscription(sub, "failed", status_res.get("transaction_id"), is_simulated=False)
                        else:
                            payment = _settle_fee_payment(payment, "failed", status_res.get("transaction_id"), is_simulated=False)
                except Exception:
                    db.session.rollback()
                    raise

        # Refresh record for final serialization
        sub, payment = _lookup_authorized_billing_record(reference_id)
        if not sub and not payment:
            return jsonify({"error": "Transaction not found."}), 404

    record = sub or payment
    record_school_id = record.school_id

    if sub:
        return jsonify({
            "kind": "subscription",
            "reference_id": sub.lipila_reference_id,
            "transaction_id": sub.lipila_transaction_id,
            "status": sub.status,
            "amount": sub.amount,
            "currency": sub.currency,
            "payment_method": sub.payment_method,
            "account_number": sub.account_number,
            "plan": sub.plan,
            "billing_cycle": sub.billing_cycle,
            "is_sandbox": sub.is_sandbox_simulated or client.simulator_enabled,
            "receipt_id": None,
            "receipt_ref": None,
        })

    student = Student.query.filter_by(id=payment.student_id, school_id=record_school_id).first()
    term = Term.query.filter_by(id=payment.term_id, school_id=record_school_id).first()
    return jsonify({
        "kind": "fee",
        "reference_id": payment.lipila_reference_id,
        "transaction_id": payment.lipila_transaction_id,
        "status": payment.status,
        "amount": payment.amount_paid,
        "currency": payment.currency or "ZMW",
        "payment_method": payment.payment_method,
        "account_number": payment.account_number,
        "student_id": payment.student_id,
        "student_name": f"{student.first_name} {student.last_name}" if student else "—",
        "term_name": term.name if term else "—",
        "is_sandbox": payment.is_sandbox_simulated or client.simulator_enabled,
        "receipt_id": payment.id if payment.status == "completed" else None,
        "receipt_ref": payment.reference if payment.status == "completed" else None,
    })


@api.route("/billing/sandbox/<reference_id>", methods=["POST"])
@login_required
def api_billing_sandbox_action(reference_id):
    if current_app.config.get("IS_PRODUCTION"):
        return jsonify({"error": "Sandbox simulator is disabled in production."}), 403

    client = LipilaClient()
    if not client.simulator_enabled:
        return jsonify({"error": "Sandbox simulator is disabled."}), 403

    sub, payment = _lookup_authorized_billing_record(reference_id)
    if not sub and not payment:
        return jsonify({"error": "Transaction not found."}), 404

    data = request.get_json(silent=True) or request.form
    action = (data.get("action") or "").strip().lower()
    if action not in ("approve", "decline"):
        return jsonify({"error": "Invalid sandbox action. Expected 'approve' or 'decline'."}), 400

    is_sub = bool(sub)
    target_id = (sub or payment).id

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        ModelCls = Subscription if is_sub else Payment
        locked = (
            db.session.query(ModelCls)
            .filter_by(id=target_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not locked or not _can_access_billing_record(locked if is_sub else None, None if is_sub else locked):
            db.session.rollback()
            return jsonify({"error": "Transaction not found."}), 404

        if locked.status != "pending":
            db.session.rollback()
            return jsonify({
                "error": f"Sandbox action is only allowed for pending transactions (current status: {locked.status})."
            }), 400

        sim_tx_id = f"SIM-TX-{reference_id[-10:]}"
        if action == "approve":
            if is_sub:
                _settle_subscription(locked, "completed", transaction_id=sim_tx_id, is_simulated=True)
            else:
                _settle_fee_payment(locked, "completed", transaction_id=sim_tx_id, is_simulated=True)
        else:
            if is_sub:
                _settle_subscription(locked, "failed", transaction_id=sim_tx_id, is_simulated=True)
            else:
                _settle_fee_payment(locked, "failed", transaction_id=sim_tx_id, is_simulated=True)
    except Exception:
        db.session.rollback()
        raise

    return api_billing_status(reference_id)


@api.route("/billing/receipt/<int:payment_id>", methods=["GET"])
@login_required
def api_billing_receipt(payment_id):
    if current_user.is_superadmin:
        payment = db.session.get(Payment, payment_id)
        if not payment:
            return jsonify({"error": "Receipt not found."}), 404
    else:
        school_id = get_current_school_id(required=False)
        if not school_id:
            return jsonify({"error": "Unauthorized."}), 403
        payment = Payment.query.filter_by(id=payment_id, school_id=school_id).first()
        if not payment:
            return jsonify({"error": "Receipt not found."}), 404

    if not _can_access_billing_record(None, payment):
        return jsonify({"error": "Unauthorized access to receipt."}), 403

    if payment.status not in ("completed", None):
        return jsonify({"error": "Receipt is only available after payment is confirmed."}), 403

    school = db.session.get(School, payment.school_id)
    student = db.session.get(Student, payment.student_id)
    term = db.session.get(Term, payment.term_id)
    school_class = db.session.get(SchoolClass, student.class_id) if student and student.class_id else None

    fee_summary = (
        get_student_term_fee_summary(student.id, term.id, school_id=payment.school_id)
        if (student and term)
        else {"total_fees": 0.0, "amount_paid": 0.0, "balance": 0.0, "credit_amount": 0.0, "categories": []}
    )

    return jsonify({
        "id": payment.id,
        "reference": payment.reference,
        "bank_reference": payment.bank_reference,
        "lipila_reference_id": payment.lipila_reference_id,
        "lipila_transaction_id": payment.lipila_transaction_id,
        "amount_paid": payment.amount_paid,
        "currency": payment.currency or "ZMW",
        "payment_method": payment.payment_method or "manual",
        "status": payment.status or "completed",
        "is_sandbox_simulated": bool(payment.is_sandbox_simulated),
        "payment_date": payment.payment_date.isoformat() if payment.payment_date else None,
        "school": _serialize_school(school),
        "student": {
            "id": student.id if student else None,
            "admission_no": student.admission_no if student else "—",
            "first_name": student.first_name if student else "—",
            "last_name": student.last_name if student else "",
            "class_name": school_class.name if school_class else "—",
        },
        "term_name": term.name if term else "—",
        "total_term_fees": fee_summary["total_fees"],
        "total_term_paid": fee_summary["amount_paid"],
        "fee_breakdown": fee_summary["categories"],
        "remaining_balance": fee_summary["balance"],
        "credit_amount": fee_summary.get("credit_amount", 0.0),
    })


# ══════════════════════════════════════════════════════════════════
#  NOTIFICATIONS
# ══════════════════════════════════════════════════════════════════

def _user_notifications_query():
    """Return a strictly tenant- and user-scoped Notification query for current_user."""
    if current_user.school_id:
        return Notification.query.filter_by(
            school_id=current_user.school_id,
            user_id=current_user.id,
        )
    if current_user.role == "superadmin":
        return Notification.query.filter_by(user_id=current_user.id)
    return None


@api.route("/notifications", methods=["GET"])
@login_required
def api_notifications():
    query = _user_notifications_query()
    if query is None:
        return jsonify({"notifications": [], "unread_notifications": 0})
    notes = (
        query.order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(50)
        .all()
    )
    unread_count = query.filter_by(is_read=False).count()
    return jsonify({
        "notifications": [serialize_notification(n, current_user) for n in notes],
        "unread_notifications": unread_count,
    })


@api.route("/notifications/<int:note_id>/read", methods=["POST"])
@login_required
def api_mark_notification_read(note_id):
    query = _user_notifications_query()
    if query is None:
        return jsonify({"error": "Notification not found."}), 404
    note = query.filter_by(id=note_id).first_or_404()
    if not note.is_read:
        note.is_read = True
        db.session.commit()
    unread_count = query.filter_by(is_read=False).count()
    serialized = serialize_notification(note, current_user)
    return jsonify({
        "message": "Notification marked as read.",
        "notification": serialized,
        "target_url": serialized["target_url"],
        "unread_notifications": unread_count,
    })


@api.route("/notifications/read-all", methods=["POST"])
@login_required
def api_mark_all_notifications_read():
    query = _user_notifications_query()
    if query is None:
        return jsonify({"message": "All notifications marked as read.", "unread_notifications": 0})
    query.filter_by(is_read=False).update({"is_read": True}, synchronize_session=False)
    db.session.commit()
    return jsonify({
        "message": "All notifications marked as read.",
        "unread_notifications": 0,
    })


# ══════════════════════════════════════════════════════════════════
#  SUPERADMIN CONSOLE — PLATFORM MONITORING, SCHOOL DETAILS & AUDIT
# ══════════════════════════════════════════════════════════════════

def _max_dt(*values):
    valid = [v for v in values if v is not None]
    return max(valid) if valid else None


def _compute_school_last_activity(school: School) -> datetime.datetime | None:
    sid = school.id
    latest_log = (
        db.session.query(func.max(ActivityLog.created_at))
        .filter(ActivityLog.school_id == sid)
        .scalar()
    )
    latest_login = (
        db.session.query(func.max(User.last_login_at))
        .filter(User.school_id == sid)
        .scalar()
    )
    latest_sub = (
        db.session.query(func.max(Subscription.created_at))
        .filter(Subscription.school_id == sid)
        .scalar()
    )
    latest_sub_rec = (
        db.session.query(func.max(Subscription.reconciled_at))
        .filter(Subscription.school_id == sid)
        .scalar()
    )
    latest_pay = (
        db.session.query(func.max(Payment.payment_date))
        .filter(Payment.school_id == sid)
        .scalar()
    )
    latest_ann = (
        db.session.query(func.max(Announcement.created_at))
        .filter(Announcement.school_id == sid)
        .scalar()
    )
    latest_stu = (
        db.session.query(func.max(Student.created_at))
        .filter(Student.school_id == sid)
        .scalar()
    )
    latest_asgn = (
        db.session.query(func.max(Assignment.created_at))
        .filter(Assignment.school_id == sid)
        .scalar()
    )
    latest_subm = (
        db.session.query(func.max(Submission.submitted_at))
        .filter(Submission.school_id == sid)
        .scalar()
    )
    latest_mat = (
        db.session.query(func.max(Material.upload_date))
        .filter(Material.school_id == sid)
        .scalar()
    )
    latest_att_date = (
        db.session.query(func.max(Attendance.date))
        .filter(Attendance.school_id == sid)
        .scalar()
    )
    latest_att_dt = (
        datetime.datetime.combine(latest_att_date, datetime.time(12, 0))
        if latest_att_date
        else None
    )

    return _max_dt(
        school.last_activity_at,
        latest_log,
        latest_login,
        latest_sub,
        latest_sub_rec,
        latest_pay,
        latest_ann,
        latest_stu,
        latest_asgn,
        latest_subm,
        latest_mat,
        latest_att_dt,
        school.created_at,
    )


def _school_subscription_state(school: School) -> dict:
    now = utc_now()
    on_trial = school.is_on_trial()
    sub_active = school.subscription_active()

    has_past_due = (
        Subscription.query.filter_by(school_id=school.id, status="past_due").first()
        is not None
    )
    trial_expired = bool(
        school.plan == "free"
        and school.trial_ends_at
        and school.trial_ends_at <= now
        and (not school.subscription_ends_at or school.subscription_ends_at <= now)
    )
    paid_expired = bool(
        school.plan != "free"
        and not on_trial
        and (not school.subscription_ends_at or school.subscription_ends_at <= now)
    )
    is_expired_or_overdue = bool(has_past_due or trial_expired or paid_expired)

    if not school.is_active:
        status_label = "Suspended"
    elif is_expired_or_overdue:
        status_label = "Expired / Overdue"
    elif school.plan != "free" and sub_active:
        status_label = "Active Paid"
    elif on_trial:
        status_label = "On Trial"
    else:
        status_label = "Free Tier"

    return {
        "on_trial": on_trial,
        "subscription_active": sub_active,
        "is_expired_or_overdue": is_expired_or_overdue,
        "status_label": status_label,
    }


def _school_mrr_zmw(school: School) -> float:
    if not school.is_active or school.plan == "free":
        return 0.0
    if not school.subscription_active():
        return 0.0
    prices = current_app.config.get("PLAN_PRICES", {})
    info = prices.get(school.plan, {})
    if school.billing_cycle == "yearly":
        return round(float(info.get("amount_yearly", 0)) / 12.0, 2)
    return round(float(info.get("amount_monthly", 0)), 2)


def _serialize_school_for_superadmin(school: School) -> dict:
    sub_state = _school_subscription_state(school)
    last_activity = _compute_school_last_activity(school)
    admin_users = (
        User.query.filter_by(school_id=school.id, role="admin")
        .order_by(User.id.asc())
        .all()
    )
    primary_admin = admin_users[0] if admin_users else None

    return {
        **_serialize_school(school),
        **sub_state,
        "is_email_verified": bool(school.is_email_verified),
        "created_at": school.created_at.isoformat() if school.created_at else None,
        "last_activity_at": last_activity.isoformat() if last_activity else None,
        "suspended_at": school.suspended_at.isoformat() if school.suspended_at else None,
        "suspension_reason": school.suspension_reason,
        "mrr_zmw": _school_mrr_zmw(school),
        "student_count": Student.query.filter_by(school_id=school.id).count(),
        "teacher_count": Teacher.query.filter_by(school_id=school.id).count(),
        "parent_count": Parent.query.filter_by(school_id=school.id).count(),
        "admin_count": len(admin_users),
        "primary_admin": {
            "id": primary_admin.id,
            "username": primary_admin.username,
            "email": primary_admin.email or school.email,
            "is_verified": bool(primary_admin.is_verified),
            "last_login_at": (
                primary_admin.last_login_at.isoformat()
                if primary_admin.last_login_at
                else None
            ),
        }
        if primary_admin
        else None,
    }


def _build_activity_feed(
    *,
    school_id: int | None = None,
    category: str | None = None,
    role: str | None = None,
    status: str | None = None,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
    search_q: str | None = None,
    page: int = 1,
    per_page: int = 25,
) -> dict:
    """
    Build a chronological activity timeline combining structured ActivityLog rows
    with genuine timestamped database records (without fabricating any events).
    """
    import json

    schools_q = School.query
    if school_id is not None:
        schools_q = schools_q.filter_by(id=school_id)
    school_map = {s.id: s for s in schools_q.all()}
    all_school_names = {s.id: s.name for s in School.query.all()}

    events: list[dict] = []
    seen_targets: set[tuple] = set()

    # 1. Structured audit log entries from activity_logs
    log_q = ActivityLog.query
    if school_id is not None:
        log_q = log_q.filter(ActivityLog.school_id == school_id)
    for log in log_q.order_by(ActivityLog.created_at.desc()).limit(500).all():
        if log.target_type and log.target_id:
            seen_targets.add((log.school_id, log.event_type, str(log.target_id)))
        meta = {}
        if log.metadata_json:
            try:
                meta = json.loads(log.metadata_json)
            except Exception:
                meta = {}
        events.append({
            "id": f"log-{log.id}",
            "source": "audit_log",
            "timestamp": log.created_at.isoformat() if log.created_at else None,
            "_dt": log.created_at or datetime.datetime.min,
            "school_id": log.school_id,
            "school_name": all_school_names.get(log.school_id, "Platform System") if log.school_id else "Platform System",
            "category": log.category,
            "event_type": log.event_type,
            "status": log.status or "success",
            "actor_username": log.actor_username or "system",
            "actor_role": log.actor_role or "system",
            "description": log.description,
            "metadata": meta,
        })

    # 2. Genuine timestamped database records (for events recorded in primary tables)
    for sid, s_obj in school_map.items():
        if s_obj.created_at and (sid, "school_registered", str(sid)) not in seen_targets:
            events.append({
                "id": f"school-reg-{sid}",
                "source": "db_record",
                "timestamp": s_obj.created_at.isoformat(),
                "_dt": s_obj.created_at,
                "school_id": sid,
                "school_name": s_obj.name,
                "category": "onboarding",
                "event_type": "school_registered",
                "status": "success",
                "actor_username": "admin",
                "actor_role": "admin",
                "description": f"School '{s_obj.name}' (/s/{s_obj.subdomain}) registered on the platform.",
                "metadata": {"subdomain": s_obj.subdomain, "plan": s_obj.plan},
            })

        if not s_obj.is_active and s_obj.suspended_at and (sid, "school_suspended", str(sid)) not in seen_targets:
            events.append({
                "id": f"school-susp-{sid}",
                "source": "db_record",
                "timestamp": s_obj.suspended_at.isoformat(),
                "_dt": s_obj.suspended_at,
                "school_id": sid,
                "school_name": s_obj.name,
                "category": "school_status",
                "event_type": "school_suspended",
                "status": "warning",
                "actor_username": "superadmin",
                "actor_role": "superadmin",
                "description": f"School '{s_obj.name}' suspended. Reason: {s_obj.suspension_reason or 'Not specified'}",
                "metadata": {"reason": s_obj.suspension_reason},
            })

        # Subscriptions with timestamps
        for sub in Subscription.query.filter_by(school_id=sid).order_by(Subscription.created_at.desc()).limit(100).all():
            ref = sub.lipila_reference_id or sub.stripe_subscription_id or f"SUB-{sub.id}"
            ev_type = (
                "subscription_confirmed"
                if sub.status in ("active", "completed")
                else "subscription_failed"
                if sub.status in ("failed", "past_due", "canceled")
                else "subscription_initiated"
            )
            ev_status = (
                "success"
                if sub.status in ("active", "completed")
                else "failed"
                if sub.status in ("failed", "past_due", "canceled")
                else "pending"
            )
            dt_val = sub.reconciled_at or sub.created_at
            if dt_val and (sid, ev_type, str(ref)) not in seen_targets:
                events.append({
                    "id": f"sub-{sub.id}",
                    "source": "db_record",
                    "timestamp": dt_val.isoformat(),
                    "_dt": dt_val,
                    "school_id": sid,
                    "school_name": s_obj.name,
                    "category": "subscription",
                    "event_type": ev_type,
                    "status": ev_status,
                    "actor_username": "admin",
                    "actor_role": "admin",
                    "description": (
                        f"Subscription ({(sub.plan or 'plan').title()}, {sub.billing_cycle or 'monthly'}) — "
                        f"K{float(sub.amount or 0):.2f} [{sub.status}] (Ref: {ref})."
                    ),
                    "metadata": {"reference": ref, "plan": sub.plan, "amount": sub.amount, "status": sub.status},
                })

        # Fee payments (redacted to receipt/reference + ZMW amount)
        for pay in Payment.query.filter_by(school_id=sid).order_by(Payment.payment_date.desc()).limit(100).all():
            ref = pay.reference or pay.lipila_reference_id or f"PAY-{pay.id}"
            ev_type = "fee_payment_confirmed" if pay.status in ("completed", None) else f"fee_payment_{pay.status}"
            ev_status = "success" if pay.status in ("completed", None) else ("failed" if pay.status == "failed" else "pending")
            if pay.payment_date and (sid, ev_type, str(ref)) not in seen_targets:
                events.append({
                    "id": f"pay-{pay.id}",
                    "source": "db_record",
                    "timestamp": pay.payment_date.isoformat(),
                    "_dt": pay.payment_date,
                    "school_id": sid,
                    "school_name": s_obj.name,
                    "category": "payment",
                    "event_type": ev_type,
                    "status": ev_status,
                    "actor_username": pay.payment_method or "school_billing",
                    "actor_role": "parent",
                    "description": f"School fee transaction ({pay.payment_method or 'manual'}) — K{float(pay.amount_paid or 0):.2f} (Ref: {ref}).",
                    "metadata": {"reference": ref, "amount": pay.amount_paid, "status": pay.status or "completed"},
                })

        # Student account creation (redacted to admission_no)
        for stu in Student.query.filter_by(school_id=sid).order_by(Student.created_at.desc()).limit(80).all():
            if stu.created_at and (sid, "student_created", str(stu.admission_no)) not in seen_targets:
                events.append({
                    "id": f"stu-{stu.id}",
                    "source": "db_record",
                    "timestamp": stu.created_at.isoformat(),
                    "_dt": stu.created_at,
                    "school_id": sid,
                    "school_name": s_obj.name,
                    "category": "student",
                    "event_type": "student_created",
                    "status": "success",
                    "actor_username": "admin",
                    "actor_role": "admin",
                    "description": f"Student enrolled with admission number '{stu.admission_no}'.",
                    "metadata": {"admission_no": stu.admission_no},
                })

        # Staff / user account creation
        for u in User.query.filter(User.school_id == sid, User.role.in_(["admin", "teacher", "parent"])).order_by(User.created_at.desc()).limit(60).all():
            ev_type = "teacher_created" if u.role == "teacher" else f"{u.role}_account_created"
            if u.created_at and (sid, ev_type, str(u.username)) not in seen_targets:
                events.append({
                    "id": f"user-{u.id}",
                    "source": "db_record",
                    "timestamp": u.created_at.isoformat(),
                    "_dt": u.created_at,
                    "school_id": sid,
                    "school_name": s_obj.name,
                    "category": "staff" if u.role in ("admin", "teacher") else "auth",
                    "event_type": ev_type,
                    "status": "success",
                    "actor_username": u.username,
                    "actor_role": u.role,
                    "description": f"{u.role.title()} account '{u.username}' provisioned.",
                    "metadata": {"username": u.username, "role": u.role},
                })

        # Announcements
        for ann in Announcement.query.filter_by(school_id=sid).order_by(Announcement.created_at.desc()).limit(50).all():
            if ann.created_at and (sid, "announcement_published", str(ann.title)) not in seen_targets:
                events.append({
                    "id": f"ann-{ann.id}",
                    "source": "db_record",
                    "timestamp": ann.created_at.isoformat(),
                    "_dt": ann.created_at,
                    "school_id": sid,
                    "school_name": s_obj.name,
                    "category": "announcement",
                    "event_type": "announcement_published",
                    "status": "success",
                    "actor_username": "admin",
                    "actor_role": "admin",
                    "description": f"Announcement published: '{ann.title}'.",
                    "metadata": {"title": ann.title},
                })

        # Assignments
        for asgn in Assignment.query.filter_by(school_id=sid).order_by(Assignment.created_at.desc()).limit(50).all():
            if asgn.created_at and (sid, "assignment_created", str(asgn.title)) not in seen_targets:
                events.append({
                    "id": f"asgn-{asgn.id}",
                    "source": "db_record",
                    "timestamp": asgn.created_at.isoformat(),
                    "_dt": asgn.created_at,
                    "school_id": sid,
                    "school_name": s_obj.name,
                    "category": "academic",
                    "event_type": "assignment_created",
                    "status": "success",
                    "actor_username": "teacher",
                    "actor_role": "teacher",
                    "description": f"Assignment published: '{asgn.title}'.",
                    "metadata": {"title": asgn.title},
                })

        # Aggregated daily Attendance per (class_id, date)
        att_groups = (
            db.session.query(
                Attendance.class_id,
                Attendance.date,
                func.count(Attendance.id),
            )
            .filter(Attendance.school_id == sid)
            .group_by(Attendance.class_id, Attendance.date)
            .order_by(Attendance.date.desc())
            .limit(40)
            .all()
        )
        cls_names = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=sid).all()}
        for cid, att_date, cnt in att_groups:
            if not att_date:
                continue
            cname = cls_names.get(cid, f"Class {cid}")
            if (sid, "attendance_recorded", cname) in seen_targets:
                continue
            att_dt = datetime.datetime.combine(att_date, datetime.time(12, 0))
            events.append({
                "id": f"att-{sid}-{cid}-{att_date.isoformat()}",
                "source": "db_record",
                "timestamp": att_dt.isoformat(),
                "_dt": att_dt,
                "school_id": sid,
                "school_name": s_obj.name,
                "category": "attendance",
                "event_type": "attendance_recorded",
                "status": "success",
                "actor_username": "teacher",
                "actor_role": "teacher",
                "description": f"Attendance recorded for {cname} ({att_date.isoformat()}) — {cnt} student record(s).",
                "metadata": {"class_name": cname, "date": att_date.isoformat(), "count": cnt},
            })

    # Apply server-side filters
    filtered = []
    q_lower = (search_q or "").strip().lower()
    cat_filter = (category or "").strip().lower()
    role_filter = (role or "").strip().lower()
    status_filter = (status or "").strip().lower()

    for ev in events:
        if cat_filter and cat_filter != "all" and ev["category"].lower() != cat_filter:
            continue
        if role_filter and role_filter != "all" and (ev["actor_role"] or "").lower() != role_filter:
            continue
        if status_filter and status_filter != "all" and (ev["status"] or "").lower() != status_filter:
            continue
        ev_date = ev["_dt"].date() if ev.get("_dt") else None
        if date_from and (not ev_date or ev_date < date_from):
            continue
        if date_to and (not ev_date or ev_date > date_to):
            continue
        if q_lower:
            haystack = " ".join([
                str(ev.get("description") or ""),
                str(ev.get("event_type") or ""),
                str(ev.get("actor_username") or ""),
                str(ev.get("school_name") or ""),
                str(ev.get("category") or ""),
            ]).lower()
            if q_lower not in haystack:
                continue
        filtered.append(ev)

    filtered.sort(key=lambda x: x["_dt"], reverse=True)

    total = len(filtered)
    safe_per_page = max(1, min(int(per_page or 25), 100))
    total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
    safe_page = max(1, min(int(page or 1), total_pages))
    start_idx = (safe_page - 1) * safe_per_page
    page_items = []
    for item in filtered[start_idx : start_idx + safe_per_page]:
        clean_item = {k: v for k, v in item.items() if k != "_dt"}
        page_items.append(clean_item)

    audit_log_count = ActivityLog.query.filter_by(school_id=school_id).count() if school_id else ActivityLog.query.count()

    return {
        "items": page_items,
        "total": total,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
        "structured_audit_log_count": audit_log_count,
        "audit_logging_notice": (
            "Structured audit logging (activity_logs) records all logins, school status changes, "
            "subscriptions, payments, and academic updates in real time. Earlier events are surfaced "
            "only where genuine database timestamps exist; unrecorded historical actions are not fabricated."
        ),
    }


@api.route("/superadmin/overview", methods=["GET"])
@login_required
def api_superadmin_overview():
    err = _require_role("superadmin")
    if err:
        return err
    origin_err = _validate_superadmin_get_origin_or_referer()
    if origin_err:
        return origin_err

    now = utc_now()
    cutoff_24h = now - datetime.timedelta(hours=24)
    cutoff_7d = now - datetime.timedelta(days=7)

    schools = School.query.order_by(School.created_at.desc()).all()
    serialized_schools = [_serialize_school_for_superadmin(s) for s in schools]

    total_students = Student.query.count()
    total_teachers = Teacher.query.count()
    total_admins = User.query.filter_by(role="admin").count()
    total_parents = Parent.query.count()

    # Platform Subscription Revenue (strictly SaaS subscriptions, NOT tenant school fee collections)
    subscription_revenue_zmw = (
        db.session.query(func.coalesce(func.sum(Subscription.amount), 0.0))
        .filter(Subscription.status.in_(["active", "completed"]))
        .scalar()
        or 0.0
    )
    completed_subs_count = Subscription.query.filter(
        Subscription.status.in_(["active", "completed"])
    ).count()

    pending_subs_zmw = (
        db.session.query(func.coalesce(func.sum(Subscription.amount), 0.0))
        .filter(Subscription.status == "pending")
        .scalar()
        or 0.0
    )
    pending_subs_count = Subscription.query.filter_by(status="pending").count()

    failed_subs_zmw = (
        db.session.query(func.coalesce(func.sum(Subscription.amount), 0.0))
        .filter(Subscription.status.in_(["failed", "past_due", "canceled"]))
        .scalar()
        or 0.0
    )
    failed_subs_count = Subscription.query.filter(
        Subscription.status.in_(["failed", "past_due", "canceled"])
    ).count()

    # Separate tenant school fee collections (explicitly NOT counted as platform revenue)
    school_fee_collections_zmw = (
        db.session.query(func.coalesce(func.sum(Payment.amount_paid), 0.0))
        .filter(db.or_(Payment.status == "completed", Payment.status.is_(None)))
        .scalar()
        or 0.0
    )

    active_24h = 0
    active_7d = 0
    for s_data in serialized_schools:
        if s_data.get("last_activity_at"):
            try:
                dt = datetime.datetime.fromisoformat(s_data["last_activity_at"])
                if dt >= cutoff_24h:
                    active_24h += 1
                if dt >= cutoff_7d:
                    active_7d += 1
            except ValueError:
                pass

    estimated_mrr_zmw = round(sum(s["mrr_zmw"] for s in serialized_schools), 2)

    plan_distribution = {"free": 0, "starter": 0, "growth": 0, "enterprise": 0}
    for s in schools:
        plan_key = (s.plan or "free").lower()
        plan_distribution[plan_key] = plan_distribution.get(plan_key, 0) + 1

    school_name_map = {s.id: s.name for s in schools}
    recent_subs = (
        Subscription.query.order_by(Subscription.created_at.desc())
        .limit(12)
        .all()
    )

    recent_activity_feed = _build_activity_feed(page=1, per_page=15)

    resp = jsonify({
        "metrics": {
            "total_schools": len(schools),
            "active_schools": sum(1 for s in schools if s.is_active),
            "suspended_schools": sum(1 for s in schools if not s.is_active),
            "trial_schools": sum(1 for s in serialized_schools if s["on_trial"]),
            "expired_or_overdue_schools": sum(
                1 for s in serialized_schools if s["is_expired_or_overdue"]
            ),
            "paid_schools": sum(
                1 for s in schools if s.plan in ("starter", "growth", "enterprise")
            ),
            "free_schools": sum(1 for s in schools if (s.plan or "free") == "free"),
            "active_schools_24h": active_24h,
            "active_schools_7d": active_7d,
            "total_students": total_students,
            "total_teachers": total_teachers,
            "total_admins": total_admins,
            "total_parents": total_parents,
            "total_staff_and_admins": total_teachers + total_admins,
            # Platform Subscription Revenue (kept backward-compatible as total_revenue_zmw as well)
            "total_revenue_zmw": round(float(subscription_revenue_zmw), 2),
            "subscription_revenue_zmw": round(float(subscription_revenue_zmw), 2),
            "estimated_mrr_zmw": estimated_mrr_zmw,
            "completed_subscriptions_count": completed_subs_count,
            "pending_subscriptions_count": pending_subs_count,
            "pending_subscriptions_zmw": round(float(pending_subs_zmw), 2),
            "failed_subscriptions_count": failed_subs_count,
            "failed_subscriptions_zmw": round(float(failed_subs_zmw), 2),
            # Tenant fee volume (explicitly separated from platform revenue)
            "school_fee_collections_zmw": round(float(school_fee_collections_zmw), 2),
            "plan_distribution": plan_distribution,
        },
        "schools": serialized_schools,
        "recent_subscriptions": [
            {
                "id": sub.id,
                "school_id": sub.school_id,
                "school_name": school_name_map.get(sub.school_id, f"School #{sub.school_id}"),
                "plan": sub.plan,
                "billing_cycle": sub.billing_cycle,
                "amount": sub.amount,
                "currency": sub.currency or "ZMW",
                "status": sub.status,
                "payment_method": sub.payment_method,
                "lipila_reference_id": sub.lipila_reference_id,
                "lipila_transaction_id": sub.lipila_transaction_id,
                "is_sandbox_simulated": bool(sub.is_sandbox_simulated),
                "created_at": sub.created_at.isoformat() if sub.created_at else None,
                "reconciled_at": sub.reconciled_at.isoformat() if sub.reconciled_at else None,
            }
            for sub in recent_subs
        ],
        "recent_activity": recent_activity_feed["items"],
        "audit_logging_notice": recent_activity_feed["audit_logging_notice"],
    })
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return resp, 200


@api.route("/superadmin/schools/<int:school_id>", methods=["GET"])
@login_required
def api_superadmin_school_detail(school_id):
    err = _require_role("superadmin")
    if err:
        return err
    origin_err = _validate_superadmin_get_origin_or_referer()
    if origin_err:
        return origin_err

    school = db.session.get(School, school_id)
    if not school:
        resp_nf = jsonify({"error": "School not found."})
        resp_nf.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        return resp_nf, 404

    school_summary = _serialize_school_for_superadmin(school)

    # A. School Administrators
    admins = (
        User.query.filter_by(school_id=school.id, role="admin")
        .order_by(User.id.asc())
        .all()
    )
    administrators = [
        {
            "id": a.id,
            "username": a.username,
            "email": a.email or school.email,
            "is_verified": bool(a.is_verified),
            "created_at": a.created_at.isoformat() if a.created_at else None,
            "last_login_at": a.last_login_at.isoformat() if a.last_login_at else None,
        }
        for a in admins
    ]

    # B. School Usage Statistics (aggregated / privacy-preserving)
    students_count = Student.query.filter_by(school_id=school.id).count()
    teachers_count = Teacher.query.filter_by(school_id=school.id).count()
    parents_count = Parent.query.filter_by(school_id=school.id).count()
    admins_count = len(admins)
    classes = SchoolClass.query.filter_by(school_id=school.id).order_by(SchoolClass.name.asc()).all()
    subjects = Subject.query.filter_by(school_id=school.id).order_by(Subject.name.asc()).all()
    terms = Term.query.filter_by(school_id=school.id).order_by(Term.start_date.desc()).all()
    active_term = next((t for t in terms if t.is_active), terms[0] if terms else None)

    attendance_total = Attendance.query.filter_by(school_id=school.id).count()
    attendance_present = Attendance.query.filter_by(school_id=school.id, status="Present").count()
    attendance_absent = Attendance.query.filter_by(school_id=school.id, status="Absent").count()
    latest_att_date = (
        db.session.query(func.max(Attendance.date))
        .filter(Attendance.school_id == school.id)
        .scalar()
    )

    exams_count = Exam.query.filter_by(school_id=school.id).count()
    results_count = Result.query.filter_by(school_id=school.id).count()
    assignments_count = Assignment.query.filter_by(school_id=school.id).count()
    submissions_count = Submission.query.filter_by(school_id=school.id).count()
    materials_count = Material.query.filter_by(school_id=school.id).count()
    announcements_count = Announcement.query.filter_by(school_id=school.id).count()
    notifications_count = Notification.query.filter_by(school_id=school.id).count()

    # Tenant school fee stats (explicitly separated from platform subscription revenue)
    fee_completed_zmw = (
        db.session.query(func.coalesce(func.sum(Payment.amount_paid), 0.0))
        .filter(
            Payment.school_id == school.id,
            db.or_(Payment.status == "completed", Payment.status.is_(None)),
        )
        .scalar()
        or 0.0
    )
    fee_completed_count = Payment.query.filter(
        Payment.school_id == school.id,
        db.or_(Payment.status == "completed", Payment.status.is_(None)),
    ).count()

    teacher_map = {
        t.id: f"{t.first_name} {t.last_name} ({t.staff_no})"
        for t in Teacher.query.filter_by(school_id=school.id).all()
    }
    classes_summary = [
        {
            "id": c.id,
            "name": c.name,
            "capacity": c.capacity,
            "student_count": Student.query.filter_by(school_id=school.id, class_id=c.id).count(),
            "class_teacher": teacher_map.get(c.class_teacher_id, "Unassigned"),
        }
        for c in classes
    ]

    terms_summary = [
        {
            "id": t.id,
            "name": t.name,
            "start_date": t.start_date.isoformat() if t.start_date else None,
            "end_date": t.end_date.isoformat() if t.end_date else None,
            "is_active": bool(t.is_active),
            "exams_count": Exam.query.filter_by(school_id=school.id, term_id=t.id).count(),
        }
        for t in terms
    ]

    recent_announcements = [
        {
            "id": a.id,
            "title": a.title,
            "priority": a.priority or "Normal",
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in Announcement.query.filter_by(school_id=school.id)
        .order_by(Announcement.created_at.desc())
        .limit(8)
        .all()
    ]

    # C. Subscription & Payments History
    subs = (
        Subscription.query.filter_by(school_id=school.id)
        .order_by(Subscription.created_at.desc())
        .all()
    )
    plan_limits_cfg = current_app.config.get("PLAN_LIMITS", {})
    current_limits = plan_limits_cfg.get(school.plan, plan_limits_cfg.get("free", {"students": 50, "teachers": 5}))

    paid_sub_zmw = sum(float(s.amount or 0) for s in subs if s.status in ("active", "completed"))
    pending_sub_zmw = sum(float(s.amount or 0) for s in subs if s.status == "pending")
    failed_sub_zmw = sum(float(s.amount or 0) for s in subs if s.status in ("failed", "past_due", "canceled"))

    verified_paid_plans = sorted({
        s.plan for s in subs if s.status in ("active", "completed") and s.plan
    })

    # D. School Activity Timeline (with optional query filters)
    category = request.args.get("category")
    role = request.args.get("role")
    status = request.args.get("status")
    q = request.args.get("q")
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)

    date_from = None
    date_to = None
    if request.args.get("date_from"):
        try:
            date_from = datetime.datetime.strptime(request.args["date_from"], "%Y-%m-%d").date()
        except ValueError:
            pass
    if request.args.get("date_to"):
        try:
            date_to = datetime.datetime.strptime(request.args["date_to"], "%Y-%m-%d").date()
        except ValueError:
            pass

    timeline = _build_activity_feed(
        school_id=school.id,
        category=category,
        role=role,
        status=status,
        date_from=date_from,
        date_to=date_to,
        search_q=q,
        page=page,
        per_page=per_page,
    )

    resp = jsonify({
        "school": school_summary,
        "administrators": administrators,
        "usage": {
            "students_count": students_count,
            "teachers_count": teachers_count,
            "parents_count": parents_count,
            "admins_count": admins_count,
            "classes_count": len(classes),
            "subjects_count": len(subjects),
            "terms_count": len(terms),
            "active_term_name": active_term.name if active_term else "None",
            "attendance_records_count": attendance_total,
            "attendance_present_count": attendance_present,
            "attendance_absent_count": attendance_absent,
            "latest_attendance_date": latest_att_date.isoformat() if latest_att_date else None,
            "exams_count": exams_count,
            "results_count": results_count,
            "assignments_count": assignments_count,
            "submissions_count": submissions_count,
            "materials_count": materials_count,
            "announcements_count": announcements_count,
            "notifications_count": notifications_count,
            "tenant_fee_payments_count": fee_completed_count,
            "tenant_fee_collections_zmw": round(float(fee_completed_zmw), 2),
            "plan_limits": current_limits,
            "classes_summary": classes_summary,
            "terms_summary": terms_summary,
            "recent_announcements": recent_announcements,
        },
        "billing": {
            "current_plan": school.plan,
            "billing_cycle": school.billing_cycle,
            "subscription_status_label": school_summary["status_label"],
            "on_trial": school_summary["on_trial"],
            "subscription_active": school_summary["subscription_active"],
            "is_expired_or_overdue": school_summary["is_expired_or_overdue"],
            "trial_ends_at": school_summary["trial_ends_at"],
            "subscription_ends_at": school_summary["subscription_ends_at"],
            "mrr_zmw": school_summary["mrr_zmw"],
            "verified_paid_plans": verified_paid_plans,
            "totals": {
                "paid_zmw": round(paid_sub_zmw, 2),
                "pending_zmw": round(pending_sub_zmw, 2),
                "failed_zmw": round(failed_sub_zmw, 2),
                "completed_count": sum(1 for s in subs if s.status in ("active", "completed")),
                "pending_count": sum(1 for s in subs if s.status == "pending"),
                "failed_count": sum(1 for s in subs if s.status in ("failed", "past_due", "canceled")),
            },
            "subscriptions": [
                {
                    "id": s.id,
                    "plan": s.plan,
                    "billing_cycle": s.billing_cycle,
                    "amount": s.amount,
                    "currency": s.currency or "ZMW",
                    "status": s.status,
                    "payment_method": s.payment_method,
                    "account_number": s.account_number,
                    "lipila_reference_id": s.lipila_reference_id,
                    "lipila_transaction_id": s.lipila_transaction_id,
                    "stripe_subscription_id": s.stripe_subscription_id,
                    "is_sandbox_simulated": bool(s.is_sandbox_simulated),
                    "period_start": s.period_start.isoformat() if s.period_start else None,
                    "period_end": s.period_end.isoformat() if s.period_end else None,
                    "reconciled_at": s.reconciled_at.isoformat() if s.reconciled_at else None,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                }
                for s in subs
            ],
        },
        "activity": timeline,
    })
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return resp, 200


@api.route("/superadmin/activity", methods=["GET"])
@login_required
def api_superadmin_activity():
    err = _require_role("superadmin")
    if err:
        return err
    origin_err = _validate_superadmin_get_origin_or_referer()
    if origin_err:
        return origin_err

    school_id = request.args.get("school_id", type=int)
    category = request.args.get("category")
    role = request.args.get("role")
    status = request.args.get("status")
    q = request.args.get("q")
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 25, type=int)

    date_from = None
    date_to = None
    if request.args.get("date_from"):
        try:
            date_from = datetime.datetime.strptime(request.args["date_from"], "%Y-%m-%d").date()
        except ValueError:
            pass
    if request.args.get("date_to"):
        try:
            date_to = datetime.datetime.strptime(request.args["date_to"], "%Y-%m-%d").date()
        except ValueError:
            pass

    feed = _build_activity_feed(
        school_id=school_id,
        category=category,
        role=role,
        status=status,
        date_from=date_from,
        date_to=date_to,
        search_q=q,
        page=page,
        per_page=per_page,
    )
    resp = jsonify(feed)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return resp, 200


@api.route("/superadmin/readiness", methods=["GET"])
@login_required
def api_superadmin_readiness():
    """
    Strictly read-only Production Readiness Diagnostics (Stage 8C / WP-8C-1).
    Superadmin-only; ignores any client-supplied environment/tenant parameters;
    performs zero DB writes or external network calls.
    """
    err = _require_role("superadmin")
    if err:
        return err

    # Enforce same-origin (and HTTPS in production) whenever Origin or Referer is sent.
    # Origin takes precedence when present; a valid Referer never overrides an invalid Origin.
    origin = (request.headers.get("Origin") or "").strip()
    referer = (request.headers.get("Referer") or "").strip()
    if origin or referer:
        from urllib.parse import urlparse

        is_prod = bool(current_app.config.get("IS_PRODUCTION"))
        req_scheme = "https" if is_prod else (request.scheme or "http").lower()
        req_parsed = urlparse(f"{req_scheme}://{request.host}")
        try:
            req_norm = _normalize_origin_host_port(req_scheme, req_parsed.hostname, req_parsed.port)
        except ValueError:
            req_norm = None
        allowed_hosts: set[str] = set()
        if req_norm:
            allowed_hosts.add(req_norm)
        if not is_prod:
            allowed_hosts.update({"localhost:5173", "127.0.0.1:5173"})

        if origin:
            if not _is_allowed_wp3_origin_url(origin, is_prod=is_prod, allowed_hosts=allowed_hosts):
                return jsonify({"error": "Origin not allowed.", "code": "ORIGIN_FORBIDDEN"}), 403
        elif referer:
            if not _is_allowed_wp3_origin_url(referer, is_prod=is_prod, allowed_hosts=allowed_hosts):
                return jsonify({"error": "Referer not allowed.", "code": "REFERER_FORBIDDEN"}), 403

    from services.readiness import evaluate_production_readiness

    payload = evaluate_production_readiness(current_app)
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return resp, 200


# ── Stage 8C / WP-8C-2: Superadmin Reconciliation Endpoints ──────────────────


def _validate_superadmin_get_origin_or_referer():
    """Enforce Origin (precedence) or Referer same-origin & prod-HTTPS on superadmin GET routes."""
    origin = (request.headers.get("Origin") or "").strip()
    referer = (request.headers.get("Referer") or "").strip()
    if not (origin or referer):
        return None
    from urllib.parse import urlparse

    is_prod = bool(current_app.config.get("IS_PRODUCTION"))
    req_scheme = "https" if is_prod else (request.scheme or "http").lower()
    req_parsed = urlparse(f"{req_scheme}://{request.host}")
    try:
        req_norm = _normalize_origin_host_port(req_scheme, req_parsed.hostname, req_parsed.port)
    except ValueError:
        req_norm = None
    allowed_hosts: set[str] = set()
    if req_norm:
        allowed_hosts.add(req_norm)
    if not is_prod:
        allowed_hosts.update({"localhost:5173", "127.0.0.1:5173"})

    if origin:
        if not _is_allowed_wp3_origin_url(origin, is_prod=is_prod, allowed_hosts=allowed_hosts):
            return jsonify({"error": "Origin not allowed.", "code": "ORIGIN_FORBIDDEN"}), 403
    elif referer:
        if not _is_allowed_wp3_origin_url(referer, is_prod=is_prod, allowed_hosts=allowed_hosts):
            return jsonify({"error": "Referer not allowed.", "code": "REFERER_FORBIDDEN"}), 403
    return None


@api.route("/superadmin/reconciliation/sms-reservations", methods=["GET"])
@login_required
def api_superadmin_list_uncertain_sms_reservations():
    err = _require_role("superadmin")
    if err:
        return err
    origin_err = _validate_superadmin_get_origin_or_referer()
    if origin_err:
        return origin_err

    school_id = request.args.get("school_id", type=int)
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 25, type=int)

    from services.reconciliation import list_uncertain_sms_reservations

    data = list_uncertain_sms_reservations(school_id=school_id, page=page, per_page=per_page)
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return resp, 200


@api.route("/superadmin/reconciliation/sms-reservations/<int:reservation_id>", methods=["POST"])
@login_required
def api_superadmin_reconcile_sms_reservation(reservation_id):
    err = _require_role("superadmin")
    if err:
        return err
    csrf_err = _validate_wp3_csrf_and_origin()
    if csrf_err:
        return csrf_err

    body = request.get_json(silent=True) or {}
    raw_school_id = body.get("school_id")
    if raw_school_id is None or isinstance(raw_school_id, bool):
        return jsonify({"error": "school_id is required.", "code": "SCHOOL_ID_REQUIRED"}), 400
    try:
        school_id = int(raw_school_id)
    except (TypeError, ValueError):
        return jsonify({"error": "school_id must be a valid integer.", "code": "INVALID_SCHOOL_ID"}), 400
    if school_id <= 0:
        return jsonify({"error": "school_id must be a positive integer.", "code": "INVALID_SCHOOL_ID"}), 400

    action = body.get("action")
    reason_code = body.get("reason_code")
    note = body.get("note")

    from services.reconciliation import ReconciliationError, reconcile_uncertain_sms_reservation

    try:
        result = reconcile_uncertain_sms_reservation(
            school_id=school_id,
            reservation_id=reservation_id,
            action=action,
            reason_code=reason_code,
            actor_user=current_user,
            note=note,
        )
        return jsonify({"success": True, **result}), 200
    except ReconciliationError as exc:
        return jsonify({"success": False, "error": exc.message, "code": exc.code}), exc.http_status


@api.route("/superadmin/reconciliation/email-dispatches", methods=["GET"])
@login_required
def api_superadmin_list_uncertain_email_dispatches():
    err = _require_role("superadmin")
    if err:
        return err
    origin_err = _validate_superadmin_get_origin_or_referer()
    if origin_err:
        return origin_err

    school_id = request.args.get("school_id", type=int)
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 25, type=int)

    from services.reconciliation import list_uncertain_email_dispatches

    data = list_uncertain_email_dispatches(school_id=school_id, page=page, per_page=per_page)
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return resp, 200


@api.route("/superadmin/reconciliation/email-dispatches/<int:dispatch_id>", methods=["POST"])
@login_required
def api_superadmin_reconcile_email_dispatch(dispatch_id):
    err = _require_role("superadmin")
    if err:
        return err
    csrf_err = _validate_wp3_csrf_and_origin()
    if csrf_err:
        return csrf_err

    body = request.get_json(silent=True) or {}
    raw_school_id = body.get("school_id")
    if raw_school_id is None or isinstance(raw_school_id, bool):
        return jsonify({"error": "school_id is required.", "code": "SCHOOL_ID_REQUIRED"}), 400
    try:
        school_id = int(raw_school_id)
    except (TypeError, ValueError):
        return jsonify({"error": "school_id must be a valid integer.", "code": "INVALID_SCHOOL_ID"}), 400
    if school_id <= 0:
        return jsonify({"error": "school_id must be a positive integer.", "code": "INVALID_SCHOOL_ID"}), 400

    action = body.get("action")
    reason_code = body.get("reason_code")
    note = body.get("note")

    from services.reconciliation import ReconciliationError, reconcile_uncertain_email_dispatch

    try:
        result = reconcile_uncertain_email_dispatch(
            school_id=school_id,
            dispatch_id=dispatch_id,
            action=action,
            reason_code=reason_code,
            actor_user=current_user,
            note=note,
        )
        return jsonify({"success": True, **result}), 200
    except ReconciliationError as exc:
        return jsonify({"success": False, "error": exc.message, "code": exc.code}), exc.http_status


@api.route("/superadmin/schools/<int:school_id>/status", methods=["POST"])
@api.route("/superadmin/schools/<int:school_id>/toggle", methods=["POST"])
@login_required
def api_superadmin_toggle_school(school_id):
    err = _require_role("superadmin")
    if err:
        return err
    csrf_err = _validate_wp3_csrf_and_origin()
    if csrf_err:
        return csrf_err

    data = request.get_json(silent=True) or request.form or {}
    requested_action = (data.get("action") or "").strip().lower()
    reason = (data.get("reason") or "").strip()

    try:
        school = (
            db.session.query(School)
            .filter_by(id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not school:
            db.session.rollback()
            return jsonify({"error": "School not found."}), 404

        if requested_action == "suspend":
            new_active = False
        elif requested_action in ("activate", "reactivate"):
            new_active = True
        else:
            new_active = not school.is_active

        if not new_active and not reason:
            reason = "Administrative suspension by platform superadmin"
        elif new_active and not reason:
            reason = "Account reactivated by platform superadmin"

        now = utc_now()
        school.is_active = new_active
        if not new_active:
            school.suspended_at = now
            school.suspension_reason = reason
        else:
            school.suspended_at = None
            school.suspension_reason = None

        action_word = "reactivated" if new_active else "suspended"
        record_activity(
            "school_status",
            "school_reactivated" if new_active else "school_suspended",
            f"School '{school.name}' (/s/{school.subdomain}) {action_word} by '{current_user.username}'. Reason: {reason}",
            school_id=school.id,
            actor_user=current_user,
            status="success" if new_active else "warning",
            target_type="school",
            target_id=school.id,
            metadata={"action": action_word, "reason": reason},
            commit=False,
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    resp = jsonify({
        "message": f"School '{school.name}' has been {action_word}.",
        "school": _serialize_school_for_superadmin(school),
    })
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return resp, 200


@api.route("/superadmin/schools/<int:school_id>/plan", methods=["POST"])
@login_required
def api_superadmin_override_plan(school_id):
    err = _require_role("superadmin")
    if err:
        return err
    csrf_err = _validate_wp3_csrf_and_origin()
    if csrf_err:
        return csrf_err

    data = request.get_json(silent=True) or request.form or {}
    new_plan = (data.get("plan") or "").strip().lower()
    reason = (data.get("reason") or "Administrative plan adjustment").strip()

    if new_plan not in ("free", "starter", "growth", "enterprise"):
        return jsonify({"error": "Invalid plan selected."}), 400

    try:
        school = (
            db.session.query(School)
            .filter_by(id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not school:
            db.session.rollback()
            return jsonify({"error": "School not found."}), 404

        old_plan = school.plan or "free"
        if new_plan == old_plan:
            db.session.rollback()
            resp_same = jsonify({
                "message": f"School '{school.name}' is already on the {new_plan.title()} plan.",
                "school": _serialize_school_for_superadmin(school),
            })
            resp_same.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
            return resp_same, 200

        # Payment integrity guard: Superadmin cannot bypass billing or falsely mark a paid plan active
        # unless the school has a verified active/completed Subscription record for that paid plan.
        if new_plan in ("starter", "growth", "enterprise"):
            verified_sub = (
                Subscription.query.filter(
                    Subscription.school_id == school.id,
                    Subscription.plan == new_plan,
                    Subscription.status.in_(["active", "completed"]),
                )
                .order_by(Subscription.created_at.desc())
                .first()
            )
            if not verified_sub:
                record_activity(
                    "subscription",
                    "plan_change_blocked_unpaid",
                    f"Blocked unpaid plan upgrade to '{new_plan.title()}' for '{school.name}' (no verified Lipila subscription payment).",
                    school_id=school.id,
                    actor_user=current_user,
                    status="failed",
                    target_type="school",
                    target_id=school.id,
                    metadata={"requested_plan": new_plan, "old_plan": old_plan, "reason": reason},
                    commit=False,
                )
                db.session.commit()
                return jsonify({
                    "error": (
                        f"Cannot assign paid plan '{new_plan.title()}' without a verified subscription payment. "
                        "Schools must complete checkout via Lipila Billing, or you may sync a plan that has a verified payment."
                    )
                }), 400

            school.plan = new_plan
            school.billing_cycle = verified_sub.billing_cycle or school.billing_cycle
            if verified_sub.period_end:
                school.subscription_ends_at = verified_sub.period_end
        else:
            # Downgrading to 'free' tier is permitted (e.g., after expiry/cancellation)
            school.plan = "free"

        record_activity(
            "subscription",
            "subscription_plan_changed",
            f"School '{school.name}' plan changed from {old_plan.title()} to {new_plan.title()} by '{current_user.username}'. Reason: {reason}",
            school_id=school.id,
            actor_user=current_user,
            status="info",
            target_type="school",
            target_id=school.id,
            metadata={"old_plan": old_plan, "new_plan": new_plan, "reason": reason},
            commit=False,
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    resp = jsonify({
        "message": f"School '{school.name}' plan updated to {new_plan.title()}.",
        "school": _serialize_school_for_superadmin(school),
    })
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return resp, 200


# ══════════════════════════════════════════════════════════════════
#  EXTENDED SMS ROLE ENDPOINTS: ATTENDANCE, EXAM APPROVALS, SETTINGS
# ══════════════════════════════════════════════════════════════════

@api.route("/admin/attendance/overview", methods=["GET"])
@login_required
def api_admin_attendance_overview():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    date_str = request.args.get("date") or datetime.date.today().isoformat()
    class_id = request.args.get("class_id", type=int)

    try:
        date_obj = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        date_obj = datetime.date.today()

    students_query = Student.query.filter_by(school_id=school_id, status="active")
    if class_id:
        students_query = students_query.filter_by(class_id=class_id)
    students = students_query.order_by(Student.first_name.asc()).all()

    att_query = Attendance.query.filter_by(school_id=school_id, date=date_obj)
    if class_id:
        att_query = att_query.filter_by(class_id=class_id)
    att_records = att_query.all()
    att_map = {a.student_id: a for a in att_records}

    classes = SchoolClass.query.filter_by(school_id=school_id, is_active=True).all()
    class_map = {c.id: c.name for c in classes}
    parents = Parent.query.filter_by(school_id=school_id).all()
    parent_map = {p.id: p.phone for p in parents}

    present_count = sum(1 for a in att_records if a.status in ("Present", "Late"))
    absent_count = sum(1 for a in att_records if a.status == "Absent")
    late_count = sum(1 for a in att_records if a.status == "Late")
    excused_count = sum(1 for a in att_records if a.status == "Excused")
    sick_count = sum(1 for a in att_records if a.status == "Sick")
    total_marked = len(att_records)
    total_students = len(students)
    rate = round((present_count / total_marked) * 100, 1) if total_marked > 0 else 0.0

    student_rows = []
    absent_list = []
    for s in students:
        a = att_map.get(s.id)
        current_status = a.status if a else "Unmarked"
        remarks = a.remarks if a else ""
        row = {
            "id": s.id,
            "admission_no": s.admission_no,
            "name": f"{s.first_name} {s.last_name}",
            "class_id": s.class_id,
            "class_name": class_map.get(s.class_id, "—"),
            "status": current_status,
            "remarks": remarks or "",
            "guardian_phone": parent_map.get(s.parent_id, "No contact on file"),
            "attendance_id": a.id if a else None,
        }
        student_rows.append(row)
        if current_status in ("Absent", "Sick", "Excused"):
            absent_list.append(row)

    # Class Teacher Attendance Monitoring calculation
    all_active_classes = SchoolClass.query.filter_by(school_id=school_id, is_active=True).all()
    teachers_list = Teacher.query.filter_by(school_id=school_id).all()
    teacher_by_id = {t.id: t for t in teachers_list}

    # Fetch active allocations
    active_alloc_map = {
        a.class_id: a.teacher_id
        for a in ClassTeacherAllocation.query.filter_by(school_id=school_id, status="active").all()
    }
    # Active substitutes today
    active_sub_map = {
        s.class_id: s.substitute_teacher_id
        for s in SubstituteAllocation.query.filter(
            SubstituteAllocation.school_id == school_id,
            SubstituteAllocation.is_active.is_(True),
            SubstituteAllocation.start_date <= date_obj,
            SubstituteAllocation.end_date >= date_obj,
        ).all()
    }

    class_monitoring = []
    classes_with_teachers = 0
    classes_without_teachers = 0
    submitted_classes_count = 0
    pending_classes_count = 0
    teachers_not_submitted = []

    for cl in all_active_classes:
        assigned_tid = active_alloc_map.get(cl.id) or cl.class_teacher_id
        is_sub = cl.id in active_sub_map
        effective_tid = active_sub_map.get(cl.id) or assigned_tid
        effective_teacher = teacher_by_id.get(effective_tid)

        if assigned_tid or is_sub:
            classes_with_teachers += 1
        else:
            classes_without_teachers += 1

        cl_students = Student.query.filter_by(school_id=school_id, class_id=cl.id, status="active").all()
        cl_tot = len(cl_students)
        cl_att = Attendance.query.filter_by(school_id=school_id, class_id=cl.id, date=date_obj).all()
        cl_marked = len(cl_att)

        if cl_marked == 0:
            c_status = "not_started"
            pending_classes_count += 1
            if effective_teacher:
                teachers_not_submitted.append({
                    "class_id": cl.id,
                    "class_name": cl.name,
                    "teacher_id": effective_teacher.id,
                    "teacher_name": f"{effective_teacher.first_name} {effective_teacher.last_name}",
                    "teacher_phone": effective_teacher.phone or "",
                    "teacher_email": effective_teacher.email or "",
                    "is_substitute": is_sub,
                })
        elif cl_marked < cl_tot and cl_tot > 0:
            c_status = "in_progress"
            pending_classes_count += 1
            if effective_teacher:
                teachers_not_submitted.append({
                    "class_id": cl.id,
                    "class_name": cl.name,
                    "teacher_id": effective_teacher.id,
                    "teacher_name": f"{effective_teacher.first_name} {effective_teacher.last_name}",
                    "teacher_phone": effective_teacher.phone or "",
                    "teacher_email": effective_teacher.email or "",
                    "is_substitute": is_sub,
                })
        else:
            c_status = "submitted"
            submitted_classes_count += 1

        first_rec = cl_att[0] if cl_att else None
        c_sub_time = first_rec.updated_at.isoformat() if (first_rec and first_rec.updated_at) else None

        class_monitoring.append({
            "class_id": cl.id,
            "class_name": cl.name,
            "status": c_status,
            "teacher_name": f"{effective_teacher.first_name} {effective_teacher.last_name}" if effective_teacher else "Unassigned",
            "is_substitute": is_sub,
            "total_students": cl_tot,
            "marked_students": cl_marked,
            "present_count": sum(1 for a in cl_att if a.status in ("Present", "Late")),
            "absent_count": sum(1 for a in cl_att if a.status in ("Absent", "Sick")),
            "late_count": sum(1 for a in cl_att if a.status == "Late"),
            "submitted_at": c_sub_time,
        })

    return jsonify({
        "date": date_obj.isoformat(),
        "class_id": class_id,
        "classes": [{"id": c.id, "name": c.name} for c in classes],
        "summary": {
            "total_students": total_students,
            "total_marked": total_marked,
            "present_count": present_count,
            "absent_count": absent_count,
            "late_count": late_count,
            "excused_count": excused_count,
            "sick_count": sick_count,
            "attendance_rate": rate,
            "total_classes": len(all_active_classes),
            "classes_with_teachers": classes_with_teachers,
            "classes_without_teachers": classes_without_teachers,
            "submitted_classes_count": submitted_classes_count,
            "pending_classes_count": pending_classes_count,
        },
        "class_monitoring": class_monitoring,
        "teachers_not_submitted": teachers_not_submitted,
        "students": student_rows,
        "absent_today": absent_list,
    })


@api.route("/admin/attendance/correct", methods=["POST"])
@login_required
def api_admin_attendance_correct():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form

    try:
        student_id = int(data.get("student_id"))
    except (ValueError, TypeError):
        return jsonify({"error": "Valid student ID is required."}), 400

    date_str = (data.get("date") or "").strip()
    status = (data.get("status") or "").strip()
    remarks = (data.get("remarks") or "").strip()
    reason = (data.get("reason") or "").strip()

    if not reason:
        return jsonify({"error": "An administrative reason is required for attendance audit records."}), 400

    if status not in ("Present", "Absent", "Late", "Excused", "Sick"):
        return jsonify({"error": "Invalid attendance status."}), 400

    try:
        date_obj = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"error": "Invalid date format. Expected YYYY-MM-DD."}), 400

    student = Student.query.filter_by(id=student_id, school_id=school_id).first_or_404()

    rec = Attendance.query.filter_by(school_id=school_id, student_id=student.id, date=date_obj).first()
    old_status = rec.status if rec else "Unmarked"
    effective_remarks = remarks if remarks else reason

    if rec:
        rec.status = status
        rec.remarks = effective_remarks
        rec.recorded_by_id = current_user.id
        rec.updated_at = utc_now()
    else:
        rec = Attendance(
            school_id=school_id,
            student_id=student.id,
            class_id=student.class_id,
            date=date_obj,
            status=status,
            remarks=effective_remarks,
            recorded_by_id=current_user.id,
            updated_at=utc_now(),
        )
        db.session.add(rec)

    record_activity(
        "attendance",
        "attendance_corrected",
        f"Attendance corrected for {student.first_name} {student.last_name} ({date_obj.isoformat()}): from '{old_status}' to '{status}'. Reason: {reason}",
        school_id=school_id,
        actor_user=current_user,
        target_type="student",
        target_id=student.id,
        metadata={"old_status": old_status, "new_status": status, "reason": reason},
        commit=True,
    )

    return jsonify({
        "message": f"Attendance successfully updated to {status}.",
        "student_id": student.id,
        "date": date_obj.isoformat(),
        "status": status,
        "remarks": remarks,
    })


@api.route("/admin/results/pending", methods=["GET"])
@login_required
def api_admin_results_pending():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    # Query results awaiting approval
    pending_results = (
        Result.query.filter_by(school_id=school_id, status="submitted")
        .all()
    )

    grouped = {}
    for r in pending_results:
        key = (r.exam_id, r.subject_id)
        if key not in grouped:
            grouped[key] = []
        grouped[key].append(r)

    classes = SchoolClass.query.filter_by(school_id=school_id).all()
    class_map = {c.id: c.name for c in classes}
    subjects = Subject.query.filter_by(school_id=school_id).all()
    subj_map = {s.id: s.name for s in subjects}
    exams = Exam.query.filter_by(school_id=school_id).all()
    exam_map = {e.id: e for e in exams}

    batches = []
    for (exam_id, subject_id), res_list in grouped.items():
        exam_obj = exam_map.get(exam_id)
        first_r = res_list[0]
        st_obj = db.session.get(Student, first_r.student_id)
        class_id = st_obj.class_id if st_obj else None
        avg_score = round(sum(r.marks for r in res_list) / len(res_list), 1)

        batches.append({
            "exam_id": exam_id,
            "exam_name": exam_obj.name if exam_obj else "—",
            "subject_id": subject_id,
            "subject_name": subj_map.get(subject_id, "—"),
            "class_id": class_id,
            "class_name": class_map.get(class_id, "—") if class_id else "—",
            "student_count": len(res_list),
            "average_score": avg_score,
            "submitted_at": first_r.updated_at.isoformat() if getattr(first_r, "updated_at", None) else None,
        })

    return jsonify({
        "pending_batches": batches,
        "total_pending_records": len(pending_results),
    })


@api.route("/admin/results/approve", methods=["POST"])
@login_required
def api_admin_results_approve():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form

    try:
        exam_id = int(data.get("exam_id"))
        subject_id = int(data.get("subject_id"))
    except (ValueError, TypeError):
        return jsonify({"error": "Exam ID and Subject ID are required."}), 400

    class_id = data.get("class_id")
    action = data.get("action") or "approve_publish"  # "approve_publish" or "reject_to_draft"

    query = Result.query.filter_by(school_id=school_id, exam_id=exam_id, subject_id=subject_id)
    if class_id:
        student_ids = [s.id for s in Student.query.filter_by(school_id=school_id, class_id=int(class_id)).all()]
        query = query.filter(Result.student_id.in_(student_ids))

    results = query.all()
    if not results:
        return jsonify({"error": "No matching examination records found to process."}), 404

    exam = db.session.get(Exam, exam_id)
    subject = db.session.get(Subject, subject_id)

    feedback = (data.get("feedback") or data.get("reason") or data.get("notes") or "").strip()
    target_status = "published" if action in ("approve", "approve_publish") else "draft"
    for r in results:
        r.status = target_status
        if target_status == "draft" and feedback:
            r.remarks = f"Returned for revision: {feedback}"
        r.updated_at = utc_now()

    affected_class_ids: set[int] = set()
    if class_id:
        try:
            affected_class_ids.add(int(class_id))
        except (ValueError, TypeError):
            pass

    if target_status == "published":
        # Create notifications for students and parents
        for r in results:
            s = db.session.get(Student, r.student_id)
            if s and s.class_id:
                affected_class_ids.add(s.class_id)
            if s and s.user_id:
                send_notification(
                    s.user_id,
                    school_id,
                    f"Exam Results Published: {subject.name if subject else 'Subject'} ({exam.name if exam else 'Exam'}) - Score: {r.marks}",
                    "exam",
                    entity_type="exam",
                    entity_id=exam.id if exam else None,
                )
            # Notify parents (via foreign key or junction table)
            parent_ids = set()
            if s and s.parent_id:
                parent_ids.add(s.parent_id)
            if s:
                ps_links = ParentStudent.query.filter_by(school_id=school_id, student_id=s.id).all()
                for psl in ps_links:
                    parent_ids.add(psl.parent_id)
            for pid in parent_ids:
                parent = db.session.get(Parent, pid)
                if parent and parent.user_id:
                    send_notification(
                        parent.user_id,
                        school_id,
                        f"Exam Results Published for {s.first_name}: {subject.name if subject else 'Subject'} ({exam.name if exam else 'Exam'}) - Score: {r.marks}",
                        "exam",
                        entity_type="exam",
                        entity_id=exam.id if exam else None,
                        destination_params={"child_id": s.id} if s else None,
                    )
        # FIX 3: Notify responsible subject/class teacher(s) when exam results are published
        teacher_uids = resolve_class_subject_teacher_user_ids(
            school_id,
            affected_class_ids,
            subject_id=subject_id,
        )
        pub_msg = (
            f"Exam results approved and published: {subject.name if subject else 'Subject'} "
            f"({exam.name if exam else 'Exam'}) - {len(results)} student(s)."
        )
        for t_uid in teacher_uids:
            _send_notification_dedup(
                t_uid,
                school_id,
                pub_msg,
                "exam",
                entity_type="exam",
                entity_id=exam.id if exam else None,
            )
    elif target_status == "draft":
        # Derive affected classes from results if class_id was not explicitly supplied
        if not affected_class_ids:
            for r in results:
                s = db.session.get(Student, r.student_id)
                if s and s.class_id:
                    affected_class_ids.add(s.class_id)
        teacher_uids = resolve_class_subject_teacher_user_ids(
            school_id,
            affected_class_ids,
            subject_id=subject_id,
        )
        msg = f"Results for {subject.name if subject else 'Subject'} ({exam.name if exam else 'Exam'}) were returned for revision."
        if feedback:
            msg += f" Note: {feedback}"
        for t_uid in teacher_uids:
            send_notification(
                t_uid,
                school_id,
                msg,
                "exam",
                entity_type="exam",
                entity_id=exam.id if exam else None,
            )

    record_activity(
        "exam",
        "results_approved" if target_status == "published" else "results_rejected_to_draft",
        f"Examination marks ({target_status}) for {subject.name if subject else 'Subject'} ({exam.name if exam else 'Exam'}) — {len(results)} student(s).",
        school_id=school_id,
        actor_user=current_user,
        target_type="exam",
        target_id=exam.name if exam else str(exam_id),
        commit=True,
    )

    action_label = "approved and published" if target_status == "published" else "returned to draft status for revision"
    return jsonify({
        "message": f"Successfully {action_label} {len(results)} student examination record(s).",
        "status": target_status,
        "count": len(results),
    })


@api.route("/admin/results/overview", methods=["GET"])
@login_required
def api_admin_results_overview():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    exam_id = request.args.get("exam_id", type=int)
    class_id = request.args.get("class_id", type=int)
    subject_id = request.args.get("subject_id", type=int)

    query = Result.query.filter_by(school_id=school_id)
    if exam_id:
        query = query.filter_by(exam_id=exam_id)
    if subject_id:
        query = query.filter_by(subject_id=subject_id)
    if class_id:
        student_ids = [s.id for s in Student.query.filter_by(school_id=school_id, class_id=class_id).all()]
        query = query.filter(Result.student_id.in_(student_ids))

    results = query.all()

    students = Student.query.filter_by(school_id=school_id).all()
    student_map = {s.id: s for s in students}
    subjects = Subject.query.filter_by(school_id=school_id).all()
    subj_map = {s.id: s.name for s in subjects}
    exams = Exam.query.filter_by(school_id=school_id).all()
    exam_map = {e.id: e.name for e in exams}
    classes = SchoolClass.query.filter_by(school_id=school_id).all()
    class_map = {c.id: c.name for c in classes}

    school_rec = db.session.get(School, school_id)
    exam_obj_map = {e.id: e for e in exams}
    class_obj_map = {c.id: c for c in classes}

    rows = []
    pass_count = 0
    fail_count = 0
    for r in results:
        s = student_map.get(r.student_id)
        s_cls = class_obj_map.get(s.class_id) if s else None
        ex_obj = exam_obj_map.get(r.exam_id)
        row_scale = resolve_grading_scale(exam=ex_obj, school_class=s_cls, school=school_rec, school_id=school_id)
        g_info = evaluate_grade(r.marks, scale=row_scale)
        if g_info["is_pass"]:
            pass_count += 1
        else:
            fail_count += 1
        rows.append({
            "id": r.id,
            "student_id": r.student_id,
            "admission_no": s.admission_no if s else "—",
            "student_name": s.full_name if s else "—",
            "class_name": class_map.get(s.class_id, "—") if s else "—",
            "exam_id": r.exam_id,
            "exam_name": exam_map.get(r.exam_id, "—"),
            "subject_id": r.subject_id,
            "subject_name": subj_map.get(r.subject_id, "—"),
            "marks": r.marks,
            "grade": g_info["grade"],
            "grade_description": g_info["description"],
            "grading_scale": g_info["scale"],
            "status": getattr(r, "status", "published") or "published",
            "remarks": getattr(r, "remarks", "") or "",
        })

    avg_score = round(sum(r.marks for r in results) / len(results), 1) if results else 0.0

    return jsonify({
        "results": rows,
        "count": len(rows),
        "average": avg_score,
        "pass_count": pass_count,
        "fail_count": fail_count,
    })


def _authorize_and_build_report_card(student_id: int, term_id: int, *, include_unapproved_for_admin: bool = False) -> tuple[dict | None, tuple | None]:
    """
    Shared report-card serializer enforcing strict role/school authorization and
    unified ECZ CBC / GCE backend grading calculations.
    """
    if current_user.role == "superadmin" and not current_user.school_id:
        stu = db.session.get(Student, student_id)
        if not stu:
            return None, (jsonify({"error": "Student not found."}), 404)
        school_id = stu.school_id
    else:
        school_id = get_current_school_id()
        stu = Student.query.filter_by(id=student_id, school_id=school_id).first()
        if not stu:
            return None, (jsonify({"error": "Student not found."}), 404)

    term = Term.query.filter_by(id=term_id, school_id=school_id).first()
    if not term:
        return None, (jsonify({"error": "Academic term not found."}), 404)

    if current_user.role == "student":
        own = _resolve_current_student(school_id)
        if not own or own.id != stu.id:
            return None, (jsonify({"error": "You can only access your own report card.", "code": "FORBIDDEN"}), 403)
    elif current_user.role == "parent":
        parent = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        is_linked = False
        if parent:
            if stu.parent_id == parent.id:
                is_linked = True
            elif ParentStudent.query.filter_by(school_id=school_id, parent_id=parent.id, student_id=stu.id).first():
                is_linked = True
        if not is_linked:
            return None, (jsonify({"error": "You can only access report cards for your linked children.", "code": "FORBIDDEN"}), 403)
    elif current_user.role not in ("admin", "teacher", "superadmin"):
        return None, (jsonify({"error": "Unauthorized role.", "code": "FORBIDDEN"}), 403)

    school_rec = db.session.get(School, school_id)
    school_class = stu.school_class

    q = (
        Result.query.join(Exam)
        .filter(
            Result.school_id == school_id,
            Result.student_id == stu.id,
            Exam.term_id == term.id,
        )
    )
    if not (include_unapproved_for_admin and current_user.role in ("admin", "superadmin")):
        q = q.filter(Result.status.in_(["published", "approved"]) | Result.status.is_(None))

    results = q.order_by(Result.subject_id.asc(), Result.id.asc()).all()
    first_exam = results[0].exam if results else None
    active_scale = resolve_grading_scale(
        exam=first_exam,
        school_class=(first_exam.school_class if first_exam and first_exam.school_class else school_class),
        school=school_rec,
        school_id=school_id,
    )

    subjects_payload = []
    published_scores = []
    published_entries = []
    row_scales_seen = set()
    for r in results:
        row_cls = (r.exam.school_class if r.exam and r.exam.school_class else school_class)
        row_scale = resolve_grading_scale(
            exam=r.exam,
            school_class=row_cls,
            school=school_rec,
            school_id=school_id,
        )
        g_info = evaluate_grade(r.marks, scale=row_scale)
        st_val = getattr(r, "status", "published") or "published"
        subj_name = r.subject.name if r.subject else "—"
        subj_code = (r.subject.code or "") if r.subject else ""
        subjects_payload.append({
            "result_id": r.id,
            "subject_id": r.subject_id,
            "subject_name": subj_name,
            "subject_code": subj_code,
            "exam_id": r.exam_id,
            "exam_name": r.exam.name if r.exam else "Term Exam",
            "marks": round(float(r.marks), 2),
            "grade": g_info["grade"],
            "grade_description": g_info["description"],
            "broad_category": g_info["broad_category"],
            "grading_scale": g_info["scale"],
            "grading_scale_pinned": bool(r.exam and normalize_grading_scale(getattr(r.exam, "grading_scale", None), allow_none=True)),
            "status": st_val,
            "remarks": (r.remarks or "").strip(),
        })
        if st_val in ("published", "approved"):
            published_scores.append(r.marks)
            row_scales_seen.add(row_scale)
            published_entries.append({
                "subject_id": r.subject_id,
                "subject_name": subj_name,
                "subject_code": subj_code,
                "exam_id": r.exam_id,
                "marks": r.marks,
            })

    overall = calculate_overall_performance(
        published_scores,
        scale=active_scale,
        subject_entries=published_entries,
    )

    class_students = Student.query.filter_by(school_id=school_id, class_id=stu.class_id).all()
    student_totals = {}
    for cs in class_students:
        c_res = (
            Result.query.join(Exam)
            .filter(
                Result.school_id == school_id,
                Result.student_id == cs.id,
                Exam.term_id == term.id,
                Result.status.in_(["published", "approved"]) | Result.status.is_(None),
            )
            .all()
        )
        student_totals[cs.id] = sum(cr.marks for cr in c_res) if c_res else 0.0
    sorted_ranks = sorted(student_totals.items(), key=lambda x: x[1], reverse=True)
    class_rank = next((idx + 1 for idx, (sid, _) in enumerate(sorted_ranks) if sid == stu.id), 1)

    academic_year_label = (
        (term.academic_year.year if term.academic_year else None)
        or (school_class.academic_year if school_class and school_class.academic_year else None)
        or (str(term.start_date.year) if term.start_date else str(datetime.date.today().year))
    )

    saved_remark = ReportCardRemark.query.filter_by(
        school_id=school_id, student_id=stu.id, term_id=term.id
    ).first()

    all_subjects = Subject.query.filter_by(school_id=school_id).order_by(Subject.name.asc()).all()
    term_exams = Exam.query.filter_by(school_id=school_id, term_id=term.id).order_by(Exam.id.asc()).all()

    payload = {
        "school": {
            "id": school_rec.id if school_rec else school_id,
            "name": school_rec.name if school_rec else "School",
            "logo_url": sanitize_school_logo_url_for_display(school_rec.logo_url) if school_rec else "",
            "address": (school_rec.address or "") if school_rec else "",
            "phone": (school_rec.phone or "") if school_rec else "",
            "email": (school_rec.email or "") if school_rec else "",
        },
        "student": {
            "id": stu.id,
            "admission_no": stu.admission_no,
            "first_name": stu.first_name,
            "middle_name": stu.middle_name or "",
            "last_name": stu.last_name,
            "full_name": stu.full_name,
            "class_id": stu.class_id,
            "class_name": school_class.name if school_class else "—",
            "status": stu.status or "active",
        },
        "term": {
            "id": term.id,
            "name": term.name,
            "academic_year": academic_year_label,
        },
        "grading_scale": overall["scale"],
        "grading_scale_label": overall["scale_label"],
        "grading_scale_note": overall["scale_note"],
        "mixed_grading_scales": len(row_scales_seen) > 1,
        "scale_legend": get_grading_scale_legend(overall["scale"]),
        "subjects": subjects_payload,
        "overall": {
            "subject_count": overall["subject_count"],
            "total_marks": overall["total_marks"],
            "average": overall["average"],
            "final_grade": overall["final_grade"],
            "final_grade_description": overall["final_grade_description"],
            "verdict": overall["verdict"],
            "best_six_points": overall["best_six_points"],
            "best_six_label": overall["best_six_label"],
            "qualification": overall["qualification"],
            "class_rank": class_rank,
            "class_size": max(len(class_students), 1),
        },
        "class_teacher_remark": (saved_remark.class_teacher_remark or "") if saved_remark else "",
        "headteacher_remark": (saved_remark.headteacher_remark or "") if saved_remark else "",
        "available_subjects": [{"id": sb.id, "name": sb.name, "code": sb.code or ""} for sb in all_subjects],
        "term_exams": [{"id": ex.id, "name": ex.name} for ex in term_exams],
        "pdf_url": f"/student/report-card/{stu.id}/{term.id}",
        "download_url": f"/student/report-card/{stu.id}/{term.id}?download=1",
        "print_url": f"/student/report-card/{stu.id}/{term.id}?print=1",
        "can_edit": current_user.role in ("admin", "superadmin"),
    }
    return payload, None


@api.route("/report-cards/<int:student_id>/<int:term_id>", methods=["GET"])
@login_required
def api_get_report_card(student_id: int, term_id: int):
    include_all = request.args.get("include_drafts", "").strip() in ("1", "true")
    payload, err = _authorize_and_build_report_card(
        student_id, term_id, include_unapproved_for_admin=include_all
    )
    if err:
        return err
    return jsonify(payload)


@api.route("/admin/report-cards/<int:student_id>/<int:term_id>", methods=["PUT"])
@login_required
def api_admin_edit_report_card(student_id: int, term_id: int):
    err = _require_role("admin", "superadmin")
    if err:
        return err

    if current_user.role == "superadmin" and not current_user.school_id:
        stu = db.session.get(Student, student_id)
        if not stu:
            return jsonify({"error": "Student not found."}), 404
        school_id = stu.school_id
    else:
        school_id = get_current_school_id()
        stu = Student.query.filter_by(id=student_id, school_id=school_id).first()
        if not stu:
            return jsonify({"error": "Student not found in your school."}), 404

    term = Term.query.filter_by(id=term_id, school_id=school_id).first()
    if not term:
        return jsonify({"error": "Academic term not found in your school."}), 404

    data = request.get_json(silent=True) or {}
    entries = data.get("subjects") or data.get("results") or []
    if not isinstance(entries, list):
        return jsonify({"error": "Invalid subjects payload."}), 400

    audit_changes: list[str] = []

    for item in entries:
        if not isinstance(item, dict):
            continue
        res_id = item.get("result_id") or item.get("id")
        raw_marks = item.get("marks")
        raw_remarks = item.get("remarks")
        raw_status = item.get("status")

        if res_id:
            res_obj = (
                Result.query.join(Exam)
                .filter(
                    Result.id == int(res_id),
                    Result.school_id == school_id,
                    Result.student_id == stu.id,
                    Exam.term_id == term.id,
                )
                .first()
            )
            if not res_obj:
                return jsonify({"error": f"Result ID {res_id} does not belong to this student and term."}), 404

            if raw_marks is not None and str(raw_marks).strip() != "":
                try:
                    new_score = validate_exam_score(raw_marks)
                except ValueError as ve:
                    return jsonify({"error": str(ve)}), 400
                if float(res_obj.marks) != new_score:
                    subj_label = res_obj.subject.name if res_obj.subject else f"Subject {res_obj.subject_id}"
                    audit_changes.append(f"{subj_label}: {res_obj.marks} -> {new_score}")
                    res_obj.marks = new_score

            if raw_remarks is not None:
                cleaned_rem = str(raw_remarks).strip()[:255] or None
                if (res_obj.remarks or None) != cleaned_rem:
                    res_obj.remarks = cleaned_rem
                    audit_changes.append(f"remark updated on result #{res_obj.id}")

            if raw_status in ("draft", "submitted", "approved", "published"):
                res_obj.status = raw_status
        else:
            # Optional new subject entry on the report card
            subj_id = item.get("subject_id")
            exam_id = item.get("exam_id")
            if not subj_id or raw_marks is None or str(raw_marks).strip() == "":
                continue
            try:
                new_score = validate_exam_score(raw_marks)
                subj_id_int = int(subj_id)
            except (ValueError, TypeError) as ve:
                return jsonify({"error": f"Invalid subject or score: {ve}"}), 400

            subj_obj = Subject.query.filter_by(id=subj_id_int, school_id=school_id).first()
            if not subj_obj:
                return jsonify({"error": "Selected subject does not belong to your school."}), 404

            if exam_id:
                exam_obj = Exam.query.filter_by(id=int(exam_id), school_id=school_id, term_id=term.id).first()
            else:
                exam_obj = Exam.query.filter_by(school_id=school_id, term_id=term.id).first()
            if not exam_obj:
                return jsonify({"error": "A valid examination in this term is required to add a subject score."}), 400

            existing_res = Result.query.filter_by(
                school_id=school_id, student_id=stu.id, subject_id=subj_obj.id, exam_id=exam_obj.id
            ).first()
            cleaned_rem = str(raw_remarks).strip()[:255] or None if raw_remarks is not None else None
            st_target = raw_status if raw_status in ("draft", "submitted", "approved", "published") else "published"
            if existing_res:
                existing_res.marks = new_score
                existing_res.remarks = cleaned_rem
                existing_res.status = st_target
                audit_changes.append(f"{subj_obj.name}: updated to {new_score}")
            else:
                db.session.add(
                    Result(
                        school_id=school_id,
                        student_id=stu.id,
                        subject_id=subj_obj.id,
                        exam_id=exam_obj.id,
                        marks=new_score,
                        status=st_target,
                        remarks=cleaned_rem,
                    )
                )
                audit_changes.append(f"{subj_obj.name}: added score {new_score}")

    if "class_teacher_remark" in data or "headteacher_remark" in data:
        rc_rem = ReportCardRemark.query.filter_by(
            school_id=school_id, student_id=stu.id, term_id=term.id
        ).first()
        if not rc_rem:
            rc_rem = ReportCardRemark(
                school_id=school_id,
                student_id=stu.id,
                term_id=term.id,
            )
            db.session.add(rc_rem)

        if "class_teacher_remark" in data:
            rc_rem.class_teacher_remark = (data.get("class_teacher_remark") or "").strip()[:1000] or None
            audit_changes.append("class_teacher_remark updated")
        if "headteacher_remark" in data:
            rc_rem.headteacher_remark = (data.get("headteacher_remark") or "").strip()[:1000] or None
            audit_changes.append("headteacher_remark updated")
        rc_rem.updated_by_user_id = current_user.id

    summary = ", ".join(audit_changes[:8]) if audit_changes else "no field changes"
    record_activity(
        "academic",
        "report_card_updated",
        f"Report card updated for {stu.full_name} ({stu.admission_no}) in {term.name}: {summary}.",
        school_id=school_id,
        target_type="report_card",
        target_id=f"{stu.id}:{term.id}",
        commit=False,
    )
    db.session.commit()

    payload, _ = _authorize_and_build_report_card(stu.id, term.id, include_unapproved_for_admin=True)
    return jsonify({
        "message": f"Report card for {stu.full_name} updated successfully.",
        "report_card": payload,
    })


@api.route("/admin/report-cards", methods=["GET"])
@login_required
def api_admin_report_cards():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    class_id = request.args.get("class_id", type=int)
    term_id = request.args.get("term_id", type=int)

    school_rec = db.session.get(School, school_id)
    classes = SchoolClass.query.filter_by(school_id=school_id, is_active=True).all()
    terms = Term.query.filter_by(school_id=school_id).all()

    if not class_id and classes:
        class_id = classes[0].id
    if not term_id and terms:
        term_id = terms[0].id

    selected_cls = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first() if class_id else None
    active_scale = resolve_grading_scale(school_class=selected_cls, school=school_rec, school_id=school_id)
    active_scale_label = "ECZ GCE (1–9)" if active_scale == SCALE_ECZ_GCE else "ECZ CBC (1–5)"

    students = Student.query.filter_by(school_id=school_id, class_id=class_id, status="active").order_by(Student.first_name.asc()).all()

    student_cards = []
    student_overalls = {}
    student_totals = {}
    for s in students:
        res = (
            Result.query.join(Exam)
            .filter(
                Result.school_id == school_id,
                Result.student_id == s.id,
                Exam.term_id == term_id,
                Result.status.in_(["published", "approved"]) | Result.status.is_(None),
            )
            .all()
        )
        first_ex = res[0].exam if res else None
        stu_scale = resolve_grading_scale(
            exam=first_ex,
            school_class=(first_ex.school_class if first_ex and first_ex.school_class else selected_cls),
            school=school_rec,
            school_id=school_id,
        )
        stu_entries = [
            {
                "subject_id": r.subject_id,
                "subject_name": r.subject.name if r.subject else "",
                "subject_code": (r.subject.code or "") if r.subject else "",
                "exam_id": r.exam_id,
                "marks": r.marks,
            }
            for r in res
        ]
        ov = calculate_overall_performance([r.marks for r in res], scale=stu_scale, subject_entries=stu_entries)
        student_overalls[s.id] = ov
        student_totals[s.id] = ov["total_marks"]

    sorted_ranks = sorted(student_totals.items(), key=lambda x: x[1], reverse=True)
    rank_map = {sid: idx + 1 for idx, (sid, _) in enumerate(sorted_ranks)}

    for s in students:
        ov = student_overalls[s.id]
        student_cards.append({
            "id": s.id,
            "admission_no": s.admission_no,
            "name": s.full_name,
            "subject_count": ov["subject_count"],
            "total_marks": ov["total_marks"],
            "average": ov["average"],
            "final_grade": ov["final_grade"],
            "final_grade_description": ov["final_grade_description"],
            "verdict": ov["verdict"],
            "grading_scale": ov["scale"],
            "best_six_points": ov["best_six_points"],
            "qualification": ov["qualification"],
            "class_rank": rank_map.get(s.id, 1),
            "class_size": len(students),
            "pdf_url": f"/student/report-card/{s.id}/{term_id}",
            "download_url": f"/student/report-card/{s.id}/{term_id}?download=1",
            "print_url": f"/student/report-card/{s.id}/{term_id}?print=1",
        })

    return jsonify({
        "class_id": class_id,
        "term_id": term_id,
        "grading_scale": active_scale,
        "grading_scale_label": active_scale_label,
        "scale_legend": get_grading_scale_legend(active_scale),
        "classes": [{"id": c.id, "name": c.name} for c in classes],
        "terms": [{"id": t.id, "name": t.name} for t in terms],
        "student_cards": student_cards,
    })


# ── Stage 8B WP3: Report-Card Signatures & Official School Stamp ──────────────
def _resolve_report_card_asset_school_id():
    """
    Strictly resolve the authorized school_id for WP3 report-card asset endpoints.
    - School admins: authoritative current_user.school_id only.
    - Superadmins: requires an explicitly selected active school (g.school); never falls back.
    - Teachers, students, parents: rejected with 403.
    """
    err = _require_role("admin", "superadmin")
    if err:
        return None, err

    if current_user.is_superadmin:
        active_school = getattr(g, "school", None)
        if not active_school or not getattr(active_school, "is_active", False):
            return None, (
                jsonify({
                    "error": "Please select an active school workspace before managing report-card assets.",
                    "code": "SCHOOL_CONTEXT_REQUIRED",
                }),
                400,
            )
        return int(active_school.id), None

    if not current_user.school_id:
        return None, (jsonify({"error": "School workspace required.", "code": "SCHOOL_REQUIRED"}), 403)
    return int(current_user.school_id), None


def _normalize_origin_host_port(scheme: str, hostname: str | None, port: int | None) -> str | None:
    host = (hostname or "").strip().lower()
    if not host:
        return None
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return host
    return f"{host}:{port}"


def _is_allowed_wp3_origin_url(raw_url: str, *, is_prod: bool, allowed_hosts: set[str]) -> bool:
    from urllib.parse import urlparse

    if not raw_url or any(ord(ch) < 32 or ch in ("\x7f", "\\") for ch in raw_url):
        return False
    parsed = urlparse(raw_url)
    scheme = (parsed.scheme or "").lower()
    if is_prod:
        if scheme != "https":
            return False
    else:
        if scheme not in ("http", "https"):
            return False
    if parsed.username or parsed.password:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    norm = _normalize_origin_host_port(scheme, parsed.hostname, port)
    return bool(norm and norm in allowed_hosts)


def _validate_wp3_csrf_and_origin():
    """
    Server-side CSRF + same-origin verification for WP3 mutating endpoints
    (required because the shared `api` blueprint is globally csrf.exempt).
    In production (`IS_PRODUCTION=True`), Origin and Referer must use HTTPS.
    """
    from urllib.parse import urlparse

    token = (
        request.headers.get("X-CSRFToken")
        or request.headers.get("X-CSRF-Token")
        or request.form.get("csrf_token")
        or ""
    ).strip()
    if not token:
        return jsonify({"error": "Missing CSRF token.", "code": "CSRF_REQUIRED"}), 403

    try:
        validate_csrf(token)
    except CsrfValidationError:
        return jsonify({"error": "Invalid or expired CSRF token.", "code": "CSRF_INVALID"}), 403

    is_prod = bool(current_app.config.get("IS_PRODUCTION"))
    req_scheme = "https" if is_prod else (request.scheme or "http").lower()
    req_parsed = urlparse(f"{req_scheme}://{request.host}")
    try:
        req_norm = _normalize_origin_host_port(req_scheme, req_parsed.hostname, req_parsed.port)
    except ValueError:
        req_norm = None

    allowed_hosts: set[str] = set()
    if req_norm:
        allowed_hosts.add(req_norm)
    if not is_prod:
        allowed_hosts.update({"localhost:5173", "127.0.0.1:5173"})

    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        if not _is_allowed_wp3_origin_url(origin, is_prod=is_prod, allowed_hosts=allowed_hosts):
            return jsonify({"error": "Cross-origin request rejected.", "code": "CSRF_ORIGIN_MISMATCH"}), 403
    else:
        referer = (request.headers.get("Referer") or "").strip()
        if referer:
            if not _is_allowed_wp3_origin_url(referer, is_prod=is_prod, allowed_hosts=allowed_hosts):
                return jsonify({"error": "Cross-origin request rejected.", "code": "CSRF_ORIGIN_MISMATCH"}), 403

    return None


@api.route("/admin/report-card-assets", methods=["GET"])
@login_required
def api_get_report_card_assets():
    from services import report_card_assets

    school_id, err = _resolve_report_card_asset_school_id()
    if err:
        return err
    return jsonify(report_card_assets.get_school_report_card_assets(school_id))


@api.route("/admin/report-card-assets/<string:slot>", methods=["POST"])
@login_required
def api_upload_report_card_asset(slot: str):
    from services import report_card_assets

    school_id, err = _resolve_report_card_asset_school_id()
    if err:
        return err
    csrf_err = _validate_wp3_csrf_and_origin()
    if csrf_err:
        return csrf_err

    file_obj = request.files.get("file") or request.files.get("image")
    if not file_obj or not file_obj.filename:
        return jsonify({"error": "Please select a PNG, JPEG, or WEBP image file to upload."}), 400

    try:
        payload = report_card_assets.upload_or_replace_report_card_asset(
            school_id,
            slot,
            file_obj,
            actor_user=current_user,
        )
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except report_card_assets.ReportCardAssetConflictError as ce:
        return jsonify({"error": str(ce), "code": "CONCURRENT_ASSET_CONFLICT"}), 409
    except storage_service.StorageConfigurationError as sce:
        return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
    except storage_service.StorageError as se:
        return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502
    except Exception as exc:
        current_app.logger.error(
            "report_card_asset_upload_error school_id=%s slot=%s error_type=%s",
            school_id,
            slot,
            type(exc).__name__,
        )
        return jsonify({"error": "Failed to save report-card asset."}), 500

    return jsonify({
        "message": "Report-card asset saved successfully.",
        **payload,
    })


@api.route("/admin/report-card-assets/<string:slot>", methods=["DELETE"])
@login_required
def api_delete_report_card_asset(slot: str):
    from services import report_card_assets

    school_id, err = _resolve_report_card_asset_school_id()
    if err:
        return err
    csrf_err = _validate_wp3_csrf_and_origin()
    if csrf_err:
        return csrf_err

    try:
        payload = report_card_assets.delete_report_card_asset(
            school_id,
            slot,
            actor_user=current_user,
        )
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    return jsonify({
        "message": "Report-card asset removed.",
        **payload,
    })


@api.route("/admin/report-card-assets/metadata", methods=["PUT"])
@login_required
def api_update_report_card_asset_metadata():
    from services import report_card_assets

    school_id, err = _resolve_report_card_asset_school_id()
    if err:
        return err
    csrf_err = _validate_wp3_csrf_and_origin()
    if csrf_err:
        return csrf_err

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON payload."}), 400

    try:
        payload = report_card_assets.update_report_card_metadata(
            school_id,
            data,
            actor_user=current_user,
        )
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except report_card_assets.ReportCardAssetConflictError as ce:
        return jsonify({"error": str(ce), "code": "CONCURRENT_ASSET_CONFLICT"}), 409

    return jsonify({
        "message": "Report-card signature details saved.",
        **payload,
    })


@api.route("/admin/report-card-assets/<string:slot>/image", methods=["GET"])
@login_required
def api_preview_report_card_asset_image(slot: str):
    import io
    from services import report_card_assets

    school_id, err = _resolve_report_card_asset_school_id()
    if err:
        return err

    try:
        raw_bytes, detected_mime = report_card_assets.fetch_report_card_asset_bytes(school_id, slot)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except storage_service.StorageFileNotFoundError:
        return jsonify({"error": "Report-card asset not found."}), 404
    except storage_service.StorageError:
        return jsonify({"error": "Unable to retrieve report-card asset from storage."}), 502

    resp = send_file(io.BytesIO(raw_bytes), mimetype=detected_mime, as_attachment=False)
    resp.headers["Cache-Control"] = "private, no-store, max-age=0"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@api.route("/admin/settings", methods=["GET", "POST"])
@login_required
def api_admin_settings():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    school = db.session.get(School, school_id)
    if not school:
        return jsonify({"error": "School not found."}), 404

    if request.method == "GET":
        cur_scale = resolve_grading_scale(school=school)
        return jsonify({
            "id": school.id,
            "name": school.name,
            "subdomain": school.subdomain,
            "email": school.email,
            "phone": school.phone or "",
            "address": school.address or "",
            "logo_url": sanitize_school_logo_url_for_display(school.logo_url),
            "currency": getattr(school, "currency", "ZMW") or "ZMW",
            "boarding_enabled": bool(getattr(school, "boarding_enabled", False)),
            "grading_scale": cur_scale,
            "supported_grading_scales": [
                {
                    "id": SCALE_ECZ_CBC,
                    "label": "ECZ CBC (1–5: Outstanding to Unsatisfactory)",
                    "note": get_grading_scale_note(SCALE_ECZ_CBC),
                    "legend": get_grading_scale_legend(SCALE_ECZ_CBC),
                },
                {
                    "id": SCALE_ECZ_GCE,
                    "label": "ECZ GCE / School Certificate (1–9: Upper Distinction to Fail / Unsatisfactory)",
                    "note": get_grading_scale_note(SCALE_ECZ_GCE),
                    "legend": get_grading_scale_legend(SCALE_ECZ_GCE),
                },
            ],
            "plan": school.plan,
            "billing_cycle": school.billing_cycle,
            "subscription_ends_at": school.subscription_ends_at.isoformat() if school.subscription_ends_at else None,
        })

    data = request.get_json(silent=True) or request.form
    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip()
    address = (data.get("address") or "").strip()
    raw_logo_url = data.get("logo_url")
    currency = (data.get("currency") or "ZMW").strip().upper()
    raw_scale = data.get("grading_scale")

    if raw_scale is not None and str(raw_scale).strip() != "":
        try:
            school.grading_scale = normalize_grading_scale(raw_scale, strict=True)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

    if "logo_url" in data:
        try:
            validated_logo = validate_school_logo_url(raw_logo_url)
        except ValueError as ve:
            return jsonify({"error": str(ve), "code": "INVALID_LOGO_URL"}), 400
    else:
        validated_logo = school.logo_url or ""

    if name:
        school.name = name
    if phone:
        school.phone = phone
    if "address" in data:
        school.address = address
    school.logo_url = validated_logo or None
    if currency in ("ZMW", "USD", "EUR", "GBP", "KES", "ZAR"):
        school.currency = currency
    if "boarding_enabled" in data:
        raw_boarding = data.get("boarding_enabled")
        if isinstance(raw_boarding, bool):
            school.boarding_enabled = raw_boarding
        elif isinstance(raw_boarding, str) and raw_boarding.strip().lower() in ("true", "1", "yes", "on"):
            school.boarding_enabled = True
        elif isinstance(raw_boarding, str) and raw_boarding.strip().lower() in ("false", "0", "no", "off"):
            school.boarding_enabled = False
        elif isinstance(raw_boarding, (int, float)) and raw_boarding in (0, 1):
            school.boarding_enabled = bool(raw_boarding)
        else:
            return jsonify({"error": "boarding_enabled must be a boolean value."}), 400

    record_activity(
        "school",
        "settings_updated",
        f"School settings and profile updated by '{current_user.username}'.",
        school_id=school_id,
        actor_user=current_user,
        target_type="school",
        target_id=school.id,
        commit=True,
    )

    return jsonify({
        "message": "School settings saved successfully.",
        "school": {
            "id": school.id,
            "name": school.name,
            "subdomain": school.subdomain,
            "email": school.email,
            "phone": school.phone,
            "address": school.address or "",
            "logo_url": sanitize_school_logo_url_for_display(school.logo_url),
            "currency": school.currency,
            "boarding_enabled": bool(getattr(school, "boarding_enabled", False)),
            "grading_scale": resolve_grading_scale(school=school),
        },
    })


@api.route("/teacher/timetable", methods=["GET"])
@login_required
def api_teacher_timetable():
    err = _require_role("teacher", "admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
    if not teacher_rec and current_user.role == "teacher":
        return jsonify({"timetable": []})

    teacher_id = teacher_rec.id if teacher_rec else request.args.get("teacher_id", type=int)

    query = Timetable.query.filter_by(school_id=school_id, is_active=True)
    if teacher_id:
        query = query.filter_by(teacher_id=teacher_id)
    timetables = query.order_by(Timetable.start_time.asc()).all()

    classes = SchoolClass.query.filter_by(school_id=school_id).all()
    class_map = {c.id: c.name for c in classes}
    subjects = Subject.query.filter_by(school_id=school_id).all()
    subj_map = {s.id: s.name for s in subjects}

    entries = [
        {
            "id": tt.id,
            "day": tt.day,
            "start_time": tt.start_time,
            "end_time": tt.end_time,
            "class_id": tt.class_id,
            "class_name": class_map.get(tt.class_id, "—"),
            "subject_id": tt.subject_id,
            "subject_name": subj_map.get(tt.subject_id, "—"),
            "room": tt.room or "Main Classroom",
        }
        for tt in timetables
    ]
    by_day = {}
    for entry in entries:
        by_day.setdefault(entry["day"], []).append(entry)

    return jsonify({
        "timetable": entries,
        "by_day": by_day,
    })


@api.route("/student/timetable", methods=["GET"])
@login_required
def api_student_timetable():
    err = _require_role("student")
    if err:
        return err
    school_id = get_current_school_id()

    stu = _resolve_current_student(school_id)
    if not stu or not stu.class_id:
        return jsonify({"timetable": []})

    timetables = Timetable.query.filter_by(school_id=school_id, class_id=stu.class_id, is_active=True).order_by(Timetable.start_time.asc()).all()
    teachers = Teacher.query.filter_by(school_id=school_id).all()
    teacher_map = {t.id: f"{t.first_name} {t.last_name}" for t in teachers}
    subjects = Subject.query.filter_by(school_id=school_id).all()
    subj_map = {s.id: s.name for s in subjects}

    return jsonify({
        "timetable": [
            {
                "id": tt.id,
                "day": tt.day,
                "start_time": tt.start_time,
                "end_time": tt.end_time,
                "subject_name": subj_map.get(tt.subject_id, "—"),
                "teacher_name": teacher_map.get(tt.teacher_id, "—"),
                "room": tt.room or "Main Classroom",
            }
            for tt in timetables
        ]
    })


@api.route("/student/attendance", methods=["GET"])
@login_required
def api_student_attendance():
    err = _require_role("student")
    if err:
        return err
    school_id = get_current_school_id()

    stu = _resolve_current_student(school_id)
    if not stu:
        return jsonify({"error": "Student not found."}), 404

    records = Attendance.query.filter_by(school_id=school_id, student_id=stu.id).order_by(Attendance.date.desc()).all()
    present_c = sum(1 for a in records if a.status in ("Present", "Late"))
    absent_c = sum(1 for a in records if a.status in ("Absent", "Sick", "Excused"))
    late_c = sum(1 for a in records if a.status == "Late")
    excused_c = sum(1 for a in records if a.status == "Excused")
    sick_c = sum(1 for a in records if a.status == "Sick")
    tot = len(records)
    rate = round((present_c / tot) * 100, 1) if tot > 0 else 100.0

    return jsonify({
        "summary": {
            "total_days": tot,
            "present_days": present_c,
            "absent_days": absent_c,
            "late_days": late_c,
            "excused_days": excused_c,
            "sick_days": sick_c,
            "attendance_rate": rate,
        },
        "records": [
            {
                "id": a.id,
                "date": a.date.isoformat(),
                "status": a.status,
                "remarks": a.remarks or "",
            }
            for a in records[:60]
        ],
    })


@api.route("/parent/child/<int:child_id>/timetable", methods=["GET"])
@login_required
def api_parent_child_timetable(child_id):
    err = _require_role("parent")
    if err:
        return err
    school_id = get_current_school_id()

    parent = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first_or_404()
    link = ParentStudent.query.filter_by(school_id=school_id, parent_id=parent.id, student_id=child_id).first()
    if not link:
        return jsonify({"error": "You are not authorized to view records for this child."}), 403

    child = db.session.get(Student, child_id)
    if not child or not child.class_id:
        return jsonify({"timetable": []})

    timetables = Timetable.query.filter_by(school_id=school_id, class_id=child.class_id, is_active=True).order_by(Timetable.start_time.asc()).all()
    teachers = Teacher.query.filter_by(school_id=school_id).all()
    teacher_map = {t.id: f"{t.first_name} {t.last_name}" for t in teachers}
    subjects = Subject.query.filter_by(school_id=school_id).all()
    subj_map = {s.id: s.name for s in subjects}

    return jsonify({
        "child_id": child.id,
        "child_name": f"{child.first_name} {child.last_name}",
        "timetable": [
            {
                "id": tt.id,
                "day": tt.day,
                "start_time": tt.start_time,
                "end_time": tt.end_time,
                "subject_name": subj_map.get(tt.subject_id, "—"),
                "teacher_name": teacher_map.get(tt.teacher_id, "—"),
                "room": tt.room or "Main Classroom",
            }
            for tt in timetables
        ]
    })




# -----------------------------------------------------------------------------
# CLASS TEACHER ALLOCATION, SUBSTITUTE ALLOCATION & SUBJECT ATTENDANCE
# -----------------------------------------------------------------------------

@api.route("/teacher/subject-attendance/<int:class_id>/<int:subject_id>", methods=["GET", "POST"])
@login_required
def api_teacher_subject_attendance(class_id, subject_id):
    err = _require_role("teacher", "admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    school = db.session.get(School, school_id)
    school_today = get_school_today(school)
    school_class = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first_or_404()
    subject = Subject.query.filter_by(id=subject_id, school_id=school_id).first_or_404()

    post_data = (request.get_json(silent=True) or {}) if request.method == "POST" else None
    if request.method == "POST":
        raw_date_str = post_data.get("date")
        if raw_date_str is None or str(raw_date_str).strip() == "":
            date_obj = school_today
        else:
            try:
                date_obj = datetime.datetime.strptime(str(raw_date_str).strip(), "%Y-%m-%d").date()
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid date format.", "code": "INVALID_ATTENDANCE_DATE"}), 400
    else:
        date_str = request.args.get("date") or school_today.isoformat()
        try:
            date_obj = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            date_obj = school_today

    teacher_rec = None
    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec:
            return jsonify({"error": "No teacher profile found."}), 403

        assigned_cids, _, class_subj_map = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
        is_subject_assigned = bool(class_id in assigned_cids and subject_id in class_subj_map.get(class_id, []))
        is_substitute = bool(
            SubstituteAllocation.query.filter(
                SubstituteAllocation.school_id == school_id,
                SubstituteAllocation.class_id == class_id,
                SubstituteAllocation.substitute_teacher_id == teacher_rec.id,
                SubstituteAllocation.is_active.is_(True),
                SubstituteAllocation.start_date <= date_obj,
                SubstituteAllocation.end_date >= date_obj,
            ).first()
        )
        if not is_subject_assigned and not is_substitute:
            return jsonify({"error": "You are not assigned to teach this subject for this class."}), 403

        if request.method == "POST":
            allowed, err_code, err_msg, err_status, effective_today = validate_teacher_attendance_date(
                date_obj, school=school
            )
            if not allowed:
                return jsonify({
                    "error": err_msg,
                    "code": err_code,
                    "school_today": effective_today.isoformat(),
                }), err_status

    students = Student.query.filter_by(school_id=school_id, class_id=class_id, status="active").order_by(Student.first_name.asc()).all()

    if request.method == "GET":
        records = SubjectAttendance.query.filter_by(
            school_id=school_id, class_id=class_id, subject_id=subject_id, date=date_obj
        ).all()
        rec_map = {r.student_id: r.status for r in records}
        remarks_map = {r.student_id: r.remarks for r in records}
        can_mark_date = bool(current_user.role != "teacher" or date_obj == school_today)

        return jsonify({
            "class_id": school_class.id,
            "class_name": school_class.name,
            "subject_id": subject.id,
            "subject_name": subject.name,
            "date": date_obj.isoformat(),
            "school_today": school_today.isoformat(),
            "can_mark_date": can_mark_date,
            "already_recorded": len(records) > 0,
            "students": [
                {
                    "id": s.id,
                    "admission_no": s.admission_no,
                    "first_name": s.first_name,
                    "last_name": s.last_name,
                    "status": rec_map.get(s.id, "Present"),
                    "remarks": remarks_map.get(s.id, ""),
                }
                for s in students
            ],
        })

    data = post_data or {}
    raw_records = data.get("records") or {}
    remarks_dict = data.get("remarks") or {}
    period_val = data.get("period")

    now_utc = utc_now()
    for s in students:
        st = raw_records.get(str(s.id)) or raw_records.get(s.id) or "Present"
        if st not in ("Present", "Absent", "Late", "Excused", "Sick"):
            st = "Present"
        rem = remarks_dict.get(str(s.id)) or remarks_dict.get(s.id)

        rec = SubjectAttendance.query.filter_by(
            school_id=school_id, class_id=class_id, subject_id=subject_id, student_id=s.id, date=date_obj
        ).first()

        if rec:
            rec.status = st
            rec.remarks = rem
            rec.period = period_val
            rec.recorded_by_id = current_user.id
        else:
            db.session.add(
                SubjectAttendance(
                    school_id=school_id,
                    class_id=class_id,
                    subject_id=subject_id,
                    student_id=s.id,
                    date=date_obj,
                    period=period_val,
                    status=st,
                    remarks=rem,
                    recorded_by_id=current_user.id,
                )
            )

    db.session.commit()
    return jsonify({"message": "Subject attendance saved successfully."}), 200


@api.route("/admin/class-teachers", methods=["GET", "POST"])
@login_required
def api_admin_class_teachers():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    if request.method == "GET":
        classes = SchoolClass.query.filter_by(school_id=school_id, is_active=True).order_by(SchoolClass.name.asc()).all()
        teachers = Teacher.query.filter_by(school_id=school_id).order_by(Teacher.first_name.asc()).all()
        teacher_map = {t.id: f"{t.first_name} {t.last_name}" for t in teachers}
        staff_no_map = {t.id: t.staff_no for t in teachers}

        active_allocs = ClassTeacherAllocation.query.filter_by(school_id=school_id, status="active").all()
        allocated_teacher_ids = {a.teacher_id for a in active_allocs}
        allocated_class_ids = {a.class_id for a in active_allocs}

        # Sync existing SchoolClass.class_teacher_id into active allocations if missing
        synced = False
        for c in classes:
            if c.class_teacher_id and c.id not in allocated_class_ids:
                alloc = ClassTeacherAllocation(
                    school_id=school_id,
                    class_id=c.id,
                    teacher_id=c.class_teacher_id,
                    academic_year="2025/2026",
                    assignment_date=datetime.date.today(),
                    status="active",
                    created_by_id=current_user.id,
                )
                db.session.add(alloc)
                allocated_teacher_ids.add(c.class_teacher_id)
                allocated_class_ids.add(c.id)
                synced = True
        if synced:
            db.session.commit()

        active_allocs = ClassTeacherAllocation.query.filter_by(school_id=school_id, status="active").order_by(ClassTeacherAllocation.assignment_date.desc()).all()
        class_map = {c.id: c.name for c in classes}
        history_allocs = ClassTeacherAllocation.query.filter_by(school_id=school_id).order_by(ClassTeacherAllocation.created_at.desc()).limit(50).all()

        unallocated_classes = [
            {"id": c.id, "name": c.name}
            for c in classes if c.id not in allocated_class_ids
        ]
        unallocated_teachers = [
            {"id": t.id, "name": f"{t.first_name} {t.last_name}", "staff_no": t.staff_no, "specialization": t.subject_specialization}
            for t in teachers if t.is_active and t.id not in allocated_teacher_ids
        ]

        return jsonify({
            "allocations": [
                {
                    "id": a.id,
                    "academic_year": a.academic_year,
                    "class_id": a.class_id,
                    "class_name": class_map.get(a.class_id, "—"),
                    "teacher_id": a.teacher_id,
                    "teacher_name": teacher_map.get(a.teacher_id, "—"),
                    "staff_no": staff_no_map.get(a.teacher_id, "—"),
                    "assignment_date": a.assignment_date.isoformat() if a.assignment_date else None,
                    "ended_date": a.ended_date.isoformat() if a.ended_date else None,
                    "status": a.status,
                    "previous_teacher_id": a.previous_teacher_id,
                    "previous_teacher_name": teacher_map.get(a.previous_teacher_id) if a.previous_teacher_id else None,
                    "is_override": a.is_override,
                    "override_reason": a.override_reason,
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                }
                for a in active_allocs
            ],
            "unallocated_classes": unallocated_classes,
            "unallocated_teachers": unallocated_teachers,
            "classes": [{"id": c.id, "name": c.name} for c in classes],
            "teachers": [
                {"id": t.id, "name": f"{t.first_name} {t.last_name}", "staff_no": t.staff_no, "is_active": bool(t.is_active)}
                for t in teachers if t.is_active
            ],
            "history": [
                {
                    "id": h.id,
                    "academic_year": h.academic_year,
                    "class_name": class_map.get(h.class_id, "—"),
                    "teacher_name": teacher_map.get(h.teacher_id, "—"),
                    "previous_teacher_name": teacher_map.get(h.previous_teacher_id) if h.previous_teacher_id else None,
                    "status": h.status,
                    "assignment_date": h.assignment_date.isoformat() if h.assignment_date else None,
                    "ended_date": h.ended_date.isoformat() if h.ended_date else None,
                    "is_override": h.is_override,
                    "override_reason": h.override_reason,
                }
                for h in history_allocs
            ],
        })

    data = request.get_json(silent=True) or request.form
    try:
        class_id = int(data.get("class_id"))
        teacher_id = int(data.get("teacher_id"))
    except (ValueError, TypeError):
        return jsonify({"error": "Class ID and Teacher ID are required."}), 400

    school_class = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first_or_404()
    academic_year = (data.get("academic_year") or school_class.academic_year or "2025/2026").strip()
    is_override = bool(data.get("is_override", False))
    override_reason = (data.get("override_reason") or "").strip()

    try:
        result = assign_class_teacher(
            school_id=school_id,
            school_class=school_class,
            teacher_id=teacher_id,
            assigned_by_user_id=current_user.id,
            academic_year=academic_year,
            is_override=is_override,
            override_reason=override_reason,
            reject_same_teacher=True,
        )
    except ClassTeacherAssignmentError as cte:
        db.session.rollback()
        return cte.to_response()

    db.session.commit()
    action_label = "reassigned" if result["action"] == "reassigned" else "assigned"
    return jsonify({"message": f"Class Teacher successfully {action_label} to {school_class.name}."}), 201


@api.route("/admin/class-teachers/<int:allocation_id>", methods=["DELETE"])
@login_required
def api_admin_class_teacher_revoke(allocation_id):
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    alloc = ClassTeacherAllocation.query.filter_by(id=allocation_id, school_id=school_id).first_or_404()
    alloc.status = "revoked"
    alloc.ended_date = datetime.date.today()

    school_class = SchoolClass.query.filter_by(id=alloc.class_id, school_id=school_id).first()
    if school_class and school_class.class_teacher_id == alloc.teacher_id:
        school_class.class_teacher_id = None

    record_activity(
        "class_teacher_allocation",
        "revoked",
        f"Class Teacher allocation revoked for class {alloc.class_id}",
        school_id=school_id,
        metadata={"class_id": alloc.class_id, "teacher_id": alloc.teacher_id},
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": "Class Teacher allocation revoked successfully."}), 200


@api.route("/admin/substitutes", methods=["GET", "POST"])
@login_required
def api_admin_substitutes():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    if request.method == "GET":
        subs = SubstituteAllocation.query.filter_by(school_id=school_id).order_by(SubstituteAllocation.start_date.desc()).all()
        teachers = Teacher.query.filter_by(school_id=school_id).all()
        teacher_map = {t.id: f"{t.first_name} {t.last_name}" for t in teachers}
        classes = SchoolClass.query.filter_by(school_id=school_id).all()
        class_map = {c.id: c.name for c in classes}

        return jsonify({
            "substitutes": [
                {
                    "id": s.id,
                    "class_id": s.class_id,
                    "class_name": class_map.get(s.class_id, "—"),
                    "original_teacher_id": s.original_teacher_id,
                    "original_teacher_name": teacher_map.get(s.original_teacher_id, "—") if s.original_teacher_id else "None",
                    "substitute_teacher_id": s.substitute_teacher_id,
                    "substitute_teacher_name": teacher_map.get(s.substitute_teacher_id, "—"),
                    "start_date": s.start_date.isoformat(),
                    "end_date": s.end_date.isoformat(),
                    "reason": s.reason,
                    "is_active": s.is_active,
                }
                for s in subs
            ]
        })

    data = request.get_json(silent=True) or request.form
    try:
        class_id = int(data.get("class_id"))
        sub_teacher_id = int(data.get("substitute_teacher_id"))
        start_date = datetime.datetime.strptime(data.get("start_date"), "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(data.get("end_date"), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return jsonify({"error": "Class ID, substitute teacher ID, start date and end date are required."}), 400

    if start_date > end_date:
        return jsonify({"error": "Start date must be before or equal to end date."}), 400

    school_class = SchoolClass.query.filter_by(id=class_id, school_id=school_id).first_or_404()
    sub_teacher = Teacher.query.filter_by(id=sub_teacher_id, school_id=school_id).first_or_404()
    reason = (data.get("reason") or "Teacher temporary leave").strip()

    sub = SubstituteAllocation(
        school_id=school_id,
        class_id=class_id,
        original_teacher_id=school_class.class_teacher_id,
        substitute_teacher_id=sub_teacher_id,
        start_date=start_date,
        end_date=end_date,
        reason=reason,
        authorized_by_id=current_user.id,
        is_active=True,
    )
    db.session.add(sub)
    db.session.commit()
    return jsonify({"message": f"Substitute teacher assigned for {school_class.name}."}), 201


@api.route("/admin/substitutes/<int:sub_id>", methods=["DELETE"])
@login_required
def api_admin_substitute_deactivate(sub_id):
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    sub = SubstituteAllocation.query.filter_by(id=sub_id, school_id=school_id).first_or_404()
    sub.is_active = False
    db.session.commit()
    return jsonify({"message": "Substitute allocation deactivated."}), 200


# -----------------------------------------------------------------------------
# SMS & PARENT COMMUNICATION
# -----------------------------------------------------------------------------

@api.route("/admin/sms/settings", methods=["GET", "PUT"])
@login_required
def api_admin_sms_settings():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    settings = SMSSettings.query.filter_by(school_id=school_id).first()
    if not settings:
        settings = SMSSettings(school_id=school_id)
        db.session.add(settings)
        db.session.commit()

    if request.method == "GET":
        client = get_sms_client()
        return jsonify({
            "sms_enabled": settings.sms_enabled,
            "sender_id": settings.sender_id or client.default_sender_id,
            "fee_reminders_enabled": settings.fee_reminders_enabled,
            "fee_reminder_intervals": settings.fee_reminder_intervals or [7, 0, -7],
            "fee_reminder_template": settings.fee_reminder_template,
            "absenteeism_alerts_enabled": settings.absenteeism_alerts_enabled,
            "absenteeism_consecutive_days": settings.absenteeism_consecutive_days or 2,
            "absenteeism_cumulative_days": settings.absenteeism_cumulative_days or 5,
            "absenteeism_template": settings.absenteeism_template,
            "enable_subject_attendance": settings.enable_subject_attendance,
            "attendance_correction_window_hours": settings.attendance_correction_window_hours or 24,
            "provider": client.display_name,
            "provider_key": client.provider_key,
            "supports_dlr": False,
            "is_dry_run": client.dry_run,
            "global_enabled": client.is_enabled,
            "api_key_configured": bool(client.api_key),
            "live_sending_active": bool(client.is_enabled and settings.sms_enabled and not client.dry_run and client.api_key),
            "currency": "Credits",
            "zmw_per_credit": client.zmw_per_credit,
            "max_message_length": SPINDLE_MAX_CHARS,
        })

    data = request.get_json(silent=True) or request.form
    if "sms_enabled" in data:
        settings.sms_enabled = bool(data["sms_enabled"])
    if "sender_id" in data:
        raw_sid = (data["sender_id"] or "").strip()
        if raw_sid:
            sid_ok, sid_or_err = validate_sender_id(raw_sid)
            if not sid_ok:
                return jsonify({"error": sid_or_err, "code": "INVALID_SENDER_ID"}), 400
            settings.sender_id = sid_or_err
        else:
            settings.sender_id = None
    if "fee_reminders_enabled" in data:
        settings.fee_reminders_enabled = bool(data["fee_reminders_enabled"])
    if "fee_reminder_intervals" in data:
        settings.fee_reminder_intervals = data["fee_reminder_intervals"]
    if "fee_reminder_template" in data:
        settings.fee_reminder_template = data["fee_reminder_template"]
    if "absenteeism_alerts_enabled" in data:
        settings.absenteeism_alerts_enabled = bool(data["absenteeism_alerts_enabled"])
    if "absenteeism_consecutive_days" in data:
        settings.absenteeism_consecutive_days = int(data["absenteeism_consecutive_days"])
    if "absenteeism_cumulative_days" in data:
        settings.absenteeism_cumulative_days = int(data["absenteeism_cumulative_days"])
    if "absenteeism_template" in data:
        settings.absenteeism_template = data["absenteeism_template"]
    if "enable_subject_attendance" in data:
        settings.enable_subject_attendance = bool(data["enable_subject_attendance"])
    if "attendance_correction_window_hours" in data:
        settings.attendance_correction_window_hours = int(data["attendance_correction_window_hours"])

    settings.provider = "spindle"
    settings.updated_at = utc_now()
    db.session.commit()
    return jsonify({"message": "SMS settings saved successfully."}), 200


def _serialize_monthly_sms_summary(summary: dict | None) -> dict | None:
    if not summary:
        return None
    return {
        "period_key": summary["period_key"],
        "plan": summary["plan"],
        "subscription_active": bool(summary["subscription_active"]),
        "allowance_credits": float(summary["allowance_credits"]),
        "bonus_credits": float(summary["bonus_credits"]),
        "reserved_credits": float(summary["reserved_credits"]),
        "consumed_credits": float(summary["consumed_credits"]),
        "released_credits": float(summary["released_credits"]),
        "available_credits": float(summary["available_credits"]),
    }


@api.route("/admin/sms/balance", methods=["GET"])
@login_required
def api_admin_sms_balance():
    from services.sms_service import get_school_monthly_sms_summary

    err = _require_role("admin", "superadmin")
    if err:
        return err

    if current_user.is_superadmin:
        active_school = getattr(g, "school", None)
        school_id = int(active_school.id) if (active_school and getattr(active_school, "is_active", False)) else None
    else:
        school_id = int(current_user.school_id) if current_user.school_id else None

    force = request.args.get("refresh", "").lower() in ("true", "1")
    bal_data = dict(get_sms_balance(force_refresh=force))
    acct_data = get_sms_account_info(force_refresh=force)
    bal_data["low_balance"] = bool(acct_data.get("low_balance", False))
    bal_data["sender_ids"] = acct_data.get("sender_ids", [])
    bal_data["approved_sender_ids"] = acct_data.get("approved_sender_ids", [])
    bal_data["shared_sender"] = acct_data.get("shared_sender")
    bal_data["monthly_sms_usage"] = (
        _serialize_monthly_sms_summary(get_school_monthly_sms_summary(school_id))
        if school_id is not None
        else None
    )
    return jsonify(bal_data), 200


@api.route("/admin/sms/send-test", methods=["POST"])
@login_required
@limiter.limit("10 per minute")
def api_admin_sms_send_test():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form
    phone = (data.get("phone_number") or "").strip()
    msg = (data.get("message") or "This is a test notification from SchoolStacks Spindle SMS integration.").strip()

    if not phone:
        return jsonify({"error": "Phone number is required."}), 400

    settings = SMSSettings.query.filter_by(school_id=school_id).first()
    sender_id = (settings.sender_id if settings and settings.sender_id else None)

    result = send_school_sms(
        school_id=school_id,
        recipient_phone=phone,
        message_text=msg,
        message_type="test",
        recipient_type="staff",
        sender_id=sender_id,
    )
    return jsonify({
        "success": result.get("success", False),
        "status": result.get("status"),
        "error": result.get("error"),
        "provider": result.provider,
        "provider_message_id": result.get("provider_message_id"),
        "cost": result.get("cost"),
        "credits_used": result.get("cost"),
        "dry_run": result.get("dry_run", False),
    }), 200 if result.get("success") else 400


@api.route("/admin/sms/history", methods=["GET"])
@login_required
def api_admin_sms_history():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    msg_type = request.args.get("message_type")
    status_filter = request.args.get("status")

    query = SMSMessage.query.filter_by(school_id=school_id)
    if msg_type:
        query = query.filter_by(message_type=msg_type)
    if status_filter:
        query = query.filter_by(status=status_filter)

    all_msgs = query.order_by(SMSMessage.created_at.desc()).limit(100).all()

    all_school_msgs = SMSMessage.query.filter_by(school_id=school_id).all()
    total_sent = len(all_school_msgs)
    accepted = sum(1 for m in all_school_msgs if m.status == "sent")
    held_for_review = sum(1 for m in all_school_msgs if m.status == "held_for_review")
    blocked = sum(1 for m in all_school_msgs if m.status == "blocked")
    delivered = sum(1 for m in all_school_msgs if m.status == "delivered")
    failed = sum(1 for m in all_school_msgs if m.status in ("failed", "undelivered", "expired", "rejected"))
    pending = sum(1 for m in all_school_msgs if m.status in ("pending", "queued"))
    total_cost = sum(m.cost or 0.0 for m in all_school_msgs)
    client = get_sms_client()

    return jsonify({
        "metrics": {
            "total_sent": total_sent,
            "accepted": accepted,
            "sent": accepted,
            "held_for_review": held_for_review,
            "blocked": blocked,
            "delivered": delivered,
            "failed": failed,
            "pending": pending,
            "total_cost": round(total_cost, 4),
            "total_credits": round(total_cost, 4),
            "currency": "Credits",
            "supports_dlr": False,
            "provider": client.display_name,
            "is_dry_run": client.dry_run,
        },
        "messages": [
            {
                "id": m.id,
                "provider": m.provider or "spindle",
                "recipient_phone": m.recipient_phone,
                "recipient_name": m.recipient_name,
                "recipient_type": "parent" if (m.student_id or m.category in ("fee_reminder", "absenteeism")) else "staff",
                "message_type": m.message_type,
                "message_body": m.message_body,
                "status": m.status,
                "cost": m.cost,
                "currency": "Credits" if (m.provider or "spindle") == "spindle" else "Legacy",
                "error_message": m.error_message,
                "retry_count": m.retry_count or 0,
                "provider_message_id": m.provider_message_id,
                "created_at": m.created_at.isoformat() if m.created_at else None,
                "sent_at": m.sent_at.isoformat() if m.sent_at else None,
                "delivered_at": m.delivered_at.isoformat() if m.delivered_at else None,
            }
            for m in all_msgs
        ],
    })


def _get_due_fee_reminders(school_id, filter_due_only=False):
    school = db.session.get(School, school_id)
    school_name = school.name if school else "SchoolStacks"
    settings = SMSSettings.query.filter_by(school_id=school_id).first()
    template = settings.fee_reminder_template if (settings and settings.fee_reminder_template) else (
        "Dear Parent/Guardian, this is a reminder from {school_name} that the outstanding fee balance for {student_name} is ZMW {balance:.2f}. Due date: {due_date}. Please pay promptly."
    )

    today = datetime.date.today()
    terms = Term.query.filter_by(school_id=school_id, is_active=True).all()
    if not terms:
        terms = Term.query.filter_by(school_id=school_id).order_by(Term.start_date.desc()).limit(1).all()

    students = Student.query.filter_by(school_id=school_id, status="active").all()
    class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}

    reminders = []
    cooldown_cutoff = utc_now() - datetime.timedelta(days=3)

    for stu in students:
        if not stu.class_id:
            continue

        parent = None
        if stu.parent_id:
            parent = db.session.get(Parent, stu.parent_id)
        if not parent:
            psl = ParentStudent.query.filter_by(school_id=school_id, student_id=stu.id).first()
            if psl:
                parent = db.session.get(Parent, psl.parent_id)

        phone = parent.phone if parent else None
        if not phone:
            continue

        norm_phone = normalize_phone_number(phone)
        if not norm_phone.is_valid:
            continue

        configured_intervals = (settings.fee_reminder_intervals if settings else None) or [7, 0, -7]
        allowed_diffs = set()
        for iv in configured_intervals:
            try:
                allowed_diffs.add(-int(iv))
            except (ValueError, TypeError):
                continue
        if not allowed_diffs:
            allowed_diffs = {-7, 0, 7}

        for t in terms:
            fee_summary = get_student_term_fee_summary(stu.id, t.id, school_id=school_id)
            if not fee_summary["categories"]:
                continue

            balance = fee_summary["balance"]
            if balance <= 0:
                continue  # Paid or zero balance strictly excluded

            due_date = t.start_date or today
            days_diff = (today - due_date).days

            # Determine stage
            if days_diff < 0:
                stage = "Upcoming Reminder"
            elif days_diff == 0:
                stage = "Due Date Reminder"
            else:
                stage = "Overdue Notice"

            if filter_due_only:
                if days_diff not in allowed_diffs:
                    continue

            # Check cooldown (matches both +260... legacy and 260... Spindle formats)
            phone_variants = phone_lookup_variants(str(norm_phone))
            recent = SMSMessage.query.filter(
                SMSMessage.school_id == school_id,
                SMSMessage.recipient_phone.in_(phone_variants),
                SMSMessage.message_type == "fee_reminder",
                SMSMessage.created_at >= cooldown_cutoff,
            ).first()

            if recent:
                continue

            default_fee_tpl = (
                "Dear Parent/Guardian, this is a reminder from {school_name} that the outstanding fee balance "
                "for {student_name} is ZMW {balance:.2f}. Due date: {due_date}. Please pay promptly."
            )
            msg_text = render_sms_template(
                template,
                {
                    "school_name": school_name,
                    "student_name": f"{stu.first_name} {stu.last_name}",
                    "balance": balance,
                    "due_date": due_date.isoformat(),
                },
                default_template=default_fee_tpl,
            )

            reminders.append({
                "student_id": stu.id,
                "student_name": f"{stu.first_name} {stu.last_name}",
                "class_name": class_map.get(stu.class_id, "—"),
                "parent_id": parent.id if parent else None,
                "parent_name": f"{parent.first_name} {parent.last_name}" if parent else "Parent",
                "phone": norm_phone,
                "total_fee": fee_summary["total_fees"],
                "balance": balance,
                "due_date": due_date.isoformat(),
                "stage": stage,
                "message": msg_text,
            })

    return reminders


@api.route("/admin/sms/fee-reminders/preview", methods=["GET"])
@login_required
@plan_feature_required("growth")
def api_admin_fee_reminders_preview():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    reminders = _get_due_fee_reminders(school_id, filter_due_only=False)
    return jsonify({
        "count": len(reminders),
        "due_reminders_count": len(reminders),
        "total_outstanding": sum(r["balance"] for r in reminders),
        "reminders": reminders,
    })


@api.route("/admin/sms/fee-reminders/run", methods=["POST"])
@login_required
@plan_feature_required("growth")
def api_admin_fee_reminders_run():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    settings = SMSSettings.query.filter_by(school_id=school_id).first()
    sender_id = (settings.sender_id if settings and settings.sender_id else None)

    reminders = _get_due_fee_reminders(school_id, filter_due_only=False)
    sent_count = 0
    failed_count = 0

    for r in reminders:
        res = send_school_sms(
            school_id=school_id,
            recipient_phone=r["phone"],
            message_text=r["message"],
            message_type="fee_reminder",
            recipient_name=r["parent_name"],
            recipient_type="parent",
            sender_id=sender_id,
            pace=True,
        )
        if res.get("success"):
            sent_count += 1
        else:
            failed_count += 1
            if "HTTP 429" in (res.error_message or "") or "rate limit" in (res.error_message or "").lower():
                break

    return jsonify({
        "message": f"Fee reminders executed: {sent_count} sent, {failed_count} failed/skipped.",
        "sent_count": sent_count,
        "failed_count": failed_count,
    })


def _analyze_absenteeism(school_id):
    settings = SMSSettings.query.filter_by(school_id=school_id).first()
    school = db.session.get(School, school_id)
    school_name = school.name if school else "SchoolStacks"

    window_days = max(1, int(getattr(settings, "absenteeism_window_days", None) or 30))
    consec_threshold = max(1, int(getattr(settings, "absenteeism_consecutive_days", None) or 2))
    urgent_threshold = max(
        consec_threshold,
        int(getattr(settings, "absenteeism_urgent_threshold", None) or max(3, consec_threshold + 1)),
    )
    cumulative_threshold = max(1, int(getattr(settings, "absenteeism_cumulative_days", None) or 5))

    today = get_school_today(school)
    window_start = today - datetime.timedelta(days=window_days)

    template = settings.absenteeism_template if (settings and settings.absenteeism_template) else (
        "Dear Parent/Guardian, {student_name} has {days} unexplained absences from {school_name}. Please contact the school."
    )

    students = Student.query.filter_by(school_id=school_id, status="active").all()
    class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}
    results = []

    for stu in students:
        records = (
            Attendance.query.filter(
                Attendance.school_id == school_id,
                Attendance.student_id == stu.id,
                Attendance.date >= window_start,
                Attendance.date <= today,
            )
            .order_by(Attendance.date.desc())
            .all()
        )

        cumulative_absent = sum(1 for r in records if r.status == "Absent")

        consecutive_absent = 0
        for r in records:
            if r.date.weekday() >= 5:  # skip weekend records if any
                continue
            if r.status == "Absent":
                consecutive_absent += 1
            elif r.status in ("Present", "Late", "Excused", "Sick"):
                break

        if consecutive_absent < consec_threshold and cumulative_absent < cumulative_threshold:
            continue

        parent = None
        if stu.parent_id:
            parent = db.session.get(Parent, stu.parent_id)
        if not parent:
            psl = ParentStudent.query.filter_by(school_id=school_id, student_id=stu.id).first()
            if psl:
                parent = db.session.get(Parent, psl.parent_id)

        phone = parent.phone if parent else None
        norm_phone = None
        if phone:
            parsed_phone = normalize_phone_number(phone)
            if parsed_phone.is_valid:
                norm_phone = str(parsed_phone)

        level = "Notice"
        if consecutive_absent >= urgent_threshold:
            level = "Urgent Follow-up"
        elif cumulative_absent >= cumulative_threshold:
            level = "Admin Intervention"

        default_abs_tpl = (
            "Dear Parent/Guardian, {student_name} has {days} unexplained absences from {school_name}. "
            "Please contact the school."
        )
        msg_text = render_sms_template(
            template,
            {
                "school_name": school_name,
                "student_name": f"{stu.first_name} {stu.last_name}",
                "days": f"{consecutive_absent} consecutive" if consecutive_absent >= consec_threshold else f"{cumulative_absent} cumulative",
            },
            default_template=default_abs_tpl,
        )

        results.append({
            "student_id": stu.id,
            "student_name": f"{stu.first_name} {stu.last_name}",
            "class_id": stu.class_id,
            "class_name": class_map.get(stu.class_id, "—"),
            "parent_id": parent.id if parent else None,
            "parent_name": f"{parent.first_name} {parent.last_name}" if parent else "Parent",
            "phone": norm_phone,
            "consecutive_absences": consecutive_absent,
            "cumulative_absences": cumulative_absent,
            "level": level,
            "flagged_for_intervention": cumulative_absent >= cumulative_threshold,
            "message": msg_text,
        })

    return results


@api.route("/admin/sms/absenteeism/preview", methods=["GET"])
@login_required
@plan_feature_required("growth")
def api_admin_absenteeism_preview():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    data = _analyze_absenteeism(school_id)
    return jsonify({"count": len(data), "alerts": data})


@api.route("/admin/sms/absenteeism/run", methods=["POST"])
@login_required
@plan_feature_required("growth")
def api_admin_absenteeism_run():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()
    settings = SMSSettings.query.filter_by(school_id=school_id).first()
    sender_id = (settings.sender_id if settings and settings.sender_id else None)

    data = _analyze_absenteeism(school_id)
    sent_count = 0
    flagged_count = 0
    seven_days_ago = utc_now() - datetime.timedelta(days=7)

    for item in data:
        if item.get("flagged_for_intervention"):
            existing_int = AbsenteeismIntervention.query.filter_by(
                school_id=school_id, student_id=item["student_id"], status="flagged"
            ).first()
            if not existing_int:
                interv = AbsenteeismIntervention(
                    school_id=school_id,
                    student_id=item["student_id"],
                    class_id=item.get("class_id"),
                    trigger_type="cumulative_5",
                    consecutive_absences=item["consecutive_absences"],
                    cumulative_absences=item["cumulative_absences"],
                    status="flagged",
                    flagged_date=datetime.date.today(),
                )
                db.session.add(interv)
                flagged_count += 1

        if item.get("phone"):
            abs_phone_variants = phone_lookup_variants(item["phone"])
            recent = SMSMessage.query.filter(
                SMSMessage.school_id == school_id,
                SMSMessage.recipient_phone.in_(abs_phone_variants),
                SMSMessage.message_type == "absenteeism",
                SMSMessage.created_at >= seven_days_ago,
            ).first()
            if not recent:
                res = send_school_sms(
                    school_id=school_id,
                    recipient_phone=item["phone"],
                    message_text=item["message"],
                    message_type="absenteeism",
                    recipient_name=item["parent_name"],
                    recipient_type="parent",
                    sender_id=sender_id,
                    pace=True,
                )
                if res.get("success"):
                    sent_count += 1
                elif "HTTP 429" in (res.error_message or "") or "rate limit" in (res.error_message or "").lower():
                    break

    db.session.commit()
    return jsonify({
        "message": f"Absenteeism sweep complete: {sent_count} SMS alerts dispatched, {flagged_count} new intervention cases flagged.",
        "sent_count": sent_count,
        "flagged_count": flagged_count,
    })


@api.route("/admin/calls", methods=["GET", "POST"])
@login_required
def api_admin_calls():
    err = _require_role("admin", "superadmin")
    if err:
        return err
    school_id = get_current_school_id()

    if request.method == "GET":
        student_id = request.args.get("student_id", type=int)
        query = ParentCommunicationLog.query.filter_by(school_id=school_id)
        if student_id:
            query = query.filter_by(student_id=student_id)

        logs = query.order_by(ParentCommunicationLog.created_at.desc()).limit(100).all()
        students_map = {s.id: f"{s.first_name} {s.last_name}" for s in Student.query.filter_by(school_id=school_id).all()}
        parents_map = {p.id: f"{p.first_name} {p.last_name}" for p in Parent.query.filter_by(school_id=school_id).all()}

        return jsonify({
            "calls": [
                {
                    "id": c.id,
                    "student_id": c.student_id,
                    "student_name": students_map.get(c.student_id, "—"),
                    "parent_id": c.parent_id,
                    "parent_name": parents_map.get(c.parent_id, "Parent"),
                    "phone_called": c.phone_called,
                    "channel": c.channel,
                    "reason": c.reason,
                    "status": c.status,
                    "remarks": c.remarks,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                }
                for c in logs
            ]
        })

    data = request.get_json(silent=True) or request.form
    try:
        student_id = int(data.get("student_id"))
    except (ValueError, TypeError):
        return jsonify({"error": "Student ID is required."}), 400

    phone_called = (data.get("phone_called") or "").strip()
    outcome = (data.get("outcome") or data.get("status") or "Answered").strip()
    reason = (data.get("reason") or "Follow-up").strip()
    remarks = (data.get("remarks") or "").strip()
    parent_id = data.get("parent_id")

    log_entry = ParentCommunicationLog(
        school_id=school_id,
        student_id=student_id,
        parent_id=parent_id if parent_id else None,
        staff_id=current_user.id,
        channel="call",
        direction="outbound",
        phone_called=phone_called,
        reason=reason,
        status=outcome,
        remarks=remarks,
    )
    db.session.add(log_entry)
    db.session.commit()

    return jsonify({"message": "Call logged successfully.", "id": log_entry.id}), 201


def _verify_cron_request():
    """
    Fail-closed authentication for scheduled cron endpoints.
    - Rejects with 503 when CRON_SECRET is missing or empty/whitespace.
    - Requires a strict `Authorization: Bearer <secret>` header (no query params).
    - Compares secrets in constant time using `hmac.compare_digest`.
    - Never logs or exposes secret values.
    """
    raw_cfg = current_app.config.get("CRON_SECRET")
    expected_secret = (str(raw_cfg) if raw_cfg is not None else "").strip()
    if not expected_secret:
        expected_secret = os.getenv("CRON_SECRET", "").strip()

    if not expected_secret:
        current_app.logger.warning("Rejected cron request: CRON_SECRET is not configured.")
        return jsonify({"error": "Cron authentication is not configured."}), 503

    auth_header = (request.headers.get("Authorization") or "").strip()
    parts = auth_header.split(" ", 1)
    if len(parts) != 2 or parts[0] != "Bearer":
        return jsonify({"error": "Unauthorized"}), 401

    provided_token = parts[1].strip()
    if not provided_token or " " in provided_token:
        return jsonify({"error": "Unauthorized"}), 401

    if not hmac.compare_digest(
        provided_token.encode("utf-8"),
        expected_secret.encode("utf-8"),
    ):
        return jsonify({"error": "Unauthorized"}), 401

    return None


def _extract_cron_sms_outcome(res) -> tuple[str, str]:
    """
    Safely classify an SMS dispatch result from either a dict or SMSMessage (ACT-S1 / ACT-S1-F2).
    Returns `(outcome, error_text)` where `outcome` is one of:
      - "delivered"       : explicitly confirmed delivered
      - "accepted"        : accepted/sent/queued/dry_run by provider (not proof of handset delivery)
      - "held_for_review" : Spindle HTTP 202 accepted and held for review (counted separately)
      - "uncertain"       : uncertain provider outcome (timeout/network ambiguity)
      - "failed"          : rejected, blocked, disabled, or None
    """
    if res is None:
        return "failed", ""

    if isinstance(res, dict) or hasattr(res, "get"):
        status_val = str(res.get("status") or "").strip().lower()
        err = str(res.get("error") or res.get("error_message") or getattr(res, "error_message", None) or "")
        if status_val == "held_for_review" or bool(res.get("held_for_review")):
            return "held_for_review", err
        if status_val == "uncertain" or bool(res.get("uncertain")):
            return "uncertain", err
        if status_val == "delivered":
            return "delivered", err
        if status_val in ("sent", "accepted", "queued", "dry_run") or bool(res.get("success")):
            return "accepted", err
        return "failed", err

    status_val = str(getattr(res, "status", "") or "").strip().lower()
    err = str(getattr(res, "error_message", None) or "")
    if status_val == "held_for_review":
        return "held_for_review", err
    if status_val == "uncertain":
        return "uncertain", err
    if status_val == "delivered":
        return "delivered", err
    if status_val in ("sent", "accepted", "queued", "dry_run"):
        return "accepted", err
    return "failed", err


@api.route("/cron/daily-sms-tasks", methods=["GET", "POST"])
def api_cron_daily_sms_tasks():
    auth_err = _verify_cron_request()
    if auth_err:
        return auth_err

    schools = School.query.filter_by(is_active=True).all()
    results = []
    schools_succeeded = 0
    schools_failed = 0
    total_held_for_review = 0

    for s in schools:
        school_id = s.id
        school_name = s.name
        fee_reminders_sent = 0
        fee_reminders_held_for_review = 0
        absenteeism_sent = 0
        absenteeism_held_for_review = 0
        try:
            if not s.subscription_active():
                continue
            plan_key = (s.plan or "free").strip().lower()
            if plan_key not in ("growth", "enterprise"):
                continue
            settings = SMSSettings.query.filter_by(school_id=school_id).first()
            if not settings or not settings.sms_enabled:
                continue

            if settings.fee_reminders_enabled:
                reminders = _get_due_fee_reminders(school_id, filter_due_only=True)
                for r in reminders:
                    res = send_school_sms(
                        school_id=school_id,
                        recipient_phone=r["phone"],
                        message_text=r["message"],
                        message_type="fee_reminder",
                        recipient_name=r["parent_name"],
                        recipient_type="parent",
                        sender_id=settings.sender_id or None,
                        pace=True,
                    )
                    outcome, err_text = _extract_cron_sms_outcome(res)
                    if outcome in ("delivered", "accepted"):
                        fee_reminders_sent += 1
                    elif outcome == "held_for_review":
                        fee_reminders_held_for_review += 1
                        total_held_for_review += 1
                    elif "HTTP 429" in err_text or "rate limit" in err_text.lower():
                        break

            if settings.absenteeism_alerts_enabled:
                alerts = _analyze_absenteeism(school_id)
                seven_days_ago = utc_now() - datetime.timedelta(days=7)
                for a in alerts:
                    if a.get("phone"):
                        cron_abs_variants = phone_lookup_variants(a["phone"])
                        recent = SMSMessage.query.filter(
                            SMSMessage.school_id == school_id,
                            SMSMessage.recipient_phone.in_(cron_abs_variants),
                            SMSMessage.message_type == "absenteeism",
                            SMSMessage.created_at >= seven_days_ago,
                        ).first()
                        if not recent:
                            res = send_school_sms(
                                school_id=school_id,
                                recipient_phone=a["phone"],
                                message_text=a["message"],
                                message_type="absenteeism",
                                recipient_name=a["parent_name"],
                                recipient_type="parent",
                                sender_id=settings.sender_id or None,
                                pace=True,
                            )
                            outcome, err_text = _extract_cron_sms_outcome(res)
                            if outcome in ("delivered", "accepted"):
                                absenteeism_sent += 1
                            elif outcome == "held_for_review":
                                absenteeism_held_for_review += 1
                                total_held_for_review += 1
                            elif "HTTP 429" in err_text or "rate limit" in err_text.lower():
                                break

            schools_succeeded += 1
            results.append({
                "school_id": school_id,
                "school_name": school_name,
                "status": "completed",
                "fee_reminders_sent": fee_reminders_sent,
                "fee_reminders_held_for_review": fee_reminders_held_for_review,
                "absenteeism_sent": absenteeism_sent,
                "absenteeism_held_for_review": absenteeism_held_for_review,
            })
        except Exception as exc:
            db.session.rollback()
            schools_failed += 1
            current_app.logger.error(
                "Daily SMS cron failed for school_id=%s (%s)",
                school_id,
                exc.__class__.__name__,
            )
            results.append({
                "school_id": school_id,
                "school_name": school_name,
                "status": "failed",
                "fee_reminders_sent": fee_reminders_sent,
                "fee_reminders_held_for_review": fee_reminders_held_for_review,
                "absenteeism_sent": absenteeism_sent,
                "absenteeism_held_for_review": absenteeism_held_for_review,
            })

    overall_status = "completed_with_errors" if schools_failed > 0 else "completed"
    return jsonify({
        "status": overall_status,
        "schools_processed": len(results),
        "schools_succeeded": schools_succeeded,
        "schools_failed": schools_failed,
        "total_held_for_review": total_held_for_review,
        "summary": results,
    }), 200


@api.route("/cron/subscription-expiry-warnings", methods=["GET", "POST"])
def api_cron_subscription_expiry_warnings():
    """
    Protected daily cron endpoint for Stage 8B WP2 subscription expiry warnings
    (7-day paid & 3-day Free Trial warnings via in-app notification + email only).
    """
    auth_err = _verify_cron_request()
    if auth_err:
        return auth_err

    from services.subscription_warnings import process_subscription_expiry_warnings

    report = process_subscription_expiry_warnings()
    return jsonify(report), 200


# ══════════════════════════════════════════════════════════════════
#  UNIFIED PROFILE MANAGEMENT & PROFILE PICTURES
# ══════════════════════════════════════════════════════════════════

def _get_linked_role_record(user: User):
    """Return (role_type, record) for a teacher, student, or parent user within their school."""
    if not user or not user.school_id:
        return None, None
    if user.role == "teacher":
        return "teacher", Teacher.query.filter_by(school_id=user.school_id, user_id=user.id).first()
    if user.role == "student":
        return "student", _resolve_current_student(user.school_id, user_obj=user)
    if user.role == "parent":
        return "parent", Parent.query.filter_by(school_id=user.school_id, user_id=user.id).first()
    return None, None


@api.route("/profile", methods=["GET"])
@login_required
def api_get_profile():
    school_id = current_user.school_id
    profile = _serialize_user(current_user)
    role_details: dict = {}

    if current_user.role == "teacher" and school_id:
        t = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if t:
            cids, _, _ = get_teacher_assigned_classes_and_subjects(t.id, school_id)
            assigned_classes = [
                {"id": c.id, "name": c.name}
                for c in SchoolClass.query.filter(SchoolClass.school_id == school_id, SchoolClass.id.in_(cids)).all()
            ] if cids else []
            role_details = {
                "staff_no": t.staff_no,
                "subject_specialization": t.subject_specialization or "",
                "hire_date": t.hire_date.isoformat() if t.hire_date else "",
                "assigned_classes": assigned_classes,
            }
    elif current_user.role == "student" and school_id:
        stu = _resolve_current_student(school_id)
        if stu:
            cls = SchoolClass.query.filter_by(id=stu.class_id, school_id=school_id).first()
            role_details = {
                "admission_no": stu.admission_no,
                "class_id": stu.class_id,
                "class_name": cls.name if cls else "Unassigned",
                "status": stu.status or "active",
                "guardians": _serialize_student_guardians(stu, school_id),
            }
    elif current_user.role == "parent" and school_id:
        p = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if p:
            class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}
            links = ParentStudent.query.filter_by(school_id=school_id, parent_id=p.id).all()
            role_details = {
                "linked_students": [
                    {
                        "id": lk.student.id,
                        "full_name": lk.student.full_name,
                        "admission_no": lk.student.admission_no,
                        "class_name": class_map.get(lk.student.class_id, "—"),
                        "relationship_type": lk.relationship_type or "Parent / Guardian",
                        "avatar_url": _avatar_url_for(
                            "student",
                            lk.student.id,
                            _record_avatar_path(lk.student),
                        ),
                    }
                    for lk in links
                    if lk.student and lk.student.school_id == school_id
                ]
            }
    elif current_user.role == "admin" and school_id:
        sch = db.session.get(School, school_id)
        if sch:
            role_details = {
                "school_name": sch.name,
                "subdomain": sch.subdomain,
                "plan": sch.plan,
            }

    can_edit_profile = current_user.role in ("admin", "superadmin")
    return jsonify({
        "profile": profile,
        "role_details": role_details,
        "can_edit_profile": can_edit_profile,
    })


@api.route("/profile", methods=["PUT"])
@login_required
def api_update_profile():
    if current_user.role not in ("admin", "superadmin"):
        return jsonify({
            "error": "Profile editing is managed by your school administrator. Your profile is read-only.",
            "code": "PROFILE_READ_ONLY",
        }), 403
    data = request.get_json(silent=True) or request.form
    school_id = current_user.school_id
    role_type, rec = _get_linked_role_record(current_user)
    target_existing = rec if rec is not None else current_user

    max_g_len = 10 if current_user.role == "student" else 20
    try:
        personal = _extract_personal_fields(data, existing=target_existing, max_gender_len=max_g_len)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    # First & last name
    first_name = (
        (data.get("first_name") or "").strip()
        if "first_name" in data
        else (getattr(target_existing, "first_name", None) or current_user.first_name or "")
    )
    last_name = (
        (data.get("last_name") or "").strip()
        if "last_name" in data
        else (getattr(target_existing, "last_name", None) or current_user.last_name or "")
    )
    if current_user.role in ("teacher", "student", "parent") and (not first_name or not last_name):
        return jsonify({"error": "First name and last name are required."}), 400
    if len(first_name) > 50 or len(last_name) > 50:
        return jsonify({"error": "First name and last name must be 50 characters or fewer."}), 400

    # Email validation
    if "email" in data:
        raw_email = (data.get("email") or "").strip().lower()
        email = raw_email or None
        if email and "@" not in email:
            return jsonify({"error": "Please enter a valid email address."}), 400
    else:
        email = current_user.email

    # Phone validation
    if "phone" in data:
        raw_phone = (data.get("phone") or "").strip()
        try:
            phone = validate_and_normalize_phone(raw_phone, required=(current_user.role == "teacher")) or None
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
    else:
        phone = getattr(target_existing, "phone", None) or current_user.phone

    # Enforce uniqueness within school for teacher / parent
    if role_type == "teacher" and rec and school_id:
        if phone and Teacher.query.filter(
            Teacher.school_id == school_id, Teacher.phone == phone, Teacher.id != rec.id
        ).first():
            return jsonify({"error": "Another teacher in your school already uses this phone number."}), 400
        if email and Teacher.query.filter(
            Teacher.school_id == school_id, func.lower(Teacher.email) == email, Teacher.id != rec.id
        ).first():
            return jsonify({"error": "Another teacher in your school already uses this email address."}), 400
    elif role_type == "parent" and rec and school_id:
        if phone and Parent.query.filter(
            Parent.school_id == school_id, Parent.phone == phone, Parent.id != rec.id
        ).first():
            return jsonify({"error": "Another parent in your school already uses this phone number."}), 400
        if email and Parent.query.filter(
            Parent.school_id == school_id, func.lower(Parent.email) == email, Parent.id != rec.id
        ).first():
            return jsonify({"error": "Another parent in your school already uses this email address."}), 400

    # Students cannot self-edit date_of_entry, admission_no, class_id, or status
    effective_entry_date = (
        getattr(rec, "date_of_entry", None)
        if current_user.role == "student" and rec is not None
        else personal["date_of_entry"]
    )

    current_user.first_name = first_name or None
    current_user.middle_name = personal["middle_name"]
    current_user.last_name = last_name or None
    current_user.email = email
    current_user.phone = phone
    current_user.dob = personal["dob"]
    current_user.gender = personal["gender"]
    current_user.street_address = personal["street_address"]
    current_user.city = personal["city"]
    current_user.country = personal["country"]
    current_user.date_of_entry = effective_entry_date

    if rec is not None:
        rec.first_name = first_name
        rec.middle_name = personal["middle_name"]
        rec.last_name = last_name
        rec.dob = personal["dob"]
        if personal["gender"] or current_user.role != "student":
            rec.gender = personal["gender"] or rec.gender
        rec.phone = phone
        rec.street_address = personal["street_address"]
        rec.city = personal["city"]
        rec.country = personal["country"]
        rec.date_of_entry = effective_entry_date
        if hasattr(rec, "email"):
            rec.email = email
        if hasattr(rec, "address"):
            rec.address = _compose_legacy_address(
                personal["street_address"], personal["city"], personal["country"], getattr(rec, "address", None)
            )
        if role_type == "teacher" and "subject_specialization" in data:
            rec.subject_specialization = (data.get("subject_specialization") or "").strip() or None

    record_activity(
        "profile",
        "profile_updated",
        f"User '{current_user.username}' updated personal profile details.",
        school_id=school_id,
        target_type="user",
        target_id=str(current_user.id),
        commit=False,
    )
    db.session.commit()
    return jsonify({
        "message": "Profile updated successfully.",
        "profile": _serialize_user(current_user),
    })


@api.route("/profile/avatar", methods=["POST"])
@login_required
def api_upload_my_avatar():
    if current_user.role not in ("admin", "superadmin"):
        return jsonify({
            "error": "Profile picture management is restricted to school administrators.",
            "code": "PROFILE_READ_ONLY",
        }), 403
    file = request.files.get("file") or request.files.get("avatar")
    if not file or not file.filename:
        return jsonify({"error": "Please select an image file to upload."}), 400

    school_id = current_user.school_id or 0
    try:
        stored = storage_service.upload_avatar_image(file, school_id=school_id)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except storage_service.StorageConfigurationError as sce:
        return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
    except storage_service.StorageError as se:
        return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502

    new_ref = stored["stored_ref"]
    role_type, rec = _get_linked_role_record(current_user)
    old_refs = {ref for ref in (current_user.avatar_path, getattr(rec, "avatar_path", None)) if ref}

    current_user.avatar_path = new_ref
    if rec is not None:
        rec.avatar_path = new_ref

    try:
        record_activity(
            "profile",
            "avatar_updated",
            f"User '{current_user.username}' updated their profile picture.",
            school_id=current_user.school_id,
            target_type="user",
            target_id=str(current_user.id),
            commit=False,
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        storage_service.delete_file(
            new_ref,
            local_dirs=[current_app.config.get("AVATAR_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
        )
        current_app.logger.exception("Failed to commit avatar update for user %s: %s", current_user.id, exc)
        return jsonify({"error": "Failed to save profile picture."}), 500

    for old_ref in old_refs:
        if old_ref != new_ref:
            storage_service.delete_file(
                old_ref,
                local_dirs=[current_app.config.get("AVATAR_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
            )

    serialized = _serialize_user(current_user)
    return jsonify({
        "message": "Profile picture updated successfully.",
        "avatar_url": serialized["avatar_url"],
        "user": serialized,
    })


@api.route("/profile/avatar", methods=["DELETE"])
@login_required
def api_delete_my_avatar():
    if current_user.role not in ("admin", "superadmin"):
        return jsonify({
            "error": "Profile picture management is restricted to school administrators.",
            "code": "PROFILE_READ_ONLY",
        }), 403
    role_type, rec = _get_linked_role_record(current_user)
    old_refs = {ref for ref in (current_user.avatar_path, getattr(rec, "avatar_path", None)) if ref}

    current_user.avatar_path = None
    if rec is not None:
        rec.avatar_path = None

    record_activity(
        "profile",
        "avatar_removed",
        f"User '{current_user.username}' removed their profile picture.",
        school_id=current_user.school_id,
        target_type="user",
        target_id=str(current_user.id),
        commit=False,
    )
    db.session.commit()

    for old_ref in old_refs:
        storage_service.delete_file(
            old_ref,
            local_dirs=[current_app.config.get("AVATAR_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
        )

    return jsonify({
        "message": "Profile picture removed.",
        "avatar_url": None,
        "user": _serialize_user(current_user),
    })


@api.route("/admin/avatars/<string:target_type>/<int:target_id>", methods=["POST"])
@login_required
def api_admin_upload_member_avatar(target_type: str, target_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    model_map = {"student": Student, "teacher": Teacher, "parent": Parent}
    model_cls = model_map.get(target_type.lower())
    if not model_cls:
        return jsonify({"error": "Invalid target type. Must be student, teacher, or parent."}), 400

    rec = model_cls.query.filter_by(id=target_id, school_id=school_id).first_or_404()
    file = request.files.get("file") or request.files.get("avatar")
    if not file or not file.filename:
        return jsonify({"error": "Please select an image file to upload."}), 400

    try:
        stored = storage_service.upload_avatar_image(file, school_id=school_id)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except storage_service.StorageConfigurationError as sce:
        return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
    except storage_service.StorageError as se:
        return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502

    new_ref = stored["stored_ref"]
    linked_user = db.session.get(User, rec.user_id) if getattr(rec, "user_id", None) else None
    old_refs = {ref for ref in (rec.avatar_path, getattr(linked_user, "avatar_path", None)) if ref}

    rec.avatar_path = new_ref
    if linked_user and linked_user.school_id == school_id:
        linked_user.avatar_path = new_ref

    try:
        record_activity(
            "profile",
            "member_avatar_updated",
            f"Admin updated profile picture for {target_type} ID {target_id}.",
            school_id=school_id,
            target_type=target_type,
            target_id=str(target_id),
            commit=False,
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        storage_service.delete_file(
            new_ref,
            local_dirs=[current_app.config.get("AVATAR_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
        )
        current_app.logger.exception("Failed to commit admin avatar upload: %s", exc)
        return jsonify({"error": "Failed to save profile picture."}), 500

    for old_ref in old_refs:
        if old_ref != new_ref:
            storage_service.delete_file(
                old_ref,
                local_dirs=[current_app.config.get("AVATAR_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
            )

    return jsonify({
        "message": "Profile picture updated successfully.",
        "avatar_url": _avatar_url_for(target_type.lower(), rec.id, new_ref),
    })


@api.route("/admin/avatars/<string:target_type>/<int:target_id>", methods=["DELETE"])
@login_required
def api_admin_delete_member_avatar(target_type: str, target_id: int):
    err = _require_role("admin")
    if err:
        return err
    school_id = get_current_school_id()
    model_map = {"student": Student, "teacher": Teacher, "parent": Parent}
    model_cls = model_map.get(target_type.lower())
    if not model_cls:
        return jsonify({"error": "Invalid target type. Must be student, teacher, or parent."}), 400

    rec = model_cls.query.filter_by(id=target_id, school_id=school_id).first_or_404()
    linked_user = db.session.get(User, rec.user_id) if getattr(rec, "user_id", None) else None
    old_refs = {ref for ref in (rec.avatar_path, getattr(linked_user, "avatar_path", None)) if ref}

    rec.avatar_path = None
    if linked_user and linked_user.school_id == school_id:
        linked_user.avatar_path = None

    record_activity(
        "profile",
        "member_avatar_removed",
        f"Admin removed profile picture for {target_type} ID {target_id}.",
        school_id=school_id,
        target_type=target_type,
        target_id=str(target_id),
        commit=False,
    )
    db.session.commit()

    for old_ref in old_refs:
        storage_service.delete_file(
            old_ref,
            local_dirs=[current_app.config.get("AVATAR_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
        )

    return jsonify({"message": "Profile picture removed.", "avatar_url": None})


@api.route("/avatars/<string:target_type>/<int:target_id>", methods=["GET"])
@login_required
def api_serve_avatar(target_type: str, target_id: int):
    """Authenticated, tenant-isolated profile picture streaming endpoint (never exposes raw Blob URLs)."""
    t_type = target_type.lower()
    avatar_ref = None

    if t_type == "user":
        target = db.session.get(User, target_id)
        if not target:
            return jsonify({"error": "User not found."}), 404
        if not current_user.is_superadmin and target.id != current_user.id:
            if not current_user.school_id or target.school_id != current_user.school_id:
                return jsonify({"error": "Not authorized to access this profile picture."}), 403
        avatar_ref = target.avatar_path
    elif t_type in ("student", "teacher", "parent"):
        model_cls = {"student": Student, "teacher": Teacher, "parent": Parent}[t_type]
        target = db.session.get(model_cls, target_id)
        if not target:
            return jsonify({"error": "Profile not found."}), 404
        if not current_user.is_superadmin:
            cur_school = get_current_school_id()
            if not cur_school or target.school_id != cur_school:
                return jsonify({"error": "Not authorized to access this profile picture."}), 403
        avatar_ref = _record_avatar_path(target)
    else:
        return jsonify({"error": "Invalid avatar resource type."}), 400

    if not avatar_ref:
        return jsonify({"error": "No profile picture set."}), 404

    try:
        file_buf, content_type = storage_service.download_file(
            avatar_ref,
            local_dirs=[current_app.config.get("AVATAR_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
        )
    except storage_service.StorageFileNotFoundError:
        return jsonify({"error": "Profile picture not found in storage."}), 404
    except storage_service.StorageError as se:
        return jsonify({"error": str(se)}), 502

    resp = send_file(file_buf, mimetype=content_type, as_attachment=False)
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


# ══════════════════════════════════════════════════════════════════
#  PHASE 0010 — ACADEMIC CALENDAR & REMINDERS
# ══════════════════════════════════════════════════════════════════

_CALENDAR_CATEGORIES = {"event", "holiday", "academic", "exam", "meeting", "sports", "other"}
_CALENDAR_AUDIENCES = {"all", "teachers", "students", "parents", "class"}


def _parse_calendar_datetime(raw, *, field_label: str = "Date", end_of_day: bool = False) -> datetime.datetime:
    """
    Parse ISO-8601 date (`YYYY-MM-DD`) or datetime (`YYYY-MM-DDTHH:MM[:SS][Z|+02:00]`)
    into a timezone-safe naive UTC datetime. Raises ValueError on invalid input.
    """
    if raw is None:
        raise ValueError(f"{field_label} is required.")
    s = str(raw).strip()
    if not s:
        raise ValueError(f"{field_label} is required.")

    if len(s) == 10:
        try:
            d = datetime.datetime.strptime(s, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"Invalid {field_label} format (expected YYYY-MM-DD).") from exc
        return datetime.datetime.combine(
            d,
            datetime.time(23, 59, 59) if end_of_day else datetime.time(0, 0, 0),
        )

    try:
        normalized = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Invalid {field_label} format (expected ISO date or datetime).") from exc

    if dt.tzinfo is not None:
        dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return dt


def _serialize_calendar_event(
    ev: CalendarEvent,
    *,
    class_map: dict[int, str],
    editable: bool = False,
) -> dict:
    return {
        "id": f"event-{ev.id}",
        "raw_id": ev.id,
        "source": "calendar_event",
        "title": ev.title,
        "description": ev.description or "",
        "category": ev.category or "event",
        "start": ev.start_datetime.isoformat() if ev.start_datetime else None,
        "end": ev.end_datetime.isoformat() if ev.end_datetime else None,
        "all_day": bool(ev.all_day),
        "location": ev.location or "",
        "audience": ev.audience or "all",
        "class_id": ev.class_id,
        "class_name": class_map.get(ev.class_id, "") if ev.class_id else "",
        "reminder_hours_before": int(ev.reminder_hours_before if ev.reminder_hours_before is not None else 24),
        "editable": editable,
        "meta": {},
    }


def _overlaps_range(
    ev_start: datetime.datetime | None,
    ev_end: datetime.datetime | None,
    range_start: datetime.datetime | None,
    range_end: datetime.datetime | None,
) -> bool:
    if not ev_start:
        return False
    eff_end = ev_end or ev_start
    if range_start and eff_end < range_start:
        return False
    if range_end and ev_start > range_end:
        return False
    return True


def _get_parent_linked_children(parent_rec: Parent | None, school_id: int) -> list[Student]:
    if not parent_rec:
        return []
    seen = set()
    out: list[Student] = []
    links = ParentStudent.query.filter_by(school_id=school_id, parent_id=parent_rec.id).all()
    for lk in links:
        if lk.student and lk.student.school_id == school_id and lk.student.id not in seen:
            seen.add(lk.student.id)
            out.append(lk.student)
    for legacy_s in Student.query.filter_by(school_id=school_id, parent_id=parent_rec.id).all():
        if legacy_s.id not in seen:
            seen.add(legacy_s.id)
            out.append(legacy_s)
    return out


@api.route("/calendar/events", methods=["GET"])
@login_required
def api_calendar_feed():
    """
    Strictly read-only aggregated Academic Calendar feed scoped to the authenticated
    user's school and role. Combines:
      - CalendarEvent (school events, holidays, meetings, sports, academic dates)
      - Term (academic term dates)
      - Exam (examination schedules)
      - Assignment (assignment deadlines integrated with Phase 0009)
    """
    school_id = get_current_school_id()
    if not school_id:
        return jsonify({"events": [], "classes": [], "permissions": {"can_create": False, "can_process_reminders": False}})

    # Optional date range & category filters
    range_start = None
    range_end = None
    if request.args.get("start"):
        try:
            range_start = _parse_calendar_datetime(request.args.get("start"), field_label="Start date", end_of_day=False)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
    if request.args.get("end"):
        try:
            range_end = _parse_calendar_datetime(request.args.get("end"), field_label="End date", end_of_day=True)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
    if range_start and range_end and range_end < range_start:
        return jsonify({"error": "End date cannot be earlier than start date."}), 400

    category_filter = (request.args.get("category") or "").strip().lower()

    all_classes = SchoolClass.query.filter_by(school_id=school_id).order_by(SchoolClass.name.asc()).all()
    class_map = {c.id: c.name for c in all_classes}
    subj_map = {s.id: s.name for s in Subject.query.filter_by(school_id=school_id).all()}
    teacher_map = {t.id: t.full_name for t in Teacher.query.filter_by(school_id=school_id).all()}

    role = current_user.role
    assigned_cids: set[int] = set()
    teacher_rec = None
    student_rec = None
    parent_children: list[Student] = []

    if role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if teacher_rec:
            assigned_cids, _, _ = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
    elif role == "student":
        student_rec = _resolve_current_student(school_id)
    elif role == "parent":
        p_rec = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        parent_children = _get_parent_linked_children(p_rec, school_id)
        raw_child_id = request.args.get("child_id")
        if raw_child_id:
            try:
                cid = int(raw_child_id)
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid child_id parameter."}), 400
            matched = [ch for ch in parent_children if ch.id == cid]
            if not matched:
                return jsonify({"error": "You are not authorized to view calendar items for this student."}), 403
            parent_children = matched

    items: list[dict] = []

    # 1. School Calendar Events
    cal_events = (
        CalendarEvent.query.filter_by(school_id=school_id)
        .order_by(CalendarEvent.start_datetime.asc())
        .all()
    )
    child_class_ids = {ch.class_id for ch in parent_children if ch.class_id}
    for ev in cal_events:
        if not _overlaps_range(ev.start_datetime, ev.end_datetime, range_start, range_end):
            continue
        aud = (ev.audience or "all").lower()
        visible = False
        editable = False
        if role == "admin":
            visible = True
            editable = True
        elif role == "teacher":
            if aud in ("all", "teachers") or ev.created_by_user_id == current_user.id:
                visible = True
            elif aud == "class" and ev.class_id in assigned_cids:
                visible = True
            editable = bool(ev.created_by_user_id == current_user.id and ev.class_id in assigned_cids)
        elif role == "student":
            if aud in ("all", "students"):
                visible = True
            elif aud == "class" and student_rec and ev.class_id == student_rec.class_id:
                visible = True
        elif role == "parent":
            if aud in ("all", "parents"):
                visible = True
            elif aud == "class" and ev.class_id in child_class_ids:
                visible = True

        if visible:
            items.append(_serialize_calendar_event(ev, class_map=class_map, editable=editable))

    # 2. Academic Terms
    for term in Term.query.filter_by(school_id=school_id).order_by(Term.start_date.asc()).all():
        t_start = datetime.datetime.combine(term.start_date, datetime.time(0, 0, 0))
        t_end = datetime.datetime.combine(term.end_date, datetime.time(23, 59, 59))
        if not _overlaps_range(t_start, t_end, range_start, range_end):
            continue
        items.append({
            "id": f"term-{term.id}",
            "raw_id": term.id,
            "source": "term",
            "title": f"Academic Term: {term.name}",
            "description": f"Term runs from {term.start_date.isoformat()} to {term.end_date.isoformat()}.",
            "category": "term",
            "start": t_start.isoformat(),
            "end": t_end.isoformat(),
            "all_day": True,
            "location": "",
            "audience": "all",
            "class_id": None,
            "class_name": "All Classes",
            "reminder_hours_before": 0,
            "editable": False,
            "meta": {"is_active": bool(term.is_active)},
        })

    # 3. Examination Schedules
    for ex in Exam.query.filter_by(school_id=school_id).all():
        if (ex.status or "scheduled").lower() == "cancelled":
            continue
        d_start = ex.start_date or ex.date
        if not d_start:
            continue
        d_end = ex.end_date or d_start
        ex_start = datetime.datetime.combine(d_start, datetime.time(8, 0, 0))
        ex_end = datetime.datetime.combine(d_end, datetime.time(16, 0, 0))
        if not _overlaps_range(ex_start, ex_end, range_start, range_end):
            continue

        visible = False
        if role == "admin":
            visible = True
        elif role == "teacher":
            visible = ex.class_id is None or ex.class_id in assigned_cids
        elif role == "student":
            visible = ex.class_id is None or (student_rec is not None and ex.class_id == student_rec.class_id)
        elif role == "parent":
            visible = ex.class_id is None or ex.class_id in child_class_ids

        if visible:
            subj_name = subj_map.get(ex.subject_id, "All Subjects") if ex.subject_id else "All Subjects"
            cls_name = class_map.get(ex.class_id, "All Classes") if ex.class_id else "All Classes"
            time_note = f"{ex.start_time}–{ex.end_time}" if ex.start_time and ex.end_time else ""
            items.append({
                "id": f"exam-{ex.id}",
                "raw_id": ex.id,
                "source": "exam",
                "title": f"Exam: {ex.name}",
                "description": f"{ex.exam_type or 'Main'} Examination • {subj_name} ({cls_name}){' • ' + time_note if time_note else ''}",
                "category": "exam",
                "start": ex_start.isoformat(),
                "end": ex_end.isoformat(),
                "all_day": not bool(ex.start_time),
                "location": ex.venue or "",
                "audience": "class" if ex.class_id else "all",
                "class_id": ex.class_id,
                "class_name": cls_name,
                "reminder_hours_before": 48,
                "editable": False,
                "meta": {
                    "subject_name": subj_name,
                    "exam_type": ex.exam_type or "Main",
                    "start_time": ex.start_time or "",
                    "end_time": ex.end_time or "",
                },
            })

    # 4. Assignment Deadlines (Phase 0009 integration)
    assign_query = Assignment.query.filter_by(school_id=school_id)
    if role == "teacher" and teacher_rec:
        if assigned_cids:
            assign_query = assign_query.filter(
                db.or_(Assignment.teacher_id == teacher_rec.id, Assignment.class_id.in_(assigned_cids))
            )
        else:
            assign_query = assign_query.filter_by(teacher_id=teacher_rec.id)
    elif role == "student":
        assign_query = assign_query.filter_by(class_id=student_rec.class_id) if student_rec else assign_query.filter(False)
    elif role == "parent":
        assign_query = assign_query.filter(Assignment.class_id.in_(child_class_ids)) if child_class_ids else assign_query.filter(False)

    stu_sub_map: dict[int, Submission] = {}
    if role == "student" and student_rec:
        for sub in (
            Submission.query.filter_by(school_id=school_id, student_id=student_rec.id)
            .order_by(Submission.version_number.desc(), Submission.id.desc())
            .all()
        ):
            if sub.assignment_id not in stu_sub_map:
                stu_sub_map[sub.assignment_id] = sub

    child_subs_by_key: dict[tuple[int, int], Submission] = {}
    if role == "parent" and parent_children:
        cids_list = [ch.id for ch in parent_children]
        for sub in (
            Submission.query.filter(Submission.school_id == school_id, Submission.student_id.in_(cids_list))
            .order_by(Submission.version_number.desc(), Submission.id.desc())
            .all()
        ):
            key = (sub.student_id, sub.assignment_id)
            if key not in child_subs_by_key:
                child_subs_by_key[key] = sub

    for a in assign_query.all():
        dl_dt = _assignment_deadline_dt(a)
        if not dl_dt or not _overlaps_range(dl_dt, dl_dt, range_start, range_end):
            continue
        subj_name = subj_map.get(a.subject_id, "General")
        cls_name = class_map.get(a.class_id, "—")
        t_name = teacher_map.get(a.teacher_id, "School Staff")

        if role == "parent":
            matching_children = [ch for ch in parent_children if ch.class_id == a.class_id]
            for ch in matching_children:
                csub = child_subs_by_key.get((ch.id, a.id))
                items.append({
                    "id": f"assignment-{a.id}-child-{ch.id}",
                    "raw_id": a.id,
                    "source": "assignment",
                    "title": f"Due: {a.title} ({ch.first_name})",
                    "description": a.description or "",
                    "category": "assignment",
                    "start": dl_dt.isoformat(),
                    "end": dl_dt.isoformat(),
                    "all_day": True,
                    "location": "",
                    "audience": "class",
                    "class_id": a.class_id,
                    "class_name": cls_name,
                    "reminder_hours_before": 48,
                    "editable": False,
                    "meta": {
                        "subject_name": subj_name,
                        "teacher_name": t_name,
                        "child_id": ch.id,
                        "child_name": ch.full_name,
                        "submission_status": (csub.status if csub else "not_submitted"),
                        "is_late": bool(csub.is_late) if csub else False,
                        "marks": csub.marks if csub else None,
                    },
                })
        else:
            latest_sub = stu_sub_map.get(a.id) if role == "student" else None
            items.append({
                "id": f"assignment-{a.id}",
                "raw_id": a.id,
                "source": "assignment",
                "title": f"Due: {a.title}",
                "description": a.description or "",
                "category": "assignment",
                "start": dl_dt.isoformat(),
                "end": dl_dt.isoformat(),
                "all_day": True,
                "location": "",
                "audience": "class",
                "class_id": a.class_id,
                "class_name": cls_name,
                "reminder_hours_before": 48,
                "editable": False,
                "meta": {
                    "subject_name": subj_name,
                    "teacher_name": t_name,
                    "submission_status": (latest_sub.status if latest_sub else "not_submitted") if role == "student" else None,
                    "marks": latest_sub.marks if latest_sub else None,
                },
            })

    if category_filter and category_filter != "all":
        items = [it for it in items if (it.get("category") or "").lower() == category_filter]

    items.sort(key=lambda it: it.get("start") or "")

    visible_classes = (
        [{"id": c.id, "name": c.name} for c in all_classes]
        if role == "admin"
        else [{"id": c.id, "name": c.name} for c in all_classes if c.id in assigned_cids]
    )

    return jsonify({
        "events": items,
        "classes": visible_classes,
        "children": [{"id": ch.id, "name": ch.full_name, "class_name": class_map.get(ch.class_id, "—")} for ch in parent_children],
        "permissions": {
            "can_create": role == "admin" or (role == "teacher" and len(assigned_cids) > 0),
            "can_create_schoolwide": role == "admin",
            "can_process_reminders": role == "admin",
        },
    })


@api.route("/calendar/events", methods=["POST"])
@login_required
def api_create_calendar_event():
    err = _require_role("admin", "teacher")
    if err:
        return err
    school_id = get_current_school_id()
    data = request.get_json(silent=True) or request.form

    title = (data.get("title") or "").strip()
    description = (data.get("description") or "").strip()
    category = (data.get("category") or "event").strip().lower()
    location = (data.get("location") or "").strip()[:150]
    audience = (data.get("audience") or ("class" if current_user.role == "teacher" else "all")).strip().lower()
    all_day = _parse_bool_flag(data.get("all_day"), False)

    if not title or len(title) > 150:
        return jsonify({"error": "Event title is required and must be 150 characters or fewer."}), 400
    if category not in _CALENDAR_CATEGORIES:
        return jsonify({"error": f"Invalid category. Must be one of: {', '.join(sorted(_CALENDAR_CATEGORIES))}."}), 400
    if audience not in _CALENDAR_AUDIENCES:
        return jsonify({"error": f"Invalid audience. Must be one of: {', '.join(sorted(_CALENDAR_AUDIENCES))}."}), 400

    try:
        start_dt = _parse_calendar_datetime(data.get("start_datetime") or data.get("start"), field_label="Start date", end_of_day=False)
        raw_end = data.get("end_datetime") or data.get("end") or data.get("start_datetime") or data.get("start")
        end_dt = _parse_calendar_datetime(raw_end, field_label="End date", end_of_day=all_day)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    if end_dt < start_dt:
        return jsonify({"error": "Event end date/time cannot be earlier than the start date/time."}), 400

    try:
        reminder_hours = int(data.get("reminder_hours_before") if data.get("reminder_hours_before") not in (None, "") else 24)
        if reminder_hours < 0 or reminder_hours > 720:
            return jsonify({"error": "Reminder interval must be between 0 and 720 hours."}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid reminder interval."}), 400

    raw_class_id = data.get("class_id")
    class_id = None
    if raw_class_id not in (None, ""):
        try:
            class_id = int(raw_class_id)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid class selected."}), 400
        cls_obj = db.session.get(SchoolClass, class_id)
        if not cls_obj:
            return jsonify({"error": "Selected class was not found."}), 404
        if cls_obj.school_id != school_id:
            return jsonify({"error": "Selected class does not belong to your school."}), 403

    if audience == "class" and class_id is None:
        return jsonify({"error": "Please select a class when targeting a class audience."}), 400

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        if not teacher_rec:
            return jsonify({"error": "No teacher profile found for your account."}), 403
        assigned_cids, _, _ = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)
        if audience != "class" or class_id not in assigned_cids:
            return jsonify({"error": "Teachers can only create class-scoped events for their assigned classes."}), 403

    ev = CalendarEvent(
        school_id=school_id,
        title=title,
        description=description or None,
        category=category,
        start_datetime=start_dt,
        end_datetime=end_dt,
        all_day=all_day,
        location=location or None,
        audience=audience,
        class_id=class_id if audience == "class" else None,
        reminder_hours_before=reminder_hours,
        created_by_user_id=current_user.id,
    )
    db.session.add(ev)
    record_activity(
        "calendar",
        "calendar_event_created",
        f"Calendar event '{title}' ({category}) created for {start_dt.strftime('%Y-%m-%d')}.",
        school_id=school_id,
        target_type="calendar_event",
        target_id=title,
        commit=False,
    )
    db.session.commit()

    class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}
    return jsonify({
        "message": f"Calendar event '{title}' created successfully.",
        "event": _serialize_calendar_event(ev, class_map=class_map, editable=True),
    }), 201


@api.route("/calendar/events/<int:event_id>", methods=["PUT"])
@login_required
def api_update_calendar_event(event_id: int):
    err = _require_role("admin", "teacher")
    if err:
        return err
    school_id = get_current_school_id()
    ev = CalendarEvent.query.filter_by(id=event_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        assigned_cids = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)[0] if teacher_rec else set()
        if ev.created_by_user_id != current_user.id or ev.class_id not in assigned_cids:
            return jsonify({"error": "You are not authorized to edit this calendar event."}), 403

    data = request.get_json(silent=True) or request.form
    title = (data.get("title") if "title" in data else ev.title) or ""
    title = title.strip()
    if not title or len(title) > 150:
        return jsonify({"error": "Event title is required and must be 150 characters or fewer."}), 400

    category = (data.get("category") or ev.category or "event").strip().lower()
    if category not in _CALENDAR_CATEGORIES:
        return jsonify({"error": "Invalid event category."}), 400

    audience = (data.get("audience") or ev.audience or "all").strip().lower()
    if audience not in _CALENDAR_AUDIENCES:
        return jsonify({"error": "Invalid event audience."}), 400

    all_day = _parse_bool_flag(data.get("all_day"), bool(ev.all_day)) if "all_day" in data else bool(ev.all_day)

    try:
        start_dt = (
            _parse_calendar_datetime(data.get("start_datetime") or data.get("start"), field_label="Start date", end_of_day=False)
            if ("start_datetime" in data or "start" in data)
            else ev.start_datetime
        )
        end_dt = (
            _parse_calendar_datetime(data.get("end_datetime") or data.get("end"), field_label="End date", end_of_day=all_day)
            if ("end_datetime" in data or "end" in data)
            else ev.end_datetime
        )
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    if end_dt < start_dt:
        return jsonify({"error": "Event end date/time cannot be earlier than the start date/time."}), 400

    if "reminder_hours_before" in data and data.get("reminder_hours_before") not in (None, ""):
        try:
            reminder_hours = int(data.get("reminder_hours_before"))
            if reminder_hours < 0 or reminder_hours > 720:
                return jsonify({"error": "Reminder interval must be between 0 and 720 hours."}), 400
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid reminder interval."}), 400
    else:
        reminder_hours = int(ev.reminder_hours_before if ev.reminder_hours_before is not None else 24)

    class_id = ev.class_id
    if "class_id" in data:
        raw_cid = data.get("class_id")
        if raw_cid in (None, ""):
            class_id = None
        else:
            try:
                class_id = int(raw_cid)
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid class selected."}), 400
            cls_obj = db.session.get(SchoolClass, class_id)
            if not cls_obj:
                return jsonify({"error": "Selected class was not found."}), 404
            if cls_obj.school_id != school_id:
                return jsonify({"error": "Selected class does not belong to your school."}), 403

    if audience == "class" and class_id is None:
        return jsonify({"error": "Please select a class when targeting a class audience."}), 400

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        assigned_cids = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)[0] if teacher_rec else set()
        if audience != "class" or class_id not in assigned_cids:
            return jsonify({"error": "Teachers can only target their own assigned classes."}), 403

    ev.title = title
    if "description" in data:
        ev.description = (data.get("description") or "").strip() or None
    if "location" in data:
        ev.location = (data.get("location") or "").strip()[:150] or None
    ev.category = category
    ev.start_datetime = start_dt
    ev.end_datetime = end_dt
    ev.all_day = all_day
    ev.audience = audience
    ev.class_id = class_id if audience == "class" else None
    ev.reminder_hours_before = reminder_hours
    ev.updated_at = utc_now()

    record_activity(
        "calendar",
        "calendar_event_updated",
        f"Calendar event '{ev.title}' updated.",
        school_id=school_id,
        target_type="calendar_event",
        target_id=str(ev.id),
        commit=False,
    )
    db.session.commit()

    class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}
    return jsonify({
        "message": f"Calendar event '{ev.title}' updated successfully.",
        "event": _serialize_calendar_event(ev, class_map=class_map, editable=True),
    })


@api.route("/calendar/events/<int:event_id>", methods=["DELETE"])
@login_required
def api_delete_calendar_event(event_id: int):
    err = _require_role("admin", "teacher")
    if err:
        return err
    school_id = get_current_school_id()
    ev = CalendarEvent.query.filter_by(id=event_id, school_id=school_id).first_or_404()

    if current_user.role == "teacher":
        teacher_rec = Teacher.query.filter_by(school_id=school_id, user_id=current_user.id).first()
        assigned_cids = get_teacher_assigned_classes_and_subjects(teacher_rec.id, school_id)[0] if teacher_rec else set()
        if ev.created_by_user_id != current_user.id or ev.class_id not in assigned_cids:
            return jsonify({"error": "You are not authorized to delete this calendar event."}), 403

    title = ev.title
    db.session.delete(ev)
    record_activity(
        "calendar",
        "calendar_event_deleted",
        f"Calendar event '{title}' deleted.",
        school_id=school_id,
        target_type="calendar_event",
        target_id=str(event_id),
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Calendar event '{title}' deleted."})


def _resolve_event_recipient_user_ids(ev: CalendarEvent, school_id: int) -> set[int]:
    aud = (ev.audience or "all").lower()
    recipients: set[int] = set()

    if aud == "all":
        for u in User.query.filter(User.school_id == school_id, User.role.in_(["admin", "teacher", "student", "parent"])).all():
            recipients.add(u.id)
    elif aud == "teachers":
        for u in User.query.filter_by(school_id=school_id, role="teacher").all():
            recipients.add(u.id)
    elif aud == "students":
        for u in User.query.filter_by(school_id=school_id, role="student").all():
            recipients.add(u.id)
    elif aud == "parents":
        for u in User.query.filter_by(school_id=school_id, role="parent").all():
            recipients.add(u.id)
    elif aud == "class" and ev.class_id:
        for stu in Student.query.filter_by(school_id=school_id, class_id=ev.class_id, status="active").all():
            stu_uid, p_uids = _get_student_and_parent_user_ids(stu, school_id)
            if stu_uid:
                recipients.add(stu_uid)
            recipients.update(p_uids)
        for ta in TeacherAssignment.query.filter_by(school_id=school_id, class_id=ev.class_id).all():
            if ta.teacher and ta.teacher.user_id:
                recipients.add(ta.teacher.user_id)
        for alloc in ClassTeacherAllocation.query.filter_by(school_id=school_id, class_id=ev.class_id, status="active").all():
            t = db.session.get(Teacher, alloc.teacher_id)
            if t and t.user_id:
                recipients.add(t.user_id)
    return recipients


@api.route("/calendar/reminders/process", methods=["POST"])
def api_process_calendar_reminders():
    """
    Idempotent reminder processor for upcoming calendar events, exams, and assignment deadlines.
    Authorization:
      - Valid `CRON_SECRET` Bearer token (processes all active schools), OR
      - Authenticated School Admin (processes their own school only).
    Students, teachers, parents, and unauthenticated callers are rejected.
    """
    has_auth_header = bool((request.headers.get("Authorization") or "").strip())
    is_cron = False
    if has_auth_header:
        cron_err = _verify_cron_request()
        if cron_err is None:
            is_cron = True
        elif not current_user.is_authenticated:
            return cron_err

    target_schools: list[School] = []
    if is_cron:
        target_schools = School.query.filter_by(is_active=True).all()
    else:
        if not current_user.is_authenticated:
            return jsonify({"error": "Authentication required."}), 401
        if current_user.role != "admin":
            return jsonify({"error": "Only school administrators or authorized scheduled jobs can process reminders."}), 403
        sid = get_current_school_id()
        sch = db.session.get(School, sid) if sid else None
        if sch:
            target_schools = [sch]

    data = request.get_json(silent=True) or {}
    try:
        exam_reminder_hours = int(data.get("exam_reminder_hours") or 48)
        exam_reminder_hours = max(1, min(720, exam_reminder_hours))
    except (ValueError, TypeError):
        exam_reminder_hours = 48

    now = _now_naive_utc()
    event_reminders_created = 0
    exam_reminders_created = 0
    assignment_students_notified = 0

    # Skip schools with expired or inactive subscriptions (zero grace period on paid, 14-day trial cap)
    target_schools = [sch for sch in target_schools if sch.subscription_active()]

    for sch in target_schools:
        sid = sch.id

        # 1. Upcoming CalendarEvent reminders
        events = CalendarEvent.query.filter_by(school_id=sid).all()
        for ev in events:
            rem_h = int(ev.reminder_hours_before if ev.reminder_hours_before is not None else 24)
            if rem_h <= 0 or not ev.start_datetime:
                continue
            delta = ev.start_datetime - now
            if datetime.timedelta(0) < delta <= datetime.timedelta(hours=rem_h):
                date_label = ev.start_datetime.strftime("%Y-%m-%d" if ev.all_day else "%Y-%m-%d %H:%M UTC")
                msg = f"Upcoming {ev.category}: '{ev.title}' on {date_label}."
                for uid in _resolve_event_recipient_user_ids(ev, sid):
                    if _send_notification_dedup(
                        uid,
                        sid,
                        msg,
                        "calendar_reminder",
                        entity_type="calendar_event",
                        entity_id=ev.id,
                    ):
                        event_reminders_created += 1

        # 2. Upcoming Exam reminders
        exams = Exam.query.filter_by(school_id=sid).all()
        for ex in exams:
            if (ex.status or "scheduled").lower() == "cancelled":
                continue
            ex_date = ex.start_date or ex.date
            if not ex_date:
                continue
            ex_dt = datetime.datetime.combine(ex_date, datetime.time(8, 0, 0))
            delta = ex_dt - now
            if datetime.timedelta(0) <= delta <= datetime.timedelta(hours=exam_reminder_hours):
                msg = f"Upcoming Examination: '{ex.name}' starts on {ex_date.isoformat()}."
                stu_q = Student.query.filter_by(school_id=sid, status="active")
                if ex.class_id:
                    stu_q = stu_q.filter_by(class_id=ex.class_id)
                recipients: set[int] = set()
                for stu in stu_q.all():
                    stu_uid, p_uids = _get_student_and_parent_user_ids(stu, sid)
                    if stu_uid:
                        recipients.add(stu_uid)
                    recipients.update(p_uids)
                for uid in recipients:
                    if _send_notification_dedup(
                        uid,
                        sid,
                        msg,
                        "exam_reminder",
                        entity_type="exam",
                        entity_id=ex.id,
                    ):
                        exam_reminders_created += 1

        # 3. Assignment deadline & overdue reminders (Phase 0009 integration)
        active_students = Student.query.filter_by(school_id=sid, status="active").all()
        for stu in active_students:
            if not stu.class_id:
                continue
            assigns = Assignment.query.filter_by(school_id=sid, class_id=stu.class_id).all()
            if not assigns:
                continue
            subs = (
                Submission.query.filter_by(school_id=sid, student_id=stu.id)
                .order_by(Submission.version_number.desc(), Submission.id.desc())
                .all()
            )
            latest_map: dict[int, Submission] = {}
            for s in subs:
                if s.assignment_id not in latest_map:
                    latest_map[s.assignment_id] = s
            if _emit_deadline_notifications_for_student(stu, assigns, latest_map, sid):
                assignment_students_notified += 1

    if event_reminders_created > 0 or exam_reminders_created > 0 or assignment_students_notified > 0:
        db.session.commit()

    return jsonify({
        "status": "completed",
        "schools_processed": len(target_schools),
        "event_reminders_created": event_reminders_created,
        "exam_reminders_created": exam_reminders_created,
        "assignment_students_notified": assignment_students_notified,
    }), 200


# ==============================================================================
#  PHASE 0015 (STAGE 4) — READ-ONLY BOARDING VISIBILITY (STUDENT & PARENT)
# ==============================================================================

def _require_boarding_enabled_for_portal(school_id: int):
    """Ensure the authenticated user's school has boarding enabled."""
    school = db.session.get(School, school_id) if school_id else None
    if not school or not bool(getattr(school, "boarding_enabled", False)):
        return None, (
            jsonify({
                "error": "Boarding Accommodation is not enabled for this school.",
                "code": "BOARDING_DISABLED",
            }),
            403,
        )
    return school, None


def _resolve_parent_linked_students(school_id: int, user_id: int) -> list[Student]:
    """
    Resolve all Student records linked to the authenticated parent within school_id.
    Checks both ParentStudent association table and legacy Student.parent_id FK.
    Strictly scoped to school_id for tenant isolation.
    """
    parent = Parent.query.filter_by(school_id=school_id, user_id=user_id).first()
    if not parent:
        return []

    seen_ids: set[int] = set()
    students: list[Student] = []

    links = (
        ParentStudent.query.options(joinedload(ParentStudent.student))
        .filter_by(school_id=school_id, parent_id=parent.id)
        .all()
    )
    for link in links:
        stu = link.student
        if stu and stu.school_id == school_id and stu.id not in seen_ids:
            seen_ids.add(stu.id)
            students.append(stu)

    legacy_students = Student.query.filter_by(school_id=school_id, parent_id=parent.id).all()
    for stu in legacy_students:
        if stu.school_id == school_id and stu.id not in seen_ids:
            seen_ids.add(stu.id)
            students.append(stu)

    students.sort(key=lambda s: ((s.first_name or "").lower(), (s.last_name or "").lower(), s.id))
    return students


def _serialize_portal_boarding_allocation(a: BoardingAllocation) -> dict:
    """
    Privacy-safe, read-only serializer for Student and Parent portals.
    Excludes internal administrative fields (allocated_by, checked_out_by)
    and never exposes other students or room occupancy lists.
    """
    return {
        "id": a.id,
        "house_name": a.house.name if a.house else None,
        "house_code": a.house.code if a.house else None,
        "gender_policy": a.house.gender_policy if a.house else None,
        "warden_name": a.house.warden_name if a.house else None,
        "room_number": a.room.room_number if a.room else None,
        "floor": a.room.floor if a.room else None,
        "bed_code": a.bed.bed_code if a.bed else None,
        "status": a.status,
        "check_in_date": a.check_in_date.isoformat() if a.check_in_date else None,
        "check_out_date": a.check_out_date.isoformat() if a.check_out_date else None,
        "academic_year_name": a.academic_year.year if a.academic_year else None,
        "term_name": a.term.name if a.term else None,
        "notes": a.notes,
    }


def _fetch_portal_allocations_by_student(
    school_id: int, student_ids: list[int]
) -> dict[int, list[BoardingAllocation]]:
    """Batch-fetch boarding allocations with joined relationships to avoid N+1 queries."""
    if not student_ids:
        return {}
    rows = (
        BoardingAllocation.query.options(
            joinedload(BoardingAllocation.house),
            joinedload(BoardingAllocation.room),
            joinedload(BoardingAllocation.bed),
            joinedload(BoardingAllocation.academic_year),
            joinedload(BoardingAllocation.term),
        )
        .filter(
            BoardingAllocation.school_id == school_id,
            BoardingAllocation.student_id.in_(student_ids),
        )
        .order_by(BoardingAllocation.check_in_date.desc(), BoardingAllocation.id.desc())
        .all()
    )
    grouped: dict[int, list[BoardingAllocation]] = {sid: [] for sid in student_ids}
    for row in rows:
        grouped.setdefault(row.student_id, []).append(row)
    return grouped


@api.route("/student/boarding", methods=["GET"])
@login_required
def api_student_boarding():
    """Read-only boarding accommodation view for the authenticated student."""
    err = _require_role("student")
    if err:
        return err

    school_id = get_current_school_id()
    _, gate_err = _require_boarding_enabled_for_portal(school_id)
    if gate_err:
        return gate_err

    student = _resolve_current_student(school_id)
    if not student:
        return jsonify({
            "boarding_enabled": True,
            "student": None,
            "active_allocation": None,
            "history": [],
        }), 200

    class_name = None
    if student.class_id:
        cls = SchoolClass.query.filter_by(id=student.class_id, school_id=school_id).first()
        class_name = cls.name if cls else None

    allocs = _fetch_portal_allocations_by_student(school_id, [student.id]).get(student.id, [])
    active_row = next((a for a in allocs if a.status == "active"), None)
    history_rows = [a for a in allocs if a.status != "active"]

    return jsonify({
        "boarding_enabled": True,
        "student": {
            "id": student.id,
            "full_name": f"{student.first_name or ''} {student.last_name or ''}".strip(),
            "admission_no": student.admission_no,
            "class_name": class_name,
        },
        "active_allocation": _serialize_portal_boarding_allocation(active_row) if active_row else None,
        "history": [_serialize_portal_boarding_allocation(a) for a in history_rows],
    }), 200


@api.route("/parent/boarding", methods=["GET"])
@login_required
def api_parent_boarding():
    """Read-only boarding accommodation view for all children linked to the authenticated parent."""
    err = _require_role("parent")
    if err:
        return err

    school_id = get_current_school_id()
    _, gate_err = _require_boarding_enabled_for_portal(school_id)
    if gate_err:
        return gate_err

    linked_students = _resolve_parent_linked_students(school_id, current_user.id)
    if not linked_students:
        return jsonify({
            "boarding_enabled": True,
            "children": [],
        }), 200

    student_ids = [s.id for s in linked_students]
    class_ids = list({s.class_id for s in linked_students if s.class_id})
    class_map = (
        {
            c.id: c.name
            for c in SchoolClass.query.filter(
                SchoolClass.school_id == school_id,
                SchoolClass.id.in_(class_ids),
            ).all()
        }
        if class_ids
        else {}
    )
    allocs_by_student = _fetch_portal_allocations_by_student(school_id, student_ids)

    children_payload = []
    for stu in linked_students:
        allocs = allocs_by_student.get(stu.id, [])
        active_row = next((a for a in allocs if a.status == "active"), None)
        history_rows = [a for a in allocs if a.status != "active"]
        children_payload.append({
            "student_id": stu.id,
            "student_name": f"{stu.first_name or ''} {stu.last_name or ''}".strip(),
            "admission_no": stu.admission_no,
            "class_name": class_map.get(stu.class_id) if stu.class_id else None,
            "active_allocation": _serialize_portal_boarding_allocation(active_row) if active_row else None,
            "history": [_serialize_portal_boarding_allocation(a) for a in history_rows],
        })

    return jsonify({
        "boarding_enabled": True,
        "children": children_payload,
    }), 200


@api.route("/parent/children/<int:student_id>/boarding", methods=["GET"])
@login_required
def api_parent_child_boarding(student_id: int):
    """Read-only boarding accommodation view for a single verified linked child."""
    err = _require_role("parent")
    if err:
        return err

    school_id = get_current_school_id()
    _, gate_err = _require_boarding_enabled_for_portal(school_id)
    if gate_err:
        return gate_err

    linked_students = _resolve_parent_linked_students(school_id, current_user.id)
    target = next((s for s in linked_students if s.id == student_id), None)
    if not target:
        return jsonify({
            "error": "You are not authorized to view boarding accommodation for this student.",
            "code": "FORBIDDEN_STUDENT",
        }), 403

    class_name = None
    if target.class_id:
        cls = SchoolClass.query.filter_by(id=target.class_id, school_id=school_id).first()
        class_name = cls.name if cls else None

    allocs = _fetch_portal_allocations_by_student(school_id, [target.id]).get(target.id, [])
    active_row = next((a for a in allocs if a.status == "active"), None)
    history_rows = [a for a in allocs if a.status != "active"]

    return jsonify({
        "boarding_enabled": True,
        "student_id": target.id,
        "student_name": f"{target.first_name or ''} {target.last_name or ''}".strip(),
        "admission_no": target.admission_no,
        "class_name": class_name,
        "active_allocation": _serialize_portal_boarding_allocation(active_row) if active_row else None,
        "history": [_serialize_portal_boarding_allocation(a) for a in history_rows],
    }), 200


# ==============================================================================
#  PHASE 0015 (STAGE 5) — ADMIN REGISTER CSV EXPORTS (TEACHERS, STUDENTS, PARENTS)
# ==============================================================================

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _build_teacher_assigned_classes_map(
    school_id: int, classes: list[SchoolClass] | None = None
) -> dict[int, list[str]]:
    """
    Build a deduplicated, sorted mapping of teacher_id -> list[class_name] for school_id
    combining both SchoolClass.class_teacher_id and TeacherAssignment (no N+1).
    """
    cls_list = classes if classes is not None else SchoolClass.query.filter_by(school_id=school_id).all()
    class_map = {c.id: c.name for c in cls_list if c.school_id == school_id}
    raw_map: dict[int, set[str]] = {}
    for c in cls_list:
        if c.school_id == school_id and c.class_teacher_id and c.name:
            raw_map.setdefault(c.class_teacher_id, set()).add(c.name)
    for ta in TeacherAssignment.query.filter_by(school_id=school_id).all():
        if ta.teacher_id and ta.class_id in class_map:
            raw_map.setdefault(ta.teacher_id, set()).add(class_map[ta.class_id])
    return {tid: sorted(names) for tid, names in raw_map.items()}


def _build_parent_linked_students_map(
    school_id: int, class_map: dict[int, str] | None = None
) -> dict[int, list[tuple[Student, str]]]:
    """
    Build a deduplicated mapping of parent_id -> list[(Student, relationship_type)]
    scoped strictly to school_id, merging ParentStudent and legacy Student.parent_id (no N+1).
    """
    links_by_parent: dict[int, list[tuple[Student, str]]] = {}
    seen_pairs: set[tuple[int, int]] = set()
    for lk in (
        ParentStudent.query.options(joinedload(ParentStudent.student))
        .filter_by(school_id=school_id)
        .all()
    ):
        if lk.student and lk.student.school_id == school_id:
            pair = (lk.parent_id, lk.student.id)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                links_by_parent.setdefault(lk.parent_id, []).append(
                    (lk.student, lk.relationship_type or "Parent / Guardian")
                )
    for stu in (
        Student.query.filter_by(school_id=school_id)
        .filter(Student.parent_id.isnot(None))
        .all()
    ):
        pair = (stu.parent_id, stu.id)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            links_by_parent.setdefault(stu.parent_id, []).append((stu, "Parent / Guardian"))
    return links_by_parent


def _csv_safe_cell(value) -> str:
    """
    Format a value safely for CSV output and neutralize spreadsheet formula injection
    for values beginning with '=', '+', '-', '@', tab, or carriage return.
    """
    if value is None:
        return ""
    if isinstance(value, (datetime.date, datetime.datetime)):
        text = value.date().isoformat() if isinstance(value, datetime.datetime) else value.isoformat()
    else:
        text = str(value)
    if not text:
        return ""
    stripped = text.lstrip(" ")
    if text[0] in _CSV_FORMULA_PREFIXES or (stripped and stripped[0] in _CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def _build_register_csv_response(
    headers: list[str],
    rows: list[list],
    school: School | None,
    register_slug: str,
) -> Response:
    """Serialize headers and rows into a UTF-8 (with BOM) CSV download response."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, quoting=csv.QUOTE_MINIMAL)
    writer.writerow([_csv_safe_cell(h) for h in headers])
    for row in rows:
        writer.writerow([_csv_safe_cell(cell) for cell in row])

    raw_slug = (school.subdomain if school and school.subdomain else (school.name if school and school.name else "school"))
    safe_school_slug = re.sub(r"[^a-z0-9]+", "-", raw_slug.lower()).strip("-") or "school"
    today_iso = get_school_today(school).isoformat()
    filename = f"{safe_school_slug}-{register_slug}-register-{today_iso}.csv"

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    resp = Response(csv_bytes, status=200, mimetype="text/csv; charset=utf-8")
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@api.route("/admin/teachers/export.csv", methods=["GET"])
@login_required
def api_admin_export_teachers_csv():
    """Export filtered Teacher Register as UTF-8 CSV (admin-only, tenant-isolated)."""
    err = _require_role("admin")
    if err:
        return err

    school_id = get_current_school_id()
    school = db.session.get(School, school_id)

    search_q = (request.args.get("search") or "").strip().lower()
    status_filter = (request.args.get("status") or "").strip().lower()

    teachers = (
        Teacher.query.filter_by(school_id=school_id)
        .order_by(Teacher.last_name.asc(), Teacher.first_name.asc(), Teacher.id.asc())
        .all()
    )
    classes = SchoolClass.query.filter_by(school_id=school_id).all()
    teacher_classes = _build_teacher_assigned_classes_map(school_id, classes=classes)

    headers = [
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
    rows: list[list] = []
    for t in teachers:
        is_active = True if t.is_active is None else bool(t.is_active)
        if status_filter == "active" and not is_active:
            continue
        if status_filter == "inactive" and is_active:
            continue

        full_name = t.full_name or f"{t.first_name or ''} {t.last_name or ''}".strip()
        specialization = t.subject_specialization or "General"
        assigned_cls_str = ", ".join(teacher_classes.get(t.id, []))
        email = t.email or ""
        phone = t.phone or ""
        staff_no = t.staff_no or ""

        if search_q:
            haystack = " ".join([
                t.first_name or "",
                t.middle_name or "",
                t.last_name or "",
                full_name,
                staff_no,
                specialization,
                phone,
                email,
                assigned_cls_str,
            ]).lower()
            if search_q not in haystack:
                continue

        entry_date = t.date_of_entry or t.hire_date
        rows.append([
            staff_no,
            full_name,
            email,
            phone,
            t.gender or "",
            specialization,
            assigned_cls_str,
            "Active" if is_active else "Inactive",
            entry_date.isoformat() if entry_date else "",
        ])

    return _build_register_csv_response(headers, rows, school, "teacher")


@api.route("/admin/students/export.csv", methods=["GET"])
@login_required
def api_admin_export_students_csv():
    """Export filtered Student Register as UTF-8 CSV (admin-only, tenant-isolated)."""
    err = _require_role("admin")
    if err:
        return err

    school_id = get_current_school_id()
    school = db.session.get(School, school_id)

    search_q = (request.args.get("search") or "").strip().lower()
    class_id_raw = (request.args.get("class_id") or "").strip()
    status_filter = (request.args.get("status") or "").strip().lower()

    class_id_filter: int | None = None
    if class_id_raw:
        try:
            class_id_filter = int(class_id_raw)
        except ValueError:
            class_id_filter = -1

    query = Student.query.filter_by(school_id=school_id)
    if class_id_filter is not None:
        query = query.filter(Student.class_id == class_id_filter)
    students = query.order_by(Student.last_name.asc(), Student.first_name.asc(), Student.id.asc()).all()

    class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}
    student_user_ids = list({s.user_id for s in students if s.user_id})
    user_email_map = (
        {
            u.id: (u.email or "")
            for u in User.query.filter(User.school_id == school_id, User.id.in_(student_user_ids)).all()
        }
        if student_user_ids
        else {}
    )

    # Batch-load guardians (ParentStudent + legacy Student.parent_id) with zero N+1
    parents_by_id = {p.id: p for p in Parent.query.filter_by(school_id=school_id).all()}
    guardians_by_student: dict[int, list[Parent]] = {}
    for link in ParentStudent.query.filter_by(school_id=school_id).all():
        p_obj = parents_by_id.get(link.parent_id)
        if p_obj:
            guardians_by_student.setdefault(link.student_id, []).append(p_obj)

    headers = [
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
    rows: list[list] = []
    for s in students:
        st_status = (s.status or "active").lower()
        if status_filter and st_status != status_filter:
            continue

        full_name = s.full_name or f"{s.first_name or ''} {s.last_name or ''}".strip()
        class_name = class_map.get(s.class_id, "Unassigned")
        email = user_email_map.get(s.user_id, "") if s.user_id else ""
        phone = s.phone or ""

        seen_p: set[int] = set()
        g_list: list[Parent] = []
        for p_obj in guardians_by_student.get(s.id, []):
            if p_obj.id not in seen_p:
                seen_p.add(p_obj.id)
                g_list.append(p_obj)
        if s.parent_id and s.parent_id not in seen_p and s.parent_id in parents_by_id:
            g_list.append(parents_by_id[s.parent_id])

        guardian_names = "; ".join(
            (g.full_name or f"{g.first_name or ''} {g.last_name or ''}".strip()) for g in g_list
        )
        guardian_phones = "; ".join(g.phone for g in g_list if g.phone)

        if search_q:
            haystack = " ".join([
                s.first_name or "",
                s.middle_name or "",
                s.last_name or "",
                full_name,
                s.admission_no or "",
                class_name,
                phone,
                email,
                guardian_names,
                guardian_phones,
            ]).lower()
            if search_q not in haystack:
                continue

        rows.append([
            s.admission_no or "",
            full_name,
            class_name,
            s.gender or "",
            s.dob.isoformat() if s.dob else "",
            phone,
            email,
            guardian_names,
            guardian_phones,
            st_status.capitalize(),
            s.date_of_entry.isoformat() if s.date_of_entry else "",
        ])

    return _build_register_csv_response(headers, rows, school, "student")


@api.route("/admin/parents/export.csv", methods=["GET"])
@login_required
def api_admin_export_parents_csv():
    """Export filtered Parent Register as UTF-8 CSV (admin-only, tenant-isolated)."""
    err = _require_role("admin")
    if err:
        return err

    school_id = get_current_school_id()
    school = db.session.get(School, school_id)

    search_q = (request.args.get("search") or "").strip().lower()
    link_status = (request.args.get("link_status") or "").strip().lower()
    relationship_filter = (request.args.get("relationship") or "").strip().lower()

    parents = (
        Parent.query.options(joinedload(Parent.user))
        .filter_by(school_id=school_id)
        .order_by(Parent.last_name.asc(), Parent.first_name.asc(), Parent.id.asc())
        .all()
    )
    class_map = {c.id: c.name for c in SchoolClass.query.filter_by(school_id=school_id).all()}

    # Batch-load linked students & relationships (ParentStudent + legacy Student.parent_id, zero N+1)
    links_by_parent = _build_parent_linked_students_map(school_id, class_map=class_map)

    headers = [
        "Full Name",
        "Username",
        "Phone",
        "Email",
        "Gender",
        "Linked Children",
        "Relationships",
        "Address",
    ]
    rows: list[list] = []
    for p in parents:
        linked = links_by_parent.get(p.id, [])
        if link_status == "linked" and not linked:
            continue
        if link_status == "unlinked" and linked:
            continue

        rel_values = [rel for _, rel in linked]
        if relationship_filter:
            if not any(relationship_filter in (r or "").lower() for r in rel_values):
                continue

        full_name = p.full_name or f"{p.first_name or ''} {p.last_name or ''}".strip()
        username = p.user.username if p.user else ""
        phone = p.phone or ""
        email = p.email or ""
        children_str = "; ".join(
            f"{stu.full_name or f'{stu.first_name} {stu.last_name}'.strip()} "
            f"({stu.admission_no or '—'} - {class_map.get(stu.class_id, 'Unassigned')})"
            for stu, _ in linked
        )
        relationships_str = "; ".join(dict.fromkeys(rel_values)) if rel_values else ""
        address_parts = [part for part in (p.street_address, p.city, p.country) if part]
        address_str = ", ".join(address_parts) if address_parts else (p.address or "")

        if search_q:
            haystack = " ".join([
                p.first_name or "",
                p.middle_name or "",
                p.last_name or "",
                full_name,
                phone,
                email,
                username,
                children_str,
                relationships_str,
            ]).lower()
            if search_q not in haystack:
                continue

        rows.append([
            full_name,
            username,
            phone,
            email,
            p.gender or "",
            children_str,
            relationships_str,
            address_str,
        ])

    return _build_register_csv_response(headers, rows, school, "parent")



