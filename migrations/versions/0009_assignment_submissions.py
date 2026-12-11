"""Phase 0009: Student assignment submission, attachments, grading, and resubmission workflow.

Revision ID: 0009_assignment_submissions
Revises: 0008_unified_profiles
Create Date: 2026-12-10 21:45:00.000000

Purely additive, backward-compatible migration:
1. Extends `assignments` with resubmission, late-submission, ZIP toggle, max marks, and attachment limits.
2. Extends `submissions` with comments, workflow status (submitted/graded/returned), late flag,
   version tracking (version_number, is_latest), per-student resubmission control, grading audit
   timestamps, and receipt code.
3. Creates `submission_attachments` table for multi-file private Blob student submissions.
"""
from alembic import op
import sqlalchemy as sa


revision = "0009_assignment_submissions"
down_revision = "0008_unified_profiles"
branch_labels = None
depends_on = None


def _has_table(bind, table_name: str) -> bool:
    return sa.inspect(bind).has_table(table_name)


def _has_column(bind, table_name: str, col_name: str) -> bool:
    if not _has_table(bind, table_name):
        return False
    return col_name in {c["name"] for c in sa.inspect(bind).get_columns(table_name)}


def _has_index(bind, table_name: str, index_name: str) -> bool:
    if not _has_table(bind, table_name):
        return False
    return index_name in {idx["name"] for idx in sa.inspect(bind).get_indexes(table_name)}


def _add_col_if_missing(bind, table_name: str, column: sa.Column) -> None:
    if _has_table(bind, table_name) and not _has_column(bind, table_name, column.name):
        op.add_column(table_name, column)


def upgrade():
    bind = op.get_bind()

    # 1. Extend assignments
    assignment_cols = [
        sa.Column("allow_resubmission", sa.Boolean(), nullable=True, server_default=sa.true()),
        sa.Column("allow_late_submission", sa.Boolean(), nullable=True, server_default=sa.true()),
        sa.Column("allow_zip", sa.Boolean(), nullable=True, server_default=sa.false()),
        sa.Column("max_marks", sa.Float(), nullable=True, server_default=sa.text("100.0")),
        sa.Column("max_file_size_mb", sa.Integer(), nullable=True, server_default=sa.text("15")),
        sa.Column("max_attachments", sa.Integer(), nullable=True, server_default=sa.text("5")),
    ]
    for col in assignment_cols:
        _add_col_if_missing(bind, "assignments", col)

    # 2. Extend submissions
    submission_cols = [
        sa.Column("file_name", sa.String(length=255), nullable=True),
        sa.Column("file_type", sa.String(length=50), nullable=True),
        sa.Column("file_size", sa.Integer(), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=30), nullable=True, server_default=sa.text("'submitted'")),
        sa.Column("is_late", sa.Boolean(), nullable=True, server_default=sa.false()),
        sa.Column("version_number", sa.Integer(), nullable=True, server_default=sa.text("1")),
        sa.Column("is_latest", sa.Boolean(), nullable=True, server_default=sa.true()),
        sa.Column("allow_resubmit", sa.Boolean(), nullable=True, server_default=sa.false()),
        sa.Column("graded_at", sa.DateTime(), nullable=True),
        sa.Column("graded_by_user_id", sa.Integer(), nullable=True),
        sa.Column("returned_at", sa.DateTime(), nullable=True),
        sa.Column("receipt_code", sa.String(length=64), nullable=True),
    ]
    for col in submission_cols:
        _add_col_if_missing(bind, "submissions", col)

    if _has_table(bind, "submissions"):
        if not _has_index(bind, "submissions", "ix_submissions_assignment_id"):
            op.create_index("ix_submissions_assignment_id", "submissions", ["assignment_id"], unique=False)
        if not _has_index(bind, "submissions", "ix_submissions_student_id"):
            op.create_index("ix_submissions_student_id", "submissions", ["student_id"], unique=False)

    # 3. Create submission_attachments table
    if not _has_table(bind, "submission_attachments"):
        op.create_table(
            "submission_attachments",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("submission_id", sa.Integer(), sa.ForeignKey("submissions.id"), nullable=False),
            sa.Column("file_path", sa.String(length=300), nullable=False),
            sa.Column("file_name", sa.String(length=255), nullable=False),
            sa.Column("file_type", sa.String(length=50), nullable=True),
            sa.Column("content_type", sa.String(length=120), nullable=True),
            sa.Column("file_size", sa.Integer(), nullable=True),
            sa.Column("uploaded_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_submission_attachments_school_id", "submission_attachments", ["school_id"], unique=False)
        op.create_index("ix_submission_attachments_submission_id", "submission_attachments", ["submission_id"], unique=False)


def downgrade():
    bind = op.get_bind()

    if _has_table(bind, "submission_attachments"):
        op.drop_table("submission_attachments")

    for col_name in (
        "receipt_code",
        "returned_at",
        "graded_by_user_id",
        "graded_at",
        "allow_resubmit",
        "is_latest",
        "version_number",
        "is_late",
        "status",
        "comment",
        "file_size",
        "file_type",
        "file_name",
    ):
        if _has_column(bind, "submissions", col_name):
            op.drop_column("submissions", col_name)

    for col_name in (
        "max_attachments",
        "max_file_size_mb",
        "max_marks",
        "allow_zip",
        "allow_late_submission",
        "allow_resubmission",
    ):
        if _has_column(bind, "assignments", col_name):
            op.drop_column("assignments", col_name)
