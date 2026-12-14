"""Add fee_structures name, category, description, and due_date fields.

Revision ID: 0006_fee_structure_scopes
Revises: 0005_schools_currency_and_schema_sync
Create Date: 2026-11-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0006_fee_structure_scopes"
down_revision = "0005_schools_currency_and_schema_sync"
branch_labels = None
depends_on = None


def _has_table(table_name: str) -> bool:
    bind = op.get_bind()
    insp = inspect(bind)
    return table_name in insp.get_table_names()


def _has_column(table_name: str, column_name: str) -> bool:
    bind = op.get_bind()
    insp = inspect(bind)
    if table_name not in insp.get_table_names():
        return False
    return any(c["name"] == column_name for c in insp.get_columns(table_name))


def upgrade():
    if _has_table("fee_structures"):
        if not _has_column("fee_structures", "name"):
            op.add_column("fee_structures", sa.Column("name", sa.String(length=100), nullable=True))
        if not _has_column("fee_structures", "category"):
            op.add_column("fee_structures", sa.Column("category", sa.String(length=50), server_default="Tuition", nullable=True))
        if not _has_column("fee_structures", "description"):
            op.add_column("fee_structures", sa.Column("description", sa.Text(), nullable=True))
        if not _has_column("fee_structures", "due_date"):
            op.add_column("fee_structures", sa.Column("due_date", sa.Date(), nullable=True))


def downgrade():
    if _has_table("fee_structures"):
        if _has_column("fee_structures", "due_date"):
            op.drop_column("fee_structures", "due_date")
        if _has_column("fee_structures", "description"):
            op.drop_column("fee_structures", "description")
        if _has_column("fee_structures", "category"):
            op.drop_column("fee_structures", "category")
        if _has_column("fee_structures", "name"):
            op.drop_column("fee_structures", "name")
