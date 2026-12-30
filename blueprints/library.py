"""
blueprints/library.py — Phase 0013 Physical Library Inventory API.

Scope: Physical books only (no borrowing/circulation or digital ebooks).
Provides school-isolated, role-authorized endpoints for:
  - Librarian permission delegation (Admin appoints/revokes existing staff accounts)
  - Library Dashboard & Accession Sequence configuration
  - Editable Categories & Hierarchical Shelf Locations
  - Book Catalogue (multi-author, ISBN-10/13 validation, cover images, archiving)
  - Individual Physical Copies & Concurrency-Safe Accession Numbers / Barcodes
  - Permanent Accession Register & 11 Library Reports (JSON + CSV export)
  - CSV & Pure-Python XLSX Inventory Import (template, preview, duplicate resolution, confirm)
  - Physical Stocktaking (scope locking, scanning, discrepancy review, completion, explicit reconciliation)
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import hmac
import io
import json
import re
import secrets
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from urllib.parse import urlparse

from flask import Blueprint, Response, current_app, jsonify, request, send_file
from flask_login import current_user, login_required
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from extensions import csrf, db, limiter
from utils import sanitize_csv_cell
from models import (
    ActivityLog,
    LibraryAccessionSequence,
    LibraryBook,
    LibraryBookCopy,
    LibraryCategory,
    LibraryLoan,
    LibraryShelf,
    LibraryStaffPermission,
    LibraryStocktake,
    LibraryStocktakeScan,
    Parent,
    ParentStudent,
    School,
    Student,
    Teacher,
    User,
    utc_now,
)
from services import storage_service
from utils import (
    get_current_school_id,
    parse_zmw_amount,
    record_activity,
    sanitize_school_logo_url_for_display,
    validate_school_logo_url,
)

library = Blueprint("library", __name__, url_prefix="/api/library")
csrf.exempt(library)

# ── Constants & Validation Tables ──────────────────────────────────────────────
ALLOWED_COPY_STATUSES = ("available", "issued", "under_repair", "damaged", "lost", "missing", "withdrawn")
MANUAL_COPY_STATUSES = ("available", "under_repair", "damaged", "lost", "missing", "withdrawn")
ALLOWED_COPY_CONDITIONS = ("new", "good", "fair", "poor", "damaged", "lost")
ALLOWED_LOAN_STATUSES = ("issued", "returned", "lost")
ALLOWED_RETURN_CONDITIONS = ("good", "damaged", "lost")
ALLOWED_ACQUISITION_TYPES = ("purchased", "donated", "transferred", "other")
ALLOWED_STOCKTAKE_SCOPES = ("all", "library", "section", "shelf", "category")
ALLOWED_STOCKTAKE_STATUSES = ("draft", "in_progress", "completed", "cancelled")


def _normalize_library_origin_host_port(scheme: str, hostname: str | None, port: int | None) -> str | None:
    host = (hostname or "").strip().lower()
    if not host:
        return None
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return host
    return f"{host}:{port}"


def _is_allowed_library_origin_url(raw_url: str, *, is_prod: bool, allowed_hosts: set[str]) -> bool:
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
    norm = _normalize_library_origin_host_port(scheme, parsed.hostname, port)
    return bool(norm and norm in allowed_hosts)


@library.before_request
def _enforce_library_same_origin():
    """
    Enforce same-origin Origin/Referer checks on state-changing Library API requests.
    In production (`IS_PRODUCTION=True`), Origin/Referer must use HTTPS.
    Origin takes strict precedence over Referer; reverse-proxy forwarded headers are never trusted.
    """
    if request.method not in ("POST", "PUT", "DELETE", "PATCH"):
        return None
    origin = (request.headers.get("Origin") or "").strip()
    referer = (request.headers.get("Referer") or "").strip()
    if not origin and not referer:
        return None

    is_prod = bool(current_app.config.get("IS_PRODUCTION"))
    req_scheme = "https" if is_prod else (request.scheme or "http").lower()
    req_parsed = urlparse(f"{req_scheme}://{request.host}")
    try:
        req_port = req_parsed.port
    except ValueError:
        req_port = None
    req_norm = _normalize_library_origin_host_port(req_scheme, req_parsed.hostname, req_port)

    allowed_hosts: set[str] = set()
    if req_norm:
        allowed_hosts.add(req_norm)
    if not is_prod:
        allowed_hosts.update({"localhost:5173", "127.0.0.1:5173"})

    check_url = origin if origin else referer
    if not _is_allowed_library_origin_url(check_url, is_prod=is_prod, allowed_hosts=allowed_hosts):
        return jsonify({
            "error": "Cross-origin or insecure state-changing request rejected.",
            "code": "INVALID_ORIGIN",
        }), 403
    return None

SUGGESTED_DEFAULT_CATEGORIES = (
    ("Mathematics", "MATH"),
    ("English", "ENG"),
    ("Science", "SCI"),
    ("Biology", "BIO"),
    ("Chemistry", "CHEM"),
    ("Physics", "PHY"),
    ("History", "HIST"),
    ("Geography", "GEO"),
    ("Literature", "LIT"),
    ("Languages", "LANG"),
    ("Religious Education", "RE"),
    ("Computer Studies", "CS"),
    ("Reference Books", "REF"),
    ("General Reading", "GEN"),
    ("Fiction", "FIC"),
    ("Non-fiction", "NFIC"),
)

MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED_BYTES = 12 * 1024 * 1024
MAX_IMPORT_ROWS = 2000
IMPORT_TOKEN_TTL_MINUTES = 30


# ── Permission Helpers ─────────────────────────────────────────────────────────

def user_is_active_librarian(user: User | None, school_id: int | None = None) -> bool:
    """Return True if user holds an active school-scoped Librarian appointment."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    sid = school_id or getattr(user, "school_id", None)
    if not sid:
        return False
    perm = LibraryStaffPermission.query.filter_by(
        school_id=sid,
        user_id=user.id,
        is_active=True,
    ).first()
    return perm is not None


def user_has_library_access(user: User | None, school_id: int | None = None) -> bool:
    """
    Authorized Library roles:
      - School Admin (own school)
      - Superadmin (platform oversight)
      - Staff/Teacher with an active LibraryStaffPermission for the school
    Teachers without permission, revoked librarians, students, and parents are denied.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if user.role == "superadmin":
        return True
    sid = school_id or getattr(user, "school_id", None)
    if not sid:
        return False
    if user.role == "admin":
        return user.school_id == sid
    if user.role in ("student", "parent"):
        return False
    return user_is_active_librarian(user, sid)


def _require_library_access():
    """Verify authentication, school context, and Admin/Librarian authorization."""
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
    school_id = get_current_school_id(required=False)
    if not school_id or not user_has_library_access(current_user, school_id):
        return None, (
            jsonify({
                "error": "Library access requires School Administrator or active Librarian permission.",
                "code": "LIBRARY_FORBIDDEN",
            }),
            403,
        )
    return school_id, None


def _require_library_admin():
    """Verify School Admin (or Superadmin) for appointing/revoking librarians."""
    if not current_user.is_authenticated:
        return None, (jsonify({"error": "Authentication required.", "code": "UNAUTHORIZED"}), 401)
    if current_user.role == "superadmin":
        sid = request.args.get("school_id", type=int) or current_user.school_id
        if not sid:
            first_school = School.query.order_by(School.id.asc()).first()
            sid = first_school.id if first_school else None
        return sid, None
    if current_user.role != "admin":
        return None, (
            jsonify({
                "error": "Only a School Administrator can manage Librarian permissions.",
                "code": "ADMIN_REQUIRED",
            }),
            403,
        )
    school_id = get_current_school_id(required=False)
    if not school_id:
        return None, (jsonify({"error": "School context required."}), 403)
    return school_id, None


# ── Validation & Formatting Helpers ────────────────────────────────────────────

def validate_isbn_10(raw: str | None) -> str | None:
    """Validate and normalize ISBN-10 (returns clean 10-char string or None if blank)."""
    if raw is None or not str(raw).strip():
        return None
    cleaned = re.sub(r"[\s-]+", "", str(raw).strip()).upper()
    if len(cleaned) != 10 or not re.match(r"^[0-9]{9}[0-9X]$", cleaned):
        raise ValueError("Invalid ISBN-10 format. Expected 10 digits (last character may be X).")
    total = 0
    for i, ch in enumerate(cleaned):
        val = 10 if ch == "X" else int(ch)
        total += (10 - i) * val
    if total % 11 != 0:
        raise ValueError("Invalid ISBN-10 checksum.")
    return cleaned


def validate_isbn_13(raw: str | None) -> str | None:
    """Validate and normalize ISBN-13 (returns clean 13-digit string or None if blank)."""
    if raw is None or not str(raw).strip():
        return None
    cleaned = re.sub(r"[\s-]+", "", str(raw).strip())
    if len(cleaned) != 13 or not cleaned.isdigit() or not cleaned.startswith(("978", "979")):
        raise ValueError("Invalid ISBN-13 format. Expected 13 digits starting with 978 or 979.")
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(cleaned))
    if total % 10 != 0:
        raise ValueError("Invalid ISBN-13 checksum.")
    return cleaned


def normalize_authors(raw_authors) -> tuple[list[str], str]:
    """Normalize single or multiple authors into (list[str], comma-joined string)."""
    if raw_authors is None:
        return [], ""
    if isinstance(raw_authors, list):
        items = [str(a).strip() for a in raw_authors if str(a).strip()]
    else:
        raw_str = str(raw_authors).strip()
        if not raw_str:
            return [], ""
        sep = ";" if ";" in raw_str else ","
        items = [p.strip() for p in raw_str.split(sep) if p.strip()]
    deduped = []
    seen = set()
    for a in items:
        clean = " ".join(a.split())[:120]
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            deduped.append(clean)
    return deduped, ", ".join(deduped)[:500]


def build_shelf_display_label(library_name: str, section: str | None, room: str | None, rack: str | None, shelf_code: str) -> str:
    parts = [p.strip() for p in (library_name, section, room, rack, shelf_code) if p and p.strip()]
    return " > ".join(parts)[:255]


def _parse_optional_date(raw, field_name: str = "Date") -> datetime.date | None:
    if raw is None or not str(raw).strip():
        return None
    s = str(raw).strip()[:10]
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{field_name} must be in YYYY-MM-DD format.") from exc


def _parse_optional_price(raw) -> Decimal | None:
    if raw is None or not str(raw).strip():
        return None
    return parse_zmw_amount(raw, allow_zero=True)


def _format_accession_number(prefix: str, seq_num: int, pad_width: int) -> str:
    clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "", (prefix or "LIB").strip().upper()) or "LIB"
    width = max(4, min(10, int(pad_width or 6)))
    return f"{clean_prefix}-{seq_num:0{width}d}"


def _allocate_next_accession_numbers(school_id: int, count: int = 1) -> list[str]:
    """
    Concurrency-safe accession number allocator.
    Must be called inside an active write transaction (with BEGIN IMMEDIATE on SQLite).
    Locks the school's LibraryAccessionSequence row (`SELECT ... FOR UPDATE`),
    ensures zero collisions with previously imported accession numbers,
    and monotonically increments next_number (never recycling withdrawn numbers).
    """
    seq = (
        db.session.query(LibraryAccessionSequence)
        .filter_by(school_id=school_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if not seq:
        seq = LibraryAccessionSequence(
            school_id=school_id,
            prefix="LIB",
            next_number=1,
            pad_width=6,
        )
        db.session.add(seq)
        db.session.flush()
        seq = (
            db.session.query(LibraryAccessionSequence)
            .filter_by(school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )

    allocated: list[str] = []
    cur_num = max(1, int(seq.next_number or 1))
    while len(allocated) < count:
        candidate = _format_accession_number(seq.prefix, cur_num, seq.pad_width)
        exists = (
            db.session.query(LibraryBookCopy.id)
            .filter_by(school_id=school_id, accession_number=candidate)
            .first()
        )
        cur_num += 1
        if not exists:
            allocated.append(candidate)

    seq.next_number = cur_num
    db.session.flush()
    return allocated


# ── Serializers ────────────────────────────────────────────────────────────────

def _serialize_category(cat: LibraryCategory, book_count: int | None = None) -> dict:
    payload = {
        "id": cat.id,
        "name": cat.name,
        "code": cat.code or "",
        "description": cat.description or "",
        "is_active": bool(cat.is_active),
        "created_at": cat.created_at.isoformat() if cat.created_at else None,
    }
    if book_count is not None:
        payload["book_count"] = book_count
    return payload


def _serialize_shelf(sh: LibraryShelf, copy_count: int | None = None) -> dict:
    payload = {
        "id": sh.id,
        "library_name": sh.library_name,
        "section": sh.section or "",
        "room": sh.room or "",
        "rack": sh.rack or "",
        "shelf_code": sh.shelf_code,
        "display_label": sh.display_label,
        "capacity": sh.capacity,
        "notes": sh.notes or "",
        "is_active": bool(sh.is_active),
        "created_at": sh.created_at.isoformat() if sh.created_at else None,
    }
    if copy_count is not None:
        payload["copy_count"] = copy_count
    return payload


def _serialize_copy(cp: LibraryBookCopy, include_book: bool = True) -> dict:
    book_obj = cp.book
    shelf_obj = cp.shelf
    reg_user = cp.registered_by
    payload = {
        "id": cp.id,
        "school_id": cp.school_id,
        "book_id": cp.book_id,
        "accession_number": cp.accession_number,
        "barcode": cp.barcode,
        "qr_code_id": cp.qr_code_id or cp.barcode,
        "acquisition_date": cp.acquisition_date.isoformat() if cp.acquisition_date else None,
        "acquisition_type": cp.acquisition_type or "purchased",
        "supplier_or_donor": cp.supplier_or_donor or "",
        "purchase_price": float(cp.purchase_price) if cp.purchase_price is not None else None,
        "currency": cp.currency or "ZMW",
        "condition": cp.condition or "good",
        "shelf_id": cp.shelf_id,
        "shelf_label": shelf_obj.display_label if shelf_obj else "Unassigned",
        "status": cp.status or "available",
        "notes": cp.notes or "",
        "is_archived": bool(cp.is_archived),
        "registered_by_user_id": cp.registered_by_user_id,
        "registered_by_name": reg_user.username if reg_user else "—",
        "registered_at": cp.registered_at.isoformat() if cp.registered_at else None,
    }
    if include_book and book_obj:
        try:
            authors_list = json.loads(book_obj.authors_json or "[]")
        except Exception:
            authors_list = []
        payload["book"] = {
            "id": book_obj.id,
            "title": book_obj.title,
            "subtitle": book_obj.subtitle or "",
            "isbn_10": book_obj.isbn_10 or "",
            "isbn_13": book_obj.isbn_13 or "",
            "authors": authors_list,
            "authors_text": book_obj.authors_text or "",
            "publisher": book_obj.publisher or "",
            "publication_year": book_obj.publication_year,
            "category_id": book_obj.category_id,
            "category_name": book_obj.category.name if book_obj.category else "Uncategorized",
            "classification_number": book_obj.classification_number or "",
        }
    return payload


def _serialize_book(book: LibraryBook, *, copy_stats: dict | None = None, copies: list[LibraryBookCopy] | None = None) -> dict:
    try:
        authors_list = json.loads(book.authors_json or "[]")
    except Exception:
        authors_list = []
    cover_url = None
    if book.cover_image_path:
        if book.cover_image_path.startswith(("http://", "https://", "/")):
            cover_url = sanitize_school_logo_url_for_display(book.cover_image_path) or None
        else:
            cover_url = f"/api/library/books/{book.id}/cover"

    payload = {
        "id": book.id,
        "school_id": book.school_id,
        "title": book.title,
        "subtitle": book.subtitle or "",
        "isbn_10": book.isbn_10 or "",
        "isbn_13": book.isbn_13 or "",
        "authors": authors_list,
        "authors_text": book.authors_text or "",
        "publisher": book.publisher or "",
        "publication_year": book.publication_year,
        "edition": book.edition or "",
        "language": book.language or "English",
        "category_id": book.category_id,
        "category_name": book.category.name if book.category else "Uncategorized",
        "subject_name": book.subject_name or "",
        "description": book.description or "",
        "cover_url": cover_url,
        "classification_number": book.classification_number or "",
        "is_archived": bool(book.is_archived),
        "created_by_user_id": book.created_by_user_id,
        "created_by_name": book.created_by.username if book.created_by else "—",
        "created_at": book.created_at.isoformat() if book.created_at else None,
        "updated_at": book.updated_at.isoformat() if book.updated_at else None,
    }
    if copy_stats is not None:
        payload["total_copies"] = copy_stats.get("total", 0)
        payload["available_copies"] = copy_stats.get("available", 0)
        payload["damaged_copies"] = copy_stats.get("damaged", 0)
        payload["lost_copies"] = copy_stats.get("lost", 0)
        payload["missing_copies"] = copy_stats.get("missing", 0)
        payload["withdrawn_copies"] = copy_stats.get("withdrawn", 0)
    if copies is not None:
        payload["copies"] = [_serialize_copy(c, include_book=False) for c in copies]
    return payload


def _serialize_stocktake(st: LibraryStocktake) -> dict:
    expected = int(st.expected_count or 0)
    scanned = int(st.scanned_count or 0)
    pct = round((scanned / expected) * 100, 1) if expected > 0 else (100.0 if st.status == "completed" else 0.0)
    return {
        "id": st.id,
        "school_id": st.school_id,
        "reference_code": st.reference_code,
        "title": st.title,
        "scope_type": st.scope_type,
        "scope_value": st.scope_value or "",
        "scope_label": st.scope_label,
        "status": st.status,
        "started_by_user_id": st.started_by_user_id,
        "started_by_name": st.started_by.username if st.started_by else "—",
        "completed_by_user_id": st.completed_by_user_id,
        "completed_by_name": st.completed_by.username if st.completed_by else None,
        "started_at": st.started_at.isoformat() if st.started_at else None,
        "completed_at": st.completed_at.isoformat() if st.completed_at else None,
        "expected_count": expected,
        "scanned_count": scanned,
        "missing_count": int(st.missing_count or 0),
        "unexpected_count": int(st.unexpected_count or 0),
        "damaged_count": int(st.damaged_count or 0),
        "progress_pct": min(100.0, pct),
        "notes": st.notes or "",
    }


def _csv_response(filename: str, headers: list[str], rows: list[list]) -> Response:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([sanitize_csv_cell(v) for v in row])
    resp = Response(buf.getvalue(), mimetype="text/csv; charset=utf-8")
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


# ══════════════════════════════════════════════════════════════════════════════
#  1. LIBRARIAN PERMISSION DELEGATION (ADMIN ONLY)
# ══════════════════════════════════════════════════════════════════════════════

@library.route("/librarians", methods=["GET"])
@login_required
def api_list_librarians():
    school_id, err = _require_library_admin()
    if err:
        return err

    perms = (
        LibraryStaffPermission.query.filter_by(school_id=school_id)
        .order_by(LibraryStaffPermission.is_active.desc(), LibraryStaffPermission.granted_at.desc())
        .all()
    )
    teachers = Teacher.query.filter_by(school_id=school_id, is_active=True).order_by(Teacher.first_name.asc()).all()
    active_user_ids = {p.user_id for p in perms if p.is_active}

    return jsonify({
        "librarians": [
            {
                "id": p.id,
                "user_id": p.user_id,
                "teacher_id": p.teacher_id,
                "username": p.user.username if p.user else "—",
                "full_name": (p.teacher.full_name if p.teacher else (p.user.username if p.user else "—")),
                "staff_no": p.teacher.staff_no if p.teacher else (p.user.username if p.user else "—"),
                "email": (p.teacher.email if p.teacher and p.teacher.email else (p.user.email if p.user else "")),
                "role_label": p.role_label,
                "is_active": bool(p.is_active),
                "granted_at": p.granted_at.isoformat() if p.granted_at else None,
                "granted_by": p.granted_by.username if p.granted_by else "—",
                "revoked_at": p.revoked_at.isoformat() if p.revoked_at else None,
                "revoked_by": p.revoked_by.username if p.revoked_by else None,
                "notes": p.notes or "",
            }
            for p in perms
        ],
        "eligible_staff": [
            {
                "teacher_id": t.id,
                "user_id": t.user_id,
                "staff_no": t.staff_no,
                "full_name": t.full_name,
                "email": t.email or "",
                "is_librarian": t.user_id in active_user_ids,
            }
            for t in teachers
            if t.user_id
        ],
    })


@library.route("/librarians", methods=["POST"])
@login_required
def api_appoint_librarian():
    school_id, err = _require_library_admin()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    user_id = data.get("user_id")
    teacher_id = data.get("teacher_id")
    notes = (data.get("notes") or "").strip()[:500] or None

    target_teacher = None
    target_user = None
    if teacher_id:
        try:
            tid = int(teacher_id)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid teacher_id."}), 400
        target_teacher = Teacher.query.filter_by(id=tid, school_id=school_id).first()
        if not target_teacher or not target_teacher.user_id:
            return jsonify({"error": "Staff member not found in your school."}), 404
        target_user = User.query.filter_by(id=target_teacher.user_id, school_id=school_id).first()
    elif user_id:
        try:
            uid = int(user_id)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid user_id."}), 400
        target_user = User.query.filter_by(id=uid, school_id=school_id).first()
        if target_user:
            target_teacher = Teacher.query.filter_by(user_id=target_user.id, school_id=school_id).first()
    else:
        return jsonify({"error": "Provide user_id or teacher_id to appoint as Librarian."}), 400

    if not target_user:
        return jsonify({"error": "Staff account not found in your school."}), 404
    if target_user.role in ("student", "parent", "superadmin"):
        return jsonify({"error": "Only existing school staff/teacher accounts can be appointed as Librarian."}), 400
    if target_teacher and not target_teacher.is_active:
        return jsonify({"error": "Cannot appoint an inactive staff account as Librarian."}), 400

    perm = LibraryStaffPermission.query.filter_by(school_id=school_id, user_id=target_user.id).first()
    if perm:
        perm.is_active = True
        perm.teacher_id = target_teacher.id if target_teacher else perm.teacher_id
        perm.granted_by_user_id = current_user.id
        perm.granted_at = utc_now()
        perm.revoked_by_user_id = None
        perm.revoked_at = None
        perm.notes = notes
    else:
        perm = LibraryStaffPermission(
            school_id=school_id,
            user_id=target_user.id,
            teacher_id=target_teacher.id if target_teacher else None,
            role_label="librarian",
            is_active=True,
            granted_by_user_id=current_user.id,
            notes=notes,
        )
        db.session.add(perm)

    record_activity(
        "library",
        "librarian_appointed",
        f"Appointed '{target_user.username}' as School Librarian.",
        school_id=school_id,
        target_type="user",
        target_id=str(target_user.id),
        commit=False,
    )
    db.session.commit()
    return jsonify({
        "message": f"{target_teacher.full_name if target_teacher else target_user.username} appointed as Librarian.",
        "permission_id": perm.id,
        "user_id": target_user.id,
        "is_active": True,
    }), 201


@library.route("/librarians/<int:user_id>", methods=["DELETE"])
@login_required
def api_revoke_librarian(user_id: int):
    school_id, err = _require_library_admin()
    if err:
        return err

    perm = LibraryStaffPermission.query.filter_by(school_id=school_id, user_id=user_id).first()
    if not perm:
        return jsonify({"error": "Librarian assignment not found in your school."}), 404

    perm.is_active = False
    perm.revoked_by_user_id = current_user.id
    perm.revoked_at = utc_now()

    record_activity(
        "library",
        "librarian_revoked",
        f"Revoked Librarian permission for user ID {user_id}.",
        school_id=school_id,
        target_type="user",
        target_id=str(user_id),
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": "Librarian permission revoked. Staff account and library history preserved.", "is_active": False})


# ══════════════════════════════════════════════════════════════════════════════
#  2. LIBRARY DASHBOARD & ACCESSION SEQUENCE SETTINGS
# ══════════════════════════════════════════════════════════════════════════════

@library.route("/dashboard", methods=["GET"])
@login_required
def api_library_dashboard():
    school_id, err = _require_library_access()
    if err:
        return err

    total_titles = LibraryBook.query.filter_by(school_id=school_id, is_archived=False).count()
    archived_titles = LibraryBook.query.filter_by(school_id=school_id, is_archived=True).count()

    status_rows = (
        db.session.query(LibraryBookCopy.status, func.count(LibraryBookCopy.id))
        .filter(LibraryBookCopy.school_id == school_id)
        .group_by(LibraryBookCopy.status)
        .all()
    )
    status_counts = {str(st or "available"): int(cnt) for st, cnt in status_rows}
    total_copies = sum(status_counts.values())

    recent_copies = (
        LibraryBookCopy.query.filter_by(school_id=school_id)
        .order_by(LibraryBookCopy.registered_at.desc(), LibraryBookCopy.id.desc())
        .limit(10)
        .all()
    )

    recent_logs = (
        ActivityLog.query.filter_by(school_id=school_id, category="library")
        .order_by(ActivityLog.created_at.desc())
        .limit(15)
        .all()
    )

    last_completed = (
        LibraryStocktake.query.filter_by(school_id=school_id, status="completed")
        .order_by(LibraryStocktake.completed_at.desc())
        .first()
    )
    active_stocktake = (
        LibraryStocktake.query.filter(
            LibraryStocktake.school_id == school_id,
            LibraryStocktake.status.in_(["draft", "in_progress"]),
        )
        .order_by(LibraryStocktake.started_at.desc())
        .first()
    )

    today = datetime.date.today()
    overdue_q = LibraryLoan.query.filter(
        LibraryLoan.school_id == school_id,
        LibraryLoan.status == "issued",
        LibraryLoan.due_date < today,
    )
    overdue_count = overdue_q.count()
    overdue_loans_list = (
        overdue_q.order_by(LibraryLoan.due_date.asc(), LibraryLoan.id.asc())
        .limit(15)
        .all()
    )
    recent_issues = (
        LibraryLoan.query.filter_by(school_id=school_id)
        .order_by(LibraryLoan.created_at.desc(), LibraryLoan.id.desc())
        .limit(10)
        .all()
    )
    recent_returns = (
        LibraryLoan.query.filter(
            LibraryLoan.school_id == school_id,
            LibraryLoan.status.in_(["returned", "lost"]),
            LibraryLoan.return_date.isnot(None),
        )
        .order_by(LibraryLoan.return_date.desc(), LibraryLoan.updated_at.desc())
        .limit(10)
        .all()
    )
    attention_copies = (
        LibraryBookCopy.query.filter(
            LibraryBookCopy.school_id == school_id,
            LibraryBookCopy.status.in_(["damaged", "lost", "under_repair", "missing"]),
            LibraryBookCopy.is_archived.is_(False),
        )
        .order_by(LibraryBookCopy.updated_at.desc(), LibraryBookCopy.id.desc())
        .limit(15)
        .all()
    )

    seq = LibraryAccessionSequence.query.filter_by(school_id=school_id).first()
    prefix = seq.prefix if seq else "LIB"
    next_num = seq.next_number if seq else 1
    pad_width = seq.pad_width if seq else 6

    return jsonify({
        "metrics": {
            "total_titles": total_titles,
            "archived_titles": archived_titles,
            "total_copies": total_copies,
            "available_copies": status_counts.get("available", 0),
            "issued_copies": status_counts.get("issued", 0),
            "under_repair_copies": status_counts.get("under_repair", 0),
            "overdue_loans": overdue_count,
            "damaged_copies": status_counts.get("damaged", 0),
            "lost_copies": status_counts.get("lost", 0),
            "withdrawn_copies": status_counts.get("withdrawn", 0),
            "missing_copies": status_counts.get("missing", 0),
            "last_stocktake_date": (
                last_completed.completed_at.isoformat() if last_completed and last_completed.completed_at else None
            ),
        },
        "active_stocktake": _serialize_stocktake(active_stocktake) if active_stocktake else None,
        "recent_acquisitions": [_serialize_copy(c, include_book=True) for c in recent_copies],
        "recent_issues": [_serialize_loan(ln, today=today) for ln in recent_issues],
        "recent_returns": [_serialize_loan(ln, today=today) for ln in recent_returns],
        "overdue_loans_list": [_serialize_loan(ln, today=today) for ln in overdue_loans_list],
        "inventory_attention": [_serialize_copy(c, include_book=True) for c in attention_copies],
        "recent_activities": [
            {
                "id": lg.id,
                "action": lg.event_type,
                "message": lg.description,
                "actor": lg.actor_username or "System",
                "created_at": lg.created_at.isoformat() if lg.created_at else None,
            }
            for lg in recent_logs
        ],
        "sequence": {
            "prefix": prefix,
            "next_number": next_num,
            "pad_width": pad_width,
            "next_preview": _format_accession_number(prefix, next_num, pad_width),
        },
        "can_manage_librarians": current_user.role in ("admin", "superadmin"),
    })


@library.route("/sequence", methods=["GET", "PUT"])
@login_required
def api_library_sequence():
    school_id, err = _require_library_access()
    if err:
        return err

    seq = LibraryAccessionSequence.query.filter_by(school_id=school_id).first()
    if request.method == "GET":
        prefix = seq.prefix if seq else "LIB"
        next_num = seq.next_number if seq else 1
        pad_width = seq.pad_width if seq else 6
        return jsonify({
            "prefix": prefix,
            "next_number": next_num,
            "pad_width": pad_width,
            "next_preview": _format_accession_number(prefix, next_num, pad_width),
        })

    data = request.get_json(silent=True) or {}
    raw_prefix = (data.get("prefix") or "LIB").strip().upper()
    clean_prefix = re.sub(r"[^A-Z0-9_-]", "", raw_prefix)[:20]
    if not clean_prefix:
        return jsonify({"error": "Prefix must contain letters or numbers (e.g. LIB)."}), 400
    try:
        pad_width = int(data.get("pad_width", seq.pad_width if seq else 6))
    except (ValueError, TypeError):
        return jsonify({"error": "Pad width must be an integer between 4 and 10."}), 400
    if not (4 <= pad_width <= 10):
        return jsonify({"error": "Pad width must be between 4 and 10 digits."}), 400

    if not seq:
        seq = LibraryAccessionSequence(school_id=school_id, prefix=clean_prefix, next_number=1, pad_width=pad_width)
        db.session.add(seq)
    else:
        seq.prefix = clean_prefix
        seq.pad_width = pad_width
    record_activity(
        "library",
        "accession_sequence_updated",
        f"Updated accession sequence prefix to '{clean_prefix}' (pad {pad_width}).",
        school_id=school_id,
        target_type="library_sequence",
        target_id=str(school_id),
        commit=False,
    )
    db.session.commit()
    return jsonify({
        "message": "Accession sequence updated.",
        "prefix": seq.prefix,
        "next_number": seq.next_number,
        "pad_width": seq.pad_width,
        "next_preview": _format_accession_number(seq.prefix, seq.next_number, seq.pad_width),
    })


# ══════════════════════════════════════════════════════════════════════════════
#  3. CATEGORIES
# ══════════════════════════════════════════════════════════════════════════════

@library.route("/categories", methods=["GET", "POST"])
@login_required
def api_library_categories():
    school_id, err = _require_library_access()
    if err:
        return err

    if request.method == "GET":
        include_archived = request.args.get("include_archived") in ("1", "true")
        q = LibraryCategory.query.filter_by(school_id=school_id)
        if not include_archived:
            q = q.filter_by(is_active=True)
        cats = q.order_by(LibraryCategory.name.asc()).all()
        counts = dict(
            db.session.query(LibraryBook.category_id, func.count(LibraryBook.id))
            .filter(LibraryBook.school_id == school_id, LibraryBook.is_archived.is_(False))
            .group_by(LibraryBook.category_id)
            .all()
        )
        return jsonify({
            "categories": [_serialize_category(c, book_count=int(counts.get(c.id, 0))) for c in cats],
            "suggested_defaults": [{"name": nm, "code": cd} for nm, cd in SUGGESTED_DEFAULT_CATEGORIES],
        })

    data = request.get_json(silent=True) or {}
    name = " ".join((data.get("name") or "").strip().split())
    code = (data.get("code") or "").strip().upper()[:30] or None
    description = (data.get("description") or "").strip()[:500] or None
    if not name or len(name) > 100:
        return jsonify({"error": "Category name is required (max 100 characters)."}), 400

    dup = LibraryCategory.query.filter(
        LibraryCategory.school_id == school_id,
        func.lower(LibraryCategory.name) == name.lower(),
    ).first()
    if dup:
        return jsonify({"error": f"Category '{name}' already exists in your school.", "code": "DUPLICATE_CATEGORY"}), 409

    cat = LibraryCategory(
        school_id=school_id,
        name=name,
        code=code,
        description=description,
        is_active=True,
        created_by_user_id=current_user.id,
    )
    db.session.add(cat)
    record_activity("library", "category_created", f"Created library category '{name}'.", school_id=school_id, commit=False)
    db.session.commit()
    return jsonify({"message": f"Category '{name}' created.", "category": _serialize_category(cat, book_count=0)}), 201


@library.route("/categories/seed-defaults", methods=["POST"])
@login_required
def api_seed_default_categories():
    school_id, err = _require_library_access()
    if err:
        return err

    existing_names = {
        c.name.lower()
        for c in LibraryCategory.query.filter_by(school_id=school_id).all()
    }
    created = 0
    for nm, cd in SUGGESTED_DEFAULT_CATEGORIES:
        if nm.lower() not in existing_names:
            db.session.add(
                LibraryCategory(
                    school_id=school_id,
                    name=nm,
                    code=cd,
                    is_active=True,
                    created_by_user_id=current_user.id,
                )
            )
            created += 1
    if created:
        record_activity("library", "categories_seeded", f"Seeded {created} default library categories.", school_id=school_id, commit=False)
        db.session.commit()
    return jsonify({"message": f"{created} default categories added.", "created_count": created}), 201


@library.route("/categories/<int:category_id>", methods=["PUT", "DELETE"])
@login_required
def api_library_category_detail(category_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    cat = LibraryCategory.query.filter_by(id=category_id, school_id=school_id).first()
    if not cat:
        return jsonify({"error": "Category not found."}), 404

    if request.method == "DELETE":
        cat.is_active = False
        record_activity("library", "category_archived", f"Archived library category '{cat.name}'.", school_id=school_id, commit=False)
        db.session.commit()
        return jsonify({"message": f"Category '{cat.name}' archived."})

    data = request.get_json(silent=True) or {}
    if "name" in data:
        new_name = " ".join((data.get("name") or "").strip().split())
        if not new_name or len(new_name) > 100:
            return jsonify({"error": "Category name is required (max 100 characters)."}), 400
        dup = LibraryCategory.query.filter(
            LibraryCategory.school_id == school_id,
            LibraryCategory.id != cat.id,
            func.lower(LibraryCategory.name) == new_name.lower(),
        ).first()
        if dup:
            return jsonify({"error": f"Category '{new_name}' already exists."}), 409
        cat.name = new_name
    if "code" in data:
        cat.code = (data.get("code") or "").strip().upper()[:30] or None
    if "description" in data:
        cat.description = (data.get("description") or "").strip()[:500] or None
    if "is_active" in data:
        cat.is_active = bool(data.get("is_active"))

    record_activity("library", "category_updated", f"Updated library category '{cat.name}'.", school_id=school_id, commit=False)
    db.session.commit()
    return jsonify({"message": "Category updated.", "category": _serialize_category(cat)})


# ══════════════════════════════════════════════════════════════════════════════
#  4. SHELVES & LOCATIONS
# ══════════════════════════════════════════════════════════════════════════════

@library.route("/shelves", methods=["GET", "POST"])
@login_required
def api_library_shelves():
    school_id, err = _require_library_access()
    if err:
        return err

    if request.method == "GET":
        include_archived = request.args.get("include_archived") in ("1", "true")
        q = LibraryShelf.query.filter_by(school_id=school_id)
        if not include_archived:
            q = q.filter_by(is_active=True)
        shelves = q.order_by(LibraryShelf.display_label.asc()).all()
        counts = dict(
            db.session.query(LibraryBookCopy.shelf_id, func.count(LibraryBookCopy.id))
            .filter(LibraryBookCopy.school_id == school_id, LibraryBookCopy.status != "withdrawn")
            .group_by(LibraryBookCopy.shelf_id)
            .all()
        )
        return jsonify({
            "shelves": [_serialize_shelf(s, copy_count=int(counts.get(s.id, 0))) for s in shelves]
        })

    data = request.get_json(silent=True) or {}
    library_name = (data.get("library_name") or "Main Library").strip()[:100]
    section = (data.get("section") or "").strip()[:100] or None
    room = (data.get("room") or "").strip()[:100] or None
    rack = (data.get("rack") or "").strip()[:50] or None
    shelf_code = (data.get("shelf_code") or "").strip()[:50]
    if not shelf_code:
        return jsonify({"error": "Shelf identifier (shelf_code) is required."}), 400
    capacity = None
    if data.get("capacity") not in (None, ""):
        try:
            capacity = int(data.get("capacity"))
            if capacity < 0:
                raise ValueError
        except (ValueError, TypeError):
            return jsonify({"error": "Capacity must be a non-negative integer."}), 400
    notes = (data.get("notes") or "").strip()[:500] or None
    display_label = build_shelf_display_label(library_name, section, room, rack, shelf_code)

    dup = LibraryShelf.query.filter(
        LibraryShelf.school_id == school_id,
        func.lower(LibraryShelf.display_label) == display_label.lower(),
    ).first()
    if dup:
        return jsonify({"error": f"Shelf location '{display_label}' already exists.", "code": "DUPLICATE_SHELF"}), 409

    sh = LibraryShelf(
        school_id=school_id,
        library_name=library_name,
        section=section,
        room=room,
        rack=rack,
        shelf_code=shelf_code,
        display_label=display_label,
        capacity=capacity,
        notes=notes,
        is_active=True,
        created_by_user_id=current_user.id,
    )
    db.session.add(sh)
    record_activity("library", "shelf_created", f"Created shelf location '{display_label}'.", school_id=school_id, commit=False)
    db.session.commit()
    return jsonify({"message": f"Shelf '{display_label}' created.", "shelf": _serialize_shelf(sh, copy_count=0)}), 201


@library.route("/shelves/<int:shelf_id>", methods=["PUT", "DELETE"])
@login_required
def api_library_shelf_detail(shelf_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    sh = LibraryShelf.query.filter_by(id=shelf_id, school_id=school_id).first()
    if not sh:
        return jsonify({"error": "Shelf location not found."}), 404

    if request.method == "DELETE":
        sh.is_active = False
        record_activity("library", "shelf_archived", f"Archived shelf '{sh.display_label}'.", school_id=school_id, commit=False)
        db.session.commit()
        return jsonify({"message": f"Shelf '{sh.display_label}' archived."})

    data = request.get_json(silent=True) or {}
    library_name = (data.get("library_name") if "library_name" in data else sh.library_name) or "Main Library"
    section = (data.get("section") if "section" in data else sh.section) or None
    room = (data.get("room") if "room" in data else sh.room) or None
    rack = (data.get("rack") if "rack" in data else sh.rack) or None
    shelf_code = (data.get("shelf_code") if "shelf_code" in data else sh.shelf_code) or ""
    shelf_code = shelf_code.strip()[:50]
    if not shelf_code:
        return jsonify({"error": "Shelf identifier (shelf_code) is required."}), 400
    new_label = build_shelf_display_label(library_name.strip()[:100], section.strip()[:100] if section else None, room.strip()[:100] if room else None, rack.strip()[:50] if rack else None, shelf_code)

    dup = LibraryShelf.query.filter(
        LibraryShelf.school_id == school_id,
        LibraryShelf.id != sh.id,
        func.lower(LibraryShelf.display_label) == new_label.lower(),
    ).first()
    if dup:
        return jsonify({"error": f"Shelf location '{new_label}' already exists."}), 409

    sh.library_name = library_name.strip()[:100]
    sh.section = section.strip()[:100] if section else None
    sh.room = room.strip()[:100] if room else None
    sh.rack = rack.strip()[:50] if rack else None
    sh.shelf_code = shelf_code
    sh.display_label = new_label
    if "capacity" in data:
        if data.get("capacity") in (None, ""):
            sh.capacity = None
        else:
            try:
                cap = int(data.get("capacity"))
                if cap < 0:
                    raise ValueError
                sh.capacity = cap
            except (ValueError, TypeError):
                return jsonify({"error": "Capacity must be a non-negative integer."}), 400
    if "notes" in data:
        sh.notes = (data.get("notes") or "").strip()[:500] or None
    if "is_active" in data:
        sh.is_active = bool(data.get("is_active"))

    record_activity("library", "shelf_updated", f"Updated shelf '{sh.display_label}'.", school_id=school_id, commit=False)
    db.session.commit()
    return jsonify({"message": "Shelf location updated.", "shelf": _serialize_shelf(sh)})


# ══════════════════════════════════════════════════════════════════════════════
#  5. BOOK CATALOGUE
# ══════════════════════════════════════════════════════════════════════════════

@library.route("/books", methods=["GET", "POST"])
@login_required
def api_library_books():
    school_id, err = _require_library_access()
    if err:
        return err

    if request.method == "GET":
        q_str = (request.args.get("q") or "").strip()
        category_id = request.args.get("category_id", type=int)
        shelf_id = request.args.get("shelf_id", type=int)
        subject_filter = (request.args.get("subject") or "").strip()
        publisher_filter = (request.args.get("publisher") or "").strip()
        include_archived = request.args.get("include_archived") in ("1", "true")
        page = max(1, request.args.get("page", type=int) or 1)
        per_page = max(1, min(100, request.args.get("per_page", type=int) or 25))

        query = LibraryBook.query.filter_by(school_id=school_id)
        if not include_archived:
            query = query.filter_by(is_archived=False)
        if category_id:
            query = query.filter_by(category_id=category_id)
        if subject_filter:
            query = query.filter(LibraryBook.subject_name.ilike(f"%{subject_filter}%"))
        if publisher_filter:
            query = query.filter(LibraryBook.publisher.ilike(f"%{publisher_filter}%"))
        if shelf_id:
            shelf_book_ids = (
                db.session.query(LibraryBookCopy.book_id)
                .filter(LibraryBookCopy.school_id == school_id, LibraryBookCopy.shelf_id == shelf_id)
                .distinct()
            )
            query = query.filter(LibraryBook.id.in_(shelf_book_ids))
        if q_str:
            like = f"%{q_str}%"
            copy_match_ids = (
                db.session.query(LibraryBookCopy.book_id)
                .filter(
                    LibraryBookCopy.school_id == school_id,
                    or_(
                        LibraryBookCopy.accession_number.ilike(like),
                        LibraryBookCopy.barcode.ilike(like),
                    ),
                )
                .distinct()
            )
            cat_match_ids = (
                db.session.query(LibraryCategory.id)
                .filter(LibraryCategory.school_id == school_id, LibraryCategory.name.ilike(like))
            )
            query = query.filter(
                or_(
                    LibraryBook.title.ilike(like),
                    LibraryBook.subtitle.ilike(like),
                    LibraryBook.authors_text.ilike(like),
                    LibraryBook.isbn_10.ilike(like),
                    LibraryBook.isbn_13.ilike(like),
                    LibraryBook.publisher.ilike(like),
                    LibraryBook.subject_name.ilike(like),
                    LibraryBook.classification_number.ilike(like),
                    LibraryBook.category_id.in_(cat_match_ids),
                    LibraryBook.id.in_(copy_match_ids),
                )
            )

        total = query.count()
        books = (
            query.order_by(LibraryBook.title.asc(), LibraryBook.id.desc())
            .offset((page - 1) * per_page)
            .limit(per_page)
            .all()
        )
        book_ids = [b.id for b in books]
        stats_map: dict[int, dict[str, int]] = {bid: {"total": 0} for bid in book_ids}
        if book_ids:
            agg = (
                db.session.query(LibraryBookCopy.book_id, LibraryBookCopy.status, func.count(LibraryBookCopy.id))
                .filter(LibraryBookCopy.school_id == school_id, LibraryBookCopy.book_id.in_(book_ids))
                .group_by(LibraryBookCopy.book_id, LibraryBookCopy.status)
                .all()
            )
            for bid, st, cnt in agg:
                d = stats_map.setdefault(bid, {"total": 0})
                d[str(st or "available")] = int(cnt)
                d["total"] = d.get("total", 0) + int(cnt)

        return jsonify({
            "books": [_serialize_book(b, copy_stats=stats_map.get(b.id, {})) for b in books],
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "pages": max(1, (total + per_page - 1) // per_page),
            },
        })

    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()[:255]
    if not title:
        return jsonify({"error": "Book title is required."}), 400

    try:
        isbn_10 = validate_isbn_10(data.get("isbn_10"))
        isbn_13 = validate_isbn_13(data.get("isbn_13"))
    except ValueError as ve:
        return jsonify({"error": str(ve), "code": "INVALID_ISBN"}), 400

    authors_list, authors_text = normalize_authors(data.get("authors") or data.get("author"))

    category_id = None
    if data.get("category_id") not in (None, ""):
        try:
            cid = int(data.get("category_id"))
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid category_id."}), 400
        cat_obj = LibraryCategory.query.filter_by(id=cid, school_id=school_id).first()
        if not cat_obj:
            return jsonify({"error": "Selected category does not belong to your school."}), 404
        category_id = cat_obj.id

    pub_year = None
    if data.get("publication_year") not in (None, ""):
        try:
            pub_year = int(data.get("publication_year"))
            if not (1400 <= pub_year <= datetime.date.today().year + 2):
                raise ValueError
        except (ValueError, TypeError):
            return jsonify({"error": "Publication year must be a valid four-digit year."}), 400

    cover_path = None
    if data.get("cover_url"):
        try:
            cover_path = validate_school_logo_url(data.get("cover_url")) or None
        except ValueError as ve:
            return jsonify({"error": f"Invalid cover image URL: {ve}"}), 400

    book = LibraryBook(
        school_id=school_id,
        title=title,
        subtitle=(data.get("subtitle") or "").strip()[:255] or None,
        isbn_10=isbn_10,
        isbn_13=isbn_13,
        authors_json=json.dumps(authors_list),
        authors_text=authors_text,
        publisher=(data.get("publisher") or "").strip()[:150] or None,
        publication_year=pub_year,
        edition=(data.get("edition") or "").strip()[:60] or None,
        language=(data.get("language") or "English").strip()[:60] or "English",
        category_id=category_id,
        subject_name=(data.get("subject_name") or data.get("subject") or "").strip()[:120] or None,
        description=(data.get("description") or "").strip() or None,
        cover_image_path=cover_path,
        classification_number=(data.get("classification_number") or "").strip()[:80] or None,
        is_archived=False,
        created_by_user_id=current_user.id,
    )
    db.session.add(book)
    db.session.flush()
    record_activity(
        "library",
        "book_catalogued",
        f"Catalogued physical book '{book.title}' (ID {book.id}).",
        school_id=school_id,
        target_type="library_book",
        target_id=str(book.id),
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Book '{book.title}' added to catalogue.", "book": _serialize_book(book, copy_stats={"total": 0})}), 201


@library.route("/books/<int:book_id>", methods=["GET", "PUT", "DELETE"])
@login_required
def api_library_book_detail(book_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    book = LibraryBook.query.filter_by(id=book_id, school_id=school_id).first()
    if not book:
        return jsonify({"error": "Book not found in your school catalogue."}), 404

    if request.method == "GET":
        copies = (
            LibraryBookCopy.query.filter_by(school_id=school_id, book_id=book.id)
            .order_by(LibraryBookCopy.accession_number.asc())
            .all()
        )
        stats: dict[str, int] = {"total": len(copies)}
        for c in copies:
            st = c.status or "available"
            stats[st] = stats.get(st, 0) + 1
        return jsonify({"book": _serialize_book(book, copy_stats=stats, copies=copies)})

    if request.method == "DELETE":
        book.is_archived = True
        record_activity(
            "library",
            "book_archived",
            f"Archived catalogue title '{book.title}' (ID {book.id}); physical copies and accession history preserved.",
            school_id=school_id,
            target_type="library_book",
            target_id=str(book.id),
            commit=False,
        )
        db.session.commit()
        return jsonify({"message": f"Catalogue title '{book.title}' archived. Historical copies remain preserved."})

    data = request.get_json(silent=True) or {}
    if "title" in data:
        new_title = (data.get("title") or "").strip()[:255]
        if not new_title:
            return jsonify({"error": "Book title is required."}), 400
        book.title = new_title
    if "subtitle" in data:
        book.subtitle = (data.get("subtitle") or "").strip()[:255] or None
    if "isbn_10" in data:
        try:
            book.isbn_10 = validate_isbn_10(data.get("isbn_10"))
        except ValueError as ve:
            return jsonify({"error": str(ve), "code": "INVALID_ISBN"}), 400
    if "isbn_13" in data:
        try:
            book.isbn_13 = validate_isbn_13(data.get("isbn_13"))
        except ValueError as ve:
            return jsonify({"error": str(ve), "code": "INVALID_ISBN"}), 400
    if "authors" in data or "author" in data:
        authors_list, authors_text = normalize_authors(data.get("authors") if "authors" in data else data.get("author"))
        book.authors_json = json.dumps(authors_list)
        book.authors_text = authors_text
    if "publisher" in data:
        book.publisher = (data.get("publisher") or "").strip()[:150] or None
    if "publication_year" in data:
        if data.get("publication_year") in (None, ""):
            book.publication_year = None
        else:
            try:
                py = int(data.get("publication_year"))
                if not (1400 <= py <= datetime.date.today().year + 2):
                    raise ValueError
                book.publication_year = py
            except (ValueError, TypeError):
                return jsonify({"error": "Publication year must be a valid four-digit year."}), 400
    if "edition" in data:
        book.edition = (data.get("edition") or "").strip()[:60] or None
    if "language" in data:
        book.language = (data.get("language") or "English").strip()[:60] or "English"
    if "category_id" in data:
        if data.get("category_id") in (None, ""):
            book.category_id = None
        else:
            try:
                cid = int(data.get("category_id"))
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid category_id."}), 400
            cat_obj = LibraryCategory.query.filter_by(id=cid, school_id=school_id).first()
            if not cat_obj:
                return jsonify({"error": "Selected category does not belong to your school."}), 404
            book.category_id = cat_obj.id
    if "subject_name" in data or "subject" in data:
        val = data.get("subject_name") if "subject_name" in data else data.get("subject")
        book.subject_name = (val or "").strip()[:120] or None
    if "description" in data:
        book.description = (data.get("description") or "").strip() or None
    if "classification_number" in data:
        book.classification_number = (data.get("classification_number") or "").strip()[:80] or None
    if "cover_url" in data:
        try:
            book.cover_image_path = validate_school_logo_url(data.get("cover_url")) or None
        except ValueError as ve:
            return jsonify({"error": f"Invalid cover image URL: {ve}"}), 400
    if "is_archived" in data:
        book.is_archived = bool(data.get("is_archived"))

    record_activity(
        "library",
        "book_updated",
        f"Updated catalogue book '{book.title}' (ID {book.id}).",
        school_id=school_id,
        target_type="library_book",
        target_id=str(book.id),
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": "Book updated successfully.", "book": _serialize_book(book)})


@library.route("/books/<int:book_id>/cover", methods=["GET", "POST"])
@login_required
def api_library_book_cover(book_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    book = LibraryBook.query.filter_by(id=book_id, school_id=school_id).first()
    if not book:
        return jsonify({"error": "Book not found."}), 404

    if request.method == "GET":
        if not book.cover_image_path:
            return jsonify({"error": "No cover image uploaded."}), 404
        try:
            buf, content_type = storage_service.download_file(
                book.cover_image_path,
                local_dirs=[current_app.config.get("AVATAR_UPLOAD"), current_app.config.get("UPLOAD_FOLDER")],
            )
        except storage_service.StorageFileNotFoundError:
            return jsonify({"error": "Cover image file not found."}), 404
        except storage_service.StorageError as se:
            return jsonify({"error": str(se)}), 502
        return send_file(buf, mimetype=content_type, as_attachment=False)

    file = request.files.get("file") or request.files.get("cover")
    if not file or not file.filename:
        return jsonify({"error": "Please select a cover image file."}), 400
    try:
        stored = storage_service.upload_avatar_image(file, school_id=school_id)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except storage_service.StorageConfigurationError as sce:
        return jsonify({"error": str(sce), "code": "STORAGE_NOT_CONFIGURED"}), 503
    except storage_service.StorageError as se:
        return jsonify({"error": str(se), "code": "STORAGE_UPLOAD_FAILED"}), 502

    book.cover_image_path = stored["stored_ref"]
    record_activity("library", "book_cover_updated", f"Updated cover image for '{book.title}'.", school_id=school_id, commit=False)
    db.session.commit()
    return jsonify({"message": "Cover image uploaded.", "cover_url": f"/api/library/books/{book.id}/cover"})


# ══════════════════════════════════════════════════════════════════════════════
#  6. PHYSICAL COPIES & CONCURRENCY-SAFE ACCESSION NUMBERS
# ══════════════════════════════════════════════════════════════════════════════

@library.route("/copies", methods=["GET", "POST"])
@login_required
def api_library_copies():
    school_id, err = _require_library_access()
    if err:
        return err

    if request.method == "GET":
        book_id = request.args.get("book_id", type=int)
        shelf_id = request.args.get("shelf_id", type=int)
        category_id = request.args.get("category_id", type=int)
        status_f = (request.args.get("status") or "").strip().lower()
        cond_f = (request.args.get("condition") or "").strip().lower()
        acq_f = (request.args.get("acquisition_type") or "").strip().lower()
        q_str = (request.args.get("q") or "").strip()
        page = max(1, request.args.get("page", type=int) or 1)
        per_page = max(1, min(100, request.args.get("per_page", type=int) or 25))

        query = LibraryBookCopy.query.join(LibraryBook).filter(LibraryBookCopy.school_id == school_id)
        if book_id:
            query = query.filter(LibraryBookCopy.book_id == book_id)
        if shelf_id:
            query = query.filter(LibraryBookCopy.shelf_id == shelf_id)
        if category_id:
            query = query.filter(LibraryBook.category_id == category_id)
        if status_f:
            query = query.filter(LibraryBookCopy.status == status_f)
        if cond_f:
            query = query.filter(LibraryBookCopy.condition == cond_f)
        if acq_f:
            query = query.filter(LibraryBookCopy.acquisition_type == acq_f)
        if q_str:
            like = f"%{q_str}%"
            query = query.filter(
                or_(
                    LibraryBookCopy.accession_number.ilike(like),
                    LibraryBookCopy.barcode.ilike(like),
                    LibraryBookCopy.supplier_or_donor.ilike(like),
                    LibraryBook.title.ilike(like),
                    LibraryBook.authors_text.ilike(like),
                    LibraryBook.isbn_10.ilike(like),
                    LibraryBook.isbn_13.ilike(like),
                )
            )

        total = query.count()
        copies = (
            query.order_by(LibraryBookCopy.registered_at.desc(), LibraryBookCopy.id.desc())
            .offset((page - 1) * per_page)
            .limit(per_page)
            .all()
        )
        return jsonify({
            "copies": [_serialize_copy(c, include_book=True) for c in copies],
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "pages": max(1, (total + per_page - 1) // per_page),
            },
        })

    data = request.get_json(silent=True) or {}
    try:
        book_id = int(data.get("book_id"))
    except (ValueError, TypeError):
        return jsonify({"error": "A valid book_id is required."}), 400

    try:
        quantity = int(data.get("quantity", 1))
    except (ValueError, TypeError):
        return jsonify({"error": "Quantity must be an integer between 1 and 100."}), 400
    if not (1 <= quantity <= 100):
        return jsonify({"error": "Quantity must be between 1 and 100 copies per batch."}), 400

    status_val = (data.get("status") or "available").strip().lower()
    if status_val not in MANUAL_COPY_STATUSES:
        return jsonify({
            "error": f"Invalid copy status '{status_val}'. Allowed statuses: {', '.join(MANUAL_COPY_STATUSES)}.",
            "code": "INVALID_COPY_STATUS",
        }), 400

    condition_val = (data.get("condition") or "good").strip().lower()
    if condition_val not in ALLOWED_COPY_CONDITIONS:
        return jsonify({"error": f"Invalid condition. Allowed: {', '.join(ALLOWED_COPY_CONDITIONS)}."}), 400

    acq_type = (data.get("acquisition_type") or "purchased").strip().lower()
    if acq_type not in ALLOWED_ACQUISITION_TYPES:
        return jsonify({"error": f"Invalid acquisition_type. Allowed: {', '.join(ALLOWED_ACQUISITION_TYPES)}."}), 400

    try:
        acq_date = _parse_optional_date(data.get("acquisition_date"), "Acquisition date") or datetime.date.today()
        price_dec = _parse_optional_price(data.get("purchase_price"))
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    custom_acc = (data.get("accession_number") or "").strip()[:64] or None
    custom_barcode = (data.get("barcode") or "").strip()[:80] or None
    if quantity > 1 and (custom_acc or custom_barcode):
        return jsonify({"error": "Custom accession_number or barcode can only be supplied when registering 1 copy."}), 400

    supplier_or_donor = (data.get("supplier_or_donor") or "").strip()[:150] or None
    currency = (data.get("currency") or "ZMW").strip().upper()[:10] or "ZMW"
    notes = (data.get("notes") or "").strip()[:1000] or None

    shelf_id = None
    if data.get("shelf_id") not in (None, ""):
        try:
            shelf_id = int(data.get("shelf_id"))
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid shelf_id."}), 400

    # Clean concurrency-safe write transaction
    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        book = LibraryBook.query.filter_by(id=book_id, school_id=school_id).first()
        if not book:
            db.session.rollback()
            return jsonify({"error": "Book not found in your school catalogue."}), 404

        if shelf_id is not None:
            shelf = LibraryShelf.query.filter_by(id=shelf_id, school_id=school_id).first()
            if not shelf:
                db.session.rollback()
                return jsonify({"error": "Shelf location does not belong to your school."}), 404

        if custom_acc:
            acc_numbers = [custom_acc]
        else:
            acc_numbers = _allocate_next_accession_numbers(school_id, count=quantity)

        created_copies: list[LibraryBookCopy] = []
        for acc in acc_numbers:
            bc = custom_barcode if custom_barcode else acc
            qr_id = f"SS-LIB-{school_id}-{acc}"
            cp = LibraryBookCopy(
                school_id=school_id,
                book_id=book.id,
                accession_number=acc,
                barcode=bc,
                qr_code_id=qr_id,
                acquisition_date=acq_date,
                acquisition_type=acq_type,
                supplier_or_donor=supplier_or_donor,
                purchase_price=price_dec,
                currency=currency,
                condition=condition_val,
                shelf_id=shelf_id,
                status=status_val,
                notes=notes,
                is_archived=(status_val == "withdrawn"),
                registered_by_user_id=current_user.id,
            )
            db.session.add(cp)
            db.session.flush()
            created_copies.append(cp)

        record_activity(
            "library",
            "copies_registered",
            f"Registered {len(created_copies)} physical copy/copies of '{book.title}' ({acc_numbers[0]}..{acc_numbers[-1]}).",
            school_id=school_id,
            target_type="library_book",
            target_id=str(book.id),
            commit=False,
        )
        db.session.commit()
        return jsonify({
            "message": f"Registered {len(created_copies)} physical copy/copies.",
            "copies": [_serialize_copy(c, include_book=True) for c in created_copies],
        }), 201
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "error": "Duplicate accession number or barcode detected within your school.",
            "code": "DUPLICATE_COPY_IDENTIFIER",
        }), 409
    except Exception:
        db.session.rollback()
        raise


@library.route("/copies/lookup", methods=["GET"])
@login_required
def api_lookup_copy():
    school_id, err = _require_library_access()
    if err:
        return err

    code = (
        request.args.get("code")
        or request.args.get("barcode")
        or request.args.get("accession_number")
        or ""
    ).strip()
    if not code:
        return jsonify({"error": "Provide code, barcode, or accession_number to look up."}), 400

    cp = (
        LibraryBookCopy.query.filter(
            LibraryBookCopy.school_id == school_id,
            or_(
                func.lower(LibraryBookCopy.barcode) == code.lower(),
                func.lower(LibraryBookCopy.accession_number) == code.lower(),
                func.lower(LibraryBookCopy.qr_code_id) == code.lower(),
            ),
        )
        .first()
    )
    if not cp:
        return jsonify({"error": f"No physical copy found for code '{code}'.", "code": "COPY_NOT_FOUND"}), 404
    return jsonify({"copy": _serialize_copy(cp, include_book=True)})


@library.route("/copies/<int:copy_id>", methods=["GET", "PUT", "DELETE"])
@login_required
def api_library_copy_detail(copy_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    if request.method == "GET":
        cp = LibraryBookCopy.query.filter_by(id=copy_id, school_id=school_id).first()
        if not cp:
            return jsonify({"error": "Physical copy not found in your school."}), 404
        return jsonify({"copy": _serialize_copy(cp, include_book=True)})

    if request.method == "DELETE":
        db.session.rollback()
        if db.engine.dialect.name == "sqlite":
            db.session.execute(db.text("BEGIN IMMEDIATE"))
        try:
            cp = (
                db.session.query(LibraryBookCopy)
                .filter_by(id=copy_id, school_id=school_id)
                .with_for_update()
                .populate_existing()
                .first()
            )
            if not cp:
                db.session.rollback()
                return jsonify({"error": "Physical copy not found in your school."}), 404
            active_loan = (
                db.session.query(LibraryLoan)
                .filter_by(school_id=school_id, copy_id=cp.id, status="issued")
                .first()
            )
            if active_loan or cp.status == "issued":
                db.session.rollback()
                return jsonify({
                    "error": f"Copy {cp.accession_number} is currently issued on an active loan. Process the return before withdrawing.",
                    "code": "COPY_CURRENTLY_ISSUED",
                }), 409
            cp.status = "withdrawn"
            cp.is_archived = True
            record_activity(
                "library",
                "copy_withdrawn",
                f"Withdrew physical copy {cp.accession_number} (accession record preserved permanently).",
                school_id=school_id,
                target_type="library_copy",
                target_id=cp.accession_number,
                commit=False,
            )
            db.session.commit()
            return jsonify({
                "message": f"Copy {cp.accession_number} marked as withdrawn. Accession number will never be recycled.",
                "copy": _serialize_copy(cp, include_book=True),
            })
        except Exception:
            db.session.rollback()
            raise

    data = request.get_json(silent=True) or {}
    # Pre-validate input fields before acquiring row locks
    st_val = None
    if "status" in data:
        st_val = (data.get("status") or "").strip().lower()
        if st_val not in MANUAL_COPY_STATUSES:
            return jsonify({
                "error": f"Invalid copy status '{st_val}'. Allowed: {', '.join(MANUAL_COPY_STATUSES)}.",
                "code": "INVALID_COPY_STATUS",
            }), 400
    cond_val = None
    if "condition" in data:
        cond_val = (data.get("condition") or "").strip().lower()
        if cond_val not in ALLOWED_COPY_CONDITIONS:
            return jsonify({"error": f"Invalid condition. Allowed: {', '.join(ALLOWED_COPY_CONDITIONS)}."}), 400
    acq_val = None
    if "acquisition_type" in data:
        acq_val = (data.get("acquisition_type") or "").strip().lower()
        if acq_val not in ALLOWED_ACQUISITION_TYPES:
            return jsonify({"error": f"Invalid acquisition_type. Allowed: {', '.join(ALLOWED_ACQUISITION_TYPES)}."}), 400
    acq_date = None
    if "acquisition_date" in data:
        try:
            acq_date = _parse_optional_date(data.get("acquisition_date"), "Acquisition date")
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
    price_val = None
    if "purchase_price" in data:
        try:
            price_val = _parse_optional_price(data.get("purchase_price"))
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
    target_shelf_id = None
    has_shelf_update = "shelf_id" in data
    if has_shelf_update and data.get("shelf_id") not in (None, ""):
        try:
            sid = int(data.get("shelf_id"))
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid shelf_id."}), 400
        sh = LibraryShelf.query.filter_by(id=sid, school_id=school_id).first()
        if not sh:
            return jsonify({"error": "Shelf location does not belong to your school."}), 404
        target_shelf_id = sh.id

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))
    try:
        cp = (
            db.session.query(LibraryBookCopy)
            .filter_by(id=copy_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not cp:
            db.session.rollback()
            return jsonify({"error": "Physical copy not found in your school."}), 404

        if st_val is not None:
            active_loan = (
                db.session.query(LibraryLoan)
                .filter_by(school_id=school_id, copy_id=cp.id, status="issued")
                .first()
            )
            if active_loan or cp.status == "issued":
                db.session.rollback()
                return jsonify({
                    "error": f"Copy {cp.accession_number} is currently issued. Process the return to change its availability status.",
                    "code": "COPY_CURRENTLY_ISSUED",
                }), 409
            cp.status = st_val
            if st_val == "withdrawn":
                cp.is_archived = True
        if cond_val is not None:
            cp.condition = cond_val
        if acq_val is not None:
            cp.acquisition_type = acq_val
        if "acquisition_date" in data:
            cp.acquisition_date = acq_date
        if "purchase_price" in data:
            cp.purchase_price = price_val
        if "supplier_or_donor" in data:
            cp.supplier_or_donor = (data.get("supplier_or_donor") or "").strip()[:150] or None
        if "currency" in data:
            cp.currency = (data.get("currency") or "ZMW").strip().upper()[:10] or "ZMW"
        if has_shelf_update:
            cp.shelf_id = target_shelf_id
        if "notes" in data:
            cp.notes = (data.get("notes") or "").strip()[:1000] or None

        record_activity(
            "library",
            "copy_updated",
            f"Updated physical copy {cp.accession_number} (status={cp.status}, condition={cp.condition}).",
            school_id=school_id,
            target_type="library_copy",
            target_id=cp.accession_number,
            commit=False,
        )
        db.session.commit()
        return jsonify({"message": f"Copy {cp.accession_number} updated.", "copy": _serialize_copy(cp, include_book=True)})
    except Exception:
        db.session.rollback()
        raise


# ══════════════════════════════════════════════════════════════════════════════
#  7. ACCESSION REGISTER & REPORTS (JSON + CSV)
# ══════════════════════════════════════════════════════════════════════════════

@library.route("/accession-register", methods=["GET"])
@login_required
def api_accession_register():
    school_id, err = _require_library_access()
    if err:
        return err

    q_str = (request.args.get("q") or "").strip()
    status_f = (request.args.get("status") or "").strip().lower()
    acq_f = (request.args.get("acquisition_type") or "").strip().lower()
    export_fmt = (request.args.get("format") or "json").strip().lower()
    page = max(1, request.args.get("page", type=int) or 1)
    per_page = max(1, min(200, request.args.get("per_page", type=int) or 50))

    query = LibraryBookCopy.query.join(LibraryBook).filter(LibraryBookCopy.school_id == school_id)
    if status_f:
        query = query.filter(LibraryBookCopy.status == status_f)
    if acq_f:
        query = query.filter(LibraryBookCopy.acquisition_type == acq_f)
    if q_str:
        like = f"%{q_str}%"
        query = query.filter(
            or_(
                LibraryBookCopy.accession_number.ilike(like),
                LibraryBookCopy.barcode.ilike(like),
                LibraryBookCopy.supplier_or_donor.ilike(like),
                LibraryBook.title.ilike(like),
                LibraryBook.authors_text.ilike(like),
                LibraryBook.isbn_13.ilike(like),
                LibraryBook.isbn_10.ilike(like),
            )
        )

    ordered = query.order_by(LibraryBookCopy.id.asc())
    if export_fmt == "csv":
        all_rows = ordered.all()
        headers = [
            "Accession Number", "Barcode", "Book Title", "Author(s)", "ISBN-13", "ISBN-10",
            "Acquisition Date", "Acquisition Type", "Supplier / Donor", "Purchase Price", "Currency",
            "Condition", "Shelf Location", "Status", "Registered By", "Registration Date",
        ]
        csv_rows = [
            [
                c.accession_number,
                c.barcode,
                c.book.title if c.book else "",
                c.book.authors_text if c.book else "",
                c.book.isbn_13 if c.book else "",
                c.book.isbn_10 if c.book else "",
                c.acquisition_date.isoformat() if c.acquisition_date else "",
                c.acquisition_type,
                c.supplier_or_donor or "",
                f"{c.purchase_price:.2f}" if c.purchase_price is not None else "",
                c.currency or "ZMW",
                c.condition,
                c.shelf.display_label if c.shelf else "Unassigned",
                c.status,
                c.registered_by.username if c.registered_by else "",
                c.registered_at.isoformat() if c.registered_at else "",
            ]
            for c in all_rows
        ]
        return _csv_response("library_accession_register.csv", headers, csv_rows)

    total = ordered.count()
    items = ordered.offset((page - 1) * per_page).limit(per_page).all()
    return jsonify({
        "entries": [_serialize_copy(c, include_book=True) for c in items],
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": max(1, (total + per_page - 1) // per_page),
        },
    })


@library.route("/reports/<string:report_type>", methods=["GET"])
@login_required
def api_library_report(report_type: str):
    school_id, err = _require_library_access()
    if err:
        return err

    rt = report_type.strip().lower()
    export_fmt = (request.args.get("format") or "json").strip().lower()

    if rt == "catalogue":
        books = LibraryBook.query.filter_by(school_id=school_id).order_by(LibraryBook.title.asc()).all()
        counts = dict(
            db.session.query(LibraryBookCopy.book_id, func.count(LibraryBookCopy.id))
            .filter_by(school_id=school_id)
            .group_by(LibraryBookCopy.book_id)
            .all()
        )
        headers = ["Title", "Authors", "ISBN-13", "ISBN-10", "Category", "Publisher", "Year", "Classification", "Total Copies", "Archived"]
        rows = [
            [
                b.title, b.authors_text, b.isbn_13 or "", b.isbn_10 or "",
                b.category.name if b.category else "Uncategorized",
                b.publisher or "", b.publication_year or "", b.classification_number or "",
                int(counts.get(b.id, 0)), "Yes" if b.is_archived else "No",
            ]
            for b in books
        ]
    elif rt in ("copies", "accession", "acquisitions", "donations", "lost_withdrawn", "missing"):
        q = LibraryBookCopy.query.join(LibraryBook).filter(LibraryBookCopy.school_id == school_id)
        if rt == "donations":
            q = q.filter(LibraryBookCopy.acquisition_type == "donated")
        elif rt == "lost_withdrawn":
            q = q.filter(LibraryBookCopy.status.in_(["lost", "withdrawn"]))
        elif rt == "missing":
            q = q.filter(LibraryBookCopy.status == "missing")
        items = q.order_by(LibraryBookCopy.acquisition_date.desc(), LibraryBookCopy.accession_number.asc()).all()
        headers = ["Accession No", "Barcode", "Title", "Authors", "Acquisition Date", "Type", "Supplier/Donor", "Price", "Condition", "Shelf", "Status"]
        rows = [
            [
                c.accession_number, c.barcode, c.book.title if c.book else "", c.book.authors_text if c.book else "",
                c.acquisition_date.isoformat() if c.acquisition_date else "", c.acquisition_type,
                c.supplier_or_donor or "", f"{c.purchase_price:.2f}" if c.purchase_price is not None else "",
                c.condition, c.shelf.display_label if c.shelf else "Unassigned", c.status,
            ]
            for c in items
        ]
    elif rt == "by_category":
        agg = (
            db.session.query(
                func.coalesce(LibraryCategory.name, "Uncategorized"),
                func.count(func.distinct(LibraryBook.id)),
                func.count(LibraryBookCopy.id),
            )
            .select_from(LibraryBook)
            .outerjoin(LibraryCategory, LibraryBook.category_id == LibraryCategory.id)
            .outerjoin(LibraryBookCopy, LibraryBookCopy.book_id == LibraryBook.id)
            .filter(LibraryBook.school_id == school_id)
            .group_by(func.coalesce(LibraryCategory.name, "Uncategorized"))
            .order_by(func.coalesce(LibraryCategory.name, "Uncategorized").asc())
            .all()
        )
        headers = ["Category", "Catalogue Titles", "Physical Copies"]
        rows = [[cat_name, int(t_cnt), int(c_cnt)] for cat_name, t_cnt, c_cnt in agg]
    elif rt == "by_shelf":
        agg = (
            db.session.query(
                func.coalesce(LibraryShelf.display_label, "Unassigned"),
                func.count(LibraryBookCopy.id),
            )
            .select_from(LibraryBookCopy)
            .outerjoin(LibraryShelf, LibraryBookCopy.shelf_id == LibraryShelf.id)
            .filter(LibraryBookCopy.school_id == school_id)
            .group_by(func.coalesce(LibraryShelf.display_label, "Unassigned"))
            .order_by(func.coalesce(LibraryShelf.display_label, "Unassigned").asc())
            .all()
        )
        headers = ["Shelf Location", "Physical Copies"]
        rows = [[sh_lbl, int(cnt)] for sh_lbl, cnt in agg]
    elif rt == "by_condition":
        agg = (
            db.session.query(LibraryBookCopy.condition, func.count(LibraryBookCopy.id))
            .filter(LibraryBookCopy.school_id == school_id)
            .group_by(LibraryBookCopy.condition)
            .all()
        )
        headers = ["Condition", "Physical Copies"]
        rows = [[cond or "good", int(cnt)] for cond, cnt in agg]
    elif rt == "stocktake":
        st_id = request.args.get("stocktake_id", type=int)
        st = (
            LibraryStocktake.query.filter_by(id=st_id, school_id=school_id).first()
            if st_id
            else LibraryStocktake.query.filter_by(school_id=school_id).order_by(LibraryStocktake.started_at.desc()).first()
        )
        if not st:
            return jsonify({"error": "No stocktake record found."}), 404
        disc = _compute_stocktake_discrepancies(st)
        headers = ["Category", "Accession No / Code", "Title", "Shelf", "Details"]
        rows = []
        for m in disc["missing_copies"]:
            rows.append(["Missing", m["accession_number"], m["book"]["title"], m["shelf_label"], f"Status: {m['status']}"])
        for d in disc["damaged_scans"]:
            rows.append(["Damaged", d["scanned_code"], d.get("book_title", ""), d.get("shelf_label", ""), d.get("notes", "")])
        for u in disc["unexpected_scans"]:
            rows.append(["Unexpected Scope", u["scanned_code"], u.get("book_title", ""), u.get("shelf_label", ""), "Outside stocktake scope"])
        for unk in disc["unknown_barcodes"]:
            rows.append(["Unknown Barcode", unk["scanned_code"], "Unregistered", "—", "Not found in school inventory"])
    elif rt in ("loans", "overdue_loans"):
        today = datetime.date.today()
        lq = LibraryLoan.query.filter_by(school_id=school_id)
        if rt == "overdue_loans":
            lq = lq.filter(LibraryLoan.status == "issued", LibraryLoan.due_date < today)
        loan_items = lq.order_by(LibraryLoan.due_date.asc(), LibraryLoan.id.desc()).all()
        headers = [
            "Loan ID", "Accession No", "Book Title", "Student Name", "Admission No",
            "Issue Date", "Due Date", "Return Date", "Status", "Overdue Days",
            "Return Condition", "Issued By", "Returned By",
        ]
        rows = []
        for ln in loan_items:
            ser = _serialize_loan(ln, today=today)
            rows.append([
                ser["id"], ser["accession_number"], ser["book_title"],
                ser["student_name"], ser["student_admission_no"],
                ser["issue_date"] or "", ser["due_date"] or "", ser["return_date"] or "",
                "overdue" if ser["is_overdue"] else ser["status"],
                ser["overdue_days"], ser["return_condition"] or "",
                ser["issued_by"] or "", ser["returned_by"] or "",
            ])
    else:
        return jsonify({"error": f"Unsupported report type '{report_type}'."}), 400

    if export_fmt == "csv":
        return _csv_response(f"library_report_{rt}.csv", headers, rows)

    return jsonify({
        "report_type": rt,
        "generated_at": utc_now().isoformat(),
        "headers": headers,
        "rows": rows,
        "row_count": len(rows),
    })


# ══════════════════════════════════════════════════════════════════════════════
#  8. INVENTORY IMPORT (CSV & PURE-PYTHON XLSX)
# ══════════════════════════════════════════════════════════════════════════════

IMPORT_TEMPLATE_HEADERS = [
    "title",
    "subtitle",
    "authors",
    "isbn_13",
    "isbn_10",
    "publisher",
    "publication_year",
    "edition",
    "language",
    "category",
    "subject",
    "classification_number",
    "accession_number",
    "barcode",
    "acquisition_date",
    "acquisition_type",
    "supplier_or_donor",
    "purchase_price",
    "currency",
    "condition",
    "shelf_location",
    "status",
    "quantity",
    "notes",
]


def _col_letters_to_index(col_ref: str) -> int:
    letters = re.sub(r"[^A-Za-z]", "", col_ref or "").upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _parse_xlsx_bytes(raw_bytes: bytes) -> list[dict[str, str]]:
    """
    Zero-dependency, zip-bomb-safe pure-Python XLSX parser (sheet 1).
    Supports inlineStr, sharedStrings, numeric, and formula-cached values.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid XLSX file (corrupt or unsupported archive).") from exc

    with zf:
        total_uncompressed = sum(info.file_size for info in zf.infolist())
        if total_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
            raise ValueError("XLSX file exceeds maximum safe uncompressed size limit.")

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            for si in ss_root.findall("s:si", ns):
                texts = [t.text or "" for t in si.findall(".//s:t", ns)]
                shared_strings.append("".join(texts))

        sheet_candidates = [
            n for n in zf.namelist()
            if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        ]
        if not sheet_candidates:
            raise ValueError("XLSX workbook contains no readable worksheets.")
        sheet_candidates.sort()
        sheet_root = ET.fromstring(zf.read(sheet_candidates[0]))
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}

        raw_rows: list[list[str]] = []
        for row_el in sheet_root.findall(".//s:sheetData/s:row", ns):
            row_cells: dict[int, str] = {}
            max_idx = -1
            for c_el in row_el.findall("s:c", ns):
                ref = c_el.attrib.get("r", "")
                c_idx = _col_letters_to_index(ref) if ref else (max_idx + 1)
                c_type = c_el.attrib.get("t", "")
                val = ""
                if c_type == "s":
                    v_el = c_el.find("s:v", ns)
                    if v_el is not None and v_el.text and v_el.text.isdigit():
                        ss_i = int(v_el.text)
                        val = shared_strings[ss_i] if 0 <= ss_i < len(shared_strings) else ""
                elif c_type == "inlineStr":
                    val = "".join(t.text or "" for t in c_el.findall(".//s:t", ns))
                else:
                    v_el = c_el.find("s:v", ns)
                    val = (v_el.text or "") if v_el is not None else ""
                row_cells[c_idx] = val.strip()
                if c_idx > max_idx:
                    max_idx = c_idx
            if max_idx >= 0:
                row_list = [row_cells.get(i, "") for i in range(max_idx + 1)]
                if any(cell != "" for cell in row_list):
                    raw_rows.append(row_list)
            if len(raw_rows) > MAX_IMPORT_ROWS + 1:
                raise ValueError(f"Import file exceeds maximum of {MAX_IMPORT_ROWS} rows.")

    if not raw_rows:
        raise ValueError("Uploaded XLSX worksheet is empty.")
    headers = [h.strip().lower().replace(" ", "_") for h in raw_rows[0]]
    parsed: list[dict[str, str]] = []
    for r in raw_rows[1:]:
        row_dict = {headers[i]: (r[i] if i < len(r) else "").strip() for i in range(len(headers)) if headers[i]}
        if any(row_dict.values()):
            parsed.append(row_dict)
    return parsed


def _parse_csv_bytes(raw_bytes: bytes) -> list[dict[str, str]]:
    try:
        text_data = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text_data = raw_bytes.decode("latin-1")
    reader = csv.DictReader(io.StringIO(text_data))
    if not reader.fieldnames:
        raise ValueError("Uploaded CSV file has no header row.")
    rows: list[dict[str, str]] = []
    for raw in reader:
        norm = {
            (k or "").strip().lower().replace(" ", "_"): (v or "").strip()
            for k, v in raw.items()
            if k is not None
        }
        if any(norm.values()):
            rows.append(norm)
        if len(rows) > MAX_IMPORT_ROWS:
            raise ValueError(f"Import file exceeds maximum of {MAX_IMPORT_ROWS} rows.")
    return rows


def _validate_import_rows(school_id: int, raw_rows: list[dict[str, str]]) -> dict:
    """Validate parsed import rows against school categories, shelves, ISBNs, and accession numbers."""
    categories = {c.name.lower(): c for c in LibraryCategory.query.filter_by(school_id=school_id, is_active=True).all()}
    shelves = {s.display_label.lower(): s for s in LibraryShelf.query.filter_by(school_id=school_id, is_active=True).all()}
    shelves_by_code = {s.shelf_code.lower(): s for s in LibraryShelf.query.filter_by(school_id=school_id, is_active=True).all()}

    existing_accessions = {
        r[0].lower()
        for r in db.session.query(LibraryBookCopy.accession_number).filter_by(school_id=school_id).all()
        if r[0]
    }
    existing_barcodes = {
        r[0].lower()
        for r in db.session.query(LibraryBookCopy.barcode).filter_by(school_id=school_id).all()
        if r[0]
    }
    existing_books = LibraryBook.query.filter_by(school_id=school_id, is_archived=False).all()
    books_by_isbn13 = {b.isbn_13: b for b in existing_books if b.isbn_13}
    books_by_isbn10 = {b.isbn_10: b for b in existing_books if b.isbn_10}
    books_by_title = {b.title.lower(): b for b in existing_books}

    seen_file_acc: set[str] = set()
    seen_file_bc: set[str] = set()

    preview_rows: list[dict] = []
    valid_count = 0
    error_count = 0
    duplicate_warnings = 0

    for idx, r in enumerate(raw_rows, start=2):
        row_errors: list[str] = []
        row_warnings: list[str] = []

        title = (r.get("title") or "").strip()[:255]
        if not title:
            row_errors.append("Missing required column 'title'.")

        isbn_13 = None
        isbn_10 = None
        try:
            isbn_13 = validate_isbn_13(r.get("isbn_13"))
        except ValueError as ve:
            row_errors.append(str(ve))
        try:
            isbn_10 = validate_isbn_10(r.get("isbn_10"))
        except ValueError as ve:
            row_errors.append(str(ve))

        pub_year = None
        if r.get("publication_year"):
            try:
                py = int(float(r["publication_year"]))
                if not (1400 <= py <= datetime.date.today().year + 2):
                    raise ValueError
                pub_year = py
            except ValueError:
                row_errors.append("Invalid publication_year.")

        cat_name = (r.get("category") or "").strip()
        cat_id = None
        if cat_name:
            cat_obj = categories.get(cat_name.lower())
            if not cat_obj:
                row_errors.append(f"Unknown category '{cat_name}'. Create it first or leave blank.")
            else:
                cat_id = cat_obj.id

        shelf_raw = (r.get("shelf_location") or r.get("shelf") or "").strip()
        shelf_id = None
        if shelf_raw:
            sh_obj = shelves.get(shelf_raw.lower()) or shelves_by_code.get(shelf_raw.lower())
            if not sh_obj:
                row_errors.append(f"Unknown shelf_location '{shelf_raw}'. Create it first or leave blank.")
            else:
                shelf_id = sh_obj.id

        acc = (r.get("accession_number") or "").strip()[:64] or None
        if acc:
            if acc.lower() in existing_accessions or acc.lower() in seen_file_acc:
                row_errors.append(f"Duplicate accession_number '{acc}'.")
            else:
                seen_file_acc.add(acc.lower())

        bc = (r.get("barcode") or "").strip()[:80] or None
        if bc:
            if bc.lower() in existing_barcodes or bc.lower() in seen_file_bc:
                row_errors.append(f"Duplicate barcode '{bc}'.")
            else:
                seen_file_bc.add(bc.lower())

        qty = 1
        if r.get("quantity"):
            try:
                qty = int(float(r["quantity"]))
                if not (1 <= qty <= 100):
                    raise ValueError
            except ValueError:
                row_errors.append("Quantity must be between 1 and 100.")
        if qty > 1 and (acc or bc):
            row_errors.append("Cannot supply a single accession_number/barcode when quantity > 1.")

        acq_type = (r.get("acquisition_type") or "purchased").strip().lower()
        if acq_type not in ALLOWED_ACQUISITION_TYPES:
            row_errors.append(f"Invalid acquisition_type '{acq_type}'.")

        cond = (r.get("condition") or "good").strip().lower()
        if cond not in ALLOWED_COPY_CONDITIONS:
            row_errors.append(f"Invalid condition '{cond}'.")

        st_val = (r.get("status") or "available").strip().lower()
        if st_val not in ALLOWED_COPY_STATUSES:
            row_errors.append(f"Invalid status '{st_val}'. Allowed: {', '.join(ALLOWED_COPY_STATUSES)}.")

        acq_date_str = None
        if r.get("acquisition_date"):
            try:
                acq_date_str = _parse_optional_date(r.get("acquisition_date"), "acquisition_date").isoformat()
            except ValueError as ve:
                row_errors.append(str(ve))

        price_val = None
        if r.get("purchase_price"):
            try:
                price_val = float(_parse_optional_price(r.get("purchase_price")))
            except ValueError as ve:
                row_errors.append(str(ve))

        # Check existing book duplicate by ISBN or Title (never auto-overwrite!)
        matched_book = None
        match_reason = None
        if isbn_13 and isbn_13 in books_by_isbn13:
            matched_book = books_by_isbn13[isbn_13]
            match_reason = "isbn_13"
        elif isbn_10 and isbn_10 in books_by_isbn10:
            matched_book = books_by_isbn10[isbn_10]
            match_reason = "isbn_10"
        elif title and title.lower() in books_by_title:
            matched_book = books_by_title[title.lower()]
            match_reason = "title"

        if matched_book:
            duplicate_warnings += 1
            row_warnings.append(
                f"Matches existing catalogue book #{matched_book.id} '{matched_book.title}' by {match_reason}. "
                "Existing book metadata will NOT be overwritten."
            )

        is_valid = len(row_errors) == 0
        if is_valid:
            valid_count += 1
        else:
            error_count += 1

        authors_list, _ = normalize_authors(r.get("authors") or r.get("author"))
        preview_rows.append({
            "row_number": idx,
            "valid": is_valid,
            "errors": row_errors,
            "warnings": row_warnings,
            "matched_book_id": matched_book.id if matched_book else None,
            "matched_by": match_reason,
            "normalized": {
                "title": title,
                "subtitle": (r.get("subtitle") or "").strip()[:255],
                "authors": authors_list,
                "isbn_13": isbn_13 or "",
                "isbn_10": isbn_10 or "",
                "publisher": (r.get("publisher") or "").strip()[:150],
                "publication_year": pub_year,
                "edition": (r.get("edition") or "").strip()[:60],
                "language": (r.get("language") or "English").strip()[:60],
                "category_id": cat_id,
                "category_name": cat_name,
                "subject_name": (r.get("subject") or r.get("subject_name") or "").strip()[:120],
                "classification_number": (r.get("classification_number") or "").strip()[:80],
                "accession_number": acc or "",
                "barcode": bc or "",
                "acquisition_date": acq_date_str or datetime.date.today().isoformat(),
                "acquisition_type": acq_type,
                "supplier_or_donor": (r.get("supplier_or_donor") or "").strip()[:150],
                "purchase_price": price_val,
                "currency": (r.get("currency") or "ZMW").strip().upper()[:10] or "ZMW",
                "condition": cond,
                "shelf_id": shelf_id,
                "shelf_location": shelf_raw,
                "status": st_val,
                "quantity": qty,
                "notes": (r.get("notes") or "").strip()[:1000],
            },
        })

    return {
        "rows": preview_rows,
        "summary": {
            "total_rows": len(preview_rows),
            "valid_rows": valid_count,
            "error_rows": error_count,
            "duplicate_warnings": duplicate_warnings,
        },
    }


@library.route("/import/template", methods=["GET"])
@login_required
def api_library_import_template():
    _, err = _require_library_access()
    if err:
        return err

    sample_rows = [
        [
            "New General Mathematics Book 1", "Zambia Junior Secondary Edition", "M.F. Macrae; A.O. Kalejaiye",
            "9780582089631", "", "Longman", "2022", "4th", "English", "Mathematics", "Mathematics", "510 MAC",
            "", "", datetime.date.today().isoformat(), "purchased", "Bookworld Zambia", "185.00", "ZMW",
            "new", "Main Library > Section A > Shelf 01", "available", "2", "Initial stock",
        ],
    ]
    return _csv_response("schoolstacks_library_import_template.csv", IMPORT_TEMPLATE_HEADERS, sample_rows)


def _canonicalize_import_rows_for_hash(rows: list[dict]) -> list[dict[str, str]]:
    """Build a deterministic canonical representation of preview/confirm rows for SHA-256 token binding."""
    canonical: list[dict[str, str]] = []
    for item in rows:
        src = item.get("normalized") if isinstance(item, dict) and isinstance(item.get("normalized"), dict) else item
        if not isinstance(src, dict):
            continue
        authors_raw = src.get("authors")
        authors_str = "; ".join(str(a) for a in authors_raw) if isinstance(authors_raw, list) else str(authors_raw or "")
        canonical.append({
            "title": str(src.get("title") or ""),
            "subtitle": str(src.get("subtitle") or ""),
            "authors": authors_str,
            "isbn_13": str(src.get("isbn_13") or ""),
            "isbn_10": str(src.get("isbn_10") or ""),
            "publisher": str(src.get("publisher") or ""),
            "publication_year": "" if src.get("publication_year") in (None, "") else str(src.get("publication_year")),
            "edition": str(src.get("edition") or ""),
            "language": str(src.get("language") or "English"),
            "category": str(src.get("category_name") or src.get("category") or ""),
            "subject": str(src.get("subject_name") or src.get("subject") or ""),
            "classification_number": str(src.get("classification_number") or ""),
            "accession_number": str(src.get("accession_number") or ""),
            "barcode": str(src.get("barcode") or ""),
            "acquisition_date": str(src.get("acquisition_date") or ""),
            "acquisition_type": str(src.get("acquisition_type") or "purchased"),
            "supplier_or_donor": str(src.get("supplier_or_donor") or ""),
            "purchase_price": "" if src.get("purchase_price") in (None, "") else str(src.get("purchase_price")),
            "currency": str(src.get("currency") or "ZMW"),
            "condition": str(src.get("condition") or "good"),
            "shelf_location": str(src.get("shelf_location") or ""),
            "status": str(src.get("status") or "available"),
            "quantity": str(src.get("quantity") or 1),
            "notes": str(src.get("notes") or ""),
        })
    return canonical


def _compute_import_payload_hash(canonical_rows: list[dict[str, str]]) -> str:
    encoded = json.dumps(canonical_rows, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@library.route("/import/preview", methods=["POST"])
@login_required
@limiter.limit("30 per hour")
def api_library_import_preview():
    school_id, err = _require_library_access()
    if err:
        return err

    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "Please upload a CSV or XLSX file."}), 400

    fname = file.filename.lower()
    if not fname.endswith((".csv", ".xlsx")):
        return jsonify({"error": "Unsupported file type. Please upload a .csv or .xlsx inventory file."}), 400

    raw_bytes = file.read(MAX_IMPORT_BYTES + 1)
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        return jsonify({"error": "Import file exceeds maximum size limit of 5 MB."}), 400
    if not raw_bytes:
        return jsonify({"error": "Uploaded file is empty."}), 400

    try:
        parsed_rows = _parse_xlsx_bytes(raw_bytes) if fname.endswith(".xlsx") else _parse_csv_bytes(raw_bytes)
    except ValueError as ve:
        return jsonify({"error": str(ve), "code": "INVALID_IMPORT_FILE"}), 400

    if not parsed_rows:
        return jsonify({"error": "No data rows found in uploaded file."}), 400
    if "title" not in parsed_rows[0]:
        return jsonify({"error": "Missing required column 'title' in import header.", "code": "MISSING_REQUIRED_COLUMNS"}), 400

    result = _validate_import_rows(school_id, parsed_rows)
    canonical_rows = _canonicalize_import_rows_for_hash(result["rows"])
    payload_hash = _compute_import_payload_hash(canonical_rows)
    import_token = f"imp_{secrets.token_hex(16)}"
    expires_at = utc_now() + datetime.timedelta(minutes=IMPORT_TOKEN_TTL_MINUTES)

    record_activity(
        "library",
        "inventory_import_preview",
        f"Previewed {result['summary']['total_rows']} import row(s) ({result['summary']['valid_rows']} valid, {result['summary']['error_rows']} errors).",
        school_id=school_id,
        status="issued",
        target_type="library_import_token",
        target_id=import_token,
        metadata={
            "payload_hash": payload_hash,
            "expires_at": expires_at.isoformat(),
            "total_rows": result["summary"]["total_rows"],
            "valid_rows": result["summary"]["valid_rows"],
            "error_rows": result["summary"]["error_rows"],
        },
        commit=True,
    )

    result["import_token"] = import_token
    result["import_token_expires_at"] = expires_at.isoformat()
    return jsonify(result)


@library.route("/import/confirm", methods=["POST"])
@login_required
@limiter.limit("20 per hour")
def api_library_import_confirm():
    school_id, err = _require_library_access()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    rows = data.get("rows")
    duplicate_strategy = (data.get("duplicate_strategy") or "skip").strip().lower()
    if duplicate_strategy not in ("skip", "add_copies_to_existing", "create_new_title"):
        return jsonify({"error": "Invalid duplicate_strategy. Use 'skip', 'add_copies_to_existing', or 'create_new_title'."}), 400
    if not isinstance(rows, list) or not rows:
        return jsonify({"error": "No import rows supplied."}), 400
    if len(rows) > MAX_IMPORT_ROWS:
        return jsonify({"error": f"Maximum {MAX_IMPORT_ROWS} rows per import."}), 400

    import_token = (data.get("import_token") or "").strip()[:80]
    if not import_token:
        return jsonify({
            "error": "A valid server-issued import_token from /api/library/import/preview is required.",
            "code": "MISSING_IMPORT_TOKEN",
        }), 400

    recheck_input = _canonicalize_import_rows_for_hash(rows)
    if not recheck_input:
        return jsonify({"error": "No valid row objects supplied."}), 400
    submitted_hash = _compute_import_payload_hash(recheck_input)

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        # Serialize imports per school and enforce atomic, single-use, scoped token verification
        db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()

        preview_log = (
            db.session.query(ActivityLog)
            .filter_by(
                category="library",
                event_type="inventory_import_preview",
                target_type="library_import_token",
                target_id=import_token,
            )
            .populate_existing()
            .first()
        )
        if not preview_log:
            db.session.rollback()
            return jsonify({
                "error": "Invalid or unrecognized import token. Please re-run import preview.",
                "code": "INVALID_IMPORT_TOKEN",
            }), 400

        if preview_log.school_id != school_id:
            db.session.rollback()
            return jsonify({
                "error": "Import token does not belong to this school.",
                "code": "IMPORT_TOKEN_SCOPE_MISMATCH",
            }), 403

        if preview_log.actor_user_id != current_user.id:
            db.session.rollback()
            return jsonify({
                "error": "Import token belongs to a different user. Please preview the file with your own account.",
                "code": "IMPORT_TOKEN_USER_MISMATCH",
            }), 403

        prior_import = (
            db.session.query(ActivityLog)
            .filter_by(
                school_id=school_id,
                category="library",
                event_type="inventory_imported",
                target_id=import_token,
            )
            .populate_existing()
            .first()
        )
        if preview_log.status == "consumed" or prior_import is not None:
            db.session.rollback()
            return jsonify({
                "error": "This import batch has already been confirmed.",
                "code": "DUPLICATE_IMPORT_CONFIRMATION",
                "import_token": import_token,
            }), 409

        try:
            meta = json.loads(preview_log.metadata_json or "{}")
        except Exception:
            meta = {}
        expected_hash = str(meta.get("payload_hash") or "")
        expires_raw = str(meta.get("expires_at") or "")
        try:
            expires_at = datetime.datetime.fromisoformat(expires_raw)
        except Exception:
            expires_at = None

        now_utc = utc_now()
        if expires_at is not None and expires_at.tzinfo is None and now_utc.tzinfo is not None:
            expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
        elif expires_at is not None and expires_at.tzinfo is not None and now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=datetime.timezone.utc)

        if not expires_at or now_utc > expires_at:
            db.session.rollback()
            return jsonify({
                "error": "Import preview token has expired. Please upload and preview the file again.",
                "code": "EXPIRED_IMPORT_TOKEN",
            }), 400

        if not expected_hash or not hmac.compare_digest(expected_hash, submitted_hash):
            db.session.rollback()
            return jsonify({
                "error": "Submitted import rows do not match the validated preview payload.",
                "code": "IMPORT_PAYLOAD_TAMPERED",
            }), 400

        validated = _validate_import_rows(school_id, recheck_input)
        rejected_rows = [
            {
                "row_number": row_res["row_number"],
                "title": row_res["normalized"]["title"],
                "errors": row_res["errors"],
            }
            for row_res in validated["rows"]
            if not row_res["valid"]
        ]
        if rejected_rows:
            db.session.rollback()
            return jsonify({
                "error": f"Import rejected: {len(rejected_rows)} row(s) failed validation. Correct all errors in the file and re-upload.",
                "code": "IMPORT_VALIDATION_FAILED",
                "imported_titles": 0,
                "imported_copies": 0,
                "rejected_count": len(rejected_rows),
                "rejected_rows": rejected_rows,
            }), 400

        imported_titles = 0
        imported_copies = 0
        skipped_rows: list[dict] = []

        for row_res in validated["rows"]:
            norm = row_res["normalized"]
            matched_id = row_res["matched_book_id"]
            target_book = None

            if matched_id:
                if duplicate_strategy == "skip":
                    skipped_rows.append({
                        "row_number": row_res["row_number"],
                        "title": norm["title"],
                        "reason": f"Matched existing book #{matched_id} (strategy=skip).",
                    })
                    continue
                elif duplicate_strategy == "add_copies_to_existing":
                    target_book = LibraryBook.query.filter_by(id=matched_id, school_id=school_id).first()

            if target_book is None:
                authors_list, authors_text = normalize_authors(norm["authors"])
                target_book = LibraryBook(
                    school_id=school_id,
                    title=norm["title"],
                    subtitle=norm["subtitle"] or None,
                    isbn_10=norm["isbn_10"] or None,
                    isbn_13=norm["isbn_13"] or None,
                    authors_json=json.dumps(authors_list),
                    authors_text=authors_text,
                    publisher=norm["publisher"] or None,
                    publication_year=norm["publication_year"],
                    edition=norm["edition"] or None,
                    language=norm["language"] or "English",
                    category_id=norm["category_id"],
                    subject_name=norm["subject_name"] or None,
                    classification_number=norm["classification_number"] or None,
                    is_archived=False,
                    created_by_user_id=current_user.id,
                )
                db.session.add(target_book)
                db.session.flush()
                imported_titles += 1

            qty = int(norm["quantity"] or 1)
            acc_list = [norm["accession_number"]] if norm["accession_number"] else _allocate_next_accession_numbers(school_id, count=qty)
            acq_date = _parse_optional_date(norm["acquisition_date"]) or datetime.date.today()
            price_dec = _parse_optional_price(norm["purchase_price"])

            for acc in acc_list:
                bc = norm["barcode"] if norm["barcode"] else acc
                cp = LibraryBookCopy(
                    school_id=school_id,
                    book_id=target_book.id,
                    accession_number=acc,
                    barcode=bc,
                    qr_code_id=f"SS-LIB-{school_id}-{acc}",
                    acquisition_date=acq_date,
                    acquisition_type=norm["acquisition_type"],
                    supplier_or_donor=norm["supplier_or_donor"] or None,
                    purchase_price=price_dec,
                    currency=norm["currency"],
                    condition=norm["condition"],
                    shelf_id=norm["shelf_id"],
                    status=norm["status"],
                    notes=norm["notes"] or None,
                    is_archived=(norm["status"] == "withdrawn"),
                    registered_by_user_id=current_user.id,
                )
                db.session.add(cp)
                db.session.flush()
                imported_copies += 1

        if imported_titles == 0 and imported_copies == 0:
            db.session.rollback()
            return jsonify({
                "message": "No new records were imported (all rows were skipped).",
                "code": "NO_RECORDS_IMPORTED",
                "imported_titles": 0,
                "imported_copies": 0,
                "skipped_count": len(skipped_rows),
                "rejected_count": 0,
                "skipped_rows": skipped_rows,
                "rejected_rows": [],
            }), 200

        preview_log.status = "consumed"
        record_activity(
            "library",
            "inventory_imported",
            f"Imported {imported_titles} title(s) and {imported_copies} physical copy/copies ({len(skipped_rows)} skipped).",
            school_id=school_id,
            target_type="library_import",
            target_id=import_token,
            commit=False,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "error": "Import aborted due to a duplicate accession number or barcode collision.",
            "code": "IMPORT_DUPLICATE_CONFLICT",
        }), 409
    except Exception:
        db.session.rollback()
        raise

    return jsonify({
        "message": f"Import complete: {imported_titles} title(s), {imported_copies} copy/copies imported.",
        "imported_titles": imported_titles,
        "imported_copies": imported_copies,
        "skipped_count": len(skipped_rows),
        "rejected_count": 0,
        "skipped_rows": skipped_rows,
        "rejected_rows": [],
    }), 201


# ══════════════════════════════════════════════════════════════════════════════
#  9. PHYSICAL STOCKTAKING
# ══════════════════════════════════════════════════════════════════════════════

def _expected_copies_query(school_id: int, scope_type: str, scope_value: str | None):
    """Return query of non-withdrawn, non-issued physical copies expected on shelves within the stocktake scope."""
    q = LibraryBookCopy.query.join(LibraryBook).filter(
        LibraryBookCopy.school_id == school_id,
        LibraryBookCopy.status.notin_(["withdrawn", "issued"]),
        LibraryBookCopy.is_archived.is_(False),
    )
    if scope_type == "shelf" and scope_value:
        q = q.filter(LibraryBookCopy.shelf_id == int(scope_value))
    elif scope_type == "category" and scope_value:
        q = q.filter(LibraryBook.category_id == int(scope_value))
    elif scope_type == "library" and scope_value:
        shelf_ids = db.session.query(LibraryShelf.id).filter(
            LibraryShelf.school_id == school_id,
            func.lower(LibraryShelf.library_name) == scope_value.lower(),
        )
        q = q.filter(LibraryBookCopy.shelf_id.in_(shelf_ids))
    elif scope_type == "section" and scope_value:
        shelf_ids = db.session.query(LibraryShelf.id).filter(
            LibraryShelf.school_id == school_id,
            func.lower(LibraryShelf.section) == scope_value.lower(),
        )
        q = q.filter(LibraryBookCopy.shelf_id.in_(shelf_ids))
    return q


def _compute_stocktake_discrepancies(st: LibraryStocktake) -> dict:
    expected_copies = _expected_copies_query(st.school_id, st.scope_type, st.scope_value).all()
    expected_ids = {c.id for c in expected_copies}

    scans = (
        LibraryStocktakeScan.query.filter_by(school_id=st.school_id, stocktake_id=st.id)
        .order_by(LibraryStocktakeScan.scanned_at.desc())
        .all()
    )
    scanned_expected_ids = {s.copy_id for s in scans if s.copy_id in expected_ids}

    missing_copies = [_serialize_copy(c, include_book=True) for c in expected_copies if c.id not in scanned_expected_ids]

    def _ser_scan(s: LibraryStocktakeScan) -> dict:
        cp = s.copy
        return {
            "id": s.id,
            "copy_id": s.copy_id,
            "scanned_code": s.scanned_code,
            "scan_result": s.scan_result,
            "observed_condition": s.observed_condition or "",
            "notes": s.notes or "",
            "scanned_by": s.scanned_by.username if s.scanned_by else "—",
            "scanned_at": s.scanned_at.isoformat() if s.scanned_at else None,
            "accession_number": cp.accession_number if cp else None,
            "book_title": cp.book.title if (cp and cp.book) else None,
            "shelf_label": cp.shelf.display_label if (cp and cp.shelf) else None,
        }

    damaged_scans = [_ser_scan(s) for s in scans if s.scan_result == "damaged"]
    unexpected_scans = [_ser_scan(s) for s in scans if s.scan_result == "unexpected_scope"]
    unknown_barcodes = [_ser_scan(s) for s in scans if s.scan_result == "unknown_barcode"]
    found_scans = [_ser_scan(s) for s in scans if s.scan_result == "found"]

    return {
        "expected_count": len(expected_copies),
        "scanned_count": len(scanned_expected_ids),
        "missing_count": len(missing_copies),
        "damaged_count": len(damaged_scans),
        "unexpected_count": len(unexpected_scans) + len(unknown_barcodes),
        "missing_copies": missing_copies,
        "damaged_scans": damaged_scans,
        "unexpected_scans": unexpected_scans,
        "unknown_barcodes": unknown_barcodes,
        "found_scans": found_scans,
        "all_scans": [_ser_scan(s) for s in scans],
    }


@library.route("/stocktakes", methods=["GET", "POST"])
@login_required
def api_library_stocktakes():
    school_id, err = _require_library_access()
    if err:
        return err

    if request.method == "GET":
        sessions = (
            LibraryStocktake.query.filter_by(school_id=school_id)
            .order_by(LibraryStocktake.started_at.desc(), LibraryStocktake.id.desc())
            .limit(50)
            .all()
        )
        return jsonify({"stocktakes": [_serialize_stocktake(s) for s in sessions]})

    data = request.get_json(silent=True) or {}
    title = (data.get("title") or f"Library Stocktake {datetime.date.today().isoformat()}").strip()[:150]
    scope_type = (data.get("scope_type") or "all").strip().lower()
    if scope_type not in ALLOWED_STOCKTAKE_SCOPES:
        return jsonify({"error": f"Invalid scope_type. Allowed: {', '.join(ALLOWED_STOCKTAKE_SCOPES)}."}), 400

    raw_scope_val = (str(data.get("scope_value") or "")).strip() or None
    scope_label = "Entire Library Inventory"

    if scope_type == "shelf":
        if not raw_scope_val or not raw_scope_val.isdigit():
            return jsonify({"error": "A valid shelf_id is required for shelf scope."}), 400
        sh = LibraryShelf.query.filter_by(id=int(raw_scope_val), school_id=school_id).first()
        if not sh:
            return jsonify({"error": "Shelf not found in your school."}), 404
        scope_label = f"Shelf: {sh.display_label}"
    elif scope_type == "category":
        if not raw_scope_val or not raw_scope_val.isdigit():
            return jsonify({"error": "A valid category_id is required for category scope."}), 400
        cat = LibraryCategory.query.filter_by(id=int(raw_scope_val), school_id=school_id).first()
        if not cat:
            return jsonify({"error": "Category not found in your school."}), 404
        scope_label = f"Category: {cat.name}"
    elif scope_type == "library":
        if not raw_scope_val:
            return jsonify({"error": "Library name is required for library scope."}), 400
        scope_label = f"Library: {raw_scope_val}"
    elif scope_type == "section":
        if not raw_scope_val:
            return jsonify({"error": "Section name is required for section scope."}), 400
        scope_label = f"Section: {raw_scope_val}"
    else:
        raw_scope_val = None

    # Prevent multiple active stocktakes for overlapping/identical scope
    active_sessions = LibraryStocktake.query.filter(
        LibraryStocktake.school_id == school_id,
        LibraryStocktake.status.in_(["draft", "in_progress"]),
    ).all()
    for act in active_sessions:
        if (
            act.scope_type == "all"
            or scope_type == "all"
            or (act.scope_type == scope_type and (act.scope_value or "").lower() == (raw_scope_val or "").lower())
        ):
            return jsonify({
                "error": f"An active stocktake ({act.reference_code} — {act.scope_label}) already covers this inventory scope.",
                "code": "ACTIVE_STOCKTAKE_EXISTS",
                "active_stocktake_id": act.id,
            }), 409

    expected_count = _expected_copies_query(school_id, scope_type, raw_scope_val).count()
    ref_code = f"STK-{datetime.date.today().strftime('%Y%m%d')}-{LibraryStocktake.query.filter_by(school_id=school_id).count() + 1:04d}"

    st = LibraryStocktake(
        school_id=school_id,
        reference_code=ref_code,
        title=title,
        scope_type=scope_type,
        scope_value=raw_scope_val,
        scope_label=scope_label,
        status="in_progress",
        started_by_user_id=current_user.id,
        expected_count=expected_count,
        scanned_count=0,
        missing_count=expected_count,
        unexpected_count=0,
        damaged_count=0,
        notes=(data.get("notes") or "").strip()[:1000] or None,
    )
    db.session.add(st)
    db.session.flush()
    record_activity(
        "library",
        "stocktake_started",
        f"Started physical stocktake {st.reference_code} ({st.scope_label}, expected {expected_count} copies).",
        school_id=school_id,
        target_type="library_stocktake",
        target_id=st.reference_code,
        commit=False,
    )
    db.session.commit()
    return jsonify({"message": f"Stocktake {st.reference_code} started.", "stocktake": _serialize_stocktake(st)}), 201


@library.route("/stocktakes/<int:stocktake_id>", methods=["GET"])
@login_required
def api_library_stocktake_detail(stocktake_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    st = LibraryStocktake.query.filter_by(id=stocktake_id, school_id=school_id).first()
    if not st:
        return jsonify({"error": "Stocktake session not found."}), 404

    disc = _compute_stocktake_discrepancies(st)
    return jsonify({
        "stocktake": _serialize_stocktake(st),
        "discrepancies": disc,
    })


@library.route("/stocktakes/<int:stocktake_id>/scan", methods=["POST"])
@login_required
def api_library_stocktake_scan(stocktake_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    code = (data.get("code") or data.get("barcode") or data.get("accession_number") or "").strip()[:120]
    if not code:
        return jsonify({"error": "Barcode or accession number is required."}), 400

    observed_condition = (data.get("observed_condition") or "").strip().lower() or None
    if observed_condition and observed_condition not in ALLOWED_COPY_CONDITIONS:
        return jsonify({"error": f"Invalid observed_condition. Allowed: {', '.join(ALLOWED_COPY_CONDITIONS)}."}), 400
    notes = (data.get("notes") or "").strip()[:500] or None

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        st = (
            db.session.query(LibraryStocktake)
            .filter_by(id=stocktake_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not st:
            db.session.rollback()
            return jsonify({"error": "Stocktake session not found."}), 404
        if st.status != "in_progress":
            db.session.rollback()
            return jsonify({"error": f"Cannot scan copies into a '{st.status}' stocktake."}), 400

        cp = (
            LibraryBookCopy.query.filter(
                LibraryBookCopy.school_id == school_id,
                or_(
                    func.lower(LibraryBookCopy.barcode) == code.lower(),
                    func.lower(LibraryBookCopy.accession_number) == code.lower(),
                    func.lower(LibraryBookCopy.qr_code_id) == code.lower(),
                ),
            )
            .first()
        )

        if cp:
            existing_scan = LibraryStocktakeScan.query.filter_by(
                school_id=school_id, stocktake_id=st.id, copy_id=cp.id
            ).first()
            if existing_scan:
                db.session.rollback()
                return jsonify({
                    "message": f"Copy {cp.accession_number} was already scanned in this stocktake.",
                    "duplicate_scan": True,
                    "scan_result": existing_scan.scan_result,
                    "copy": _serialize_copy(cp, include_book=True),
                    "stocktake": _serialize_stocktake(st),
                }), 200

            expected_ids = {c.id for c in _expected_copies_query(school_id, st.scope_type, st.scope_value).all()}
            if cp.id not in expected_ids:
                scan_result = "unexpected_scope"
            elif observed_condition == "damaged" or cp.condition == "damaged" or cp.status == "damaged":
                scan_result = "damaged"
            else:
                scan_result = "found"

            scan_row = LibraryStocktakeScan(
                school_id=school_id,
                stocktake_id=st.id,
                copy_id=cp.id,
                scanned_code=code,
                scan_result=scan_result,
                observed_condition=observed_condition or cp.condition,
                notes=notes,
                scanned_by_user_id=current_user.id,
            )
            db.session.add(scan_row)
            db.session.flush()
        else:
            # Unknown barcode — report without auto-registering any duplicate copy
            scan_result = "unknown_barcode"
            scan_row = LibraryStocktakeScan(
                school_id=school_id,
                stocktake_id=st.id,
                copy_id=None,
                scanned_code=code,
                scan_result=scan_result,
                observed_condition=observed_condition,
                notes=notes,
                scanned_by_user_id=current_user.id,
            )
            db.session.add(scan_row)
            db.session.flush()

        disc = _compute_stocktake_discrepancies(st)
        st.expected_count = disc["expected_count"]
        st.scanned_count = disc["scanned_count"]
        st.missing_count = disc["missing_count"]
        st.damaged_count = disc["damaged_count"]
        st.unexpected_count = disc["unexpected_count"]
        db.session.commit()

        return jsonify({
            "message": f"Recorded scan ({scan_result}) for '{code}'.",
            "duplicate_scan": False,
            "scan_result": scan_result,
            "copy": _serialize_copy(cp, include_book=True) if cp else None,
            "stocktake": _serialize_stocktake(st),
        }), 201
    except IntegrityError:
        db.session.rollback()
        st_cur = LibraryStocktake.query.filter_by(id=stocktake_id, school_id=school_id).first()
        return jsonify({
            "message": f"Copy '{code}' was already scanned in this stocktake.",
            "duplicate_scan": True,
            "scan_result": "duplicate",
            "stocktake": _serialize_stocktake(st_cur) if st_cur else None,
        }), 200
    except Exception:
        db.session.rollback()
        raise


@library.route("/stocktakes/<int:stocktake_id>/complete", methods=["POST"])
@login_required
def api_library_stocktake_complete(stocktake_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        st = (
            db.session.query(LibraryStocktake)
            .filter_by(id=stocktake_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not st:
            db.session.rollback()
            return jsonify({"error": "Stocktake session not found."}), 404
        if st.status != "in_progress":
            db.session.rollback()
            return jsonify({"error": f"Only an in-progress stocktake can be completed (current: {st.status})."}), 400

        if data.get("notes"):
            st.notes = str(data.get("notes")).strip()[:1000]

        disc = _compute_stocktake_discrepancies(st)
        st.expected_count = disc["expected_count"]
        st.scanned_count = disc["scanned_count"]
        st.missing_count = disc["missing_count"]
        st.damaged_count = disc["damaged_count"]
        st.unexpected_count = disc["unexpected_count"]
        st.status = "completed"
        st.completed_by_user_id = current_user.id
        st.completed_at = utc_now()

        # Never automatically delete or withdraw missing copies — keep flagged for explicit reconciliation!
        record_activity(
            "library",
            "stocktake_completed",
            f"Completed stocktake {st.reference_code}: {st.scanned_count}/{st.expected_count} scanned, {st.missing_count} missing, {st.damaged_count} damaged, {st.unexpected_count} unexpected.",
            school_id=school_id,
            target_type="library_stocktake",
            target_id=st.reference_code,
            commit=False,
        )
        db.session.commit()
        return jsonify({
            "message": f"Stocktake {st.reference_code} completed. Missing copies are flagged for explicit review.",
            "stocktake": _serialize_stocktake(st),
            "discrepancies": disc,
        })
    except Exception:
        db.session.rollback()
        raise


@library.route("/stocktakes/<int:stocktake_id>/cancel", methods=["POST"])
@login_required
def api_library_stocktake_cancel(stocktake_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        st = (
            db.session.query(LibraryStocktake)
            .filter_by(id=stocktake_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not st:
            db.session.rollback()
            return jsonify({"error": "Stocktake session not found."}), 404
        if st.status not in ("draft", "in_progress"):
            db.session.rollback()
            return jsonify({"error": f"Cannot cancel a '{st.status}' stocktake."}), 400

        st.status = "cancelled"
        record_activity("library", "stocktake_cancelled", f"Cancelled stocktake {st.reference_code}.", school_id=school_id, commit=False)
        db.session.commit()
        return jsonify({"message": f"Stocktake {st.reference_code} cancelled.", "stocktake": _serialize_stocktake(st)})
    except Exception:
        db.session.rollback()
        raise


@library.route("/stocktakes/<int:stocktake_id>/reconcile", methods=["POST"])
@login_required
def api_library_stocktake_reconcile(stocktake_id: int):
    """Explicit authorized librarian/admin confirmation to update flagged missing or damaged copy statuses."""
    school_id, err = _require_library_access()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    try:
        mark_missing_ids = sorted({int(x) for x in (data.get("mark_missing_copy_ids") or [])})
        mark_damaged_ids = sorted({int(x) for x in (data.get("mark_damaged_copy_ids") or [])})
    except (ValueError, TypeError):
        return jsonify({"error": "Copy IDs must be valid integers."}), 400

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        st = LibraryStocktake.query.filter_by(id=stocktake_id, school_id=school_id).first()
        if not st:
            db.session.rollback()
            return jsonify({"error": "Stocktake session not found."}), 404

        # Canonical lock order: lock LibraryBookCopy rows in ascending ID order before checking active LibraryLoan
        all_target_ids = sorted(set(mark_missing_ids) | set(mark_damaged_ids))
        missing_set = set(mark_missing_ids)
        damaged_set = set(mark_damaged_ids)
        updated = 0

        for cid in all_target_ids:
            cp = (
                db.session.query(LibraryBookCopy)
                .filter_by(id=cid, school_id=school_id)
                .with_for_update()
                .populate_existing()
                .first()
            )
            if not cp or cp.status in ("withdrawn", "issued"):
                continue
            active_loan = (
                db.session.query(LibraryLoan)
                .filter_by(school_id=school_id, copy_id=cp.id, status="issued")
                .first()
            )
            if active_loan:
                continue
            if cid in damaged_set:
                cp.status = "damaged"
                cp.condition = "damaged"
                updated += 1
            elif cid in missing_set:
                cp.status = "missing"
                updated += 1

        record_activity(
            "library",
            "stocktake_reconciled",
            f"Confirmed status reconciliation on {updated} copy/copies from stocktake {st.reference_code}.",
            school_id=school_id,
            target_type="library_stocktake",
            target_id=st.reference_code,
            commit=False,
        )
        db.session.commit()
        return jsonify({"message": f"Reconciled {updated} copy status(es).", "updated_count": updated})
    except Exception:
        db.session.rollback()
        raise


# ══════════════════════════════════════════════════════════════════════════════
#  10. PHYSICAL BOOK CIRCULATION (ISSUING, RETURNS, OVERDUE & BORROWING HISTORY)
# ══════════════════════════════════════════════════════════════════════════════

def _serialize_loan(loan: LibraryLoan, *, today: datetime.date | None = None) -> dict:
    ref_day = today or datetime.date.today()
    is_overdue = bool(loan.status == "issued" and loan.due_date and loan.due_date < ref_day)
    overdue_days = max(0, (ref_day - loan.due_date).days) if is_overdue else 0
    cp = loan.copy
    bk = loan.book or (cp.book if cp else None)
    stu = loan.student
    stu_name = (
        f"{stu.first_name or ''} {stu.last_name or ''}".strip()
        if stu
        else "Unknown Student"
    )
    cls_name = stu.school_class.name if (stu and getattr(stu, "school_class", None)) else ""
    return {
        "id": loan.id,
        "school_id": loan.school_id,
        "copy_id": loan.copy_id,
        "book_id": loan.book_id,
        "student_id": loan.student_id,
        "accession_number": cp.accession_number if cp else "",
        "barcode": cp.barcode if cp else "",
        "copy_status": cp.status if cp else "",
        "copy_condition": cp.condition if cp else "",
        "shelf_label": cp.shelf.display_label if (cp and cp.shelf) else "Unassigned",
        "book_title": bk.title if bk else "",
        "book_authors": bk.authors_text if bk else "",
        "isbn_13": bk.isbn_13 if bk else None,
        "student_name": stu_name,
        "student_admission_no": stu.admission_no if stu else "",
        "student_class": cls_name,
        "issue_date": loan.issue_date.isoformat() if loan.issue_date else None,
        "due_date": loan.due_date.isoformat() if loan.due_date else None,
        "return_date": loan.return_date.isoformat() if loan.return_date else None,
        "status": loan.status,
        "effective_status": "overdue" if is_overdue else loan.status,
        "is_overdue": is_overdue,
        "overdue_days": overdue_days,
        "issue_condition": loan.issue_condition or "",
        "return_condition": loan.return_condition or "",
        "issue_remarks": loan.issue_remarks or "",
        "return_remarks": loan.return_remarks or "",
        "issued_by": loan.issued_by.username if loan.issued_by else "",
        "returned_by": loan.returned_by.username if loan.returned_by else "",
        "created_at": loan.created_at.isoformat() if loan.created_at else None,
        "updated_at": loan.updated_at.isoformat() if loan.updated_at else None,
    }


@library.route("/students/search", methods=["GET"])
@login_required
def api_library_students_search():
    """Search active students in the authenticated school for book issuing."""
    school_id, err = _require_library_access()
    if err:
        return err

    q_str = (request.args.get("q") or "").strip()
    limit = max(1, min(50, request.args.get("limit", type=int) or 20))
    query = Student.query.filter_by(school_id=school_id, status="active")
    if q_str:
        like = f"%{q_str}%"
        query = query.filter(
            or_(
                Student.first_name.ilike(like),
                Student.last_name.ilike(like),
                Student.admission_no.ilike(like),
            )
        )
    students = query.order_by(Student.first_name.asc(), Student.last_name.asc()).limit(limit).all()

    active_counts = dict(
        db.session.query(LibraryLoan.student_id, func.count(LibraryLoan.id))
        .filter(LibraryLoan.school_id == school_id, LibraryLoan.status == "issued")
        .group_by(LibraryLoan.student_id)
        .all()
    )

    return jsonify({
        "students": [
            {
                "id": s.id,
                "admission_no": s.admission_no,
                "full_name": f"{s.first_name or ''} {s.last_name or ''}".strip(),
                "class_name": s.school_class.name if getattr(s, "school_class", None) else "",
                "active_loans_count": int(active_counts.get(s.id, 0)),
            }
            for s in students
        ]
    })


@library.route("/loans", methods=["GET", "POST"])
@login_required
def api_library_loans():
    """List/search loans (GET) or issue an available physical book copy to a student (POST)."""
    school_id, err = _require_library_access()
    if err:
        return err

    today = datetime.date.today()

    if request.method == "GET":
        q_str = (request.args.get("q") or "").strip()
        status_f = (request.args.get("status") or "all").strip().lower()
        student_id = request.args.get("student_id", type=int)
        copy_id = request.args.get("copy_id", type=int)
        book_id = request.args.get("book_id", type=int)
        date_from_raw = (request.args.get("date_from") or "").strip()
        date_to_raw = (request.args.get("date_to") or "").strip()
        page = max(1, request.args.get("page", type=int) or 1)
        per_page = max(1, min(100, request.args.get("per_page", type=int) or 25))

        query = (
            LibraryLoan.query
            .join(LibraryBookCopy, LibraryLoan.copy_id == LibraryBookCopy.id)
            .join(LibraryBook, LibraryLoan.book_id == LibraryBook.id)
            .join(Student, LibraryLoan.student_id == Student.id)
            .filter(LibraryLoan.school_id == school_id)
        )
        if student_id:
            query = query.filter(LibraryLoan.student_id == student_id)
        if copy_id:
            query = query.filter(LibraryLoan.copy_id == copy_id)
        if book_id:
            query = query.filter(LibraryLoan.book_id == book_id)
        if status_f == "overdue":
            query = query.filter(LibraryLoan.status == "issued", LibraryLoan.due_date < today)
        elif status_f in ("issued", "outstanding"):
            query = query.filter(LibraryLoan.status == "issued")
        elif status_f in ("returned", "lost"):
            query = query.filter(LibraryLoan.status == status_f)
        elif status_f != "all":
            return jsonify({"error": f"Invalid status filter '{status_f}'."}), 400

        try:
            d_from = _parse_optional_date(date_from_raw, "date_from")
            d_to = _parse_optional_date(date_to_raw, "date_to")
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        if d_from:
            query = query.filter(LibraryLoan.issue_date >= d_from)
        if d_to:
            query = query.filter(LibraryLoan.issue_date <= d_to)

        if q_str:
            like = f"%{q_str}%"
            query = query.filter(
                or_(
                    LibraryBookCopy.accession_number.ilike(like),
                    LibraryBookCopy.barcode.ilike(like),
                    LibraryBook.title.ilike(like),
                    LibraryBook.authors_text.ilike(like),
                    Student.first_name.ilike(like),
                    Student.last_name.ilike(like),
                    Student.admission_no.ilike(like),
                )
            )

        total = query.count()
        items = (
            query.order_by(LibraryLoan.created_at.desc(), LibraryLoan.id.desc())
            .offset((page - 1) * per_page)
            .limit(per_page)
            .all()
        )
        return jsonify({
            "loans": [_serialize_loan(ln, today=today) for ln in items],
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "pages": max(1, (total + per_page - 1) // per_page),
            },
        })

    # POST — Issue a physical book copy (transactional & concurrency-safe)
    data = request.get_json(silent=True) or {}
    try:
        student_id = int(data.get("student_id"))
    except (ValueError, TypeError):
        return jsonify({"error": "A valid student_id is required.", "code": "INVALID_STUDENT"}), 400

    copy_id_raw = data.get("copy_id")
    accession_raw = (data.get("accession_number") or "").strip()
    copy_id = None
    if copy_id_raw not in (None, ""):
        try:
            copy_id = int(copy_id_raw)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid copy_id.", "code": "INVALID_COPY"}), 400
    elif not accession_raw:
        return jsonify({"error": "Either copy_id or accession_number is required.", "code": "COPY_REQUIRED"}), 400

    try:
        issue_date = _parse_optional_date(data.get("issue_date"), "Issue date") or today
        due_date = _parse_optional_date(data.get("due_date"), "Due date")
    except ValueError as ve:
        return jsonify({"error": str(ve), "code": "INVALID_DATE"}), 400

    if not due_date:
        due_date = issue_date + datetime.timedelta(days=14)
    if due_date < issue_date:
        return jsonify({"error": "Due date cannot be earlier than issue date.", "code": "INVALID_DUE_DATE"}), 400

    issue_remarks = (data.get("remarks") or data.get("issue_remarks") or "").strip()[:1000] or None

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        student = Student.query.filter_by(id=student_id, school_id=school_id).first()
        if not student:
            db.session.rollback()
            return jsonify({"error": "Student not found in your school.", "code": "STUDENT_NOT_FOUND"}), 404
        if student.status != "active":
            db.session.rollback()
            return jsonify({"error": "Cannot issue books to an inactive student.", "code": "STUDENT_INACTIVE"}), 400

        cp_query = db.session.query(LibraryBookCopy).filter(LibraryBookCopy.school_id == school_id)
        if copy_id is not None:
            cp_query = cp_query.filter(LibraryBookCopy.id == copy_id)
        else:
            cp_query = cp_query.filter(
                or_(
                    LibraryBookCopy.accession_number == accession_raw,
                    LibraryBookCopy.barcode == accession_raw,
                )
            )
        cp = cp_query.with_for_update().populate_existing().first()
        if not cp:
            db.session.rollback()
            return jsonify({"error": "Physical book copy not found in your school.", "code": "COPY_NOT_FOUND"}), 404

        if cp.is_archived or cp.status == "withdrawn":
            db.session.rollback()
            return jsonify({"error": f"Copy {cp.accession_number} is withdrawn/archived and cannot be issued.", "code": "COPY_UNAVAILABLE"}), 409

        if cp.status != "available":
            db.session.rollback()
            return jsonify({
                "error": f"Copy {cp.accession_number} is currently '{cp.status}' and is not available for issuing.",
                "code": "COPY_UNAVAILABLE",
            }), 409

        existing_active = (
            db.session.query(LibraryLoan)
            .filter_by(school_id=school_id, copy_id=cp.id, status="issued")
            .first()
        )
        if existing_active:
            db.session.rollback()
            return jsonify({
                "error": f"Copy {cp.accession_number} already has an active loan.",
                "code": "DUPLICATE_ACTIVE_LOAN",
            }), 409

        loan = LibraryLoan(
            school_id=school_id,
            copy_id=cp.id,
            book_id=cp.book_id,
            student_id=student.id,
            issued_by_user_id=current_user.id,
            issue_date=issue_date,
            due_date=due_date,
            status="issued",
            issue_condition=cp.condition,
            issue_remarks=issue_remarks,
        )
        cp.status = "issued"
        db.session.add(loan)
        db.session.flush()

        record_activity(
            "library",
            "book_issued",
            (
                f"Issued copy {cp.accession_number} ({cp.book.title if cp.book else ''}) "
                f"to {student.first_name} {student.last_name} ({student.admission_no}); due {due_date.isoformat()}."
            ),
            school_id=school_id,
            target_type="library_loan",
            target_id=str(loan.id),
            commit=False,
        )
        db.session.commit()
        return jsonify({
            "message": f"Issued copy {cp.accession_number} to {student.first_name} {student.last_name}.",
            "loan": _serialize_loan(loan, today=today),
        }), 201
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "error": "This physical copy was just issued in another concurrent request.",
            "code": "CONCURRENT_ISSUE_CONFLICT",
        }), 409
    except Exception:
        db.session.rollback()
        raise


@library.route("/loans/overdue", methods=["GET"])
@login_required
def api_library_overdue_loans():
    """Return all currently overdue physical book loans for the authenticated school."""
    school_id, err = _require_library_access()
    if err:
        return err

    today = datetime.date.today()
    loans = (
        LibraryLoan.query.filter(
            LibraryLoan.school_id == school_id,
            LibraryLoan.status == "issued",
            LibraryLoan.due_date < today,
        )
        .order_by(LibraryLoan.due_date.asc(), LibraryLoan.id.asc())
        .all()
    )
    serialized = [_serialize_loan(ln, today=today) for ln in loans]
    max_days = max((x["overdue_days"] for x in serialized), default=0)
    affected_students = len({x["student_id"] for x in serialized})
    return jsonify({
        "summary": {
            "total_overdue": len(serialized),
            "max_overdue_days": max_days,
            "affected_students": affected_students,
        },
        "loans": serialized,
    })


@library.route("/loans/<int:loan_id>", methods=["GET"])
@login_required
def api_library_loan_detail(loan_id: int):
    school_id, err = _require_library_access()
    if err:
        return err

    loan = LibraryLoan.query.filter_by(id=loan_id, school_id=school_id).first()
    if not loan:
        return jsonify({"error": "Loan record not found in your school."}), 404
    return jsonify({"loan": _serialize_loan(loan)})


@library.route("/loans/<int:loan_id>/return", methods=["POST"])
@login_required
def api_library_return_loan(loan_id: int):
    """
    Process a physical book return (good / damaged / lost) and preserve immutable loan history.
    Canonical lock order (matching POST /loans, copy edit/withdraw, and stocktake reconcile):
      1. Lock LibraryBookCopy (FOR UPDATE)
      2. Lock LibraryLoan (FOR UPDATE)
    """
    school_id, err = _require_library_access()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    return_condition = (data.get("return_condition") or "good").strip().lower()
    if return_condition not in ALLOWED_RETURN_CONDITIONS:
        return jsonify({
            "error": f"Invalid return_condition '{return_condition}'. Allowed: {', '.join(ALLOWED_RETURN_CONDITIONS)}.",
            "code": "INVALID_RETURN_CONDITION",
        }), 400

    today = datetime.date.today()
    try:
        return_date = _parse_optional_date(data.get("return_date"), "Return date") or today
    except ValueError as ve:
        return jsonify({"error": str(ve), "code": "INVALID_DATE"}), 400

    remarks = (data.get("remarks") or data.get("return_remarks") or "").strip()[:1000] or None

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        # Step 1: Identify copy_id for this school-scoped loan without locking LibraryLoan first
        loan_ref = (
            db.session.query(LibraryLoan.id, LibraryLoan.copy_id)
            .filter_by(id=loan_id, school_id=school_id)
            .first()
        )
        if not loan_ref:
            db.session.rollback()
            return jsonify({"error": "Loan record not found in your school.", "code": "LOAN_NOT_FOUND"}), 404

        # Step 2 (Canonical Lock Order #1): Lock LibraryBookCopy first
        cp = (
            db.session.query(LibraryBookCopy)
            .filter_by(id=loan_ref.copy_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not cp:
            db.session.rollback()
            return jsonify({"error": "Associated physical copy not found."}), 404

        # Step 3 (Canonical Lock Order #2): Lock LibraryLoan and re-verify ownership & active status
        loan = (
            db.session.query(LibraryLoan)
            .filter_by(id=loan_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not loan or loan.copy_id != cp.id:
            db.session.rollback()
            return jsonify({"error": "Loan record not found in your school.", "code": "LOAN_NOT_FOUND"}), 404
        if loan.status != "issued":
            db.session.rollback()
            return jsonify({
                "error": f"Loan #{loan.id} is already closed (status='{loan.status}').",
                "code": "LOAN_ALREADY_CLOSED",
            }), 409
        if return_date < loan.issue_date:
            db.session.rollback()
            return jsonify({
                "error": "Return date cannot be earlier than the issue date.",
                "code": "INVALID_RETURN_DATE",
            }), 400

        loan.return_date = return_date
        loan.return_condition = return_condition
        loan.return_remarks = remarks
        loan.returned_by_user_id = current_user.id

        if return_condition == "good":
            loan.status = "returned"
            cp.status = "available"
            cp.condition = "good"
        elif return_condition == "damaged":
            loan.status = "returned"
            cp.status = "damaged"
            cp.condition = "damaged"
        else:  # lost
            loan.status = "lost"
            cp.status = "lost"
            cp.condition = "lost"

        event_name = "book_reported_lost" if return_condition == "lost" else "book_returned"
        record_activity(
            "library",
            event_name,
            (
                f"Processed return for copy {cp.accession_number} (loan #{loan.id}): "
                f"condition={return_condition}, copy_status={cp.status}."
            ),
            school_id=school_id,
            target_type="library_loan",
            target_id=str(loan.id),
            commit=False,
        )
        db.session.commit()
        return jsonify({
            "message": f"Return recorded for copy {cp.accession_number} (condition: {return_condition}).",
            "loan": _serialize_loan(loan, today=today),
            "copy": _serialize_copy(cp, include_book=True),
        }), 200
    except Exception:
        db.session.rollback()
        raise


@library.route("/my-loans", methods=["GET"])
@login_required
def api_library_student_my_loans():
    """Student-only endpoint: view own currently borrowed books, overdue status, and full borrowing history."""
    if not current_user.is_authenticated:
        return jsonify({"error": "Authentication required.", "code": "UNAUTHORIZED"}), 401
    if current_user.role != "student":
        return jsonify({"error": "Student account required.", "code": "STUDENT_REQUIRED"}), 403
    school_id = get_current_school_id(required=False)
    if not school_id:
        return jsonify({"error": "School context required."}), 403

    stu = Student.query.filter_by(school_id=school_id, user_id=current_user.id).first()
    if not stu:
        return jsonify({"error": "Student profile not found."}), 404

    today = datetime.date.today()
    loans = (
        LibraryLoan.query.filter_by(school_id=school_id, student_id=stu.id)
        .order_by(LibraryLoan.issue_date.desc(), LibraryLoan.id.desc())
        .all()
    )
    serialized = [_serialize_loan(ln, today=today) for ln in loans]
    current_loans = [x for x in serialized if x["status"] == "issued"]
    history_loans = [x for x in serialized if x["status"] != "issued"]
    overdue_count = sum(1 for x in current_loans if x["is_overdue"])

    return jsonify({
        "student": {
            "id": stu.id,
            "full_name": f"{stu.first_name or ''} {stu.last_name or ''}".strip(),
            "admission_no": stu.admission_no,
            "class_name": stu.school_class.name if getattr(stu, "school_class", None) else "",
        },
        "summary": {
            "active_loans": len(current_loans),
            "overdue_loans": overdue_count,
            "total_history": len(serialized),
        },
        "current_loans": current_loans,
        "history": history_loans,
        "all_loans": serialized,
    })


@library.route("/parent/loans", methods=["GET"])
@login_required
def api_library_parent_loans():
    """Parent-only endpoint: view borrowing history & outstanding loans for linked children only."""
    if not current_user.is_authenticated:
        return jsonify({"error": "Authentication required.", "code": "UNAUTHORIZED"}), 401
    if current_user.role != "parent":
        return jsonify({"error": "Parent account required.", "code": "PARENT_REQUIRED"}), 403
    school_id = get_current_school_id(required=False)
    if not school_id:
        return jsonify({"error": "School context required."}), 403

    parent = Parent.query.filter_by(school_id=school_id, user_id=current_user.id).first()
    if not parent:
        return jsonify({"error": "Parent profile not found."}), 404

    links = (
        ParentStudent.query.filter_by(school_id=school_id, parent_id=parent.id)
        .all()
    )
    linked_students = [
        lnk.student
        for lnk in links
        if lnk.student is not None and lnk.student.school_id == school_id
    ]
    linked_ids = {s.id for s in linked_students}

    requested_student_id = request.args.get("student_id", type=int)
    if requested_student_id is not None:
        if requested_student_id not in linked_ids:
            return jsonify({
                "error": "You are not authorized to view borrowing history for that student.",
                "code": "CHILD_NOT_LINKED",
            }), 403
        linked_students = [s for s in linked_students if s.id == requested_student_id]

    today = datetime.date.today()
    children_payload = []
    for stu in linked_students:
        loans = (
            LibraryLoan.query.filter_by(school_id=school_id, student_id=stu.id)
            .order_by(LibraryLoan.issue_date.desc(), LibraryLoan.id.desc())
            .all()
        )
        serialized = [_serialize_loan(ln, today=today) for ln in loans]
        current_loans = [x for x in serialized if x["status"] == "issued"]
        history_loans = [x for x in serialized if x["status"] != "issued"]
        overdue_count = sum(1 for x in current_loans if x["is_overdue"])
        children_payload.append({
            "student_id": stu.id,
            "student_name": f"{stu.first_name or ''} {stu.last_name or ''}".strip(),
            "admission_no": stu.admission_no,
            "class_name": stu.school_class.name if getattr(stu, "school_class", None) else "",
            "summary": {
                "active_loans": len(current_loans),
                "overdue_loans": overdue_count,
                "total_history": len(serialized),
            },
            "current_loans": current_loans,
            "history": history_loans,
            "all_loans": serialized,
        })

    return jsonify({"children": children_payload})
