"""Phase 0012: Configurable ECZ CBC/GCE grading scales, report card remarks, and multi-category fee support.

Revision ID: 0011_phase0012_grading_fees
Revises: 0010_academic_calendar
Create Date: 2026-12-16 18:00:00.000000

Purely additive, backward-compatible migration:
1. Adds `schools.grading_scale` (default 'ECZ_CBC') and optional overrides `classes.grading_scale`
   and `exams.grading_scale` (supporting both ECZ CBC 1-5 and ECZ GCE 1-9 without altering historical marks).
2. Adds `fee_structures.is_active` (default true) and composite lookup index
   `ix_fee_structures_school_class_term` to support multiple active fee categories per class and term
   while preserving all historical fee and payment records.
3. Creates `report_card_remarks` table for auditable per-student, per-term report card remarks.
"""
from alembic import op
import sqlalchemy as sa


revision = "0011_phase0012_grading_fees"
down_revision = "0010_academic_calendar"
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


def upgrade():
    bind = op.get_bind()

    # 1. Configurable ECZ grading scale columns
    if _has_table(bind, "schools") and not _has_column(bind, "schools", "grading_scale"):
        op.add_column(
            "schools",
            sa.Column("grading_scale", sa.String(length=20), nullable=True, server_default=sa.text("'ECZ_CBC'")),
        )

    if _has_table(bind, "classes") and not _has_column(bind, "classes", "grading_scale"):
        op.add_column("classes", sa.Column("grading_scale", sa.String(length=20), nullable=True))

    if _has_table(bind, "exams") and not _has_column(bind, "exams", "grading_scale"):
        op.add_column("exams", sa.Column("grading_scale", sa.String(length=20), nullable=True))

    # 2. Multi-category fee structure active flag & composite lookup index
    if _has_table(bind, "fee_structures"):
        if not _has_column(bind, "fee_structures", "is_active"):
            op.add_column(
                "fee_structures",
                sa.Column("is_active", sa.Boolean(), nullable=True, server_default=sa.true()),
            )
        if not _has_index(bind, "fee_structures", "ix_fee_structures_school_class_term"):
            op.create_index(
                "ix_fee_structures_school_class_term",
                "fee_structures",
                ["school_id", "class_id", "term_id"],
                unique=False,
            )

    # 3. Report card summary remarks table
    if not _has_table(bind, "report_card_remarks"):
        op.create_table(
            "report_card_remarks",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("student_id", sa.Integer(), sa.ForeignKey("students.id"), nullable=False),
            sa.Column("term_id", sa.Integer(), sa.ForeignKey("terms.id"), nullable=False),
            sa.Column("class_teacher_remark", sa.Text(), nullable=True),
            sa.Column("headteacher_remark", sa.Text(), nullable=True),
            sa.Column("updated_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "student_id", "term_id", name="uq_report_card_remarks_student_term"),
        )
        op.create_index("ix_report_card_remarks_school_id", "report_card_remarks", ["school_id"], unique=False)
        op.create_index("ix_report_card_remarks_student_id", "report_card_remarks", ["student_id"], unique=False)
        op.create_index("ix_report_card_remarks_term_id", "report_card_remarks", ["term_id"], unique=False)


def downgrade():
    bind = op.get_bind()

    if _has_table(bind, "report_card_remarks"):
        op.drop_table("report_card_remarks")

    if _has_table(bind, "fee_structures"):
        if _has_index(bind, "fee_structures", "ix_fee_structures_school_class_term"):
            op.drop_index("ix_fee_structures_school_class_term", table_name="fee_structures")
        if _has_column(bind, "fee_structures", "is_active"):
            op.drop_column("fee_structures", "is_active")

    if _has_table(bind, "exams") and _has_column(bind, "exams", "grading_scale"):
        op.drop_column("exams", "grading_scale")

    if _has_table(bind, "classes") and _has_column(bind, "classes", "grading_scale"):
        op.drop_column("classes", "grading_scale")

    if _has_table(bind, "schools") and _has_column(bind, "schools", "grading_scale"):
        op.drop_column("schools", "grading_scale")
