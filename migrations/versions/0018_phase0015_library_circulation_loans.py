"""Phase 0015 Library Remediation: Physical Book Circulation & Loans.

Revision ID: 0018_phase0015_library_circulation_loans
Revises: 0017_phase0015_stage8b_wp3_report_card_assets
Create Date: 2026-12-30 15:15:00.000000

Additive, backward-compatible migration adding ONLY:
  - library_loans (with partial unique index preventing duplicate active loans per copy)

Preserves all existing Phase 0013 library inventory tables and data.
"""
from alembic import op
import sqlalchemy as sa


revision = "0018_phase0015_library_circulation_loans"
down_revision = "0017_phase0015_stage8b_wp3_report_card_assets"
branch_labels = None
depends_on = None


def _has_table(insp, name: str) -> bool:
    return name in insp.get_table_names()


def _has_index(insp, table: str, index_name: str) -> bool:
    if not _has_table(insp, table):
        return False
    return index_name in {ix["name"] for ix in insp.get_indexes(table)}


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not _has_table(insp, "library_loans"):
        op.create_table(
            "library_loans",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("copy_id", sa.Integer(), sa.ForeignKey("library_book_copies.id"), nullable=False),
            sa.Column("book_id", sa.Integer(), sa.ForeignKey("library_books.id"), nullable=False),
            sa.Column("student_id", sa.Integer(), sa.ForeignKey("students.id"), nullable=False),
            sa.Column("issued_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("returned_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("issue_date", sa.Date(), nullable=False),
            sa.Column("due_date", sa.Date(), nullable=False),
            sa.Column("return_date", sa.Date(), nullable=True),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="issued"),
            sa.Column("issue_condition", sa.String(length=30), nullable=True),
            sa.Column("return_condition", sa.String(length=30), nullable=True),
            sa.Column("issue_remarks", sa.Text(), nullable=True),
            sa.Column("return_remarks", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        insp = sa.inspect(bind)

    if not _has_index(insp, "library_loans", "ix_library_loans_school_id"):
        op.create_index("ix_library_loans_school_id", "library_loans", ["school_id"])
    if not _has_index(insp, "library_loans", "ix_library_loans_copy_id"):
        op.create_index("ix_library_loans_copy_id", "library_loans", ["copy_id"])
    if not _has_index(insp, "library_loans", "ix_library_loans_book_id"):
        op.create_index("ix_library_loans_book_id", "library_loans", ["book_id"])
    if not _has_index(insp, "library_loans", "ix_library_loans_student_id"):
        op.create_index("ix_library_loans_student_id", "library_loans", ["student_id"])
    if not _has_index(insp, "library_loans", "ix_library_loans_status"):
        op.create_index("ix_library_loans_status", "library_loans", ["status"])
    if not _has_index(insp, "library_loans", "ix_library_loans_school_status_due"):
        op.create_index(
            "ix_library_loans_school_status_due",
            "library_loans",
            ["school_id", "status", "due_date"],
        )
    if not _has_index(insp, "library_loans", "ix_library_loans_school_student"):
        op.create_index(
            "ix_library_loans_school_student",
            "library_loans",
            ["school_id", "student_id"],
        )
    if not _has_index(insp, "library_loans", "uq_library_loans_active_copy"):
        op.create_index(
            "uq_library_loans_active_copy",
            "library_loans",
            ["school_id", "copy_id"],
            unique=True,
            postgresql_where=sa.text("status = 'issued'"),
            sqlite_where=sa.text("status = 'issued'"),
        )


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _has_table(insp, "library_loans"):
        for ix_name in (
            "uq_library_loans_active_copy",
            "ix_library_loans_school_student",
            "ix_library_loans_school_status_due",
            "ix_library_loans_status",
            "ix_library_loans_student_id",
            "ix_library_loans_book_id",
            "ix_library_loans_copy_id",
            "ix_library_loans_school_id",
        ):
            if _has_index(insp, "library_loans", ix_name):
                op.drop_index(ix_name, table_name="library_loans")
        op.drop_table("library_loans")
