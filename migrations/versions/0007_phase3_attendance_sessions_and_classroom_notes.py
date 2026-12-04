"""Phase 3: Add attendance_sessions and classroom_notes tables safely and idempotently.

Revision ID: 0007_phase3_attendance_notes
Revises: 0006_fee_structure_scopes
Create Date: 2026-12-04
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0007_phase3_attendance_notes"
down_revision = "0006_fee_structure_scopes"
branch_labels = None
depends_on = None


def _has_table(table_name: str) -> bool:
    bind = op.get_bind()
    inspector = inspect(bind)
    return table_name in inspector.get_table_names()


def upgrade():
    if not _has_table("attendance_sessions"):
        op.create_table(
            "attendance_sessions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("class_id", sa.Integer(), sa.ForeignKey("classes.id"), nullable=False),
            sa.Column("date", sa.Date(), nullable=False),
            sa.Column("academic_year_id", sa.Integer(), sa.ForeignKey("academic_years.id"), nullable=True),
            sa.Column("term_id", sa.Integer(), sa.ForeignKey("terms.id"), nullable=True),
            sa.Column("recorded_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("present_count", sa.Integer(), server_default="0"),
            sa.Column("absent_count", sa.Integer(), server_default="0"),
            sa.Column("total_students", sa.Integer(), server_default="0"),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "class_id", "date", name="uq_attendance_session_school_class_date"),
        )
        op.create_index("ix_attendance_sessions_school_id", "attendance_sessions", ["school_id"])
        op.create_index("ix_attendance_sessions_class_id", "attendance_sessions", ["class_id"])
        op.create_index("ix_attendance_sessions_date", "attendance_sessions", ["date"])

    if not _has_table("classroom_notes"):
        op.create_table(
            "classroom_notes",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("teacher_id", sa.Integer(), sa.ForeignKey("teachers.id"), nullable=True),
            sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("class_id", sa.Integer(), sa.ForeignKey("classes.id"), nullable=False),
            sa.Column("subject_id", sa.Integer(), sa.ForeignKey("subjects.id"), nullable=False),
            sa.Column("title", sa.String(150), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("topic", sa.String(150), nullable=True),
            sa.Column("attachment_path", sa.String(300), nullable=True),
            sa.Column("attachment_name", sa.String(255), nullable=True),
            sa.Column("attachment_type", sa.String(50), nullable=True),
            sa.Column("file_size", sa.Integer(), nullable=True),
            sa.Column("publication_date", sa.Date(), nullable=True),
            sa.Column("is_published", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("is_archived", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_classroom_notes_school_id", "classroom_notes", ["school_id"])
        op.create_index("ix_classroom_notes_teacher_id", "classroom_notes", ["teacher_id"])
        op.create_index("ix_classroom_notes_class_id", "classroom_notes", ["class_id"])
        op.create_index("ix_classroom_notes_subject_id", "classroom_notes", ["subject_id"])


def downgrade():
    # Non-destructive downgrade to preserve historical classroom notes & attendance sessions
    pass
