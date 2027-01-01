"""
utils.py — Helpers, decorators, multi-tenant enforcement, and plan enforcement
"""
import os
import re
import hmac
import ipaddress
import json
import mimetypes
import posixpath
import secrets
import socket
import ssl
import urllib.parse
import urllib.request
from datetime import datetime, date, timezone, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from flask import redirect, url_for, flash, g, current_app, abort
from flask_login import current_user
from sqlalchemy import func
from werkzeug.security import generate_password_hash, check_password_hash
from extensions import db


def get_current_school_id(required=True):
    """
    Return the authoritative school_id for the current request.
    Never trusts client-supplied school_id.
    """
    if current_user.is_authenticated and not current_user.is_superadmin:
        if current_user.school_id:
            return current_user.school_id
    school = getattr(g, "school", None)
    if school:
        return school.id
    if required:
        abort(403)
    return None


FALLBACK_SCHOOL_TIMEZONE = "Africa/Lusaka"


def resolve_school_timezone(school=None):
    """
    Resolve the effective timezone for a school using priority:
      1. school.timezone (if present and valid)
      2. current_app.config['DEFAULT_SCHOOL_TIMEZONE'] (if valid)
      3. 'Africa/Lusaka' fallback (or fixed UTC+2 if tzdata is unavailable)
    """
    candidates = []
    if school is not None:
        target_school = school
    else:
        try:
            target_school = getattr(g, "school", None)
        except RuntimeError:
            target_school = None
    school_tz = getattr(target_school, "timezone", None) if target_school is not None else None
    if isinstance(school_tz, str) and school_tz.strip():
        candidates.append(school_tz.strip())

    try:
        cfg_tz = current_app.config.get("DEFAULT_SCHOOL_TIMEZONE")
        if isinstance(cfg_tz, str) and cfg_tz.strip():
            candidates.append(cfg_tz.strip())
    except RuntimeError:
        pass

    candidates.append(FALLBACK_SCHOOL_TIMEZONE)

    for tz_name in candidates:
        try:
            return ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            continue

    return timezone(timedelta(hours=2))


def get_school_now(school=None, now_utc=None) -> datetime:
    """Return an aware datetime in the school's resolved timezone."""
    if now_utc is None:
        base_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        base_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        base_utc = now_utc.astimezone(timezone.utc)
    return base_utc.astimezone(resolve_school_timezone(school))


def get_school_today(school=None, now_utc=None) -> date:
    """Return the current local calendar date in the school's resolved timezone."""
    return get_school_now(school=school, now_utc=now_utc).date()


def validate_teacher_attendance_date(target_date: date, school=None, now_utc=None):
    """
    Enforce that teachers may only mark or modify attendance for the current
    school-local calendar date.

    Returns: (allowed: bool, code: str | None, message: str | None, status_code: int, school_today: date)
    """
    school_today = get_school_today(school=school, now_utc=now_utc)
    if target_date < school_today:
        return (
            False,
            "PAST_ATTENDANCE_DATE_FORBIDDEN",
            f"Teachers can only mark attendance for the current school date ({school_today.isoformat()}). Past attendance dates are locked; please contact a school administrator for corrections.",
            403,
            school_today,
        )
    if target_date > school_today:
        return (
            False,
            "FUTURE_ATTENDANCE_DATE_FORBIDDEN",
            f"Teachers can only mark attendance for the current school date ({school_today.isoformat()}). Future attendance dates are not permitted.",
            400,
            school_today,
        )
    return (True, None, None, 200, school_today)


# ── ECZ Grading (CBC 1–5 & GCE 1–9) and Multi-Category Fee Balance Helpers ────
SCALE_ECZ_CBC = "ECZ_CBC"
SCALE_ECZ_GCE = "ECZ_GCE"
SUPPORTED_GRADING_SCALES = (SCALE_ECZ_CBC, SCALE_ECZ_GCE)

# Authoritative ECZ CBC Grading Scale (1–5)
ECZ_CBC_BANDS = (
    (70, 100, "1", "Outstanding", "Outstanding"),
    (60, 69, "2", "Advanced", "Advanced"),
    (50, 59, "3", "Basic", "Basic"),
    (40, 49, "4", "Satisfactory", "Satisfactory"),
    (0, 39, "5", "Unsatisfactory", "Unsatisfactory"),
)

# ECZ GCE / School Certificate 9-Point Grading Scale (1–9)
# Official ECZ 1–9 stanine grade descriptions (Upper/Lower Distinction, Merit, Credit, Satisfactory, Fail / Unsatisfactory).
# Note: National ECZ examinations award standardized subject grades (1–9); the percentage intervals below
# are school-level percentage-to-grade calculation bands and must not be labeled statutory ECZ raw-mark cutoffs.
ECZ_GCE_BANDS = (
    (75, 100, "1", "Upper Distinction", "Distinction"),
    (70, 74, "2", "Lower Distinction", "Distinction"),
    (65, 69, "3", "Upper Merit", "Merit"),
    (60, 64, "4", "Lower Merit", "Merit"),
    (55, 59, "5", "Upper Credit", "Credit"),
    (50, 54, "6", "Lower Credit", "Credit"),
    (45, 49, "7", "Upper Satisfactory", "Satisfactory"),
    (40, 44, "8", "Lower Satisfactory", "Satisfactory"),
    (0, 39, "9", "Fail / Unsatisfactory", "Unsatisfactory"),
)

_SCALE_ALIASES = {
    "CBC": SCALE_ECZ_CBC,
    "ECZ_CBC": SCALE_ECZ_CBC,
    "ECZ-CBC": SCALE_ECZ_CBC,
    "GCE": SCALE_ECZ_GCE,
    "ECZ_GCE": SCALE_ECZ_GCE,
    "ECZ-GCE": SCALE_ECZ_GCE,
    "ECZ_9": SCALE_ECZ_GCE,
}


def normalize_grading_scale(raw_scale, *, allow_none: bool = False, strict: bool = False) -> str | None:
    """Normalize a grading scale identifier to 'ECZ_CBC' or 'ECZ_GCE'."""
    if raw_scale is None or str(raw_scale).strip() == "":
        return None if allow_none else SCALE_ECZ_CBC
    key = str(raw_scale).strip().upper().replace(" ", "_")
    mapped = _SCALE_ALIASES.get(key)
    if mapped:
        return mapped
    if strict:
        raise ValueError("Unsupported grading scale. Supported scales are ECZ_CBC (1-5) and ECZ_GCE (1-9).")
    return SCALE_ECZ_CBC


def resolve_grading_scale(*, exam=None, school_class=None, school=None, school_id=None) -> str:
    """
    Deterministically resolve the active ECZ grading scale using explicit hierarchy:
      1. exam.grading_scale (pinned at exam creation or explicitly overridden)
      2. school_class.grading_scale (if explicitly set)
      3. school.grading_scale (if explicitly set)
      4. Default: 'ECZ_CBC'
    """
    if exam is not None:
        raw_ex = getattr(exam, "grading_scale", None)
        norm_ex = normalize_grading_scale(raw_ex, allow_none=True)
        if norm_ex:
            return norm_ex
        if school_class is None:
            school_class = getattr(exam, "school_class", None)

    for obj in (school_class, school):
        if obj is not None:
            raw = getattr(obj, "grading_scale", None)
            norm = normalize_grading_scale(raw, allow_none=True)
            if norm:
                return norm
    if school is None and school_id is not None:
        from models import School
        sch = db.session.get(School, school_id)
        if sch is not None:
            norm = normalize_grading_scale(getattr(sch, "grading_scale", None), allow_none=True)
            if norm:
                return norm
    return SCALE_ECZ_CBC


def get_grading_scale_note(scale: str = SCALE_ECZ_CBC) -> str:
    """Return an accurate explanatory note distinguishing standardized ECZ grades from school percentage bands."""
    norm = normalize_grading_scale(scale) or SCALE_ECZ_CBC
    if norm == SCALE_ECZ_GCE:
        return (
            "Grades 1–9 follow the official ECZ School Certificate / GCE 9-point stanine scale "
            "(Distinction 1–2, Merit 3–4, Credit 5–6, Satisfactory 7–8, Fail / Unsatisfactory 9). "
            "Percentage ranges represent school-level calculation bands; national ECZ examinations use standardized subject grading."
        )
    return "ECZ Competence-Based Curriculum (CBC) 5-point grading scale (1 Outstanding to 5 Unsatisfactory)."


def get_grading_scale_legend(scale: str = SCALE_ECZ_CBC) -> list[dict]:
    """Return structured legend rows for the given ECZ grading scale."""
    norm = normalize_grading_scale(scale) or SCALE_ECZ_CBC
    bands = ECZ_GCE_BANDS if norm == SCALE_ECZ_GCE else ECZ_CBC_BANDS
    return [
        {
            "min_score": low,
            "max_score": high,
            "range_label": f"{low}–{high}",
            "grade": grade,
            "description": desc,
            "broad_category": broad,
        }
        for low, high, grade, desc, broad in bands
    ]


def _parse_exam_score_decimal(raw_value) -> Decimal:
    """Parse and validate an examination percentage score in [0, 100] as an exact Decimal."""
    if raw_value is None or isinstance(raw_value, bool):
        raise ValueError("Score must be a valid number between 0 and 100.")
    s = str(raw_value).strip()
    if not s:
        raise ValueError("Score must be a valid number between 0 and 100.")
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Score must be a valid number between 0 and 100.") from exc
    if not d.is_finite():
        raise ValueError("Score must be a finite number between 0 and 100.")
    if d < Decimal("0") or d > Decimal("100"):
        raise ValueError("Score must be between 0 and 100.")
    return d


def validate_exam_score(raw_value) -> float:
    """
    Strictly validate a percentage/examination score in [0, 100].
    Raises ValueError on None, boolean, non-numeric, NaN/Inf, negative, or >100 inputs.
    """
    d = _parse_exam_score_decimal(raw_value)
    return float(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def evaluate_grade(marks, scale: str = SCALE_ECZ_CBC) -> dict:
    """
    Evaluate a percentage score [0, 100] against the requested ECZ grading scale
    ('ECZ_CBC' 1–5 or 'ECZ_GCE' 1–9) using single-step Decimal ROUND_HALF_UP rounding.
    Raises ValueError if marks is non-None and outside [0, 100].
    """
    norm_scale = normalize_grading_scale(scale) or SCALE_ECZ_CBC
    scale_label = "ECZ GCE (1–9)" if norm_scale == SCALE_ECZ_GCE else "ECZ CBC (1–5)"
    if marks is None:
        return {
            "grade": "N/A",
            "description": "Not Graded",
            "broad_category": "Not Graded",
            "scale": norm_scale,
            "scale_label": scale_label,
            "is_pass": False,
            "is_credit_or_better": False,
        }

    score_dec = _parse_exam_score_decimal(marks)
    rounded = int(score_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    rounded = max(0, min(100, rounded))

    bands = ECZ_GCE_BANDS if norm_scale == SCALE_ECZ_GCE else ECZ_CBC_BANDS
    for low, high, grade, desc, broad in bands:
        if low <= rounded <= high:
            is_credit = (int(grade) <= 6) if norm_scale == SCALE_ECZ_GCE else (int(grade) <= 3)
            return {
                "grade": grade,
                "description": desc,
                "broad_category": broad,
                "scale": norm_scale,
                "scale_label": scale_label,
                "is_pass": rounded >= 40,
                "is_credit_or_better": is_credit,
            }

    last = bands[-1]
    return {
        "grade": last[2],
        "description": last[3],
        "broad_category": last[4],
        "scale": norm_scale,
        "scale_label": scale_label,
        "is_pass": False,
        "is_credit_or_better": False,
    }


def calculate_grade(marks, scale: str = SCALE_ECZ_CBC) -> str:
    """Return the ECZ grade string ('1'..'5' for CBC, '1'..'9' for GCE, or 'N/A' for None)."""
    return evaluate_grade(marks, scale=scale)["grade"]


_ECZ_ENGLISH_LANGUAGE_CODES = {"1121", "1121/1", "1121/2", "ENG1121"}
_ECZ_LITERATURE_CODES = {"2011", "2011/1", "2011/2"}


def is_english_language_subject(subject_name: str | None, subject_code: str | None = None) -> bool:
    """
    Identify compulsory ECZ English Language (syllabus 1121) conservatively without
    confusing Literature in English (2011) or ambiguous custom subject names.
    """
    code_norm = (subject_code or "").strip().upper().replace(" ", "")
    if code_norm in _ECZ_LITERATURE_CODES:
        return False
    name_norm = " ".join((subject_name or "").strip().lower().split())
    if "literature" in name_norm:
        return False
    if code_norm in _ECZ_ENGLISH_LANGUAGE_CODES:
        return True
    return name_norm in ("english language", "english", "english lang", "english language (1121)")


def assess_school_certificate_qualification(
    subject_entries: list[dict] | None,
    *,
    scale: str = SCALE_ECZ_GCE,
    single_sitting_verified: bool = False,
) -> dict:
    """
    Assess official ECZ School Certificate qualification separately from:
      1. Individual subject grades, and
      2. Simple best-six grade-point sums.

    Official ECZ School Certificate single-sitting conditions (exams-council.org.zm):
      - Option 1: Pass (Grade 1–8) in >= 6 eligible subjects including English Language,
                  with Credit or better (Grade 1–6) in >= 1 of them, at one single sitting.
      - Option 2: Pass (Grade 1–8) in >= 5 eligible subjects including English Language,
                  with Credit or better (Grade 1–6) in >= 2 of them, at one single sitting.

    Never fabricates missing subjects or assumes unverified school subjects are ECZ-eligible.
    """
    norm_scale = normalize_grading_scale(scale) or SCALE_ECZ_CBC
    if norm_scale != SCALE_ECZ_GCE:
        return {
            "applicable": False,
            "status": "not_applicable",
            "qualified": None,
            "reason_code": "NOT_GCE_SCALE",
            "label": "Not Applicable (CBC Scale)",
            "message": "Official ECZ School Certificate qualification assessment applies only to ECZ GCE / School Certificate (1–9) records.",
            "passes_count": 0,
            "credits_count": 0,
            "english_identified": False,
            "english_passed": None,
            "single_sitting": None,
            "eligibility_verified": False,
        }

    entries = [e for e in (subject_entries or []) if isinstance(e, dict) and e.get("marks") is not None]
    if not entries:
        return {
            "applicable": True,
            "status": "verification_required",
            "qualified": None,
            "reason_code": "NO_RESULTS",
            "label": "Verification Required",
            "message": "Qualification assessment requires examination eligibility verification (no graded subjects recorded).",
            "passes_count": 0,
            "credits_count": 0,
            "english_identified": False,
            "english_passed": None,
            "single_sitting": None,
            "eligibility_verified": False,
        }

    # Check whether results come from multiple examination sittings / exam records
    sitting_keys = set()
    for e in entries:
        sk = e.get("sitting_key")
        if sk is None and e.get("exam_id") is not None:
            sk = f"exam:{e.get('exam_id')}"
        elif sk is None and e.get("exam_year") is not None:
            sk = f"year:{e.get('exam_year')}:{e.get('exam_sitting', '')}"
        if sk is not None:
            sitting_keys.add(str(sk))

    if len(sitting_keys) > 1:
        return {
            "applicable": True,
            "status": "verification_required",
            "qualified": None,
            "reason_code": "MULTIPLE_SITTINGS",
            "label": "Single-Sitting Verification Required",
            "message": (
                "Qualification assessment requires examination eligibility verification "
                "(results span multiple examination sittings; ECZ School Certificate requires qualifying at one single sitting)."
            ),
            "passes_count": 0,
            "credits_count": 0,
            "english_identified": False,
            "english_passed": None,
            "single_sitting": False,
            "eligibility_verified": False,
        }

    # Deduplicate by subject (never count two rows of the same subject as two distinct ECZ subjects)
    deduped: list[dict] = []
    seen_subj_keys: set[str] = set()
    for idx, e in enumerate(entries):
        if e.get("is_eligible") is False:
            continue
        sid = e.get("subject_id")
        sname = " ".join(str(e.get("subject_name") or e.get("subject") or "").strip().lower().split())
        key = f"id:{sid}" if sid is not None else (f"name:{sname}" if sname else f"row:{idx}")
        if key in seen_subj_keys:
            return {
                "applicable": True,
                "status": "verification_required",
                "qualified": None,
                "reason_code": "DUPLICATE_SUBJECT_ENTRIES",
                "label": "Verification Required",
                "message": (
                    "Qualification assessment requires examination eligibility verification "
                    "(duplicate subject entries detected across records)."
                ),
                "passes_count": 0,
                "credits_count": 0,
                "english_identified": False,
                "english_passed": None,
                "single_sitting": None,
                "eligibility_verified": False,
            }
        seen_subj_keys.add(key)
        g_info = evaluate_grade(e["marks"], scale=SCALE_ECZ_GCE)
        grade_num = int(g_info["grade"])
        is_eng = (
            bool(e["is_english_language"])
            if isinstance(e.get("is_english_language"), bool)
            else is_english_language_subject(
                e.get("subject_name") or e.get("subject"),
                e.get("subject_code") or e.get("code"),
            )
        )
        deduped.append({
            "grade_num": grade_num,
            "is_pass": grade_num <= 8,
            "is_credit": grade_num <= 6,
            "is_english": is_eng,
            "eligibility_explicit": e.get("is_eligible") is True,
        })

    total_subjects = len(deduped)
    passes_count = sum(1 for d in deduped if d["is_pass"])
    credits_count = sum(1 for d in deduped if d["is_credit"])
    eng_rows = [d for d in deduped if d["is_english"]]
    english_identified = len(eng_rows) == 1
    english_passed = eng_rows[0]["is_pass"] if english_identified else None
    all_eligibility_verified = bool(deduped) and all(d["eligibility_explicit"] for d in deduped) and bool(single_sitting_verified)

    if total_subjects < 5:
        return {
            "applicable": True,
            "status": "verification_required",
            "qualified": None,
            "reason_code": "INSUFFICIENT_SUBJECTS",
            "label": "Verification Required",
            "message": (
                "Qualification assessment requires examination eligibility verification "
                f"(only {total_subjects} graded subject(s) recorded; at least 5 eligible subjects at one sitting are required)."
            ),
            "passes_count": passes_count,
            "credits_count": credits_count,
            "english_identified": english_identified,
            "english_passed": english_passed,
            "single_sitting": len(sitting_keys) <= 1,
            "eligibility_verified": all_eligibility_verified,
        }

    if not english_identified:
        return {
            "applicable": True,
            "status": "verification_required",
            "qualified": None,
            "reason_code": "ENGLISH_NOT_IDENTIFIED",
            "label": "Verification Required",
            "message": (
                "Qualification assessment requires examination eligibility verification "
                "(compulsory English Language subject is not unambiguously identified in recorded subjects)."
            ),
            "passes_count": passes_count,
            "credits_count": credits_count,
            "english_identified": False,
            "english_passed": None,
            "single_sitting": len(sitting_keys) <= 1,
            "eligibility_verified": all_eligibility_verified,
        }

    if not english_passed:
        return {
            "applicable": True,
            "status": "not_qualified" if all_eligibility_verified else "does_not_meet_criteria",
            "qualified": False,
            "reason_code": "ENGLISH_NOT_PASSED",
            "label": "Does Not Meet School Certificate Criteria",
            "message": (
                "Does not meet official ECZ School Certificate criteria on recorded marks "
                "(compulsory English Language received Grade 9 — Fail / Unsatisfactory; Grade 1–8 pass required)."
            ),
            "passes_count": passes_count,
            "credits_count": credits_count,
            "english_identified": True,
            "english_passed": False,
            "single_sitting": len(sitting_keys) <= 1,
            "eligibility_verified": all_eligibility_verified,
        }

    meets_option_1 = passes_count >= 6 and credits_count >= 1
    meets_option_2 = passes_count >= 5 and credits_count >= 2

    if not (meets_option_1 or meets_option_2):
        return {
            "applicable": True,
            "status": "not_qualified" if all_eligibility_verified else "does_not_meet_criteria",
            "qualified": False,
            "reason_code": "PASS_CREDIT_THRESHOLD_NOT_MET",
            "label": "Does Not Meet School Certificate Criteria",
            "message": (
                "Does not meet official ECZ School Certificate pass/credit criteria on recorded marks "
                f"({passes_count} pass(es), {credits_count} credit(s); requires >=6 passes incl. English with >=1 credit, "
                "or >=5 passes incl. English with >=2 credits)."
            ),
            "passes_count": passes_count,
            "credits_count": credits_count,
            "english_identified": True,
            "english_passed": True,
            "single_sitting": len(sitting_keys) <= 1,
            "eligibility_verified": all_eligibility_verified,
        }

    if all_eligibility_verified:
        route_code = "QUALIFIED_OPTION_1" if meets_option_1 else "QUALIFIED_OPTION_2"
        return {
            "applicable": True,
            "status": "qualified",
            "qualified": True,
            "reason_code": route_code,
            "label": "Meets ECZ School Certificate Criteria",
            "message": (
                f"Meets official ECZ School Certificate qualification criteria "
                f"({passes_count} passes incl. English Language, {credits_count} credit(s) at one verified sitting)."
            ),
            "passes_count": passes_count,
            "credits_count": credits_count,
            "english_identified": True,
            "english_passed": True,
            "single_sitting": True,
            "eligibility_verified": True,
        }

    # Standard school database records lack official ECZ subject-group eligibility & candidate entry metadata:
    # never claim School Certificate award without verified subject eligibility.
    return {
        "applicable": True,
        "status": "verification_required",
        "qualified": None,
        "reason_code": "ELIGIBILITY_VERIFICATION_REQUIRED",
        "label": "Eligibility Verification Required",
        "message": (
            "Qualification assessment requires examination eligibility verification "
            f"(recorded school marks show {passes_count} passes incl. English Language and {credits_count} credit(s), "
            "but official ECZ subject eligibility and single-sitting candidate registration are not verified)."
        ),
        "passes_count": passes_count,
        "credits_count": credits_count,
        "english_identified": True,
        "english_passed": True,
        "single_sitting": len(sitting_keys) <= 1,
        "eligibility_verified": False,
    }


def calculate_overall_performance(
    marks_list,
    scale: str = SCALE_ECZ_CBC,
    *,
    subject_entries: list[dict] | None = None,
    single_sitting_verified: bool = False,
) -> dict:
    """
    Compute clearly defined overall report-card academic performance while separating:
      1. Subject/average grade evaluation (`final_grade`, `final_grade_description`),
      2. Simple best-six grade-point sum (`best_six_points` — purely an arithmetic sum of lowest 6
         numeric subject grades for GCE single-sitting summaries, never Certificate qualification), and
      3. Official ECZ School Certificate qualification assessment (`qualification`).
    """
    norm_scale = normalize_grading_scale(scale) or SCALE_ECZ_CBC
    scale_label = "ECZ GCE (1–9)" if norm_scale == SCALE_ECZ_GCE else "ECZ CBC (1–5)"
    valid_scores = [validate_exam_score(m) for m in (marks_list or []) if m is not None]
    count = len(valid_scores)

    qualification = assess_school_certificate_qualification(
        subject_entries if subject_entries is not None else [{"marks": s} for s in valid_scores],
        scale=norm_scale,
        single_sitting_verified=single_sitting_verified,
    )

    if count == 0:
        return {
            "subject_count": 0,
            "total_marks": 0.0,
            "average": 0.0,
            "final_grade": "—",
            "final_grade_description": "No Marks Recorded",
            "verdict": "PENDING",
            "is_pass": False,
            "scale": norm_scale,
            "scale_label": scale_label,
            "scale_note": get_grading_scale_note(norm_scale),
            "best_six_points": None,
            "best_six_label": "Best-6 Grade Points (School Summary)",
            "qualification": qualification,
        }

    total_dec = sum((Decimal(str(s)) for s in valid_scores), Decimal("0.00"))
    avg_dec = (total_dec / Decimal(count)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total_val = float(total_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    avg_val = float(avg_dec)

    eval_info = evaluate_grade(avg_val, scale=norm_scale)
    best_six = None
    if norm_scale == SCALE_ECZ_GCE and count >= 6:
        if qualification.get("reason_code") not in ("MULTIPLE_SITTINGS", "DUPLICATE_SUBJECT_ENTRIES"):
            subj_grades = sorted(int(evaluate_grade(s, scale=SCALE_ECZ_GCE)["grade"]) for s in valid_scores)
            best_six = sum(subj_grades[:6])

    return {
        "subject_count": count,
        "total_marks": total_val,
        "average": avg_val,
        "final_grade": eval_info["grade"],
        "final_grade_description": eval_info["description"],
        "verdict": "PASS" if eval_info["is_pass"] else "UNSATISFACTORY",
        "is_pass": eval_info["is_pass"],
        "scale": norm_scale,
        "scale_label": scale_label,
        "scale_note": get_grading_scale_note(norm_scale),
        "best_six_points": best_six,
        "best_six_label": "Best-6 Grade Points (School Summary)",
        "qualification": qualification,
    }


# ── School Logo URL Validation & Safe WeasyPrint URL Fetcher ─────────────────
_ALLOWED_REL_LOGO_PREFIXES = ("/static/", "/images/", "/assets/", "/api/avatars/")
_ALLOWED_LOGO_IMAGE_MIMES = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"}
_ALLOWED_REL_LOGO_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa", ".lan", ".corp")
_BLOCKED_EXACT_HOSTS = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "instance-data",
    "169.254.169.254",
    "100.100.100.200",
}
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_global_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True strictly for public, globally routable unicast IP addresses."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return False
    return bool(ip_obj.is_global)


def _validate_public_https_hostname(hostname: str) -> None:
    """Reject localhost, internal domains, and private/loopback/link-local/metadata IP literals."""
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Logo URL must include a valid hostname.")
    if host in _BLOCKED_EXACT_HOSTS or any(host.endswith(suf) for suf in _BLOCKED_HOST_SUFFIXES):
        raise ValueError("Logo URL cannot reference localhost, internal, or metadata hosts.")

    # Check if host is an IP literal (IPv4, IPv6, or integer-encoded IPv4)
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is None and host.isdigit():
        raise ValueError("Numeric IP hostnames are not permitted for logo URLs.")

    if ip_obj is not None:
        if not _is_global_public_ip(ip_obj):
            raise ValueError("Logo URL cannot target private, loopback, link-local, or reserved IP addresses.")
        return

    if "." not in host:
        raise ValueError("Logo URL hostname must be a fully qualified public domain.")


def validate_school_logo_url(raw_url: str | None) -> str:
    """
    Validate a school logo URL:
      - Empty/None returns '' (clears logo and renders school crest).
      - Application-relative paths must begin with '/static/', '/images/', '/assets/', or '/api/avatars/'
        with no '//' protocol-relative prefix, backslashes, or '..' traversal.
      - External URLs must use 'https://' on port 443 with no credentials and a public global host.
      - Rejects 'file:', 'javascript:', 'data:', 'http:', Windows/POSIX local paths, and internal/SSRF targets.
    """
    if raw_url is None:
        return ""
    s = str(raw_url).strip()
    if not s:
        return ""
    if len(s) > 300:
        raise ValueError("Logo URL must be 300 characters or fewer.")
    if any(ord(ch) < 32 or ch in ("\x7f", "\\") for ch in s):
        raise ValueError("Logo URL contains invalid characters or backslashes.")

    # Windows drive path check (e.g. C:/... or D:...)
    if len(s) >= 2 and s[0].isalpha() and s[1] == ":":
        raise ValueError("Local filesystem paths are not permitted as school logo URLs.")

    if s.startswith("/"):
        if s.startswith("//"):
            raise ValueError("Protocol-relative logo URLs ('//...') are not permitted. Use 'https://'.")
        parsed_rel = urllib.parse.urlsplit(s)
        if parsed_rel.scheme or parsed_rel.netloc:
            raise ValueError("Invalid application-relative logo path.")
        raw_segments = parsed_rel.path.split("/")
        if ".." in raw_segments or "." in raw_segments:
            raise ValueError("Path traversal segments are not permitted in logo paths.")
        norm_path = posixpath.normpath(parsed_rel.path)
        if not norm_path.startswith("/"):
            norm_path = "/" + norm_path
        if not any(norm_path.startswith(prefix) for prefix in _ALLOWED_REL_LOGO_PREFIXES):
            raise ValueError(
                "Relative logo paths must start with /static/, /images/, /assets/, or /api/avatars/."
            )
        if not norm_path.startswith("/api/avatars/"):
            _, ext = posixpath.splitext(norm_path.lower())
            if ext not in _ALLOWED_REL_LOGO_EXTS:
                raise ValueError("Relative logo path must reference a supported image file (.png, .jpg, .jpeg, .webp, .gif, .svg).")
        return norm_path

    parsed = urllib.parse.urlsplit(s)
    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise ValueError("External logo URLs must use 'https://' (unsafe schemes such as http:, file:, javascript:, and data: are rejected).")
    if parsed.username or parsed.password:
        raise ValueError("Logo URLs must not include embedded credentials.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Logo URL has an invalid port.") from exc
    if port not in (None, 443):
        raise ValueError("External logo URLs must use standard HTTPS port 443.")

    _validate_public_https_hostname(parsed.hostname or "")
    return s


def sanitize_school_logo_url_for_display(raw_url: str | None) -> str:
    """Return validated logo URL for safe template/API rendering, or '' if legacy stored value is unsafe."""
    try:
        return validate_school_logo_url(raw_url)
    except ValueError:
        return ""


class _NoRedirectHTTPRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP 3xx redirects during PDF image fetching to prevent open-redirect SSRF."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirects are disabled for report-card media fetching.", headers, fp)


def safe_weasyprint_url_fetcher(url: str, timeout: float = 3.0, ssl_context=None) -> dict:
    """
    Hardened WeasyPrint `url_fetcher` blocking SSRF, DNS-rebinding to private/internal IPs,
    HTTP redirects, and `file://` or arbitrary local filesystem reads.

    Narrowly permits validated base64 raster data URIs (image/png, image/jpeg, image/webp,
    <= 2 MB decoded, verified magic bytes & structure) for server-embedded report-card assets.
    """
    if isinstance(url, str) and url.strip().lower().startswith("data:"):
        import base64
        import binascii
        from services.report_card_assets import validate_report_card_image_bytes

        raw_data_uri = url.strip()
        m = re.match(r"^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=\s]+)$", raw_data_uri)
        if not m:
            raise ValueError("Only base64-encoded PNG, JPEG, or WEBP data URIs are permitted.")
        declared_mime = m.group(1).lower()
        b64_payload = re.sub(r"\s+", "", m.group(2))
        if not b64_payload:
            raise ValueError("Empty base64 image data URI.")
        # Fast pre-decode size guard (2 MB binary <= ~2.75 MB base64)
        if len(b64_payload) > 3 * 1024 * 1024:
            raise ValueError("Embedded data URI image exceeds the 2 MB limit.")
        try:
            decoded = base64.b64decode(b64_payload, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Invalid base64 encoding in image data URI.") from exc
        _, verified_mime = validate_report_card_image_bytes(
            decoded,
            expected_mime=declared_mime,
            max_bytes=2 * 1024 * 1024,
        )
        return {"string": decoded, "mime_type": verified_mime}

    validated = validate_school_logo_url(url)
    if not validated:
        raise ValueError("Empty media URL blocked by safe URL fetcher.")

    # 1. Safe application-relative static files (confined strictly to allowed app asset directories)
    if validated.startswith("/"):
        if validated.startswith("/api/"):
            raise ValueError("Dynamic API endpoints are not fetched directly by WeasyPrint.")
        root_path = current_app.root_path
        allowed_roots = [
            (
                "/static/",
                os.path.realpath(os.path.join(root_path, "static")),
            ),
            (
                "/images/",
                os.path.realpath(os.path.join(root_path, "images")),
            ),
            (
                "/assets/",
                os.path.realpath(os.path.join(root_path, "frontend", "dist", "assets")),
            ),
        ]
        for prefix, base_real in allowed_roots:
            if validated.startswith(prefix):
                rel_part = validated[len(prefix):].lstrip("/")
                candidate_real = os.path.realpath(os.path.join(base_real, *rel_part.split("/")))
                if os.path.commonpath([base_real, candidate_real]) != base_real:
                    raise ValueError("Blocked path traversal outside static directory.")
                if not os.path.isfile(candidate_real):
                    raise FileNotFoundError("Static logo file does not exist.")
                mime, _ = mimetypes.guess_type(candidate_real)
                if (mime or "").lower() not in (_ALLOWED_LOGO_IMAGE_MIMES | {"image/svg+xml"}):
                    raise ValueError("Disallowed static logo MIME type.")
                with open(candidate_real, "rb") as fh:
                    data = fh.read(2 * 1024 * 1024 + 1)
                if len(data) > 2 * 1024 * 1024:
                    raise ValueError("Logo image exceeds 2 MB limit.")
                return {"string": data, "mime_type": mime or "image/png"}
        raise ValueError("Relative path is outside allowed static media prefixes.")

    # 2. External HTTPS URL: resolve DNS and verify ALL resolved IPs are public/global
    parsed = urllib.parse.urlsplit(validated)
    host = parsed.hostname or ""
    port = parsed.port or 443
    try:
        addr_infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError("Unable to resolve logo hostname.") from exc

    if not addr_infos:
        raise ValueError("Logo hostname returned no network addresses.")
    for info in addr_infos:
        sockaddr = info[4]
        ip_str = sockaddr[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if not _is_global_public_ip(ip_obj):
            raise ValueError("Blocked DNS resolution to non-public IP address.")

    ctx = ssl_context or ssl.create_default_context()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        _NoRedirectHTTPRedirectHandler(),
    )
    req = urllib.request.Request(
        validated,
        headers={"User-Agent": "SchoolStacks-ReportCardRenderer/1.0", "Accept": "image/*"},
        method="GET",
    )
    with opener.open(req, timeout=timeout) as resp:
        raw_ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if raw_ct not in _ALLOWED_LOGO_IMAGE_MIMES:
            raise ValueError(f"Unsupported logo Content-Type '{raw_ct}'.")
        max_bytes = 2 * 1024 * 1024
        body = resp.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError("Remote logo image exceeds 2 MB size limit.")
        return {"string": body, "mime_type": raw_ct}


def _to_decimal_money(value) -> Decimal:
    """Safely convert numeric/DB float values to 2-decimal Decimal via str()."""
    if value is None or isinstance(value, bool):
        return Decimal("0.00")
    if isinstance(value, Decimal):
        if not value.is_finite():
            return Decimal("0.00")
        return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    try:
        d = Decimal(str(value).strip())
        if not d.is_finite():
            return Decimal("0.00")
        return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0.00")


def parse_zmw_amount(raw_value, *, allow_zero: bool = False) -> Decimal:
    """
    Strictly validate an incoming ZMW monetary value as a finite Decimal with at most
    two decimal places. Never silently rounds excess-precision inputs.
    Raises ValueError on malformed, non-numeric, boolean, negative, zero (unless allow_zero),
    or >2 decimal-place values.
    """
    if raw_value is None or isinstance(raw_value, bool):
        raise ValueError("A valid ZMW monetary amount is required.")
    s = str(raw_value).strip()
    if not s:
        raise ValueError("A valid ZMW monetary amount is required.")
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Invalid monetary amount format.") from exc
    if not d.is_finite():
        raise ValueError("Invalid monetary amount format.")
    exp = d.as_tuple().exponent
    if not isinstance(exp, int) or exp < -2:
        raise ValueError("ZMW monetary amounts cannot exceed two decimal places.")
    quantized = d.quantize(Decimal("0.01"))
    if allow_zero:
        if quantized < Decimal("0.00"):
            raise ValueError("Payment amount cannot be negative.")
    else:
        if quantized <= Decimal("0.00"):
            raise ValueError("Payment amount must be greater than K0.00.")
    return quantized


def amounts_match_zmw(remote_amount, expected_amount) -> bool:
    """
    Return True only when remote_amount is a valid positive ZMW amount (<= 2 decimal places)
    that equals expected_amount to the exact ngwee (0.01 ZMW).
    """
    try:
        r_dec = parse_zmw_amount(remote_amount, allow_zero=False)
        e_dec = parse_zmw_amount(
            _to_decimal_money(expected_amount) if isinstance(expected_amount, float) else expected_amount,
            allow_zero=False,
        )
    except ValueError:
        return False
    return r_dec == e_dec


STANDARD_FEE_CATEGORIES = (
    "Tuition",
    "Accommodation",
    "Sports",
    "Activities",
    "Examination",
    "Boarding",
    "Uniform",
    "PTA",
    "Other",
)

_CANONICAL_FEE_CATEGORY_MAP = {c.lower(): c for c in STANDARD_FEE_CATEGORIES}


def normalize_fee_category(raw_category) -> str:
    """
    Normalize a fee category name while permitting custom school-approved categories.
    Empty/None defaults to 'Tuition'. Standard categories use canonical casing.
    """
    if raw_category is None:
        return "Tuition"
    cleaned = " ".join(str(raw_category).strip().split())
    if not cleaned:
        return "Tuition"
    if len(cleaned) > 50:
        raise ValueError("Fee category name must be 50 characters or fewer.")
    return _CANONICAL_FEE_CATEGORY_MAP.get(cleaned.lower(), cleaned)


def get_class_term_fee_structures(school_id: int, class_id: int | None, term_id: int | None, *, active_only: bool = True):
    """Return all FeeStructure rows for a given (school_id, class_id, term_id), ordered deterministically."""
    from models import FeeStructure

    if not school_id or not class_id or not term_id:
        return []
    q = FeeStructure.query.filter(
        FeeStructure.school_id == school_id,
        FeeStructure.class_id == class_id,
        FeeStructure.term_id == term_id,
    )
    if active_only:
        q = q.filter(db.or_(FeeStructure.is_active.is_(True), FeeStructure.is_active.is_(None)))
    return q.order_by(FeeStructure.id.asc()).all()


def get_student_term_fee_summary(student_id: int, term_id: int, school_id: int | None = None) -> dict:
    """
    Compute the complete multi-category fee breakdown, total payable, total completed payments,
    and remaining balance for a student in a given term using exact Decimal arithmetic.
    Never modifies historical Payment rows.
    """
    from models import Student, Payment

    if school_id is None:
        school_id = get_current_school_id(required=True)

    student = Student.query.filter_by(id=student_id, school_id=school_id).first()
    if not student:
        return {
            "total_fees": 0.0,
            "amount_paid": 0.0,
            "balance": 0.0,
            "credit_amount": 0.0,
            "net_balance": 0.0,
            "categories": [],
        }

    fee_rows = get_class_term_fee_structures(school_id, student.class_id, term_id, active_only=True)

    categories = []
    fee_total_dec = Decimal("0.00")
    for f in fee_rows:
        amt_dec = _to_decimal_money(f.amount)
        fee_total_dec += amt_dec
        cat_label = normalize_fee_category(getattr(f, "category", None))
        categories.append({
            "id": f.id,
            "category": cat_label,
            "name": (getattr(f, "name", None) or f"{cat_label} Fee").strip(),
            "amount": float(amt_dec),
            "description": getattr(f, "description", None) or "",
            "due_date": f.due_date.isoformat() if getattr(f, "due_date", None) else None,
        })

    # Always retrieve completed payments, even when all fee categories are archived or none exist.
    completed_payments = (
        db.session.query(Payment.amount_paid)
        .filter(
            Payment.school_id == school_id,
            Payment.student_id == student_id,
            Payment.term_id == term_id,
            db.or_(Payment.status == "completed", Payment.status.is_(None)),
        )
        .all()
    )
    total_paid_dec = sum(
        (_to_decimal_money(row[0]) for row in completed_payments),
        Decimal("0.00"),
    )
    fee_total_dec = fee_total_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total_paid_dec = total_paid_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    net_dec = (fee_total_dec - total_paid_dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    # Outstanding payable balance is never negative (0.00 when active fee total <= completed payments),
    # while historical payments and any resulting credit remain explicitly reported.
    payable_balance_dec = max(Decimal("0.00"), net_dec)
    credit_dec = max(Decimal("0.00"), (total_paid_dec - fee_total_dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    return {
        "total_fees": float(fee_total_dec),
        "amount_paid": float(total_paid_dec),
        "balance": float(payable_balance_dec),
        "credit_amount": float(credit_dec),
        "net_balance": float(net_dec),
        "categories": categories,
    }


def calculate_balance(student_id, term_id, school_id=None):
    """
    Calculate outstanding fee balance for a student in a specific term and school
    by summing all active FeeStructure categories for the student's class and term
    minus all completed payments (exact 2-decimal ZMW arithmetic).
    """
    return get_student_term_fee_summary(student_id, term_id, school_id=school_id)["balance"]


def generate_unique_reference(school_id=None):
    """Generate a unique, collision-resistant receipt reference (RCT-xxxxx)."""
    from models import Payment

    if school_id is None:
        school_id = get_current_school_id(required=False)

    for _ in range(50):
        digits = secrets.randbelow(90000) + 10000
        ref = f"RCT-{digits}"
        q = Payment.query.filter_by(reference=ref)
        if school_id is not None:
            q = q.filter_by(school_id=school_id)
        if not q.first():
            return ref

    # Fallback with hex suffix if 5-digit space is dense
    return f"RCT-{secrets.token_hex(4).upper()}"


def allowed_file(filename):
    exts = current_app.config.get("ALLOWED_EXTENSIONS", set())
    return "." in filename and filename.rsplit(".", 1)[1].lower() in exts


def send_notification(
    user_id,
    school_id_or_msg,
    message=None,
    notif_type=None,
    *,
    entity_type=None,
    entity_id=None,
    destination=None,
    destination_params=None,
):
    """
    Queue a notification (caller must commit).
    Supports both 4-arg (user_id, school_id, message, notif_type)
    and legacy 3-arg (user_id, message, notif_type) call signatures,
    plus optional structured destination metadata (zero-migration).
    """
    from models import Notification
    from services.notifications import build_notification_metadata, encode_notification_message

    if notif_type is None and message is not None:
        # Called as send_notification(user_id, message, notif_type)
        notif_type = message
        message = school_id_or_msg
        school_id = get_current_school_id(required=True)
    else:
        school_id = school_id_or_msg

    metadata = build_notification_metadata(
        entity_type=entity_type,
        entity_id=entity_id,
        destination=destination,
        destination_params=destination_params,
    )
    stored_message = encode_notification_message(message or "", metadata)

    n = Notification(
        user_id=user_id,
        school_id=school_id,
        message=stored_message,
        type=notif_type,
    )
    db.session.add(n)


def check_fee_reminders():
    """Iterate active schools and create fee reminder notifications for students with balances."""
    from models import School, Student, User, Term

    for school in School.query.filter_by(is_active=True).all():
        students = Student.query.filter_by(school_id=school.id).all()
        terms = Term.query.filter_by(school_id=school.id, is_active=True).all()
        for student in students:
            user = User.query.filter_by(
                school_id=school.id, username=student.admission_no
            ).first()
            if not user:
                continue
            for term in terms:
                balance = calculate_balance(student.id, term.id, school.id)
                if balance > 0:
                    send_notification(
                        user.id,
                        school.id,
                        f"Outstanding balance of K{balance:.2f} for {term.name}",
                        "fee",
                        entity_type="fee",
                        entity_id=term.id,
                        destination_params={"term_id": term.id},
                    )
    db.session.commit()


# ── Email helpers ─────────────────────────────────────────────────
def send_verification_email(user):
    """Send email verification link."""
    from extensions import mail
    from flask_mail import Message
    from itsdangerous import URLSafeTimedSerializer

    s = URLSafeTimedSerializer(current_app.config["SECRET_KEY"])
    token = s.dumps(user.email, salt="email-verify")
    link = url_for("onboarding.verify_email", token=token, _external=True)
    msg = Message(
        subject="Verify your EduManage account",
        recipients=[user.email],
        html=f"""
        <h2>Welcome to EduManage!</h2>
        <p>Click the link below to verify your email address:</p>
        <a href="{link}" style="background:#0f1f3d;color:#fff;padding:12px 24px;
        border-radius:8px;text-decoration:none;font-weight:bold;">
        Verify Email
        </a>
        <p>This link expires in 24 hours.</p>
        """,
    )
    mail.send(msg)


def verify_email_token(token, max_age=86400):
    from itsdangerous import URLSafeTimedSerializer, SignatureExpired, BadSignature

    s = URLSafeTimedSerializer(current_app.config["SECRET_KEY"])
    try:
        email = s.loads(token, salt="email-verify", max_age=max_age)
        return email
    except (SignatureExpired, BadSignature):
        return None


# ── Plan limit enforcement ─────────────────────────────────────────
def check_plan_limit(resource: str):
    """
    Check whether the current school has hit its plan limit.
    Locks the School row (`SELECT ... FOR UPDATE`) within the active transaction
    on PostgreSQL/Neon so concurrent registrations cannot race past the quota.
    resource: 'students' | 'teachers'
    Returns True if allowed, False if at limit.
    """
    from models import Student, Teacher, School

    school_id = get_current_school_id(required=False)
    if not school_id:
        return True
    school = (
        db.session.query(School)
        .filter_by(id=school_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if not school:
        return True

    limits = current_app.config["PLAN_LIMITS"]
    plan_limits = limits.get(school.plan, limits["free"])
    limit = plan_limits.get(resource, 0)

    if resource == "students":
        count = Student.query.filter_by(school_id=school.id).count()
    elif resource == "teachers":
        count = Teacher.query.filter_by(school_id=school.id).count()
    else:
        return True

    return count < limit


def plan_feature_required(min_plan: str):
    """
    Decorator: blocks a route if the school's plan is below min_plan.
    Order: free < starter < growth < enterprise
    - Superadmins retain full administrative access.
    - API routes (/api/* or JSON requests) receive a 403 JSON response.
    - HTML routes redirect to the billing plans page.
    """
    plan_order = ["free", "starter", "growth", "enterprise"]

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            from flask import jsonify, request
            from models import School

            if current_user.is_authenticated and getattr(current_user, "is_superadmin", False):
                return f(*args, **kwargs)

            school = getattr(g, "school", None)
            if not school and current_user.is_authenticated and current_user.school_id:
                school = db.session.get(School, current_user.school_id)
            if not school:
                if request.path.startswith("/api/") or request.is_json:
                    return jsonify({"error": "School workspace required.", "code": "SCHOOL_REQUIRED"}), 403
                abort(403)

            plan_key = (school.plan or "free").strip().lower()
            current_idx = plan_order.index(plan_key) if plan_key in plan_order else 0
            required_idx = plan_order.index(min_plan) if min_plan in plan_order else 0

            if current_idx < required_idx:
                msg = f"This feature requires the {min_plan.title()} plan or higher."
                if request.path.startswith("/api/") or request.is_json:
                    return jsonify({
                        "error": msg,
                        "code": "PLAN_UPGRADE_REQUIRED",
                        "required_plan": min_plan,
                        "current_plan": plan_key,
                    }), 403
                flash(msg, "warning")
                return redirect(url_for("billing.plans"))

            return f(*args, **kwargs)

        return wrapper

    return decorator


# ── Role decorators ───────────────────────────────────────────────
def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated:
            flash("Admin access required.", "danger")
            return redirect(url_for("auth.login"))
        if current_user.role not in ("admin", "superadmin"):
            abort(403)
        if current_user.role == "admin" and not current_user.school_id:
            abort(403)
        return f(*args, **kwargs)

    return decorated


def teacher_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated:
            flash("Teacher access required.", "danger")
            return redirect(url_for("auth.login"))
        if current_user.role != "teacher" or not current_user.school_id:
            abort(403)
        return f(*args, **kwargs)

    return decorated


def student_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated:
            flash("Student access required.", "danger")
            return redirect(url_for("auth.login"))
        if current_user.role != "student" or not current_user.school_id:
            abort(403)
        return f(*args, **kwargs)

    return decorated


def parent_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated:
            flash("Parent access required.", "danger")
            return redirect(url_for("auth.login"))
        if current_user.role != "parent" or not current_user.school_id:
            abort(403)
        return f(*args, **kwargs)

    return decorated


def superadmin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_superadmin:
            abort(403)
        return f(*args, **kwargs)

    return decorated


def record_activity(
    category: str,
    event_type: str,
    description: str,
    *,
    school_id: int | None = None,
    actor_user=None,
    actor_username: str | None = None,
    actor_role: str | None = None,
    status: str = "success",
    target_type: str | None = None,
    target_id: str | int | None = None,
    metadata: dict | None = None,
    commit: bool = False,
):
    """
    Record a structured audit/activity event in activity_logs and update
    the target school's last_activity_at timestamp.
    """
    import json
    from models import ActivityLog, School, utc_now

    now = utc_now()
    user_obj = actor_user
    if user_obj is None and current_user and getattr(current_user, "is_authenticated", False):
        user_obj = current_user

    resolved_user_id = getattr(user_obj, "id", None) if user_obj else None
    resolved_username = actor_username or (getattr(user_obj, "username", None) if user_obj else "system")
    resolved_role = actor_role or (getattr(user_obj, "role", None) if user_obj else "system")

    if school_id is None and user_obj and getattr(user_obj, "school_id", None):
        school_id = user_obj.school_id

    entry = ActivityLog(
        school_id=school_id,
        actor_user_id=resolved_user_id,
        actor_username=resolved_username,
        actor_role=resolved_role,
        category=category,
        event_type=event_type,
        status=status,
        description=description,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        metadata_json=json.dumps(metadata) if metadata else None,
        created_at=now,
    )
    db.session.add(entry)

    if school_id is not None:
        school = db.session.get(School, school_id)
        if school:
            school.last_activity_at = now

    if commit:
        db.session.commit()

    return entry


def find_user_for_login(identifier: str, school_subdomain: str | None = None, target_school=None):
    """
    Look up a user attempting to sign in by username OR email address.
    Supports case-insensitive matching for usernames, emails, and the platform superadmin.

    Resolution order:
    1. Superadmin Check (by username 'superadmin' OR by superadmin email):
       Superadmin is a platform-wide role (school_id=None). If identifier matches 'superadmin'
       or any registered superadmin email, or the configured SUPERADMIN_EMAIL env variable,
       resolve to the platform superadmin regardless of whether a school is selected in the UI.
    2. School-scoped lookup:
       If target_school or school_subdomain is specified, look up within that school by
       username (case-insensitive) or email (case-insensitive).
    3. Single-school convenience fallback:
       If no school was specified and only 1 active school exists in the system, search that school.
    4. Global fallback across users:
       If no school was specified and no user was found yet, search all users by email or username.
    """
    from models import User, School

    if not identifier:
        return None

    clean_id = identifier.strip()
    id_lower = clean_id.lower()

    # 1. Platform Superadmin resolution (by username 'superadmin' OR by superadmin email)
    sa_email_env = (
        os.environ.get("SUPERADMIN_EMAIL")
        or (current_app.config.get("SUPERADMIN_EMAIL") if current_app else "")
        or ""
    ).strip().lower()

    if id_lower == "superadmin" or (sa_email_env and id_lower == sa_email_env):
        sa = User.query.filter_by(role="superadmin").first()
        if sa:
            return sa

    # Check if this identifier matches any existing superadmin's email directly
    sa_by_email = User.query.filter(
        User.role == "superadmin",
        func.lower(User.email) == id_lower
    ).first()
    if sa_by_email:
        return sa_by_email

    # Resolve target school
    resolved_school = target_school
    if not resolved_school and school_subdomain:
        clean_sub = school_subdomain.strip().lower()
        resolved_school = School.query.filter_by(subdomain=clean_sub, is_active=True).first()

    # 2. School-scoped lookup (username, email, student admission_no, or teacher staff_no — case-insensitive)
    if resolved_school:
        user = User.query.filter(
            User.school_id == resolved_school.id,
            (func.lower(User.username) == id_lower) | (func.lower(User.email) == id_lower)
        ).first()
        if user:
            return user

        # Fallback: Student lookup by admission_no within resolved school
        from models import Student, Teacher
        stu = Student.query.filter(
            Student.school_id == resolved_school.id,
            func.lower(Student.admission_no) == id_lower,
        ).first()
        if stu:
            if stu.user_id:
                u = User.query.filter_by(id=stu.user_id, school_id=resolved_school.id).first()
                if u:
                    return u
            u = User.query.filter_by(student_id=stu.id, school_id=resolved_school.id).first()
            if u:
                return u

        # Fallback: Teacher lookup by staff_no within resolved school
        tchr = Teacher.query.filter(
            Teacher.school_id == resolved_school.id,
            func.lower(Teacher.staff_no) == id_lower,
        ).first()
        if tchr and tchr.user_id:
            u = User.query.filter_by(id=tchr.user_id, school_id=resolved_school.id).first()
            if u:
                return u

    # 3. Single-school convenience fallback
    if not resolved_school:
        active_schools = School.query.filter_by(is_active=True).all()
        if len(active_schools) == 1:
            user = User.query.filter(
                User.school_id == active_schools[0].id,
                (func.lower(User.username) == id_lower) | (func.lower(User.email) == id_lower)
            ).first()
            if user:
                return user

    # 4. Global fallback across users (by email, username, or student admission_no)
    user = User.query.filter(
        (func.lower(User.username) == id_lower) | (func.lower(User.email) == id_lower)
    ).first()
    if user:
        return user

    from models import Student
    stu_global = Student.query.filter(func.lower(Student.admission_no) == id_lower).first()
    if stu_global:
        if stu_global.user_id:
            u = db.session.get(User, stu_global.user_id)
            if u:
                return u
        u = User.query.filter_by(student_id=stu_global.id).first()
        if u:
            return u
    return None


def handle_superadmin_recovery(data: dict | None = None, header_token: str | None = None) -> tuple[dict, int]:
    """
    Secure administrative recovery for the Platform Superadmin account.
    Requires server-side SUPERADMIN_RECOVERY_TOKEN in environment variables.

    Security & Idempotency:
    - Returns 403 Forbidden if SUPERADMIN_RECOVERY_TOKEN is not configured on the server.
    - Uses constant-time hmac.compare_digest to prevent timing attacks.
    - Updates or provisions the Superadmin account using server environment credentials
      (SUPERADMIN_PASSWORD or ADMIN_PASSWORD, and SUPERADMIN_EMAIL) or authorized payload data.
    - Password is encrypted using werkzeug generate_password_hash; never logged or returned in plain text.
    - Enforces must_change_password=True.
    - Emits a security audit record.
    """
    from models import User

    configured_token = (
        os.environ.get("SUPERADMIN_RECOVERY_TOKEN")
        or (current_app.config.get("SUPERADMIN_RECOVERY_TOKEN") if current_app else "")
        or ""
    ).strip()

    if not configured_token:
        return {
            "error": "Superadmin recovery is disabled. Configure SUPERADMIN_RECOVERY_TOKEN in server environment variables to enable recovery."
        }, 403

    payload = data or {}
    provided_token = (header_token or payload.get("recovery_token") or "").strip()

    if not provided_token or not hmac.compare_digest(provided_token, configured_token):
        record_activity(
            "security",
            "superadmin_recovery_failed",
            "Unauthorized attempt to invoke superadmin recovery endpoint (invalid or missing token).",
            status="failed",
            commit=True,
        )
        return {"error": "Invalid recovery token."}, 401

    new_password = (
        payload.get("new_password")
        or os.environ.get("SUPERADMIN_PASSWORD")
        or os.environ.get("ADMIN_PASSWORD")
    )
    if not new_password:
        return {
            "error": "No new password provided in payload, and neither SUPERADMIN_PASSWORD nor ADMIN_PASSWORD is set in server environment."
        }, 400

    target_email = (
        payload.get("email")
        or os.environ.get("SUPERADMIN_EMAIL")
        or (current_app.config.get("SUPERADMIN_EMAIL") if current_app else None)
        or "superadmin@edumanage.zm"
    ).strip().lower()

    # Locate existing superadmin
    sa = User.query.filter_by(role="superadmin").first()
    if not sa:
        sa = User.query.filter(func.lower(User.email) == target_email).first()

    if not sa:
        sa = User(
            school_id=None,
            username="superadmin",
            email=target_email,
            password_hash=generate_password_hash(new_password),
            role="superadmin",
            is_verified=True,
            must_change_password=True,
        )
        db.session.add(sa)
    else:
        sa.username = "superadmin"
        sa.email = target_email
        sa.password_hash = generate_password_hash(new_password)
        sa.is_verified = True
        sa.must_change_password = True

    db.session.commit()

    record_activity(
        "security",
        "superadmin_password_recovered",
        f"Superadmin account credentials securely recovered for '{target_email}'.",
        status="warning",
        commit=True,
    )

    return {
        "message": "Superadmin credentials recovered successfully.",
        "username": sa.username,
        "email": sa.email,
        "must_change_password": True,
    }, 200


# ── Shared CSV Formula-Injection Sanitization (Stage 7 WP-7-1) ─────────────────
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CSV_NEGATIVE_NUMBER_RE = re.compile(r"^-\d+(?:\.\d+)?$")
_CSV_LEADING_CONTROL_AND_SPACE_RE = re.compile(r"^[\x00-\x20]+")


def sanitize_csv_cell(value) -> str:
    """
    Safely format a CSV data cell and neutralize spreadsheet formula injection
    (DDE / Excel / LibreOffice formulas) for values whose leading content begins
    with '=', '+', '-', '@', TAB, or CR — including after leading whitespace or
    ASCII control characters — while preserving None/empty values, ordinary text,
    and legitimate numeric values (including negative numbers).
    """
    if value is None:
        return ""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()

    text = str(value)
    if not text:
        return ""

    # Preserve plain legitimate negative numbers (e.g. "-12", "-45.50")
    if _CSV_NEGATIVE_NUMBER_RE.fullmatch(text):
        return text

    effective = _CSV_LEADING_CONTROL_AND_SPACE_RE.sub("", text)
    if text[0] in _CSV_FORMULA_PREFIXES or (effective and effective[0] in _CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


