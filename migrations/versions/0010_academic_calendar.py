"""Phase 0010: Academic Calendar & Reminders (calendar_events table).

Revision ID: 0010_academic_calendar
Revises: 0009_assignment_submissions
Create Date: 2026-12-11 19:45:00.000000

Purely additive migration creating the `calendar_events` table with
school-level isolation and indexes for date-range and class queries.
"""
from alembic import op
import sqlalchemy as sa


revision = "0010_academic_calendar"
down_revision = "0009_assignment_submissions"
branch_labels = None
depends_on = None


def _has_table(bind, table_name: str) -> bool:
    return sa.inspect(bind).has_table(table_name)


def upgrade():
    bind = op.get_bind()

    if not _has_table(bind, "calendar_events"):
        op.create_table(
            "calendar_events",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("title", sa.String(length=150), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("category", sa.String(length=40), nullable=False, server_default=sa.text("'event'")),
            sa.Column("start_datetime", sa.DateTime(), nullable=False),
            sa.Column("end_datetime", sa.DateTime(), nullable=False),
            sa.Column("all_day", sa.Boolean(), nullable=True, server_default=sa.false()),
            sa.Column("location", sa.String(length=150), nullable=True),
            sa.Column("audience", sa.String(length=30), nullable=False, server_default=sa.text("'all'")),
            sa.Column("class_id", sa.Integer(), sa.ForeignKey("classes.id"), nullable=True),
            sa.Column("reminder_hours_before", sa.Integer(), nullable=True, server_default=sa.text("24")),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_calendar_events_school_id", "calendar_events", ["school_id"], unique=False)
        op.create_index("ix_calendar_events_start_datetime", "calendar_events", ["start_datetime"], unique=False)
        op.create_index("ix_calendar_events_class_id", "calendar_events", ["class_id"], unique=False)


def downgrade():
    bind = op.get_bind()
    if _has_table(bind, "calendar_events"):
        op.drop_table("calendar_events")
