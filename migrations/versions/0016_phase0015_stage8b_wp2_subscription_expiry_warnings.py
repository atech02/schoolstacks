"""Phase 0015 Stage 8B WP2: Subscription Expiry Warnings.

Revision ID: 0016_phase0015_stage8b_wp2_subscription_expiry_warnings
Revises: 0015_phase0015_stage8b_sms_expiry_report_assets
Create Date: 2026-12-29 13:20:00.000000

Additive, backward-compatible migration adding ONLY WP2 tables:
  - subscription_expiry_warnings
  - subscription_expiry_warning_email_dispatches
  - subscription_expiry_warning_deliveries
"""
from alembic import op
import sqlalchemy as sa


revision = "0016_phase0015_stage8b_wp2_subscription_expiry_warnings"
down_revision = "0015_phase0015_stage8b_sms_expiry_report_assets"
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

    # 1. Parent warning events (one per school, full-precision expiry period, warning_type)
    if not _has_table(insp, "subscription_expiry_warnings"):
        op.create_table(
            "subscription_expiry_warnings",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("period_end_key", sa.String(length=32), nullable=False),
            sa.Column("warning_type", sa.String(length=20), nullable=False),
            sa.Column("plan_at_warning", sa.String(length=20), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("school_id", "period_end_key", "warning_type", name="uq_sub_warn_school_period_type"),
            sa.UniqueConstraint("id", "school_id", name="uq_sub_warn_id_school"),
            sa.CheckConstraint("warning_type IN ('paid_7d', 'trial_3d')", name="ck_sub_warn_valid_type"),
        )
    if not _has_index(insp, "subscription_expiry_warnings", "ix_subscription_expiry_warnings_school_id"):
        op.create_index(
            "ix_subscription_expiry_warnings_school_id",
            "subscription_expiry_warnings",
            ["school_id"],
            unique=False,
        )

    # 2. Deduplicated per-warning, per-normalized-email SMTP dispatches
    if not _has_table(insp, "subscription_expiry_warning_email_dispatches"):
        op.create_table(
            "subscription_expiry_warning_email_dispatches",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("warning_id", sa.Integer(), nullable=False),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("normalized_email", sa.String(length=150), nullable=False),
            sa.Column("delivery_status", sa.String(length=30), nullable=False, server_default="pending"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("claimed_at", sa.DateTime(), nullable=True),
            sa.Column("sent_at", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["warning_id", "school_id"],
                ["subscription_expiry_warnings.id", "subscription_expiry_warnings.school_id"],
                name="fk_sub_warn_dispatch_warn_school",
            ),
            sa.UniqueConstraint("warning_id", "normalized_email", name="uq_sub_warn_dispatch_warn_email"),
            sa.UniqueConstraint("id", "warning_id", "school_id", name="uq_sub_warn_dispatch_id_warn_school"),
            sa.CheckConstraint("attempt_count >= 0", name="ck_sub_warn_dispatch_attempts_nonneg"),
            sa.CheckConstraint(
                "delivery_status IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'skipped_unconfigured', 'skipped_no_recipient')",
                name="ck_sub_warn_dispatch_valid_status",
            ),
        )
    if not _has_index(insp, "subscription_expiry_warning_email_dispatches", "ix_sub_warn_dispatch_warning_id"):
        op.create_index(
            "ix_sub_warn_dispatch_warning_id",
            "subscription_expiry_warning_email_dispatches",
            ["warning_id"],
            unique=False,
        )
    if not _has_index(insp, "subscription_expiry_warning_email_dispatches", "ix_sub_warn_dispatch_school_id"):
        op.create_index(
            "ix_sub_warn_dispatch_school_id",
            "subscription_expiry_warning_email_dispatches",
            ["school_id"],
            unique=False,
        )
    if not _has_index(insp, "subscription_expiry_warning_email_dispatches", "ix_sub_warn_dispatch_status_claimed"):
        op.create_index(
            "ix_sub_warn_dispatch_status_claimed",
            "subscription_expiry_warning_email_dispatches",
            ["delivery_status", "claimed_at"],
            unique=False,
        )

    # 3. Independent per-administrator, per-channel delivery history
    if not _has_table(insp, "subscription_expiry_warning_deliveries"):
        op.create_table(
            "subscription_expiry_warning_deliveries",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("warning_id", sa.Integer(), nullable=False),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("recipient_username", sa.String(length=80), nullable=True),
            sa.Column("channel", sa.String(length=16), nullable=False),
            sa.Column("email_dispatch_id", sa.Integer(), nullable=True),
            sa.Column("recipient_email", sa.String(length=150), nullable=True),
            sa.Column("delivery_status", sa.String(length=30), nullable=False, server_default="pending"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("claimed_at", sa.DateTime(), nullable=True),
            sa.Column("sent_at", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["warning_id", "school_id"],
                ["subscription_expiry_warnings.id", "subscription_expiry_warnings.school_id"],
                name="fk_sub_warn_delivery_warn_school",
            ),
            sa.ForeignKeyConstraint(
                ["email_dispatch_id", "warning_id", "school_id"],
                [
                    "subscription_expiry_warning_email_dispatches.id",
                    "subscription_expiry_warning_email_dispatches.warning_id",
                    "subscription_expiry_warning_email_dispatches.school_id",
                ],
                name="fk_sub_warn_delivery_dispatch_warn_school",
            ),
            sa.UniqueConstraint("warning_id", "user_id", "channel", name="uq_sub_warn_delivery_warn_user_chan"),
            sa.CheckConstraint("channel IN ('in_app', 'email')", name="ck_sub_warn_delivery_valid_channel"),
            sa.CheckConstraint("attempt_count >= 0", name="ck_sub_warn_delivery_attempts_nonneg"),
            sa.CheckConstraint(
                "delivery_status IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'skipped_unconfigured', 'skipped_no_recipient')",
                name="ck_sub_warn_delivery_valid_status",
            ),
            sa.CheckConstraint(
                "(channel = 'in_app' AND email_dispatch_id IS NULL AND delivery_status IN ('pending', 'sent', 'failed')) "
                "OR (channel = 'email' AND (email_dispatch_id IS NOT NULL OR delivery_status IN ('skipped_no_recipient', 'skipped_unconfigured')))",
                name="ck_sub_warn_delivery_channel_dispatch_combo",
            ),
        )
    if not _has_index(insp, "subscription_expiry_warning_deliveries", "ix_sub_warn_delivery_warning_id"):
        op.create_index(
            "ix_sub_warn_delivery_warning_id",
            "subscription_expiry_warning_deliveries",
            ["warning_id"],
            unique=False,
        )
    if not _has_index(insp, "subscription_expiry_warning_deliveries", "ix_sub_warn_delivery_school_id"):
        op.create_index(
            "ix_sub_warn_delivery_school_id",
            "subscription_expiry_warning_deliveries",
            ["school_id"],
            unique=False,
        )
    if not _has_index(insp, "subscription_expiry_warning_deliveries", "ix_sub_warn_delivery_user_id"):
        op.create_index(
            "ix_sub_warn_delivery_user_id",
            "subscription_expiry_warning_deliveries",
            ["user_id"],
            unique=False,
        )
    if not _has_index(insp, "subscription_expiry_warning_deliveries", "ix_sub_warn_delivery_email_dispatch_id"):
        op.create_index(
            "ix_sub_warn_delivery_email_dispatch_id",
            "subscription_expiry_warning_deliveries",
            ["email_dispatch_id"],
            unique=False,
        )
    if not _has_index(insp, "subscription_expiry_warning_deliveries", "ix_sub_warn_delivery_school_chan_status"):
        op.create_index(
            "ix_sub_warn_delivery_school_chan_status",
            "subscription_expiry_warning_deliveries",
            ["school_id", "channel", "delivery_status"],
            unique=False,
        )


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _has_table(insp, "subscription_expiry_warning_deliveries"):
        op.drop_table("subscription_expiry_warning_deliveries")
    if _has_table(insp, "subscription_expiry_warning_email_dispatches"):
        op.drop_table("subscription_expiry_warning_email_dispatches")
    if _has_table(insp, "subscription_expiry_warnings"):
        op.drop_table("subscription_expiry_warnings")
