"""Phase 0012.1: Partial functional unique index preventing duplicate active fee categories under concurrency.

Revision ID: 0012_phase0012_1_hardening
Revises: 0011_phase0012_grading_fees
Create Date: 2026-12-17 15:10:00.000000

Purely additive, non-destructive migration:
- Preserves legacy NULL, empty, and mixed-case `fee_structures.category` values in place without mutating rows.
- Runs a read-only precheck for pre-existing duplicate active `(school_id, class_id, term_id, normalized_category)`
  groups; if duplicates exist, aborts cleanly with an actionable cleanup report rather than performing destructive edits.
- Creates partial functional unique index `uq_fee_structures_active_category` enforcing case-insensitive,
  whitespace-normalized uniqueness across active (`is_active IS TRUE OR is_active IS NULL`) fee categories
  while permitting multiple archived (`is_active = FALSE`) historical rows.
"""
from alembic import op
import sqlalchemy as sa


revision = "0012_phase0012_1_hardening"
down_revision = "0011_phase0012_grading_fees"
branch_labels = None
depends_on = None

INDEX_NAME = "uq_fee_structures_active_category"


def _has_table(bind, table_name: str) -> bool:
    return sa.inspect(bind).has_table(table_name)


def _has_index(bind, table_name: str, index_name: str) -> bool:
    if not _has_table(bind, table_name):
        return False
    if bind.dialect.name == "postgresql":
        row = bind.execute(
            sa.text(
                "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
                "AND tablename = :t AND indexname = :i"
            ),
            {"t": table_name, "i": index_name},
        ).fetchone()
        return row is not None
    if bind.dialect.name == "sqlite":
        row = bind.execute(
            sa.text(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = :t AND name = :i"
            ),
            {"t": table_name, "i": index_name},
        ).fetchone()
        return row is not None
    return index_name in {idx["name"] for idx in sa.inspect(bind).get_indexes(table_name)}


def upgrade():
    bind = op.get_bind()
    if not _has_table(bind, "fee_structures") or _has_index(bind, "fee_structures", INDEX_NAME):
        return

    dialect = bind.dialect.name
    if dialect == "postgresql":
        norm_expr = "lower(coalesce(nullif(regexp_replace(btrim(coalesce(category, '')), '\\s+', ' ', 'g'), ''), 'tuition'))"
        active_pred = "(is_active IS TRUE OR is_active IS NULL) AND class_id IS NOT NULL AND term_id IS NOT NULL"
    else:
        norm_expr = "lower(coalesce(nullif(trim(coalesce(category, '')), ''), 'tuition'))"
        active_pred = "(is_active = 1 OR is_active IS NULL) AND class_id IS NOT NULL AND term_id IS NOT NULL"

    # Non-destructive duplicate precheck: never delete or overwrite existing fee rows automatically.
    dup_rows = bind.execute(
        sa.text(
            f"""
            SELECT school_id, class_id, term_id, {norm_expr} AS norm_cat, COUNT(*) AS dup_count
            FROM fee_structures
            WHERE {active_pred}
            GROUP BY school_id, class_id, term_id, {norm_expr}
            HAVING COUNT(*) > 1
            """
        )
    ).fetchall()

    if dup_rows:
        details = ", ".join(
            f"(school_id={r[0]}, class_id={r[1]}, term_id={r[2]}, category='{r[3]}', count={r[4]})"
            for r in dup_rows[:10]
        )
        raise RuntimeError(
            f"Cannot create {INDEX_NAME}: {len(dup_rows)} pre-existing duplicate active fee category group(s) "
            f"require administrator review/archival (set is_active=false on superseded rows): {details}"
        )

    bind.execute(
        sa.text(
            f"""
            CREATE UNIQUE INDEX {INDEX_NAME}
            ON fee_structures (school_id, class_id, term_id, ({norm_expr}))
            WHERE {active_pred}
            """
        )
    )


def downgrade():
    bind = op.get_bind()
    if not _has_table(bind, "fee_structures"):
        return
    if _has_index(bind, "fee_structures", INDEX_NAME):
        bind.execute(sa.text(f"DROP INDEX IF EXISTS {INDEX_NAME}"))
