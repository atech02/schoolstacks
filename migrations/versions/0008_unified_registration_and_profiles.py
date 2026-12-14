"""Unified Registration & Profile Management Upgrade + Schema Reconciliation.

Revision ID: 0008_unified_profiles
Revises: 0007_phase3_attendance_notes
Create Date: 2026-12-10

Includes:
1. Outstanding Phase 3.5.3 schema reconciliation:
   - Missing `ix_results_status` index on `results(status)`
   - PostgreSQL server defaults on `attendance_sessions` and `classroom_notes`
2. Additive, nullable backward-compatible columns for unified personal details
   (middle_name, dob, gender, street_address, city, country, date_of_entry),
   profile pictures (avatar_path), and guardian relationship metadata
   across `users`, `students`, `teachers`, `parents`, and `parent_students`.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0008_unified_profiles"
down_revision = "0007_phase3_attendance_notes"
branch_labels = None
depends_on = None


def _has_table(table_name: str) -> bool:
    bind = op.get_bind()
    return table_name in inspect(bind).get_table_names()


def _has_column(table_name: str, column_name: str) -> bool:
    bind = op.get_bind()
    insp = inspect(bind)
    if table_name not in insp.get_table_names():
        return False
    return any(c["name"] == column_name for c in insp.get_columns(table_name))


def _has_index(table_name: str, index_name: str) -> bool:
    bind = op.get_bind()
    insp = inspect(bind)
    if table_name not in insp.get_table_names():
        return False
    return any(idx["name"] == index_name for idx in insp.get_indexes(table_name))


def _add_columns_if_missing(table_name: str, columns: list[tuple[str, sa.Column]]) -> None:
    if not _has_table(table_name):
        return
    for col_name, col_def in columns:
        if not _has_column(table_name, col_name):
            op.add_column(table_name, col_def)


def upgrade():
    bind = op.get_bind()

    # 1. Reconcile missing results.ix_results_status index identified in Phase 3.5.3
    if _has_table("results") and _has_column("results", "status") and not _has_index("results", "ix_results_status"):
        op.create_index("ix_results_status", "results", ["status"])

    # 2. Reconcile PostgreSQL server_defaults on Phase 3 tables (metadata-only instant DDL on PG)
    if bind.dialect.name == "postgresql":
        if _has_table("attendance_sessions"):
            for col in ("present_count", "absent_count", "total_students"):
                if _has_column("attendance_sessions", col):
                    op.alter_column("attendance_sessions", col, server_default="0")
        if _has_table("classroom_notes"):
            if _has_column("classroom_notes", "is_published"):
                op.alter_column("classroom_notes", "is_published", server_default=sa.true())
            if _has_column("classroom_notes", "is_archived"):
                op.alter_column("classroom_notes", "is_archived", server_default=sa.false())

    # 3. Unified registration, personal details, and avatar columns (all nullable for backward compatibility)
    _add_columns_if_missing("users", [
        ("first_name", sa.Column("first_name", sa.String(length=50), nullable=True)),
        ("middle_name", sa.Column("middle_name", sa.String(length=50), nullable=True)),
        ("last_name", sa.Column("last_name", sa.String(length=50), nullable=True)),
        ("phone", sa.Column("phone", sa.String(length=30), nullable=True)),
        ("dob", sa.Column("dob", sa.Date(), nullable=True)),
        ("gender", sa.Column("gender", sa.String(length=20), nullable=True)),
        ("street_address", sa.Column("street_address", sa.String(length=255), nullable=True)),
        ("city", sa.Column("city", sa.String(length=100), nullable=True)),
        ("country", sa.Column("country", sa.String(length=100), nullable=True)),
        ("date_of_entry", sa.Column("date_of_entry", sa.Date(), nullable=True)),
        ("avatar_path", sa.Column("avatar_path", sa.String(length=300), nullable=True)),
    ])

    _add_columns_if_missing("students", [
        ("middle_name", sa.Column("middle_name", sa.String(length=50), nullable=True)),
        ("street_address", sa.Column("street_address", sa.String(length=255), nullable=True)),
        ("city", sa.Column("city", sa.String(length=100), nullable=True)),
        ("country", sa.Column("country", sa.String(length=100), nullable=True)),
        ("date_of_entry", sa.Column("date_of_entry", sa.Date(), nullable=True)),
        ("avatar_path", sa.Column("avatar_path", sa.String(length=300), nullable=True)),
    ])

    _add_columns_if_missing("teachers", [
        ("middle_name", sa.Column("middle_name", sa.String(length=50), nullable=True)),
        ("dob", sa.Column("dob", sa.Date(), nullable=True)),
        ("gender", sa.Column("gender", sa.String(length=20), nullable=True)),
        ("street_address", sa.Column("street_address", sa.String(length=255), nullable=True)),
        ("city", sa.Column("city", sa.String(length=100), nullable=True)),
        ("country", sa.Column("country", sa.String(length=100), nullable=True)),
        ("date_of_entry", sa.Column("date_of_entry", sa.Date(), nullable=True)),
        ("avatar_path", sa.Column("avatar_path", sa.String(length=300), nullable=True)),
    ])

    _add_columns_if_missing("parents", [
        ("middle_name", sa.Column("middle_name", sa.String(length=50), nullable=True)),
        ("dob", sa.Column("dob", sa.Date(), nullable=True)),
        ("gender", sa.Column("gender", sa.String(length=20), nullable=True)),
        ("street_address", sa.Column("street_address", sa.String(length=255), nullable=True)),
        ("city", sa.Column("city", sa.String(length=100), nullable=True)),
        ("country", sa.Column("country", sa.String(length=100), nullable=True)),
        ("date_of_entry", sa.Column("date_of_entry", sa.Date(), nullable=True)),
        ("avatar_path", sa.Column("avatar_path", sa.String(length=300), nullable=True)),
    ])

    _add_columns_if_missing("parent_students", [
        ("relationship_type", sa.Column("relationship_type", sa.String(length=50), nullable=True)),
    ])


def downgrade():
    # Non-destructive downgrade to preserve personal records, guardian relationships, and profile avatars
    pass
