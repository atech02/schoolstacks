"""Phase 0015 Stage 8B WP3: School Report-Card Signatures & Official Stamp.

Revision ID: 0017_phase0015_stage8b_wp3_report_card_assets
Revises: 0016_phase0015_stage8b_wp2_subscription_expiry_warnings
Create Date: 2026-12-29 14:20:00.000000

Additive, backward-compatible migration adding ONLY the WP3 table:
  - school_report_card_assets
"""
from alembic import op
import sqlalchemy as sa


revision = "0017_phase0015_stage8b_wp3_report_card_assets"
down_revision = "0016_phase0015_stage8b_wp2_subscription_expiry_warnings"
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

    if not _has_table(insp, "school_report_card_assets"):
        op.create_table(
            "school_report_card_assets",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("headteacher_signature_ref", sa.String(length=500), nullable=True),
            sa.Column("headteacher_signature_mime", sa.String(length=50), nullable=True),
            sa.Column("headteacher_signature_updated_at", sa.DateTime(), nullable=True),
            sa.Column("headteacher_name", sa.String(length=120), nullable=True),
            sa.Column("headteacher_title", sa.String(length=120), nullable=True),
            sa.Column("school_stamp_ref", sa.String(length=500), nullable=True),
            sa.Column("school_stamp_mime", sa.String(length=50), nullable=True),
            sa.Column("school_stamp_updated_at", sa.DateTime(), nullable=True),
            sa.Column("class_teacher_signature_ref", sa.String(length=500), nullable=True),
            sa.Column("class_teacher_signature_mime", sa.String(length=50), nullable=True),
            sa.Column("class_teacher_signature_updated_at", sa.DateTime(), nullable=True),
            sa.Column("class_teacher_name", sa.String(length=120), nullable=True),
            sa.Column("class_teacher_title", sa.String(length=120), nullable=True),
            sa.Column("updated_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("school_id", name="uq_school_report_card_assets_school_id"),
            sa.CheckConstraint(
                "headteacher_signature_mime IS NULL OR headteacher_signature_mime IN ('image/png', 'image/jpeg', 'image/webp')",
                name="ck_rc_assets_ht_mime",
            ),
            sa.CheckConstraint(
                "school_stamp_mime IS NULL OR school_stamp_mime IN ('image/png', 'image/jpeg', 'image/webp')",
                name="ck_rc_assets_stamp_mime",
            ),
            sa.CheckConstraint(
                "class_teacher_signature_mime IS NULL OR class_teacher_signature_mime IN ('image/png', 'image/jpeg', 'image/webp')",
                name="ck_rc_assets_ct_mime",
            ),
        )
    if not _has_index(insp, "school_report_card_assets", "ix_school_report_card_assets_school_id"):
        op.create_index(
            "ix_school_report_card_assets_school_id",
            "school_report_card_assets",
            ["school_id"],
            unique=False,
        )


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _has_table(insp, "school_report_card_assets"):
        op.drop_table("school_report_card_assets")
