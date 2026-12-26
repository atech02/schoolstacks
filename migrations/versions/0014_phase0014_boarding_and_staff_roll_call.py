"""Phase 0014: Boarding Accommodation & Full-Time Staff Roll Call.

Revision ID: 0014_phase0014_boarding_staff
Revises: 0013_phase0013_library
Create Date: 2026-12-23 18:00:00.000000

Additive, backward-compatible migration adding:
  - schools.boarding_enabled BOOLEAN NOT NULL DEFAULT FALSE
  - boarding_houses, boarding_rooms, boarding_beds, boarding_allocations
  - staff_members, staff_roll_call_sessions, staff_attendance_records, staff_attendance_audit_logs
"""
from alembic import op
import sqlalchemy as sa


revision = "0014_phase0014_boarding_staff"
down_revision = "0013_phase0013_library"
branch_labels = None
depends_on = None


def _has_table(insp, name: str) -> bool:
    return name in insp.get_table_names()


def _has_column(insp, table: str, column: str) -> bool:
    if not _has_table(insp, table):
        return False
    return column in {c["name"] for c in insp.get_columns(table)}


def _has_index(insp, table: str, index_name: str) -> bool:
    if not _has_table(insp, table):
        return False
    return index_name in {ix["name"] for ix in insp.get_indexes(table)}


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    # 1. School boarding feature flag (additive, default False for all existing day schools)
    if _has_table(insp, "schools") and not _has_column(insp, "schools", "boarding_enabled"):
        op.add_column(
            "schools",
            sa.Column("boarding_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        )

    # 2. boarding_houses
    if not _has_table(insp, "boarding_houses"):
        op.create_table(
            "boarding_houses",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("code", sa.String(length=30), nullable=False),
            sa.Column("gender_policy", sa.String(length=20), nullable=False, server_default="mixed"),
            sa.Column("warden_name", sa.String(length=120), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "name", name="uq_boarding_houses_school_name"),
            sa.UniqueConstraint("school_id", "code", name="uq_boarding_houses_school_code"),
        )
        op.create_index("ix_boarding_houses_school_id", "boarding_houses", ["school_id"])
        op.create_index("ix_boarding_houses_school_active", "boarding_houses", ["school_id", "is_active"])

    # 3. boarding_rooms
    if not _has_table(insp, "boarding_rooms"):
        op.create_table(
            "boarding_rooms",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("house_id", sa.Integer(), sa.ForeignKey("boarding_houses.id"), nullable=False),
            sa.Column("room_number", sa.String(length=40), nullable=False),
            sa.Column("floor", sa.String(length=30), nullable=True),
            sa.Column("capacity", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="active"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "house_id", "room_number", name="uq_boarding_rooms_school_house_num"),
            sa.CheckConstraint("capacity >= 1", name="ck_boarding_rooms_capacity_min"),
        )
        op.create_index("ix_boarding_rooms_school_id", "boarding_rooms", ["school_id"])
        op.create_index("ix_boarding_rooms_house_id", "boarding_rooms", ["house_id"])
        op.create_index("ix_boarding_rooms_school_status", "boarding_rooms", ["school_id", "status"])

    # 4. boarding_beds
    if not _has_table(insp, "boarding_beds"):
        op.create_table(
            "boarding_beds",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("house_id", sa.Integer(), sa.ForeignKey("boarding_houses.id"), nullable=False),
            sa.Column("room_id", sa.Integer(), sa.ForeignKey("boarding_rooms.id"), nullable=False),
            sa.Column("bed_code", sa.String(length=40), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="available"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "room_id", "bed_code", name="uq_boarding_beds_school_room_code"),
        )
        op.create_index("ix_boarding_beds_school_id", "boarding_beds", ["school_id"])
        op.create_index("ix_boarding_beds_house_id", "boarding_beds", ["house_id"])
        op.create_index("ix_boarding_beds_room_id", "boarding_beds", ["room_id"])
        op.create_index("ix_boarding_beds_school_status", "boarding_beds", ["school_id", "status"])

    # 5. boarding_allocations
    if not _has_table(insp, "boarding_allocations"):
        op.create_table(
            "boarding_allocations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("student_id", sa.Integer(), sa.ForeignKey("students.id"), nullable=False),
            sa.Column("house_id", sa.Integer(), sa.ForeignKey("boarding_houses.id"), nullable=False),
            sa.Column("room_id", sa.Integer(), sa.ForeignKey("boarding_rooms.id"), nullable=False),
            sa.Column("bed_id", sa.Integer(), sa.ForeignKey("boarding_beds.id"), nullable=False),
            sa.Column("academic_year_id", sa.Integer(), sa.ForeignKey("academic_years.id"), nullable=True),
            sa.Column("term_id", sa.Integer(), sa.ForeignKey("terms.id"), nullable=True),
            sa.Column("check_in_date", sa.Date(), nullable=False),
            sa.Column("check_out_date", sa.Date(), nullable=True),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="active"),
            sa.Column("transfer_from_allocation_id", sa.Integer(), sa.ForeignKey("boarding_allocations.id"), nullable=True),
            sa.Column("allocated_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("checked_out_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_boarding_allocations_school_id", "boarding_allocations", ["school_id"])
        op.create_index("ix_boarding_allocations_student_id", "boarding_allocations", ["student_id"])
        op.create_index("ix_boarding_allocations_house_id", "boarding_allocations", ["house_id"])
        op.create_index("ix_boarding_allocations_room_id", "boarding_allocations", ["room_id"])
        op.create_index("ix_boarding_allocations_bed_id", "boarding_allocations", ["bed_id"])
        op.create_index("ix_boarding_allocations_status", "boarding_allocations", ["status"])
        op.create_index("ix_boarding_allocations_school_status", "boarding_allocations", ["school_id", "status"])
        op.create_index(
            "uq_boarding_active_student",
            "boarding_allocations",
            ["school_id", "student_id"],
            unique=True,
            postgresql_where=sa.text("status = 'active'"),
            sqlite_where=sa.text("status = 'active'"),
        )
        op.create_index(
            "uq_boarding_active_bed",
            "boarding_allocations",
            ["school_id", "bed_id"],
            unique=True,
            postgresql_where=sa.text("status = 'active'"),
            sqlite_where=sa.text("status = 'active'"),
        )

    # 6. staff_members
    if not _has_table(insp, "staff_members"):
        op.create_table(
            "staff_members",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("teacher_id", sa.Integer(), sa.ForeignKey("teachers.id"), nullable=True),
            sa.Column("staff_no", sa.String(length=40), nullable=False),
            sa.Column("first_name", sa.String(length=50), nullable=False),
            sa.Column("middle_name", sa.String(length=50), nullable=True),
            sa.Column("last_name", sa.String(length=50), nullable=False),
            sa.Column("email", sa.String(length=150), nullable=True),
            sa.Column("phone", sa.String(length=30), nullable=True),
            sa.Column("staff_category", sa.String(length=30), nullable=False, server_default="support"),
            sa.Column("job_title", sa.String(length=100), nullable=True),
            sa.Column("employment_type", sa.String(length=20), nullable=False, server_default="part_time"),
            sa.Column("employment_status", sa.String(length=20), nullable=False, server_default="active"),
            sa.Column("roll_call_eligible", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("hire_date", sa.Date(), nullable=True),
            sa.Column("left_at", sa.Date(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "staff_no", name="uq_staff_members_school_staff_no"),
        )
        op.create_index("ix_staff_members_school_id", "staff_members", ["school_id"])
        op.create_index("ix_staff_members_user_id", "staff_members", ["user_id"])
        op.create_index("ix_staff_members_teacher_id", "staff_members", ["teacher_id"])
        op.create_index(
            "ix_staff_members_school_eligibility",
            "staff_members",
            ["school_id", "employment_type", "employment_status", "roll_call_eligible"],
        )
        op.create_index(
            "uq_staff_members_school_teacher",
            "staff_members",
            ["school_id", "teacher_id"],
            unique=True,
            postgresql_where=sa.text("teacher_id IS NOT NULL"),
            sqlite_where=sa.text("teacher_id IS NOT NULL"),
        )
        op.create_index(
            "uq_staff_members_school_user",
            "staff_members",
            ["school_id", "user_id"],
            unique=True,
            postgresql_where=sa.text("user_id IS NOT NULL"),
            sqlite_where=sa.text("user_id IS NOT NULL"),
        )

    # 7. staff_roll_call_sessions
    if not _has_table(insp, "staff_roll_call_sessions"):
        op.create_table(
            "staff_roll_call_sessions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("attendance_date", sa.Date(), nullable=False),
            sa.Column("marked_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("eligible_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("present_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("absent_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("late_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("excused_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("sick_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("unmarked_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "attendance_date", name="uq_staff_roll_call_school_date"),
        )
        op.create_index("ix_staff_roll_call_sessions_school_id", "staff_roll_call_sessions", ["school_id"])
        op.create_index("ix_staff_roll_call_sessions_attendance_date", "staff_roll_call_sessions", ["attendance_date"])

    # 8. staff_attendance_records
    if not _has_table(insp, "staff_attendance_records"):
        op.create_table(
            "staff_attendance_records",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("session_id", sa.Integer(), sa.ForeignKey("staff_roll_call_sessions.id"), nullable=False),
            sa.Column("staff_member_id", sa.Integer(), sa.ForeignKey("staff_members.id"), nullable=False),
            sa.Column("attendance_date", sa.Date(), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("arrival_time", sa.String(length=10), nullable=True),
            sa.Column("remarks", sa.String(length=255), nullable=True),
            sa.Column("marked_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("updated_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "staff_member_id", "attendance_date", name="uq_staff_attendance_school_member_date"),
        )
        op.create_index("ix_staff_attendance_records_school_id", "staff_attendance_records", ["school_id"])
        op.create_index("ix_staff_attendance_records_session_id", "staff_attendance_records", ["session_id"])
        op.create_index("ix_staff_attendance_records_staff_member_id", "staff_attendance_records", ["staff_member_id"])
        op.create_index("ix_staff_attendance_records_attendance_date", "staff_attendance_records", ["attendance_date"])
        op.create_index("ix_staff_attendance_school_date", "staff_attendance_records", ["school_id", "attendance_date"])

    # 9. staff_attendance_audit_logs
    if not _has_table(insp, "staff_attendance_audit_logs"):
        op.create_table(
            "staff_attendance_audit_logs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("attendance_record_id", sa.Integer(), sa.ForeignKey("staff_attendance_records.id"), nullable=False),
            sa.Column("staff_member_id", sa.Integer(), sa.ForeignKey("staff_members.id"), nullable=False),
            sa.Column("attendance_date", sa.Date(), nullable=False),
            sa.Column("previous_status", sa.String(length=20), nullable=False),
            sa.Column("new_status", sa.String(length=20), nullable=False),
            sa.Column("previous_arrival_time", sa.String(length=10), nullable=True),
            sa.Column("new_arrival_time", sa.String(length=10), nullable=True),
            sa.Column("previous_remarks", sa.String(length=255), nullable=True),
            sa.Column("new_remarks", sa.String(length=255), nullable=True),
            sa.Column("reason", sa.String(length=255), nullable=False),
            sa.Column("changed_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("changed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_staff_attendance_audit_logs_school_id", "staff_attendance_audit_logs", ["school_id"])
        op.create_index("ix_staff_attendance_audit_logs_attendance_record_id", "staff_attendance_audit_logs", ["attendance_record_id"])
        op.create_index("ix_staff_attendance_audit_logs_staff_member_id", "staff_attendance_audit_logs", ["staff_member_id"])
        op.create_index("ix_staff_attendance_audit_logs_attendance_date", "staff_attendance_audit_logs", ["attendance_date"])
        op.create_index("ix_staff_attendance_audit_logs_changed_at", "staff_attendance_audit_logs", ["changed_at"])


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    for tbl in (
        "staff_attendance_audit_logs",
        "staff_attendance_records",
        "staff_roll_call_sessions",
        "staff_members",
        "boarding_allocations",
        "boarding_beds",
        "boarding_rooms",
        "boarding_houses",
    ):
        if _has_table(insp, tbl):
            op.drop_table(tbl)

    if _has_table(insp, "schools") and _has_column(insp, "schools", "boarding_enabled"):
        op.drop_column("schools", "boarding_enabled")
