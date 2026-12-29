"""
blueprints/boarding.py — Phase 0014 Boarding Accommodation Management API.

Optional per-school module gated by `School.boarding_enabled`.
Provides Admin-only, school-isolated, concurrency-safe endpoints for:
  - Dashboard KPIs & recent allocations
  - Boarding Houses / Hostels (archive-safe, never hard-deleted with history)
  - Dormitory Rooms (capacity enforcement, active-allocation protection)
  - Individual Beds (single/batch generation up to room capacity; occupancy derived strictly from active allocations)
  - Student Allocations, Check-outs & Atomic Transfers (DB partial unique indexes + row locks)
  - Reports & CSV exports (occupancy, available_beds, house_room_register, student_history)
"""
from __future__ import annotations

import csv
import datetime
import io

from flask import Blueprint, Response, jsonify, request
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from extensions import csrf, db, limiter
from utils import sanitize_csv_cell
from models import (
    AcademicYear,
    BoardingAllocation,
    BoardingBed,
    BoardingHouse,
    BoardingRoom,
    School,
    Student,
    Term,
    utc_now,
)
from utils import get_current_school_id, record_activity

boarding = Blueprint("boarding", __name__, url_prefix="/api/boarding")
csrf.exempt(boarding)

ALLOWED_GENDER_POLICIES = ("boys", "girls", "mixed")
ALLOWED_ROOM_STATUSES = ("active", "maintenance", "archived")
ALLOWED_BED_STATUSES = ("available", "maintenance", "retired")
ALLOWED_ALLOCATION_STATUSES = ("active", "checked_out", "transferred", "cancelled")


def _require_boarding_admin():
    """Verify School Admin (or Superadmin with school context) AND School.boarding_enabled == True."""
    if not current_user.is_authenticated:
        return None, None, (jsonify({"error": "Authentication required.", "code": "UNAUTHORIZED"}), 401)
    if current_user.role == "superadmin":
        sid = request.args.get("school_id", type=int) or current_user.school_id
        if not sid:
            first_school = School.query.order_by(School.id.asc()).first()
            sid = first_school.id if first_school else None
        if not sid:
            return None, None, (jsonify({"error": "School context required.", "code": "SCHOOL_REQUIRED"}), 400)
    elif current_user.role == "admin":
        sid = get_current_school_id(required=False)
        if not sid:
            return None, None, (jsonify({"error": "School context required.", "code": "SCHOOL_REQUIRED"}), 403)
    else:
        return None, None, (
            jsonify({
                "error": "Only authorized School Administrators can manage Boarding Accommodation.",
                "code": "ADMIN_REQUIRED",
            }),
            403,
        )

    school = db.session.get(School, sid)
    if not school:
        return None, None, (jsonify({"error": "School not found."}), 404)
    if not bool(getattr(school, "boarding_enabled", False)):
        return None, None, (
            jsonify({
                "error": "Boarding Accommodation is disabled for this school. Enable it in School Settings first.",
                "code": "BOARDING_DISABLED",
            }),
            403,
        )
    return sid, school, None


def _parse_date(raw, field_name: str = "Date", *, required: bool = False) -> datetime.date | None:
    if raw is None or not str(raw).strip():
        if required:
            raise ValueError(f"{field_name} is required (YYYY-MM-DD).")
        return None
    try:
        return datetime.datetime.strptime(str(raw).strip()[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{field_name} must be in YYYY-MM-DD format.") from exc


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


def _active_allocation_by_bed_map(school_id: int) -> dict[int, BoardingAllocation]:
    active = BoardingAllocation.query.filter_by(school_id=school_id, status="active").all()
    return {a.bed_id: a for a in active}


def _serialize_house(h: BoardingHouse, *, room_count: int = 0, bed_count: int = 0, occupied_count: int = 0) -> dict:
    return {
        "id": h.id,
        "school_id": h.school_id,
        "name": h.name,
        "code": h.code,
        "gender_policy": h.gender_policy,
        "warden_name": h.warden_name or "",
        "description": h.description or "",
        "is_active": bool(h.is_active),
        "room_count": room_count,
        "bed_count": bed_count,
        "occupied_count": occupied_count,
        "available_count": max(0, bed_count - occupied_count),
        "created_at": h.created_at.isoformat() if h.created_at else None,
    }


def _serialize_room(r: BoardingRoom, *, bed_count: int = 0, occupied_count: int = 0) -> dict:
    return {
        "id": r.id,
        "school_id": r.school_id,
        "house_id": r.house_id,
        "house_name": r.house.name if r.house else "",
        "house_code": r.house.code if r.house else "",
        "room_number": r.room_number,
        "floor": r.floor or "",
        "capacity": r.capacity,
        "status": r.status,
        "notes": r.notes or "",
        "bed_count": bed_count,
        "occupied_count": occupied_count,
        "remaining_bed_slots": max(0, r.capacity - bed_count),
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _serialize_bed(b: BoardingBed, active_alloc: BoardingAllocation | None = None) -> dict:
    is_occupied = active_alloc is not None
    effective_state = "occupied" if is_occupied else b.status
    return {
        "id": b.id,
        "school_id": b.school_id,
        "house_id": b.house_id,
        "house_name": b.house.name if b.house else "",
        "room_id": b.room_id,
        "room_number": b.room.room_number if b.room else "",
        "bed_code": b.bed_code,
        "status": b.status,
        "effective_status": effective_state,
        "is_occupied": is_occupied,
        "notes": b.notes or "",
        "active_allocation_id": active_alloc.id if active_alloc else None,
        "occupant": (
            {
                "student_id": active_alloc.student_id,
                "admission_no": active_alloc.student.admission_no if active_alloc.student else "",
                "full_name": active_alloc.student.full_name if active_alloc.student else "",
                "class_name": (
                    active_alloc.student.school_class.name
                    if (active_alloc.student and active_alloc.student.school_class)
                    else ""
                ),
                "check_in_date": active_alloc.check_in_date.isoformat() if active_alloc.check_in_date else None,
            }
            if active_alloc
            else None
        ),
    }


def _serialize_allocation(a: BoardingAllocation) -> dict:
    stu = a.student
    return {
        "id": a.id,
        "school_id": a.school_id,
        "student_id": a.student_id,
        "student_name": stu.full_name if stu else "",
        "admission_no": stu.admission_no if stu else "",
        "class_id": stu.class_id if stu else None,
        "class_name": stu.school_class.name if (stu and stu.school_class) else "",
        "house_id": a.house_id,
        "house_name": a.house.name if a.house else "",
        "room_id": a.room_id,
        "room_number": a.room.room_number if a.room else "",
        "bed_id": a.bed_id,
        "bed_code": a.bed.bed_code if a.bed else "",
        "academic_year_id": a.academic_year_id,
        "term_id": a.term_id,
        "check_in_date": a.check_in_date.isoformat() if a.check_in_date else None,
        "check_out_date": a.check_out_date.isoformat() if a.check_out_date else None,
        "status": a.status,
        "transfer_from_allocation_id": a.transfer_from_allocation_id,
        "allocated_by_user_id": a.allocated_by_user_id,
        "allocated_by_name": a.allocated_by.username if a.allocated_by else "—",
        "checked_out_by_user_id": a.checked_out_by_user_id,
        "checked_out_by_name": a.checked_out_by.username if a.checked_out_by else None,
        "notes": a.notes or "",
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


# ══════════════════════════════════════════════════════════════════════════════
#  1. DASHBOARD
# ══════════════════════════════════════════════════════════════════════════════

@boarding.route("/dashboard", methods=["GET"])
@login_required
def api_boarding_dashboard():
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    total_houses = BoardingHouse.query.filter_by(school_id=school_id, is_active=True).count()
    total_rooms = BoardingRoom.query.filter(
        BoardingRoom.school_id == school_id,
        BoardingRoom.status != "archived",
    ).count()
    all_beds = BoardingBed.query.filter(
        BoardingBed.school_id == school_id,
        BoardingBed.status != "retired",
    ).all()
    active_map = _active_allocation_by_bed_map(school_id)

    occupied_beds = sum(1 for b in all_beds if b.id in active_map)
    maintenance_beds = sum(1 for b in all_beds if b.status == "maintenance" and b.id not in active_map)
    available_beds = sum(1 for b in all_beds if b.status == "available" and b.id not in active_map)

    recent_allocs = (
        BoardingAllocation.query.filter_by(school_id=school_id)
        .order_by(BoardingAllocation.created_at.desc(), BoardingAllocation.id.desc())
        .limit(12)
        .all()
    )

    return jsonify({
        "summary": {
            "total_houses": total_houses,
            "total_rooms": total_rooms,
            "total_beds": len(all_beds),
            "occupied_beds": occupied_beds,
            "available_beds": available_beds,
            "maintenance_beds": maintenance_beds,
            "occupancy_rate_pct": round((occupied_beds / len(all_beds)) * 100, 1) if all_beds else 0.0,
        },
        "recent_allocations": [_serialize_allocation(a) for a in recent_allocs],
    })


# ══════════════════════════════════════════════════════════════════════════════
#  2. BOARDING HOUSES
# ══════════════════════════════════════════════════════════════════════════════

@boarding.route("/houses", methods=["GET", "POST"])
@login_required
def api_boarding_houses():
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    if request.method == "GET":
        include_archived = request.args.get("include_archived") in ("1", "true")
        q = BoardingHouse.query.filter_by(school_id=school_id)
        if not include_archived:
            q = q.filter_by(is_active=True)
        houses = q.order_by(BoardingHouse.name.asc()).all()

        room_counts = dict(
            db.session.query(BoardingRoom.house_id, func.count(BoardingRoom.id))
            .filter(BoardingRoom.school_id == school_id, BoardingRoom.status != "archived")
            .group_by(BoardingRoom.house_id)
            .all()
        )
        bed_counts = dict(
            db.session.query(BoardingBed.house_id, func.count(BoardingBed.id))
            .filter(BoardingBed.school_id == school_id, BoardingBed.status != "retired")
            .group_by(BoardingBed.house_id)
            .all()
        )
        occ_counts = dict(
            db.session.query(BoardingAllocation.house_id, func.count(BoardingAllocation.id))
            .filter(BoardingAllocation.school_id == school_id, BoardingAllocation.status == "active")
            .group_by(BoardingAllocation.house_id)
            .all()
        )
        return jsonify({
            "houses": [
                _serialize_house(
                    h,
                    room_count=int(room_counts.get(h.id, 0)),
                    bed_count=int(bed_counts.get(h.id, 0)),
                    occupied_count=int(occ_counts.get(h.id, 0)),
                )
                for h in houses
            ]
        })

    data = request.get_json(silent=True) or {}
    name = " ".join((data.get("name") or "").strip().split())[:100]
    code = (data.get("code") or "").strip().upper()[:30]
    gender_policy = (data.get("gender_policy") or "mixed").strip().lower()
    warden_name = (data.get("warden_name") or "").strip()[:120] or None
    description = (data.get("description") or "").strip()[:1000] or None

    if not name or not code:
        return jsonify({"error": "House name and code are required."}), 400
    if gender_policy not in ALLOWED_GENDER_POLICIES:
        return jsonify({"error": f"Invalid gender_policy. Allowed: {', '.join(ALLOWED_GENDER_POLICIES)}."}), 400

    dup = BoardingHouse.query.filter(
        BoardingHouse.school_id == school_id,
        (func.lower(BoardingHouse.name) == name.lower()) | (func.lower(BoardingHouse.code) == code.lower()),
    ).first()
    if dup:
        return jsonify({"error": "A boarding house with this name or code already exists.", "code": "DUPLICATE_HOUSE"}), 409

    house = BoardingHouse(
        school_id=school_id,
        name=name,
        code=code,
        gender_policy=gender_policy,
        warden_name=warden_name,
        description=description,
        is_active=True,
        created_by_user_id=current_user.id,
    )
    db.session.add(house)
    record_activity("boarding", "house_created", f"Created boarding house '{name}' ({code}).", school_id=school_id, commit=False)
    db.session.commit()
    return jsonify({"message": f"Boarding house '{name}' created.", "house": _serialize_house(house)}), 201


@boarding.route("/houses/<int:house_id>", methods=["PUT", "DELETE"])
@login_required
def api_boarding_house_detail(house_id: int):
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    house = BoardingHouse.query.filter_by(id=house_id, school_id=school_id).first()
    if not house:
        return jsonify({"error": "Boarding house not found."}), 404

    if request.method == "DELETE":
        db.session.rollback()
        if db.engine.dialect.name == "sqlite":
            db.session.execute(db.text("BEGIN IMMEDIATE"))
        try:
            db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()
            locked_house = (
                db.session.query(BoardingHouse)
                .filter_by(id=house_id, school_id=school_id)
                .with_for_update()
                .populate_existing()
                .first()
            )
            if not locked_house:
                db.session.rollback()
                return jsonify({"error": "Boarding house not found."}), 404
            active_allocs = BoardingAllocation.query.filter_by(
                school_id=school_id, house_id=locked_house.id, status="active"
            ).count()
            if active_allocs > 0:
                db.session.rollback()
                return jsonify({
                    "error": f"Cannot archive house '{locked_house.name}' while {active_allocs} student(s) have active allocations.",
                    "code": "HOUSE_HAS_ACTIVE_ALLOCATIONS",
                }), 409
            locked_house.is_active = False
            record_activity("boarding", "house_archived", f"Archived boarding house '{locked_house.name}'.", school_id=school_id, commit=False)
            db.session.commit()
            return jsonify({"message": f"Boarding house '{locked_house.name}' archived (history preserved)."})
        except Exception:
            db.session.rollback()
            raise

    data = request.get_json(silent=True) or {}
    if "name" in data:
        new_name = " ".join((data.get("name") or "").strip().split())[:100]
        if not new_name:
            return jsonify({"error": "House name cannot be empty."}), 400
        dup = BoardingHouse.query.filter(
            BoardingHouse.school_id == school_id,
            BoardingHouse.id != house.id,
            func.lower(BoardingHouse.name) == new_name.lower(),
        ).first()
        if dup:
            return jsonify({"error": f"House name '{new_name}' already exists."}), 409
        house.name = new_name
    if "code" in data:
        new_code = (data.get("code") or "").strip().upper()[:30]
        if not new_code:
            return jsonify({"error": "House code cannot be empty."}), 400
        dup = BoardingHouse.query.filter(
            BoardingHouse.school_id == school_id,
            BoardingHouse.id != house.id,
            func.lower(BoardingHouse.code) == new_code.lower(),
        ).first()
        if dup:
            return jsonify({"error": f"House code '{new_code}' already exists."}), 409
        house.code = new_code
    if "gender_policy" in data:
        gp = (data.get("gender_policy") or "").strip().lower()
        if gp not in ALLOWED_GENDER_POLICIES:
            return jsonify({"error": f"Invalid gender_policy. Allowed: {', '.join(ALLOWED_GENDER_POLICIES)}."}), 400
        house.gender_policy = gp
    if "warden_name" in data:
        house.warden_name = (data.get("warden_name") or "").strip()[:120] or None
    if "description" in data:
        house.description = (data.get("description") or "").strip()[:1000] or None
    if "is_active" in data:
        house.is_active = bool(data.get("is_active"))

    record_activity("boarding", "house_updated", f"Updated boarding house '{house.name}'.", school_id=school_id, commit=False)
    db.session.commit()
    return jsonify({"message": "Boarding house updated.", "house": _serialize_house(house)})


# ══════════════════════════════════════════════════════════════════════════════
#  3. DORMITORY ROOMS
# ══════════════════════════════════════════════════════════════════════════════

@boarding.route("/rooms", methods=["GET", "POST"])
@login_required
def api_boarding_rooms():
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    if request.method == "GET":
        house_id = request.args.get("house_id", type=int)
        include_archived = request.args.get("include_archived") in ("1", "true")
        q = BoardingRoom.query.filter_by(school_id=school_id)
        if house_id:
            q = q.filter_by(house_id=house_id)
        if not include_archived:
            q = q.filter(BoardingRoom.status != "archived")
        rooms = q.order_by(BoardingRoom.house_id.asc(), BoardingRoom.room_number.asc()).all()

        bed_counts = dict(
            db.session.query(BoardingBed.room_id, func.count(BoardingBed.id))
            .filter(BoardingBed.school_id == school_id, BoardingBed.status != "retired")
            .group_by(BoardingBed.room_id)
            .all()
        )
        occ_counts = dict(
            db.session.query(BoardingAllocation.room_id, func.count(BoardingAllocation.id))
            .filter(BoardingAllocation.school_id == school_id, BoardingAllocation.status == "active")
            .group_by(BoardingAllocation.room_id)
            .all()
        )
        return jsonify({
            "rooms": [
                _serialize_room(
                    r,
                    bed_count=int(bed_counts.get(r.id, 0)),
                    occupied_count=int(occ_counts.get(r.id, 0)),
                )
                for r in rooms
            ]
        })

    data = request.get_json(silent=True) or {}
    house_id = data.get("house_id")
    room_number = (data.get("room_number") or "").strip()[:40]
    floor = (data.get("floor") or "").strip()[:30] or None
    notes = (data.get("notes") or "").strip()[:500] or None
    status = (data.get("status") or "active").strip().lower()

    if not house_id or not room_number:
        return jsonify({"error": "house_id and room_number are required."}), 400
    if status not in ALLOWED_ROOM_STATUSES:
        return jsonify({"error": f"Invalid status. Allowed: {', '.join(ALLOWED_ROOM_STATUSES)}."}), 400
    try:
        capacity = int(data.get("capacity", 1))
        if capacity < 1 or capacity > 500:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify({"error": "Room capacity must be an integer between 1 and 500."}), 400

    house = BoardingHouse.query.filter_by(id=int(house_id), school_id=school_id).first()
    if not house:
        return jsonify({"error": "Boarding house not found in this school."}), 404

    dup = BoardingRoom.query.filter(
        BoardingRoom.school_id == school_id,
        BoardingRoom.house_id == house.id,
        func.lower(BoardingRoom.room_number) == room_number.lower(),
    ).first()
    if dup:
        return jsonify({"error": f"Room '{room_number}' already exists in '{house.name}'.", "code": "DUPLICATE_ROOM"}), 409

    room = BoardingRoom(
        school_id=school_id,
        house_id=house.id,
        room_number=room_number,
        floor=floor,
        capacity=capacity,
        status=status,
        notes=notes,
    )
    db.session.add(room)
    record_activity("boarding", "room_created", f"Created room '{room_number}' in '{house.name}' (capacity {capacity}).", school_id=school_id, commit=False)
    db.session.commit()
    return jsonify({"message": f"Room '{room_number}' created.", "room": _serialize_room(room)}), 201


@boarding.route("/rooms/<int:room_id>", methods=["PUT", "DELETE"])
@login_required
def api_boarding_room_detail(room_id: int):
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    room = BoardingRoom.query.filter_by(id=room_id, school_id=school_id).first()
    if not room:
        return jsonify({"error": "Room not found."}), 404

    if request.method == "DELETE":
        db.session.rollback()
        if db.engine.dialect.name == "sqlite":
            db.session.execute(db.text("BEGIN IMMEDIATE"))
        try:
            db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()
            locked_room = (
                db.session.query(BoardingRoom)
                .filter_by(id=room_id, school_id=school_id)
                .with_for_update()
                .populate_existing()
                .first()
            )
            if not locked_room:
                db.session.rollback()
                return jsonify({"error": "Room not found."}), 404
            active_allocs = BoardingAllocation.query.filter_by(
                school_id=school_id, room_id=locked_room.id, status="active"
            ).count()
            if active_allocs > 0:
                db.session.rollback()
                return jsonify({
                    "error": f"Cannot archive room '{locked_room.room_number}' while {active_allocs} student(s) are actively allocated.",
                    "code": "ROOM_HAS_ACTIVE_ALLOCATIONS",
                }), 409
            locked_room.status = "archived"
            record_activity("boarding", "room_archived", f"Archived room '{locked_room.room_number}'.", school_id=school_id, commit=False)
            db.session.commit()
            return jsonify({"message": f"Room '{locked_room.room_number}' archived."})
        except Exception:
            db.session.rollback()
            raise

    data = request.get_json(silent=True) or {}
    if "room_number" in data:
        rn = (data.get("room_number") or "").strip()[:40]
        if not rn:
            return jsonify({"error": "room_number cannot be empty."}), 400
        dup = BoardingRoom.query.filter(
            BoardingRoom.school_id == school_id,
            BoardingRoom.house_id == room.house_id,
            BoardingRoom.id != room.id,
            func.lower(BoardingRoom.room_number) == rn.lower(),
        ).first()
        if dup:
            return jsonify({"error": f"Room '{rn}' already exists in this house."}), 409
        room.room_number = rn
    if "floor" in data:
        room.floor = (data.get("floor") or "").strip()[:30] or None
    if "notes" in data:
        room.notes = (data.get("notes") or "").strip()[:500] or None
    if "capacity" in data:
        try:
            new_cap = int(data.get("capacity"))
            if new_cap < 1 or new_cap > 500:
                raise ValueError
        except (ValueError, TypeError):
            return jsonify({"error": "Capacity must be an integer between 1 and 500."}), 400
        active_beds = BoardingBed.query.filter(
            BoardingBed.school_id == school_id,
            BoardingBed.room_id == room.id,
            BoardingBed.status != "retired",
        ).count()
        if new_cap < active_beds:
            return jsonify({
                "error": f"Cannot reduce room capacity to {new_cap} because {active_beds} non-retired bed(s) exist.",
                "code": "CAPACITY_BELOW_BEDS",
            }), 400
        room.capacity = new_cap
    if "status" in data:
        st = (data.get("status") or "").strip().lower()
        if st not in ALLOWED_ROOM_STATUSES:
            return jsonify({"error": f"Invalid status. Allowed: {', '.join(ALLOWED_ROOM_STATUSES)}."}), 400
        if st == "archived":
            active_allocs = BoardingAllocation.query.filter_by(
                school_id=school_id, room_id=room.id, status="active"
            ).count()
            if active_allocs > 0:
                return jsonify({
                    "error": "Cannot archive room with active student allocations.",
                    "code": "ROOM_HAS_ACTIVE_ALLOCATIONS",
                }), 409
        room.status = st

    record_activity("boarding", "room_updated", f"Updated room '{room.room_number}'.", school_id=school_id, commit=False)
    db.session.commit()
    return jsonify({"message": "Room updated.", "room": _serialize_room(room)})


# ══════════════════════════════════════════════════════════════════════════════
#  4. INDIVIDUAL BEDS
# ══════════════════════════════════════════════════════════════════════════════

@boarding.route("/beds", methods=["GET", "POST"])
@login_required
def api_boarding_beds():
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    if request.method == "GET":
        house_id = request.args.get("house_id", type=int)
        room_id = request.args.get("room_id", type=int)
        only_available = request.args.get("only_available") in ("1", "true")
        include_retired = request.args.get("include_retired") in ("1", "true")

        q = BoardingBed.query.filter_by(school_id=school_id)
        if house_id:
            q = q.filter_by(house_id=house_id)
        if room_id:
            q = q.filter_by(room_id=room_id)
        if not include_retired:
            q = q.filter(BoardingBed.status != "retired")
        beds = q.order_by(BoardingBed.house_id.asc(), BoardingBed.room_id.asc(), BoardingBed.bed_code.asc()).all()
        active_map = _active_allocation_by_bed_map(school_id)

        serialized = [_serialize_bed(b, active_map.get(b.id)) for b in beds]
        if only_available:
            serialized = [b for b in serialized if b["status"] == "available" and not b["is_occupied"]]
        return jsonify({"beds": serialized})

    data = request.get_json(silent=True) or {}
    room_id = data.get("room_id")
    if not room_id:
        return jsonify({"error": "room_id is required."}), 400

    # Support either single bed_code OR batch count + prefix
    count = data.get("count")
    bed_code = (data.get("bed_code") or "").strip()[:40]
    prefix = (data.get("prefix") or "B").strip().upper()[:20] or "B"
    notes = (data.get("notes") or "").strip()[:500] or None

    if count is not None and not bed_code:
        try:
            qty = int(count)
            if qty < 1 or qty > 200:
                raise ValueError
        except (ValueError, TypeError):
            return jsonify({"error": "count must be between 1 and 200."}), 400
    else:
        if not bed_code:
            return jsonify({"error": "Provide either bed_code or count."}), 400
        qty = 1

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()
        room = (
            db.session.query(BoardingRoom)
            .filter_by(id=int(room_id), school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not room:
            db.session.rollback()
            return jsonify({"error": "Boarding room not found in this school."}), 404
        if room.status == "archived":
            db.session.rollback()
            return jsonify({"error": "Cannot add beds to an archived room."}), 400

        existing_non_retired = BoardingBed.query.filter(
            BoardingBed.school_id == school_id,
            BoardingBed.room_id == room.id,
            BoardingBed.status != "retired",
        ).count()
        if existing_non_retired + qty > room.capacity:
            db.session.rollback()
            return jsonify({
                "error": f"Room capacity exceeded. Room '{room.room_number}' capacity is {room.capacity} and already has {existing_non_retired} active bed(s).",
                "code": "ROOM_CAPACITY_EXCEEDED",
            }), 400

        existing_codes = {
            r[0].lower()
            for r in db.session.query(BoardingBed.bed_code).filter_by(school_id=school_id, room_id=room.id).all()
        }
        created: list[BoardingBed] = []
        if bed_code:
            if bed_code.lower() in existing_codes:
                db.session.rollback()
                return jsonify({"error": f"Bed '{bed_code}' already exists in room '{room.room_number}'.", "code": "DUPLICATE_BED"}), 409
            b = BoardingBed(
                school_id=school_id,
                house_id=room.house_id,
                room_id=room.id,
                bed_code=bed_code,
                status="available",
                notes=notes,
            )
            db.session.add(b)
            created.append(b)
        else:
            seq = 1
            while len(created) < qty:
                cand = f"{prefix}{seq:02d}"
                seq += 1
                if cand.lower() in existing_codes:
                    continue
                existing_codes.add(cand.lower())
                b = BoardingBed(
                    school_id=school_id,
                    house_id=room.house_id,
                    room_id=room.id,
                    bed_code=cand,
                    status="available",
                    notes=notes,
                )
                db.session.add(b)
                created.append(b)

        db.session.flush()
        record_activity(
            "boarding",
            "beds_created",
            f"Added {len(created)} bed(s) to room '{room.room_number}'.",
            school_id=school_id,
            commit=False,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "error": "Bed creation conflict: duplicate bed code or concurrent room update.",
            "code": "BED_CONFLICT",
        }), 409
    except Exception:
        db.session.rollback()
        raise

    return jsonify({
        "message": f"Created {len(created)} bed(s).",
        "beds": [_serialize_bed(b, None) for b in created],
    }), 201


@boarding.route("/beds/<int:bed_id>", methods=["PUT"])
@login_required
def api_boarding_bed_detail(bed_id: int):
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    data = request.get_json(silent=True) or {}

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()
        bed = (
            db.session.query(BoardingBed)
            .filter_by(id=bed_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not bed:
            db.session.rollback()
            return jsonify({"error": "Bed not found."}), 404

        active_alloc = BoardingAllocation.query.filter_by(
            school_id=school_id, bed_id=bed.id, status="active"
        ).first()

        if "status" in data:
            new_status = (data.get("status") or "").strip().lower()
            if new_status not in ALLOWED_BED_STATUSES:
                db.session.rollback()
                return jsonify({
                    "error": f"Invalid bed status. Allowed: {', '.join(ALLOWED_BED_STATUSES)} (occupancy is controlled strictly by allocations).",
                    "code": "INVALID_BED_STATUS",
                }), 400
            if new_status in ("maintenance", "retired") and active_alloc is not None:
                db.session.rollback()
                return jsonify({
                    "error": "Cannot set bed to maintenance or retired while it has an active student allocation.",
                    "code": "BED_HAS_ACTIVE_ALLOCATION",
                }), 409
            if bed.status == "retired" and new_status != "retired":
                room = (
                    db.session.query(BoardingRoom)
                    .filter_by(id=bed.room_id, school_id=school_id)
                    .with_for_update()
                    .populate_existing()
                    .first()
                )
                non_retired = BoardingBed.query.filter(
                    BoardingBed.school_id == school_id,
                    BoardingBed.room_id == bed.room_id,
                    BoardingBed.status != "retired",
                ).count()
                if room and non_retired + 1 > room.capacity:
                    db.session.rollback()
                    return jsonify({
                        "error": "Cannot reactivate retired bed because room capacity is full.",
                        "code": "ROOM_CAPACITY_EXCEEDED",
                    }), 400
            bed.status = new_status

        if "bed_code" in data:
            bc = (data.get("bed_code") or "").strip()[:40]
            if not bc:
                db.session.rollback()
                return jsonify({"error": "bed_code cannot be empty."}), 400
            dup = BoardingBed.query.filter(
                BoardingBed.school_id == school_id,
                BoardingBed.room_id == bed.room_id,
                BoardingBed.id != bed.id,
                func.lower(BoardingBed.bed_code) == bc.lower(),
            ).first()
            if dup:
                db.session.rollback()
                return jsonify({"error": f"Bed code '{bc}' already exists in this room."}), 409
            bed.bed_code = bc
        if "notes" in data:
            bed.notes = (data.get("notes") or "").strip()[:500] or None

        record_activity("boarding", "bed_updated", f"Updated bed '{bed.bed_code}' (status: {bed.status}).", school_id=school_id, commit=False)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "Bed update conflict. Please retry.", "code": "BED_CONFLICT"}), 409
    except Exception:
        db.session.rollback()
        raise

    return jsonify({"message": "Bed updated.", "bed": _serialize_bed(bed, active_alloc)})


# ══════════════════════════════════════════════════════════════════════════════
#  5. ALLOCATIONS, CHECK-OUTS & ATOMIC TRANSFERS
# ══════════════════════════════════════════════════════════════════════════════

@boarding.route("/allocations", methods=["GET", "POST"])
@login_required
@limiter.limit("60 per minute")
def api_boarding_allocations():
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    if request.method == "GET":
        status_filter = (request.args.get("status") or "").strip().lower()
        house_id = request.args.get("house_id", type=int)
        room_id = request.args.get("room_id", type=int)
        student_id = request.args.get("student_id", type=int)

        q = BoardingAllocation.query.filter_by(school_id=school_id)
        if status_filter and status_filter != "all":
            q = q.filter_by(status=status_filter)
        if house_id:
            q = q.filter_by(house_id=house_id)
        if room_id:
            q = q.filter_by(room_id=room_id)
        if student_id:
            q = q.filter_by(student_id=student_id)
        allocs = q.order_by(BoardingAllocation.created_at.desc(), BoardingAllocation.id.desc()).all()
        return jsonify({"allocations": [_serialize_allocation(a) for a in allocs]})

    data = request.get_json(silent=True) or {}
    student_id = data.get("student_id")
    bed_id = data.get("bed_id")
    academic_year_id = data.get("academic_year_id") or None
    term_id = data.get("term_id") or None
    notes = (data.get("notes") or "").strip()[:1000] or None

    if not student_id or not bed_id:
        return jsonify({"error": "student_id and bed_id are required."}), 400
    try:
        check_in_date = _parse_date(data.get("check_in_date"), "check_in_date") or datetime.date.today()
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()

        student = Student.query.filter_by(id=int(student_id), school_id=school_id).first()
        if not student:
            db.session.rollback()
            return jsonify({"error": "Student not found in this school."}), 404

        bed = (
            db.session.query(BoardingBed)
            .filter_by(id=int(bed_id), school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not bed:
            db.session.rollback()
            return jsonify({"error": "Bed not found in this school."}), 404

        room = BoardingRoom.query.filter_by(id=bed.room_id, school_id=school_id).first()
        house = BoardingHouse.query.filter_by(id=bed.house_id, school_id=school_id).first()
        if not room or not house or not house.is_active or room.status != "active":
            db.session.rollback()
            return jsonify({"error": "Target bed's house or room is not active."}), 400
        if bed.status != "available":
            db.session.rollback()
            return jsonify({"error": f"Bed '{bed.bed_code}' is currently '{bed.status}' and cannot be allocated.", "code": "BED_UNAVAILABLE"}), 409

        if academic_year_id:
            ay = AcademicYear.query.filter_by(id=int(academic_year_id), school_id=school_id).first()
            if not ay:
                db.session.rollback()
                return jsonify({"error": "Academic year not found in this school."}), 404
            academic_year_id = ay.id
        if term_id:
            tm = Term.query.filter_by(id=int(term_id), school_id=school_id).first()
            if not tm:
                db.session.rollback()
                return jsonify({"error": "Term not found in this school."}), 404
            term_id = tm.id

        existing_stu = BoardingAllocation.query.filter_by(
            school_id=school_id, student_id=student.id, status="active"
        ).first()
        if existing_stu:
            db.session.rollback()
            return jsonify({
                "error": f"Student '{student.full_name}' already has an active bed allocation. Use transfer or check-out first.",
                "code": "STUDENT_ALREADY_ALLOCATED",
            }), 409

        existing_bed = BoardingAllocation.query.filter_by(
            school_id=school_id, bed_id=bed.id, status="active"
        ).first()
        if existing_bed:
            db.session.rollback()
            return jsonify({
                "error": f"Bed '{bed.bed_code}' is already occupied by another student.",
                "code": "BED_ALREADY_OCCUPIED",
            }), 409

        alloc = BoardingAllocation(
            school_id=school_id,
            student_id=student.id,
            house_id=house.id,
            room_id=room.id,
            bed_id=bed.id,
            academic_year_id=academic_year_id,
            term_id=term_id,
            check_in_date=check_in_date,
            status="active",
            allocated_by_user_id=current_user.id,
            notes=notes,
        )
        db.session.add(alloc)
        db.session.flush()
        record_activity(
            "boarding",
            "student_allocated",
            f"Allocated {student.full_name} ({student.admission_no}) to {house.name} / Room {room.room_number} / Bed {bed.bed_code}.",
            school_id=school_id,
            target_type="boarding_allocation",
            target_id=str(alloc.id),
            commit=False,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "error": "Allocation conflict: student or bed already has an active boarding allocation.",
            "code": "ALLOCATION_CONFLICT",
        }), 409
    except Exception:
        db.session.rollback()
        raise

    return jsonify({"message": "Student allocated to bed.", "allocation": _serialize_allocation(alloc)}), 201


@boarding.route("/allocations/<int:allocation_id>/checkout", methods=["POST"])
@login_required
def api_boarding_checkout(allocation_id: int):
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    try:
        check_out_date = _parse_date(data.get("check_out_date"), "check_out_date") or datetime.date.today()
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    notes = (data.get("notes") or "").strip()[:1000] or None

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        alloc = (
            db.session.query(BoardingAllocation)
            .filter_by(id=allocation_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not alloc:
            db.session.rollback()
            return jsonify({"error": "Boarding allocation not found."}), 404
        if alloc.status != "active":
            db.session.rollback()
            return jsonify({"error": f"Allocation is already '{alloc.status}'."}), 409
        if alloc.check_in_date and check_out_date < alloc.check_in_date:
            db.session.rollback()
            return jsonify({"error": "check_out_date cannot be earlier than check_in_date."}), 400

        alloc.status = "checked_out"
        alloc.check_out_date = check_out_date
        alloc.checked_out_by_user_id = current_user.id
        if notes:
            alloc.notes = f"{alloc.notes}\nCheckout: {notes}".strip() if alloc.notes else f"Checkout: {notes}"
        record_activity(
            "boarding",
            "student_checked_out",
            f"Checked out student #{alloc.student_id} from allocation #{alloc.id} on {check_out_date.isoformat()}.",
            school_id=school_id,
            target_type="boarding_allocation",
            target_id=str(alloc.id),
            commit=False,
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return jsonify({"message": "Student checked out and bed released.", "allocation": _serialize_allocation(alloc)})


@boarding.route("/allocations/<int:allocation_id>/transfer", methods=["POST"])
@login_required
def api_boarding_transfer(allocation_id: int):
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    target_bed_id = data.get("target_bed_id") or data.get("bed_id")
    if not target_bed_id:
        return jsonify({"error": "target_bed_id is required."}), 400
    try:
        transfer_date = _parse_date(data.get("transfer_date"), "transfer_date") or datetime.date.today()
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    notes = (data.get("notes") or "").strip()[:1000] or None

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        db.session.query(School).filter_by(id=school_id).with_for_update().populate_existing().first()

        old_alloc = (
            db.session.query(BoardingAllocation)
            .filter_by(id=allocation_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not old_alloc:
            db.session.rollback()
            return jsonify({"error": "Boarding allocation not found."}), 404
        if old_alloc.status != "active":
            db.session.rollback()
            return jsonify({"error": f"Only active allocations can be transferred (current status: '{old_alloc.status}')."}), 409
        if old_alloc.check_in_date and transfer_date < old_alloc.check_in_date:
            db.session.rollback()
            return jsonify({
                "error": f"transfer_date ({transfer_date.isoformat()}) cannot be earlier than the original check_in_date ({old_alloc.check_in_date.isoformat()}).",
                "code": "INVALID_TRANSFER_DATE",
            }), 400
        if int(target_bed_id) == old_alloc.bed_id:
            db.session.rollback()
            return jsonify({"error": "Target bed must be different from the current bed."}), 400

        target_bed = (
            db.session.query(BoardingBed)
            .filter_by(id=int(target_bed_id), school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not target_bed:
            db.session.rollback()
            return jsonify({"error": "Target bed not found in this school."}), 404
        target_room = BoardingRoom.query.filter_by(id=target_bed.room_id, school_id=school_id).first()
        target_house = BoardingHouse.query.filter_by(id=target_bed.house_id, school_id=school_id).first()
        if not target_room or not target_house or not target_house.is_active or target_room.status != "active":
            db.session.rollback()
            return jsonify({"error": "Target bed's house or room is not active."}), 400
        if target_bed.status != "available":
            db.session.rollback()
            return jsonify({"error": f"Target bed '{target_bed.bed_code}' is '{target_bed.status}'."}), 409

        occ = BoardingAllocation.query.filter_by(
            school_id=school_id, bed_id=target_bed.id, status="active"
        ).first()
        if occ:
            db.session.rollback()
            return jsonify({"error": f"Target bed '{target_bed.bed_code}' is already occupied.", "code": "BED_ALREADY_OCCUPIED"}), 409

        # Atomically close old allocation as 'transferred' and create new active allocation
        old_alloc.status = "transferred"
        old_alloc.check_out_date = transfer_date
        old_alloc.checked_out_by_user_id = current_user.id
        db.session.flush()

        new_alloc = BoardingAllocation(
            school_id=school_id,
            student_id=old_alloc.student_id,
            house_id=target_house.id,
            room_id=target_room.id,
            bed_id=target_bed.id,
            academic_year_id=old_alloc.academic_year_id,
            term_id=old_alloc.term_id,
            check_in_date=transfer_date,
            status="active",
            transfer_from_allocation_id=old_alloc.id,
            allocated_by_user_id=current_user.id,
            notes=notes or f"Transferred from allocation #{old_alloc.id}",
        )
        db.session.add(new_alloc)
        db.session.flush()
        record_activity(
            "boarding",
            "student_transferred",
            f"Transferred student #{old_alloc.student_id} from allocation #{old_alloc.id} to {target_house.name} / Room {target_room.room_number} / Bed {target_bed.bed_code}.",
            school_id=school_id,
            target_type="boarding_allocation",
            target_id=str(new_alloc.id),
            commit=False,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "Transfer conflict: target bed or student allocation changed concurrently.", "code": "TRANSFER_CONFLICT"}), 409
    except Exception:
        db.session.rollback()
        raise

    return jsonify({
        "message": "Student transferred successfully.",
        "previous_allocation": _serialize_allocation(old_alloc),
        "new_allocation": _serialize_allocation(new_alloc),
    }), 201


@boarding.route("/students/<int:student_id>/history", methods=["GET"])
@login_required
def api_boarding_student_history(student_id: int):
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    student = Student.query.filter_by(id=student_id, school_id=school_id).first()
    if not student:
        return jsonify({"error": "Student not found in this school."}), 404

    allocs = (
        BoardingAllocation.query.filter_by(school_id=school_id, student_id=student.id)
        .order_by(BoardingAllocation.check_in_date.desc(), BoardingAllocation.id.desc())
        .all()
    )
    return jsonify({
        "student": {
            "id": student.id,
            "admission_no": student.admission_no,
            "full_name": student.full_name,
            "class_id": student.class_id,
            "class_name": student.school_class.name if student.school_class else "",
        },
        "history": [_serialize_allocation(a) for a in allocs],
    })


# ══════════════════════════════════════════════════════════════════════════════
#  6. REPORTS & CSV EXPORTS
# ══════════════════════════════════════════════════════════════════════════════

@boarding.route("/reports/<string:report_type>", methods=["GET"])
@login_required
def api_boarding_reports(report_type: str):
    school_id, _, err = _require_boarding_admin()
    if err:
        return err

    rt = report_type.strip().lower()
    export_fmt = (request.args.get("format") or "json").strip().lower()

    if rt == "occupancy":
        allocs = (
            BoardingAllocation.query.filter_by(school_id=school_id, status="active")
            .order_by(BoardingAllocation.house_id.asc(), BoardingAllocation.room_id.asc())
            .all()
        )
        headers = ["House", "Room", "Bed", "Admission No", "Student Name", "Class", "Check-In Date"]
        rows = [
            [
                a.house.name if a.house else "",
                a.room.room_number if a.room else "",
                a.bed.bed_code if a.bed else "",
                a.student.admission_no if a.student else "",
                a.student.full_name if a.student else "",
                a.student.school_class.name if (a.student and a.student.school_class) else "",
                a.check_in_date.isoformat() if a.check_in_date else "",
            ]
            for a in allocs
        ]
    elif rt == "available_beds":
        beds = BoardingBed.query.filter_by(school_id=school_id, status="available").order_by(
            BoardingBed.house_id.asc(), BoardingBed.room_id.asc(), BoardingBed.bed_code.asc()
        ).all()
        active_map = _active_allocation_by_bed_map(school_id)
        avail = [b for b in beds if b.id not in active_map]
        headers = ["House", "Gender Policy", "Room", "Floor", "Bed Code", "Status"]
        rows = [
            [
                b.house.name if b.house else "",
                b.house.gender_policy if b.house else "",
                b.room.room_number if b.room else "",
                b.room.floor or "" if b.room else "",
                b.bed_code,
                b.status,
            ]
            for b in avail
        ]
    elif rt == "house_room_register":
        rooms = BoardingRoom.query.filter(
            BoardingRoom.school_id == school_id, BoardingRoom.status != "archived"
        ).order_by(BoardingRoom.house_id.asc(), BoardingRoom.room_number.asc()).all()
        bed_counts = dict(
            db.session.query(BoardingBed.room_id, func.count(BoardingBed.id))
            .filter(BoardingBed.school_id == school_id, BoardingBed.status != "retired")
            .group_by(BoardingBed.room_id)
            .all()
        )
        occ_counts = dict(
            db.session.query(BoardingAllocation.room_id, func.count(BoardingAllocation.id))
            .filter(BoardingAllocation.school_id == school_id, BoardingAllocation.status == "active")
            .group_by(BoardingAllocation.room_id)
            .all()
        )
        headers = ["House", "Warden", "Room", "Floor", "Capacity", "Active Beds", "Occupied", "Available", "Status"]
        rows = [
            [
                r.house.name if r.house else "",
                r.house.warden_name or "" if r.house else "",
                r.room_number,
                r.floor or "",
                r.capacity,
                int(bed_counts.get(r.id, 0)),
                int(occ_counts.get(r.id, 0)),
                max(0, int(bed_counts.get(r.id, 0)) - int(occ_counts.get(r.id, 0))),
                r.status,
            ]
            for r in rooms
        ]
    elif rt == "student_history":
        student_id = request.args.get("student_id", type=int)
        q = BoardingAllocation.query.filter_by(school_id=school_id)
        if student_id:
            q = q.filter_by(student_id=student_id)
        allocs = q.order_by(BoardingAllocation.check_in_date.desc(), BoardingAllocation.id.desc()).all()
        headers = ["Admission No", "Student Name", "House", "Room", "Bed", "Check-In", "Check-Out", "Status", "Notes"]
        rows = [
            [
                a.student.admission_no if a.student else "",
                a.student.full_name if a.student else "",
                a.house.name if a.house else "",
                a.room.room_number if a.room else "",
                a.bed.bed_code if a.bed else "",
                a.check_in_date.isoformat() if a.check_in_date else "",
                a.check_out_date.isoformat() if a.check_out_date else "",
                a.status,
                a.notes or "",
            ]
            for a in allocs
        ]
    else:
        return jsonify({"error": f"Unsupported boarding report '{report_type}'."}), 400

    if export_fmt == "csv":
        return _csv_response(f"boarding_report_{rt}.csv", headers, rows)

    return jsonify({
        "report_type": rt,
        "generated_at": utc_now().isoformat(),
        "headers": headers,
        "rows": rows,
        "row_count": len(rows),
    })
