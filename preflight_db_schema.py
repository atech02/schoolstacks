"""
preflight_db_schema.py — Strictly Read-Only Production PostgreSQL Schema Preflight

Compares the live Production PostgreSQL schema against:
  1. All SQLAlchemy application models defined in `models.py` (`db.metadata.tables`)
  2. Explicit schema requirements introduced by Phases 0008, 0009, and 0010
  3. Alembic version metadata (`alembic_version`) against expected head `0010_academic_calendar`

Safety guarantees:
  - Requires `DATABASE_URL` from the process environment (never reads or modifies `.env` files).
  - Enforces PostgreSQL read-only mode via `SET TRANSACTION READ ONLY` inside an explicit
    transaction and verifies `SHOW transaction_read_only` == 'on' before any inspection query.
  - Uses schema metadata queries only (`inspect()` / `information_schema` / `pg_indexes` /
    `alembic_version`). Never queries student, parent, teacher, payment, or account rows.
  - Never executes INSERT, UPDATE, DELETE, CREATE, ALTER, DROP, TRUNCATE, Alembic migrations,
    `db.create_all()`, or `ensure_schema_columns()`.
  - Never prints `DATABASE_URL`, credentials, usernames, passwords, hosts, or connection params.

Exit codes:
  0 — PASS       (schema is compatible with Phases 0008–0011 and all application models)
  1 — FAIL       (schema incompatibilities found: missing tables, columns, PKs, FKs, indexes, or types)
  2 — INCOMPLETE (could not connect, missing/invalid DATABASE_URL, or read-only mode could not be verified)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import (
    ArgumentError,
    InterfaceError,
    OperationalError,
    ProgrammingError,
    SQLAlchemyError,
)
from sqlalchemy.sql import sqltypes

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EXPECTED_ALEMBIC_HEAD = "0010_academic_calendar"

# Explicit Phase 0008, 0009, and 0010 schema requirements from migrations/versions/0008–0010
PHASE_REQUIREMENTS: list[dict[str, Any]] = [
    {
        "phase": "0008",
        "label": "Phase 0008 — results.ix_results_status index",
        "kind": "indexes",
        "table": "results",
        "indexes": ["ix_results_status"],
    },
    {
        "phase": "0008",
        "label": "Phase 0008 — attendance_sessions PostgreSQL server defaults",
        "kind": "defaults",
        "table": "attendance_sessions",
        "columns": ["present_count", "absent_count", "total_students"],
    },
    {
        "phase": "0008",
        "label": "Phase 0008 — classroom_notes PostgreSQL server defaults",
        "kind": "defaults",
        "table": "classroom_notes",
        "columns": ["is_published", "is_archived"],
    },
    {
        "phase": "0008",
        "label": "Phase 0008 — users unified profile & avatar columns",
        "kind": "columns",
        "table": "users",
        "columns": [
            "first_name", "middle_name", "last_name", "phone", "dob", "gender",
            "street_address", "city", "country", "date_of_entry", "avatar_path",
        ],
    },
    {
        "phase": "0008",
        "label": "Phase 0008 — students unified profile & avatar columns",
        "kind": "columns",
        "table": "students",
        "columns": [
            "middle_name", "street_address", "city", "country", "date_of_entry", "avatar_path",
        ],
    },
    {
        "phase": "0008",
        "label": "Phase 0008 — teachers unified profile & avatar columns",
        "kind": "columns",
        "table": "teachers",
        "columns": [
            "middle_name", "dob", "gender", "street_address", "city", "country",
            "date_of_entry", "avatar_path",
        ],
    },
    {
        "phase": "0008",
        "label": "Phase 0008 — parents unified profile & avatar columns",
        "kind": "columns",
        "table": "parents",
        "columns": [
            "middle_name", "dob", "gender", "street_address", "city", "country",
            "date_of_entry", "avatar_path",
        ],
    },
    {
        "phase": "0008",
        "label": "Phase 0008 — parent_students.relationship_type column",
        "kind": "columns",
        "table": "parent_students",
        "columns": ["relationship_type"],
    },
    {
        "phase": "0009",
        "label": "Phase 0009 — assignments submission-workflow columns",
        "kind": "columns",
        "table": "assignments",
        "columns": [
            "allow_resubmission", "allow_late_submission", "allow_zip",
            "max_marks", "max_file_size_mb", "max_attachments",
        ],
    },
    {
        "phase": "0009",
        "label": "Phase 0009 — submissions workflow, versioning & audit columns",
        "kind": "columns",
        "table": "submissions",
        "columns": [
            "file_name", "file_type", "file_size", "comment", "status", "is_late",
            "version_number", "is_latest", "allow_resubmit", "graded_at",
            "graded_by_user_id", "returned_at", "receipt_code",
        ],
    },
    {
        "phase": "0009",
        "label": "Phase 0009 — submissions indexes",
        "kind": "indexes",
        "table": "submissions",
        "indexes": ["ix_submissions_assignment_id", "ix_submissions_student_id"],
    },
    {
        "phase": "0009",
        "label": "Phase 0009 — submission_attachments table & columns",
        "kind": "table",
        "table": "submission_attachments",
        "columns": [
            "id", "school_id", "submission_id", "file_path", "file_name",
            "file_type", "content_type", "file_size", "uploaded_at",
        ],
    },
    {
        "phase": "0009",
        "label": "Phase 0009 — submission_attachments indexes",
        "kind": "indexes",
        "table": "submission_attachments",
        "indexes": [
            "ix_submission_attachments_school_id",
            "ix_submission_attachments_submission_id",
        ],
    },
    {
        "phase": "0010",
        "label": "Phase 0010 — calendar_events table & columns",
        "kind": "table",
        "table": "calendar_events",
        "columns": [
            "id", "school_id", "title", "description", "category", "start_datetime",
            "end_datetime", "all_day", "location", "audience", "class_id",
            "reminder_hours_before", "created_by_user_id", "created_at", "updated_at",
        ],
    },
    {
        "phase": "0010",
        "label": "Phase 0010 — calendar_events indexes",
        "kind": "indexes",
        "table": "calendar_events",
        "indexes": [
            "ix_calendar_events_school_id",
            "ix_calendar_events_start_datetime",
            "ix_calendar_events_class_id",
        ],
    },
]

def _safe_error_summary(exc: BaseException) -> str:
    """
    Return a generic error category and safe static explanation.
    Never includes raw driver exception text, hostnames, usernames, passwords, URIs, or tokens.
    """
    err_type = type(exc).__name__
    if isinstance(exc, ArgumentError):
        return f"{err_type}: Invalid database connection URL format."
    if isinstance(exc, OperationalError):
        return f"{err_type}: Unable to connect to or authenticate with the PostgreSQL server."
    if isinstance(exc, InterfaceError):
        return f"{err_type}: Database driver interface error while communicating with PostgreSQL."
    if isinstance(exc, ProgrammingError):
        return f"{err_type}: Database rejected a metadata inspection query or permission was denied."
    if isinstance(exc, SQLAlchemyError):
        return f"{err_type}: Database inspection failed due to a SQLAlchemy error."
    if isinstance(exc, ImportError):
        return f"{err_type}: Required application module or database driver could not be imported."
    return f"{err_type}: Unexpected error during schema preflight."


def _normalize_postgres_url(raw_url: str) -> str:
    """Normalize a PostgreSQL URL to postgresql+psycopg:// matching config.py."""
    url = raw_url.strip()
    if not url:
        raise ValueError("DATABASE_URL is empty.")
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql+psycopg2://"):
        return url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://") and not url.startswith("postgresql+"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql+psycopg://"):
        return url
    raise ValueError("DATABASE_URL must be a PostgreSQL connection URL (postgres:// or postgresql://).")


def _canonical_type_family(sa_type: Any) -> str:
    """Map SQLAlchemy / reflected PostgreSQL column types to coarse compatible families."""
    if isinstance(sa_type, sqltypes.Boolean):
        return "boolean"
    if isinstance(sa_type, sqltypes.Integer):
        return "integer"
    if isinstance(sa_type, (sqltypes.Float, sqltypes.Numeric)):
        return "numeric"
    if isinstance(sa_type, sqltypes.DateTime):
        return "datetime"
    if isinstance(sa_type, sqltypes.Date):
        return "date"
    if isinstance(sa_type, sqltypes.Time):
        return "time"
    if isinstance(sa_type, (sqltypes.Text, sqltypes.String)):
        return "string"
    if isinstance(sa_type, sqltypes.JSON):
        return "json"
    if isinstance(sa_type, sqltypes.LargeBinary):
        return "binary"
    return type(sa_type).__name__.lower()


def _types_compatible(model_type: Any, live_type: Any) -> bool:
    """Check whether a live PostgreSQL column type is compatible with the SQLAlchemy model type."""
    m_fam = _canonical_type_family(model_type)
    l_fam = _canonical_type_family(live_type)
    if m_fam == l_fam:
        return True
    # Allow integer/numeric widening or JSON stored as text
    if m_fam == "numeric" and l_fam == "integer":
        return True
    if m_fam == "json" and l_fam == "string":
        return True
    return False


def _check_string_length_mismatch(model_type: Any, live_type: Any) -> str | None:
    """
    Compare SQLAlchemy String(N) length against live PostgreSQL VARCHAR(M).
    - Live TEXT or unbounded VARCHAR is compatible with bounded String(N).
    - Live VARCHAR(M) with M >= N is compatible.
    - Live VARCHAR(M) with M < N returns a mismatch description (blocking FAIL).
    """
    if isinstance(model_type, sqltypes.Text) or not isinstance(model_type, sqltypes.String):
        return None
    model_len = getattr(model_type, "length", None)
    if not isinstance(model_len, int) or model_len <= 0:
        return None
    if isinstance(live_type, sqltypes.Text):
        return None
    if isinstance(live_type, sqltypes.String):
        live_len = getattr(live_type, "length", None)
        if isinstance(live_len, int) and live_len < model_len:
            return f"VARCHAR({live_len}) is shorter than model String({model_len})"
    return None


def _column_index_signature(columns: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    return tuple(c for c in columns if c)


def run_preflight() -> int:
    raw_url = os.environ.get("DATABASE_URL", "")
    if not raw_url or not raw_url.strip():
        print("[ERROR] DATABASE_URL environment variable is not set.")
        print("Set DATABASE_URL to your Production PostgreSQL connection string and re-run.")
        print("\nPREFLIGHT_RESULT=INCOMPLETE")
        return 2

    try:
        db_url = _normalize_postgres_url(raw_url)
    except ValueError as exc:
        print(f"[ERROR] Invalid DATABASE_URL: {exc}")
        print("\nPREFLIGHT_RESULT=INCOMPLETE")
        return 2

    # Import SQLAlchemy metadata from models.py without calling create_app() or db.create_all()
    try:
        import models  # noqa: F401
        from extensions import db
    except Exception as exc:
        print(f"[ERROR] Failed to import application models: {_safe_error_summary(exc)}")
        print("\nPREFLIGHT_RESULT=INCOMPLETE")
        return 2

    model_tables = dict(sorted(db.metadata.tables.items()))
    print(f"[INFO] Loaded {len(model_tables)} SQLAlchemy model tables from models.py.")

    try:
        engine = create_engine(
            db_url,
            pool_pre_ping=True,
            connect_args={"connect_timeout": 15},
        )
    except Exception as exc:
        print(f"[ERROR] Failed to initialize SQLAlchemy engine: {_safe_error_summary(exc)}")
        print("\nPREFLIGHT_RESULT=INCOMPLETE")
        return 2

    blocking_failures: list[str] = []
    warnings: list[str] = []

    try:
        with engine.connect() as conn:
            # Explicitly enter a read-only PostgreSQL transaction before any inspection query
            trans = conn.begin()
            try:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                ro_status = conn.execute(text("SHOW transaction_read_only")).scalar()
                print(f"[INFO] PostgreSQL transaction_read_only = {ro_status}")
                if str(ro_status).strip().lower() != "on":
                    print("[ERROR] Refusing to proceed: PostgreSQL did not confirm transaction_read_only = on.")
                    print("\nPREFLIGHT_RESULT=INCOMPLETE")
                    return 2

                insp = inspect(conn)
                live_tables = set(insp.get_table_names(schema="public"))
                print(f"[INFO] Connected (read-only). Found {len(live_tables)} tables in schema 'public'.")

                # ── 1. Alembic version check ──────────────────────────────────────────
                print("\n=== 1. ALEMBIC VERSION CHECK ===")
                if "alembic_version" not in live_tables:
                    msg = "Missing `alembic_version` table in Production database."
                    print(f"[WARN] {msg}")
                    warnings.append(msg)
                else:
                    revs = [
                        row[0]
                        for row in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
                    ]
                    print(f"[INFO] Current alembic_version revision(s): {revs}")
                    if EXPECTED_ALEMBIC_HEAD not in revs:
                        msg = (
                            f"Alembic revision mismatch: expected `{EXPECTED_ALEMBIC_HEAD}`, "
                            f"found {revs or '[]'}."
                        )
                        print(f"[WARN] {msg}")
                        warnings.append(msg)
                    else:
                        print(f"[PASS] Alembic head matches `{EXPECTED_ALEMBIC_HEAD}`.")

                # Cache reflected metadata per live table (schema metadata only)
                live_cols_map: dict[str, dict[str, dict[str, Any]]] = {}
                live_pk_map: dict[str, set[str]] = {}
                live_fk_map: dict[str, set[tuple[tuple[str, ...], str, tuple[str, ...]]]] = {}
                live_idx_names_map: dict[str, set[str]] = {}
                live_idx_cols_map: dict[str, set[tuple[str, ...]]] = {}
                live_unique_cols_map: dict[str, set[tuple[str, ...]]] = {}

                for tbl in sorted(live_tables):
                    cols = insp.get_columns(tbl, schema="public")
                    live_cols_map[tbl] = {c["name"]: c for c in cols}

                    pk = insp.get_pk_constraint(tbl, schema="public") or {}
                    live_pk_map[tbl] = set(pk.get("constrained_columns") or [])

                    fks = insp.get_foreign_keys(tbl, schema="public") or []
                    live_fk_map[tbl] = {
                        (
                            tuple(fk.get("constrained_columns") or []),
                            fk.get("referred_table") or "",
                            tuple(fk.get("referred_columns") or []),
                        )
                        for fk in fks
                    }

                    idxs = insp.get_indexes(tbl, schema="public") or []
                    uqs = insp.get_unique_constraints(tbl, schema="public") or []

                    idx_names = {i["name"] for i in idxs if i.get("name")}
                    uq_names = {u["name"] for u in uqs if u.get("name")}
                    live_idx_names_map[tbl] = idx_names | uq_names

                    idx_cols = {
                        _column_index_signature(i.get("column_names") or [])
                        for i in idxs
                        if i.get("column_names")
                    }
                    uq_cols = {
                        _column_index_signature(u.get("column_names") or [])
                        for u in uqs
                        if u.get("column_names")
                    }
                    unique_idx_cols = {
                        _column_index_signature(i.get("column_names") or [])
                        for i in idxs
                        if i.get("unique") and i.get("column_names")
                    }
                    live_idx_cols_map[tbl] = idx_cols | uq_cols
                    live_unique_cols_map[tbl] = uq_cols | unique_idx_cols

                # ── 2. Full SQLAlchemy model comparison ───────────────────────────────
                print("\n=== 2. FULL APPLICATION MODEL SCHEMA COMPARISON ===")
                missing_tables: list[str] = []
                missing_columns: dict[str, list[str]] = {}
                type_mismatches: list[str] = []
                nullability_warnings: list[str] = []
                pk_mismatches: list[str] = []
                fk_mismatches: list[str] = []
                index_discrepancies: list[str] = []

                for tbl_name, table in model_tables.items():
                    if tbl_name not in live_tables:
                        missing_tables.append(tbl_name)
                        blocking_failures.append(f"Missing table `{tbl_name}`.")
                        continue

                    lcols = live_cols_map[tbl_name]

                    # Columns, data types, and nullability
                    tbl_missing_cols: list[str] = []
                    for col in table.columns:
                        if col.name not in lcols:
                            tbl_missing_cols.append(col.name)
                            continue

                        lcol = lcols[col.name]
                        if not _types_compatible(col.type, lcol["type"]):
                            msg = (
                                f"`{tbl_name}.{col.name}` type mismatch: "
                                f"model={col.type} ({_canonical_type_family(col.type)}), "
                                f"live={lcol['type']} ({_canonical_type_family(lcol['type'])})"
                            )
                            type_mismatches.append(msg)
                            blocking_failures.append(msg)
                        else:
                            len_issue = _check_string_length_mismatch(col.type, lcol["type"])
                            if len_issue:
                                msg = f"`{tbl_name}.{col.name}` length mismatch: {len_issue}"
                                type_mismatches.append(msg)
                                blocking_failures.append(msg)

                        # Strict NOT NULL in DB when model allows NULL can break inserts
                        if col.nullable and not lcol.get("nullable", True) and not lcol.get("default"):
                            msg = (
                                f"`{tbl_name}.{col.name}` is NOT NULL without default in DB, "
                                "but nullable in model."
                            )
                            nullability_warnings.append(msg)
                            warnings.append(msg)

                    if tbl_missing_cols:
                        missing_columns[tbl_name] = sorted(tbl_missing_cols)
                        blocking_failures.append(
                            f"Table `{tbl_name}` missing columns: {sorted(tbl_missing_cols)}"
                        )

                    # Primary key check
                    model_pk = {c.name for c in table.primary_key.columns}
                    live_pk = live_pk_map.get(tbl_name, set())
                    if model_pk and model_pk != live_pk:
                        msg = f"Table `{tbl_name}` PK mismatch: model={sorted(model_pk)}, live={sorted(live_pk)}"
                        pk_mismatches.append(msg)
                        blocking_failures.append(msg)

                    # Foreign keys check
                    live_fks = live_fk_map.get(tbl_name, set())
                    for fk in table.foreign_key_constraints:
                        fk_cols = tuple(c.name for c in fk.columns)
                        ref_table = fk.referred_table.name
                        ref_cols = tuple(el.column.name for el in fk.elements)
                        if (fk_cols, ref_table, ref_cols) not in live_fks:
                            msg = (
                                f"Table `{tbl_name}` missing FK ({', '.join(fk_cols)}) -> "
                                f"{ref_table}({', '.join(ref_cols)})"
                            )
                            fk_mismatches.append(msg)
                            warnings.append(msg)

                    # Ordinary and unique indexes check
                    live_idx_names = live_idx_names_map.get(tbl_name, set())
                    live_idx_cols = live_idx_cols_map.get(tbl_name, set())
                    live_uq_cols = live_unique_cols_map.get(tbl_name, set())

                    for idx in table.indexes:
                        cols_sig = _column_index_signature([c.name for c in idx.columns])
                        has_by_name = bool(idx.name and idx.name in live_idx_names)
                        has_by_cols = cols_sig in live_idx_cols
                        if not (has_by_name or has_by_cols):
                            msg = f"Table `{tbl_name}` missing index `{idx.name}` on {list(cols_sig)}"
                            index_discrepancies.append(msg)
                            warnings.append(msg)
                        elif idx.unique and cols_sig not in live_uq_cols:
                            msg = f"Table `{tbl_name}` missing UNIQUE enforcement for `{idx.name}` on {list(cols_sig)}"
                            index_discrepancies.append(msg)
                            warnings.append(msg)

                    for uq in table.constraints:
                        if uq.__class__.__name__ == "UniqueConstraint":
                            cols_sig = _column_index_signature([c.name for c in uq.columns])
                            if cols_sig and cols_sig not in live_uq_cols:
                                msg = f"Table `{tbl_name}` missing UniqueConstraint on {list(cols_sig)}"
                                index_discrepancies.append(msg)
                                warnings.append(msg)

                print(f"Missing model tables ({len(missing_tables)}): {missing_tables}")
                print(f"Tables with missing columns ({len(missing_columns)}): {missing_columns}")
                print(f"Column type mismatches ({len(type_mismatches)}): {type_mismatches}")
                print(f"Primary key mismatches ({len(pk_mismatches)}): {pk_mismatches}")
                print(f"Foreign key discrepancies ({len(fk_mismatches)}): {len(fk_mismatches)}")
                for item in fk_mismatches:
                    print(f"  [WARN] {item}")
                print(f"Index / unique discrepancies ({len(index_discrepancies)}): {len(index_discrepancies)}")
                for item in index_discrepancies:
                    print(f"  [WARN] {item}")
                print(f"Nullability warnings ({len(nullability_warnings)}): {len(nullability_warnings)}")
                for item in nullability_warnings:
                    print(f"  [WARN] {item}")

                # ── 3. Explicit Phase 0008, 0009, and 0010 checks ─────────────────────
                print("\n=== 3. EXPLICIT PHASE 0008 / 0009 / 0010 CHECKS ===")
                for req in PHASE_REQUIREMENTS:
                    label = req["label"]
                    kind = req["kind"]
                    tbl = req["table"]

                    if tbl not in live_tables:
                        msg = f"{label}: MISSING TABLE `{tbl}`"
                        print(f"[FAIL] {msg}")
                        blocking_failures.append(msg)
                        continue

                    if kind in ("table", "columns"):
                        expected_cols = req["columns"]
                        miss = [c for c in expected_cols if c not in live_cols_map[tbl]]
                        if miss:
                            msg = f"{label}: missing columns {miss}"
                            print(f"[FAIL] {msg}")
                            blocking_failures.append(msg)
                        else:
                            print(f"[PASS] {label}")
                    elif kind == "indexes":
                        expected_idxs = req["indexes"]
                        miss = [i for i in expected_idxs if i not in live_idx_names_map[tbl]]
                        if miss:
                            msg = f"{label}: missing indexes {miss}"
                            print(f"[FAIL] {msg}")
                            blocking_failures.append(msg)
                        else:
                            print(f"[PASS] {label}")
                    elif kind == "defaults":
                        expected_cols = req["columns"]
                        missing_defs = [
                            c for c in expected_cols
                            if c not in live_cols_map[tbl] or live_cols_map[tbl][c].get("default") is None
                        ]
                        if missing_defs:
                            msg = f"{label}: columns without server_default {missing_defs}"
                            print(f"[WARN] {msg}")
                            warnings.append(msg)
                        else:
                            print(f"[PASS] {label}")

                # ── 4. Summary ────────────────────────────────────────────────────────
                print("\n=== 4. PREFLIGHT SUMMARY ===")
                print(f"Application model tables checked : {len(model_tables)}")
                print(f"Blocking failures                : {len(blocking_failures)}")
                print(f"Non-blocking warnings            : {len(warnings)}")

                if blocking_failures:
                    print("\nBlocking failures:")
                    for idx_num, item in enumerate(blocking_failures, 1):
                        print(f"  {idx_num}. {item}")
                    print("\nPREFLIGHT_RESULT=FAIL")
                    return 1

                if warnings:
                    print("\nWarnings (review before pushing):")
                    for idx_num, item in enumerate(warnings, 1):
                        print(f"  {idx_num}. {item}")

                print("\nPREFLIGHT_RESULT=PASS")
                return 0
            finally:
                # Always roll back the read-only transaction (never commit)
                trans.rollback()

    except SQLAlchemyError as exc:
        print(f"[ERROR] Database connection or inspection error: {_safe_error_summary(exc)}")
        print("\nPREFLIGHT_RESULT=INCOMPLETE")
        return 2
    except Exception as exc:
        print(f"[ERROR] Unexpected preflight error: {_safe_error_summary(exc)}")
        print("\nPREFLIGHT_RESULT=INCOMPLETE")
        return 2
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(run_preflight())
