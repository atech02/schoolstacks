"""Phase 0015 Stage 8B Foundation + WP1: Monthly SMS Credit Ledger & Reservations.

Revision ID: 0015_phase0015_stage8b_sms_expiry_report_assets
Revises: 0014_phase0014_boarding_staff
Create Date: 2026-12-29 12:15:00.000000

Additive, backward-compatible migration adding ONLY WP1 tables:
  - sms_monthly_usage
  - sms_credit_reservations
"""
from alembic import op
import sqlalchemy as sa


revision = "0015_phase0015_stage8b_sms_expiry_report_assets"
down_revision = "0014_phase0014_boarding_staff"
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

    # 1. Persistent school-local monthly SMS credit usage ledger
    if not _has_table(insp, "sms_monthly_usage"):
        op.create_table(
            "sms_monthly_usage",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("period_key", sa.String(length=7), nullable=False),
            sa.Column("plan_at_snapshot", sa.String(length=20), nullable=False, server_default="free"),
            sa.Column("allowance_credits", sa.Numeric(12, 4), nullable=False, server_default="0.0000"),
            sa.Column("bonus_credits", sa.Numeric(12, 4), nullable=False, server_default="0.0000"),
            sa.Column("reserved_credits", sa.Numeric(12, 4), nullable=False, server_default="0.0000"),
            sa.Column("consumed_credits", sa.Numeric(12, 4), nullable=False, server_default="0.0000"),
            sa.Column("released_credits", sa.Numeric(12, 4), nullable=False, server_default="0.0000"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("school_id", "period_key", name="uq_sms_monthly_usage_school_period"),
            sa.CheckConstraint("allowance_credits >= 0", name="ck_sms_monthly_allowance_nonneg"),
            sa.CheckConstraint("bonus_credits >= 0", name="ck_sms_monthly_bonus_nonneg"),
            sa.CheckConstraint("reserved_credits >= 0", name="ck_sms_monthly_reserved_nonneg"),
            sa.CheckConstraint("consumed_credits >= 0", name="ck_sms_monthly_consumed_nonneg"),
            sa.CheckConstraint("released_credits >= 0", name="ck_sms_monthly_released_nonneg"),
        )
    if not _has_index(insp, "sms_monthly_usage", "ix_sms_monthly_usage_school_id"):
        op.create_index("ix_sms_monthly_usage_school_id", "sms_monthly_usage", ["school_id"], unique=False)

    # 2. Per-dispatch SMS credit reservations and settlement audit rows
    if not _has_table(insp, "sms_credit_reservations"):
        op.create_table(
            "sms_credit_reservations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("usage_id", sa.Integer(), sa.ForeignKey("sms_monthly_usage.id"), nullable=False),
            sa.Column("sms_message_id", sa.Integer(), sa.ForeignKey("sms_messages.id"), nullable=True),
            sa.Column("idempotency_key", sa.String(length=120), nullable=False),
            sa.Column("reserved_credits", sa.Numeric(12, 4), nullable=False, server_default="0.0000"),
            sa.Column("settled_credits", sa.Numeric(12, 4), nullable=False, server_default="0.0000"),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="reserved"),
            sa.Column("provider_message_id", sa.String(length=100), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("school_id", "idempotency_key", name="uq_sms_credit_res_school_idemp"),
            sa.CheckConstraint("reserved_credits >= 0", name="ck_sms_credit_res_reserved_nonneg"),
            sa.CheckConstraint("settled_credits >= 0", name="ck_sms_credit_res_settled_nonneg"),
            sa.CheckConstraint(
                "status IN ('reserved', 'settled', 'released', 'held_for_review', 'uncertain')",
                name="ck_sms_credit_res_valid_status",
            ),
        )
    if not _has_index(insp, "sms_credit_reservations", "ix_sms_credit_reservations_school_id"):
        op.create_index("ix_sms_credit_reservations_school_id", "sms_credit_reservations", ["school_id"], unique=False)
    if not _has_index(insp, "sms_credit_reservations", "ix_sms_credit_reservations_usage_id"):
        op.create_index("ix_sms_credit_reservations_usage_id", "sms_credit_reservations", ["usage_id"], unique=False)
    if not _has_index(insp, "sms_credit_reservations", "ix_sms_credit_reservations_sms_message_id"):
        op.create_index("ix_sms_credit_reservations_sms_message_id", "sms_credit_reservations", ["sms_message_id"], unique=False)
    if not _has_index(insp, "sms_credit_reservations", "ix_sms_credit_res_school_status"):
        op.create_index("ix_sms_credit_res_school_status", "sms_credit_reservations", ["school_id", "status"], unique=False)


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _has_table(insp, "sms_credit_reservations"):
        op.drop_table("sms_credit_reservations")
    if _has_table(insp, "sms_monthly_usage"):
        op.drop_table("sms_monthly_usage")
