"""
migrations_helper.py — Safe, non-destructive schema evolution helper.
Ensures existing databases (SQLite or PostgreSQL) gain the Lipila and multi-tenant
reconciliation columns without dropping tables or losing historical records.
"""
import logging
from sqlalchemy import inspect, text

logger = logging.getLogger(__name__)


REQUIRED_COLUMNS = {
    "schools": [
        ("lipila_customer_ref", "VARCHAR(100)"),
        ("lipila_subscription_ref", "VARCHAR(100)"),
        ("last_activity_at", "TIMESTAMP"),
        ("suspended_at", "TIMESTAMP"),
        ("suspension_reason", "TEXT"),
        ("currency", "VARCHAR(10) DEFAULT 'ZMW'"),
        ("grading_scale", "VARCHAR(20) DEFAULT 'ECZ_CBC'"),
        ("boarding_enabled", "BOOLEAN DEFAULT FALSE"),
    ],
    "users": [
        ("last_login_at", "TIMESTAMP"),
        ("must_change_password", "BOOLEAN DEFAULT FALSE"),
        ("first_name", "VARCHAR(50)"),
        ("middle_name", "VARCHAR(50)"),
        ("last_name", "VARCHAR(50)"),
        ("phone", "VARCHAR(30)"),
        ("dob", "DATE"),
        ("gender", "VARCHAR(20)"),
        ("street_address", "VARCHAR(255)"),
        ("city", "VARCHAR(100)"),
        ("country", "VARCHAR(100)"),
        ("date_of_entry", "DATE"),
        ("avatar_path", "VARCHAR(300)"),
    ],
    "subscriptions": [
        ("lipila_reference_id", "VARCHAR(100)"),
        ("lipila_transaction_id", "VARCHAR(100)"),
        ("payment_method", "VARCHAR(30) DEFAULT 'mobile_money'"),
        ("account_number", "VARCHAR(50)"),
        ("is_sandbox_simulated", "BOOLEAN DEFAULT FALSE"),
        ("reconciled_at", "TIMESTAMP"),
        ("updated_at", "TIMESTAMP"),
    ],
    "payments": [
        ("currency", "VARCHAR(10) DEFAULT 'ZMW'"),
        ("lipila_reference_id", "VARCHAR(100)"),
        ("lipila_transaction_id", "VARCHAR(100)"),
        ("payment_method", "VARCHAR(30) DEFAULT 'manual'"),
        ("account_number", "VARCHAR(50)"),
        ("narration", "VARCHAR(255)"),
        ("status", "VARCHAR(30) DEFAULT 'completed'"),
        ("is_sandbox_simulated", "BOOLEAN DEFAULT FALSE"),
        ("reconciled_at", "TIMESTAMP"),
        ("updated_at", "TIMESTAMP"),
    ],
    "teachers": [
        ("is_active", "BOOLEAN DEFAULT TRUE"),
        ("email", "VARCHAR(150)"),
        ("middle_name", "VARCHAR(50)"),
        ("dob", "DATE"),
        ("gender", "VARCHAR(20)"),
        ("street_address", "VARCHAR(255)"),
        ("city", "VARCHAR(100)"),
        ("country", "VARCHAR(100)"),
        ("date_of_entry", "DATE"),
        ("avatar_path", "VARCHAR(300)"),
    ],
    "students": [
        ("status", "VARCHAR(30) DEFAULT 'active'"),
        ("phone", "VARCHAR(30)"),
        ("middle_name", "VARCHAR(50)"),
        ("street_address", "VARCHAR(255)"),
        ("city", "VARCHAR(100)"),
        ("country", "VARCHAR(100)"),
        ("date_of_entry", "DATE"),
        ("avatar_path", "VARCHAR(300)"),
    ],
    "parents": [
        ("middle_name", "VARCHAR(50)"),
        ("dob", "DATE"),
        ("gender", "VARCHAR(20)"),
        ("street_address", "VARCHAR(255)"),
        ("city", "VARCHAR(100)"),
        ("country", "VARCHAR(100)"),
        ("date_of_entry", "DATE"),
        ("avatar_path", "VARCHAR(300)"),
    ],
    "parent_students": [
        ("relationship_type", "VARCHAR(50)"),
    ],
    "classes": [
        ("is_active", "BOOLEAN DEFAULT TRUE"),
        ("grade_level", "VARCHAR(50)"),
        ("academic_year", "VARCHAR(50)"),
        ("class_teacher_id", "INTEGER"),
        ("grading_scale", "VARCHAR(20)"),
    ],
    "subjects": [
        ("is_active", "BOOLEAN DEFAULT TRUE"),
        ("description", "TEXT"),
    ],
    "exams": [
        ("class_id", "INTEGER"),
        ("subject_id", "INTEGER"),
        ("start_time", "VARCHAR(10)"),
        ("end_time", "VARCHAR(10)"),
        ("venue", "VARCHAR(100)"),
        ("exam_type", "VARCHAR(50) DEFAULT 'Main'"),
        ("status", "VARCHAR(30) DEFAULT 'scheduled'"),
        ("start_date", "DATE"),
        ("end_date", "DATE"),
        ("grading_scale", "VARCHAR(20)"),
    ],
    "timetables": [
        ("room", "VARCHAR(50)"),
        ("term_id", "INTEGER"),
        ("is_active", "BOOLEAN DEFAULT TRUE"),
    ],
    "attendance": [
        ("recorded_by_id", "INTEGER"),
        ("updated_at", "TIMESTAMP"),
        ("remarks", "VARCHAR(255)"),
    ],
    "results": [
        ("status", "VARCHAR(20) DEFAULT 'draft'"),
        ("remarks", "VARCHAR(255)"),
        ("created_at", "TIMESTAMP"),
        ("updated_at", "TIMESTAMP"),
    ],
    "fee_structures": [
        ("name", "VARCHAR(100)"),
        ("category", "VARCHAR(50) DEFAULT 'Tuition'"),
        ("description", "TEXT"),
        ("due_date", "DATE"),
        ("is_active", "BOOLEAN DEFAULT TRUE"),
    ],
    "assignments": [
        ("assignment_date", "DATE"),
        ("attachment_path", "VARCHAR(300)"),
        ("attachment_name", "VARCHAR(255)"),
        ("attachment_type", "VARCHAR(100)"),
        ("allow_resubmission", "BOOLEAN DEFAULT TRUE"),
        ("allow_late_submission", "BOOLEAN DEFAULT TRUE"),
        ("allow_zip", "BOOLEAN DEFAULT FALSE"),
        ("max_marks", "FLOAT DEFAULT 100.0"),
        ("max_file_size_mb", "INTEGER DEFAULT 15"),
        ("max_attachments", "INTEGER DEFAULT 5"),
    ],
    "submissions": [
        ("file_name", "VARCHAR(255)"),
        ("file_type", "VARCHAR(50)"),
        ("file_size", "INTEGER"),
        ("comment", "TEXT"),
        ("status", "VARCHAR(30) DEFAULT 'submitted'"),
        ("is_late", "BOOLEAN DEFAULT FALSE"),
        ("version_number", "INTEGER DEFAULT 1"),
        ("is_latest", "BOOLEAN DEFAULT TRUE"),
        ("allow_resubmit", "BOOLEAN DEFAULT FALSE"),
        ("graded_at", "TIMESTAMP"),
        ("graded_by_user_id", "INTEGER"),
        ("returned_at", "TIMESTAMP"),
        ("receipt_code", "VARCHAR(64)"),
    ],
    "materials": [
        ("term_id", "INTEGER"),
        ("is_archived", "BOOLEAN DEFAULT FALSE"),
        ("file_size", "INTEGER"),
    ],
    "sms_settings": [
        ("provider", "VARCHAR(50) DEFAULT 'easysendsms'"),
    ],
    "sms_messages": [
        ("provider", "VARCHAR(50) DEFAULT 'easysendsms'"),
    ],
}


def ensure_schema_columns(db):
    """Add missing tables/columns to existing databases safely without destructive operations."""
    try:
        from models import (
            AttendanceSession,
            BoardingAllocation,
            BoardingBed,
            BoardingHouse,
            BoardingRoom,
            CalendarEvent,
            ClassroomNote,
            LibraryAccessionSequence,
            LibraryBook,
            LibraryBookCopy,
            LibraryCategory,
            LibraryShelf,
            LibraryStaffPermission,
            LibraryStocktake,
            LibraryStocktakeScan,
            ReportCardRemark,
            StaffAttendanceAuditLog,
            StaffAttendanceRecord,
            StaffMember,
            StaffRollCallSession,
            SubmissionAttachment,
        )
        db.Model.metadata.create_all(
            db.engine,
            tables=[
                AttendanceSession.__table__,
                ClassroomNote.__table__,
                SubmissionAttachment.__table__,
                CalendarEvent.__table__,
                ReportCardRemark.__table__,
                LibraryStaffPermission.__table__,
                LibraryAccessionSequence.__table__,
                LibraryCategory.__table__,
                LibraryShelf.__table__,
                LibraryBook.__table__,
                LibraryBookCopy.__table__,
                LibraryStocktake.__table__,
                LibraryStocktakeScan.__table__,
                BoardingHouse.__table__,
                BoardingRoom.__table__,
                BoardingBed.__table__,
                BoardingAllocation.__table__,
                StaffMember.__table__,
                StaffRollCallSession.__table__,
                StaffAttendanceRecord.__table__,
                StaffAttendanceAuditLog.__table__,
            ],
            checkfirst=True,
        )
    except Exception as exc:
        logger.warning("Could not ensure new Phase 3/9/10 tables: %s", exc)

    try:
        inspector = inspect(db.engine)
        existing_tables = set(inspector.get_table_names())
    except Exception as exc:
        logger.error("Could not inspect database tables during schema verification: %s", exc)
        return

    for table_name, columns in REQUIRED_COLUMNS.items():
        if table_name not in existing_tables:
            continue

        try:
            existing_cols = {col["name"] for col in inspector.get_columns(table_name)}
        except Exception as exc:
            logger.warning("Could not inspect columns for table %s: %s", table_name, exc)
            continue

        for col_name, col_type in columns:
            if col_name not in existing_cols:
                stmt = f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}"
                try:
                    db.session.execute(text(stmt))
                    db.session.commit()
                    logger.info("Added missing column %s.%s", table_name, col_name)
                    existing_cols.add(col_name)
                except Exception as exc:
                    db.session.rollback()
                    logger.warning("Could not add column %s.%s: %s", table_name, col_name, exc)

    # Safe backfill for multi-day exams from existing single-date records
    if "exams" in existing_tables:
        try:
            db.session.execute(text("UPDATE exams SET start_date = date, end_date = date WHERE start_date IS NULL AND date IS NOT NULL"))
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.debug("Could not backfill exam start/end dates: %s", exc)

    # Safe backfill for school currency
    if "schools" in existing_tables:
        try:
            db.session.execute(text("UPDATE schools SET currency = 'ZMW' WHERE currency IS NULL"))
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.debug("Could not backfill school currency: %s", exc)

    # Safe backfill for historical results (preserve legacy results as published)
    if "results" in existing_tables:
        try:
            db.session.execute(text("UPDATE results SET status = 'published' WHERE status IS NULL"))
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.debug("Could not backfill result status: %s", exc)

    # Non-destructive partial unique index on active fee categories (local/dev parity with migration 0012)
    if "fee_structures" in existing_tables:
        try:
            dialect = db.engine.dialect.name
            if dialect == "postgresql":
                norm_expr = "lower(coalesce(nullif(regexp_replace(btrim(coalesce(category, '')), '\\s+', ' ', 'g'), ''), 'tuition'))"
                active_pred = "(is_active IS TRUE OR is_active IS NULL) AND class_id IS NOT NULL AND term_id IS NOT NULL"
            else:
                norm_expr = "lower(coalesce(nullif(trim(coalesce(category, '')), ''), 'tuition'))"
                active_pred = "(is_active = 1 OR is_active IS NULL) AND class_id IS NOT NULL AND term_id IS NOT NULL"
            db.session.execute(
                text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS uq_fee_structures_active_category "
                    f"ON fee_structures (school_id, class_id, term_id, ({norm_expr})) "
                    f"WHERE {active_pred}"
                )
            )
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.debug("Could not ensure uq_fee_structures_active_category index: %s", exc)

    # NOTE: Do NOT modify or overwrite alembic_version during application startup.
    # Alembic revision state is managed exclusively by `flask db upgrade`.
