"""Phase 0013: Physical Library Inventory tables, constraints, and indexes.

Revision ID: 0013_phase0013_library
Revises: 0012_phase0012_1_hardening
Create Date: 2026-12-21 22:15:00.000000

Purely additive migration introducing eight school-scoped physical library tables:
  1. `library_staff_permissions` — Librarian role delegation for existing staff accounts
  2. `library_accession_sequences` — Concurrency-safe per-school accession number sequence
  3. `library_categories` — School-scoped editable book categories
  4. `library_shelves` — Library sections, rooms, racks, and shelf locations
  5. `library_books` — Book catalogue titles (separate from physical copies)
  6. `library_book_copies` — Individual physical copies & permanent accession register
  7. `library_stocktakes` — Physical stocktake sessions
  8. `library_stocktake_scans` — Individual barcode scans recorded during stocktakes

No existing tables, user accounts, passwords, roles, or payment records are modified.
"""
from alembic import op
import sqlalchemy as sa


revision = "0013_phase0013_library"
down_revision = "0012_phase0012_1_hardening"
branch_labels = None
depends_on = None


def _has_table(bind, table_name: str) -> bool:
    return sa.inspect(bind).has_table(table_name)


def upgrade():
    bind = op.get_bind()

    if not _has_table(bind, "library_staff_permissions"):
        op.create_table(
            "library_staff_permissions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("teacher_id", sa.Integer(), sa.ForeignKey("teachers.id"), nullable=True),
            sa.Column("role_label", sa.String(length=50), nullable=False, server_default=sa.text("'librarian'")),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("granted_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("granted_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.UniqueConstraint("school_id", "user_id", name="uq_library_staff_permissions_school_user"),
        )
        op.create_index("ix_library_staff_permissions_school_id", "library_staff_permissions", ["school_id"])
        op.create_index("ix_library_staff_permissions_user_id", "library_staff_permissions", ["user_id"])
        op.create_index("ix_library_staff_permissions_teacher_id", "library_staff_permissions", ["teacher_id"])

    if not _has_table(bind, "library_accession_sequences"):
        op.create_table(
            "library_accession_sequences",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("prefix", sa.String(length=20), nullable=False, server_default=sa.text("'LIB'")),
            sa.Column("next_number", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("pad_width", sa.Integer(), nullable=False, server_default=sa.text("6")),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", name="uq_library_accession_sequences_school_id"),
        )
        op.create_index("ix_library_accession_sequences_school_id", "library_accession_sequences", ["school_id"], unique=True)

    if not _has_table(bind, "library_categories"):
        op.create_table(
            "library_categories",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("code", sa.String(length=30), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "name", name="uq_library_categories_school_name"),
        )
        op.create_index("ix_library_categories_school_id", "library_categories", ["school_id"])

    if not _has_table(bind, "library_shelves"):
        op.create_table(
            "library_shelves",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("library_name", sa.String(length=100), nullable=False, server_default=sa.text("'Main Library'")),
            sa.Column("section", sa.String(length=100), nullable=True),
            sa.Column("room", sa.String(length=100), nullable=True),
            sa.Column("rack", sa.String(length=50), nullable=True),
            sa.Column("shelf_code", sa.String(length=50), nullable=False),
            sa.Column("display_label", sa.String(length=255), nullable=False),
            sa.Column("capacity", sa.Integer(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "display_label", name="uq_library_shelves_school_label"),
        )
        op.create_index("ix_library_shelves_school_id", "library_shelves", ["school_id"])

    if not _has_table(bind, "library_books"):
        op.create_table(
            "library_books",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("subtitle", sa.String(length=255), nullable=True),
            sa.Column("isbn_10", sa.String(length=20), nullable=True),
            sa.Column("isbn_13", sa.String(length=20), nullable=True),
            sa.Column("authors_json", sa.Text(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("authors_text", sa.String(length=500), nullable=False, server_default=sa.text("''")),
            sa.Column("publisher", sa.String(length=150), nullable=True),
            sa.Column("publication_year", sa.Integer(), nullable=True),
            sa.Column("edition", sa.String(length=60), nullable=True),
            sa.Column("language", sa.String(length=60), nullable=True, server_default=sa.text("'English'")),
            sa.Column("category_id", sa.Integer(), sa.ForeignKey("library_categories.id"), nullable=True),
            sa.Column("subject_name", sa.String(length=120), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("cover_image_path", sa.String(length=500), nullable=True),
            sa.Column("classification_number", sa.String(length=80), nullable=True),
            sa.Column("is_archived", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_library_books_school_id", "library_books", ["school_id"])
        op.create_index("ix_library_books_title", "library_books", ["title"])
        op.create_index("ix_library_books_isbn_10", "library_books", ["isbn_10"])
        op.create_index("ix_library_books_isbn_13", "library_books", ["isbn_13"])
        op.create_index("ix_library_books_authors_text", "library_books", ["authors_text"])
        op.create_index("ix_library_books_category_id", "library_books", ["category_id"])

    if not _has_table(bind, "library_book_copies"):
        op.create_table(
            "library_book_copies",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("book_id", sa.Integer(), sa.ForeignKey("library_books.id"), nullable=False),
            sa.Column("accession_number", sa.String(length=64), nullable=False),
            sa.Column("barcode", sa.String(length=80), nullable=False),
            sa.Column("qr_code_id", sa.String(length=100), nullable=True),
            sa.Column("acquisition_date", sa.Date(), nullable=True),
            sa.Column("acquisition_type", sa.String(length=30), nullable=False, server_default=sa.text("'purchased'")),
            sa.Column("supplier_or_donor", sa.String(length=150), nullable=True),
            sa.Column("purchase_price", sa.Numeric(precision=12, scale=2), nullable=True),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default=sa.text("'ZMW'")),
            sa.Column("condition", sa.String(length=30), nullable=False, server_default=sa.text("'good'")),
            sa.Column("shelf_id", sa.Integer(), sa.ForeignKey("library_shelves.id"), nullable=True),
            sa.Column("status", sa.String(length=30), nullable=False, server_default=sa.text("'available'")),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("is_archived", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("registered_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("registered_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "accession_number", name="uq_library_copies_school_accession"),
            sa.UniqueConstraint("school_id", "barcode", name="uq_library_copies_school_barcode"),
        )
        op.create_index("ix_library_book_copies_school_id", "library_book_copies", ["school_id"])
        op.create_index("ix_library_book_copies_book_id", "library_book_copies", ["book_id"])
        op.create_index("ix_library_book_copies_shelf_id", "library_book_copies", ["shelf_id"])
        op.create_index("ix_library_copies_school_status", "library_book_copies", ["school_id", "status"])

    if not _has_table(bind, "library_stocktakes"):
        op.create_table(
            "library_stocktakes",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("reference_code", sa.String(length=64), nullable=False),
            sa.Column("title", sa.String(length=150), nullable=False),
            sa.Column("scope_type", sa.String(length=30), nullable=False, server_default=sa.text("'all'")),
            sa.Column("scope_value", sa.String(length=150), nullable=True),
            sa.Column("scope_label", sa.String(length=255), nullable=False, server_default=sa.text("'Entire Library Inventory'")),
            sa.Column("status", sa.String(length=30), nullable=False, server_default=sa.text("'in_progress'")),
            sa.Column("started_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("completed_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.Column("expected_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("scanned_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("missing_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("unexpected_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("damaged_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("school_id", "reference_code", name="uq_library_stocktakes_school_ref"),
        )
        op.create_index("ix_library_stocktakes_school_id", "library_stocktakes", ["school_id"])
        op.create_index("ix_library_stocktakes_school_status", "library_stocktakes", ["school_id", "status"])

    if not _has_table(bind, "library_stocktake_scans"):
        op.create_table(
            "library_stocktake_scans",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("school_id", sa.Integer(), sa.ForeignKey("schools.id"), nullable=False),
            sa.Column("stocktake_id", sa.Integer(), sa.ForeignKey("library_stocktakes.id"), nullable=False),
            sa.Column("copy_id", sa.Integer(), sa.ForeignKey("library_book_copies.id"), nullable=True),
            sa.Column("scanned_code", sa.String(length=120), nullable=False),
            sa.Column("scan_result", sa.String(length=30), nullable=False),
            sa.Column("observed_condition", sa.String(length=30), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("scanned_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("scanned_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("stocktake_id", "copy_id", name="uq_library_stocktake_scans_session_copy"),
        )
        op.create_index("ix_library_stocktake_scans_school_id", "library_stocktake_scans", ["school_id"])
        op.create_index("ix_library_stocktake_scans_stocktake_id", "library_stocktake_scans", ["stocktake_id"])
        op.create_index("ix_library_stocktake_scans_copy_id", "library_stocktake_scans", ["copy_id"])
        op.create_index("ix_library_stocktake_scans_session_copy", "library_stocktake_scans", ["stocktake_id", "copy_id"])


def downgrade():
    bind = op.get_bind()
    for tbl in (
        "library_stocktake_scans",
        "library_stocktakes",
        "library_book_copies",
        "library_books",
        "library_shelves",
        "library_categories",
        "library_accession_sequences",
        "library_staff_permissions",
    ):
        if _has_table(bind, tbl):
            op.drop_table(tbl)
