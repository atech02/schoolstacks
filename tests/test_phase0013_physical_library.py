"""
Phase 0013 — Physical Library Inventory Automated Regression Suite.
Covers:
  1. Authentication, Librarian delegation & revocation, non-admin isolation, cross-school denial.
  2. Book catalogue (multi-author, ISBN-10/13 validation, cross-school ISBN reuse, search, archive).
  3. Categories & hierarchical shelves.
  4. Physical copies, concurrency-safe accession sequence, non-recycling after withdrawal, no borrowed status.
  5. CSV & XLSX inventory imports (template, validation, duplicate resolution, partial failure).
  6. Physical stocktaking (overlapping scope lock, scanning, duplicates, unknown/unexpected/damaged/missing,
     non-destructive completion, explicit reconciliation, CSV report).
  7. All 11 physical library reports & Alembic migration 0013 upgrade/downgrade verification.
"""
from __future__ import annotations

import concurrent.futures
import datetime
import importlib.util
import io
import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from werkzeug.security import generate_password_hash

from app import create_app
from extensions import db
from models import (
    ActivityLog,
    LibraryBook,
    LibraryBookCopy,
    LibraryStocktake,
    Parent,
    School,
    SchoolClass,
    Student,
    Teacher,
    User,
)


def _build_minimal_xlsx(rows: list[list[str]]) -> bytes:
    """Create a valid minimal OOXML .xlsx workbook in memory (no openpyxl dependency)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Inventory" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        xml_rows = []
        for r_idx, row in enumerate(rows, start=1):
            cells = []
            for c_idx, val in enumerate(row):
                col = chr(ord("A") + c_idx)
                esc = str(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                cells.append(f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{esc}</t></is></c>')
            xml_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(xml_rows)}</sheetData></worksheet>',
        )
    return buf.getvalue()


@pytest.fixture
def lib_env(tmp_path):
    db_path = tmp_path / "phase0013_library.db"
    app = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
            "AVATAR_UPLOAD": str(tmp_path / "avatars"),
            "UPLOAD_FOLDER": str(tmp_path / "uploads"),
            "ASSIGNMENT_UPLOAD": str(tmp_path / "assignments"),
            "SUBMISSION_UPLOAD": str(tmp_path / "submissions"),
            "ANNOUNCEMENT_UPLOAD": str(tmp_path / "announcements"),
        }
    )

    with app.app_context():
        active_until = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(days=30)
        sch_a = School(
            name="Lusaka Boys Secondary",
            subdomain="lusaka-lib",
            email="admin@lbs.edu.zm",
            currency="ZMW",
            plan="growth",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        sch_b = School(
            name="Ndola Girls High",
            subdomain="ndola-lib",
            email="admin@ngh.edu.zm",
            currency="ZMW",
            plan="starter",
            subscription_ends_at=active_until,
            is_active=True,
            is_email_verified=True,
        )
        db.session.add_all([sch_a, sch_b])
        db.session.flush()

        cls_a = SchoolClass(school_id=sch_a.id, name="Grade 10A", academic_year="2026")
        db.session.add(cls_a)
        db.session.flush()

        pw = generate_password_hash("Pass1234!")
        adm_a = User(school_id=sch_a.id, username="lib_admin_a", email="a@lbs.zm", password_hash=pw, role="admin", is_verified=True)
        adm_b = User(school_id=sch_b.id, username="lib_admin_b", email="b@ngh.zm", password_hash=pw, role="admin", is_verified=True)
        tch_lib_u = User(school_id=sch_a.id, username="STF-LIB-01", email="lib@lbs.zm", password_hash=pw, role="teacher", is_verified=True)
        tch_plain_u = User(school_id=sch_a.id, username="STF-PLN-02", email="pln@lbs.zm", password_hash=pw, role="teacher", is_verified=True)
        stu_u = User(school_id=sch_a.id, username="LBS-001", email="stu@lbs.zm", password_hash=pw, role="student", is_verified=True)
        par_u = User(school_id=sch_a.id, username="lib_parent_a", email="par@lbs.zm", password_hash=pw, role="parent", is_verified=True)
        db.session.add_all([adm_a, adm_b, tch_lib_u, tch_plain_u, stu_u, par_u])
        db.session.flush()

        tch_lib = Teacher(school_id=sch_a.id, user_id=tch_lib_u.id, staff_no="STF-LIB-01", first_name="Chipo", last_name="Banda", phone="0977111001")
        tch_plain = Teacher(school_id=sch_a.id, user_id=tch_plain_u.id, staff_no="STF-PLN-02", first_name="Kelvin", last_name="Phiri", phone="0977111002")
        par_a = Parent(school_id=sch_a.id, user_id=par_u.id, first_name="Grace", last_name="Mbewe", phone="0977111003")
        stu_a = Student(school_id=sch_a.id, user_id=stu_u.id, admission_no="LBS-001", first_name="Mwansa", last_name="Mbewe", class_id=cls_a.id, status="active")
        db.session.add_all([tch_lib, tch_plain, par_a, stu_a])
        db.session.commit()

        ids = {
            "school_a_id": sch_a.id,
            "school_b_id": sch_b.id,
            "tch_lib_id": tch_lib.id,
            "tch_lib_user_id": tch_lib_u.id,
            "tch_plain_user_id": tch_plain_u.id,
        }

    return app, app.test_client(), ids


def _login(client, username: str):
    r = client.post("/api/auth/login", json={"username": username, "password": "Pass1234!"})
    assert r.status_code == 200, r.get_json()


def _logout(client):
    client.post("/api/auth/logout")


# ══════════════════════════════════════════════════════════════════════════════
#  1. AUTHENTICATION, LIBRARIAN DELEGATION & CROSS-SCHOOL ISOLATION
# ══════════════════════════════════════════════════════════════════════════════

def test_01_permissions_librarian_delegation_revocation_and_non_admin_isolation(lib_env):
    _, client, ids = lib_env

    # Unauthorized roles (plain teacher, student, parent) denied 403
    for uname in ("STF-PLN-02", "LBS-001", "lib_parent_a"):
        _login(client, uname)
        assert client.get("/api/library/dashboard").status_code == 403
        assert client.post("/api/library/books", json={"title": "Denied"}).status_code == 403
        assert client.get("/api/library/librarians").status_code == 403
        _logout(client)

    # Admin A appoints STF-LIB-01 as Librarian
    _login(client, "lib_admin_a")
    app_res = client.post("/api/library/librarians", json={"teacher_id": ids["tch_lib_id"]})
    assert app_res.status_code == 201
    _logout(client)

    # Appointed Librarian logs in with existing teacher account:
    # has library access + is_librarian=True, but CANNOT access Admin-only endpoints!
    _login(client, "STF-LIB-01")
    boot = client.get("/api/bootstrap").get_json()
    assert boot["user"]["role"] == "teacher"
    assert boot["user"]["is_librarian"] is True
    assert boot["user"]["has_library_access"] is True
    assert client.get("/api/library/dashboard").status_code == 200
    assert client.get("/api/admin/overview").status_code == 403
    assert client.get("/api/library/librarians").status_code == 403

    # Librarian catalogues a book
    b_res = client.post("/api/library/books", json={"title": "Zambian History Volume 1", "authors": ["Bizeck Phiri"]})
    assert b_res.status_code == 201
    book_id = b_res.get_json()["book"]["id"]
    _logout(client)

    # Cross-school Admin B CANNOT view, edit, or archive School A's book
    _login(client, "lib_admin_b")
    assert client.get(f"/api/library/books/{book_id}").status_code == 404
    assert client.put(f"/api/library/books/{book_id}", json={"title": "Hacked"}).status_code == 404
    assert client.delete(f"/api/library/books/{book_id}").status_code == 404
    assert client.post("/api/library/copies", json={"book_id": book_id, "quantity": 1}).status_code == 404
    _logout(client)

    # Admin A revokes Librarian access -> STF-LIB-01 immediately loses library access, but account & book remain intact!
    _login(client, "lib_admin_a")
    rev = client.delete(f"/api/library/librarians/{ids['tch_lib_user_id']}")
    assert rev.status_code == 200
    assert client.get(f"/api/library/books/{book_id}").status_code == 200
    _logout(client)

    _login(client, "STF-LIB-01")
    assert client.get("/api/library/dashboard").status_code == 403
    assert client.get("/api/teacher/overview").status_code == 200  # Staff account still active!
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  2. CATALOGUE, CATEGORIES, SHELVES & MULTI-AUTHOR / ISBN VALIDATION
# ══════════════════════════════════════════════════════════════════════════════

def test_02_catalogue_categories_shelves_isbn_and_multi_author(lib_env):
    _, client, _ = lib_env
    _login(client, "lib_admin_a")

    # Seed 16 default categories & create custom category + hierarchical shelf
    seed = client.post("/api/library/categories/seed-defaults")
    assert seed.status_code == 201
    assert seed.get_json()["created_count"] == 16

    cats = client.get("/api/library/categories").get_json()["categories"]
    math_cat = next(c for c in cats if c["name"] == "Mathematics")

    sh_res = client.post(
        "/api/library/shelves",
        json={"library_name": "Main Library", "section": "Section A", "shelf_code": "Shelf 03"},
    )
    assert sh_res.status_code == 201
    shelf = sh_res.get_json()["shelf"]
    assert shelf["display_label"] == "Main Library > Section A > Shelf 03"

    # Invalid ISBN checksum rejected
    bad_isbn = client.post("/api/library/books", json={"title": "Bad ISBN Book", "isbn_13": "9780582089639"})
    assert bad_isbn.status_code == 400
    assert bad_isbn.get_json()["code"] == "INVALID_ISBN"

    # Valid ISBN-13 + multiple authors
    ok_book = client.post(
        "/api/library/books",
        json={
            "title": "New General Mathematics",
            "authors": ["M.F. Macrae", "A.O. Kalejaiye", "Z.I. Chima"],
            "isbn_13": "978-0-582-08963-1",
            "publisher": "Longman",
            "publication_year": 2022,
            "category_id": math_cat["id"],
            "subject_name": "Mathematics",
            "classification_number": "510 MAC",
        },
    )
    assert ok_book.status_code == 201
    book = ok_book.get_json()["book"]
    assert len(book["authors"]) == 3
    assert book["isbn_13"] == "9780582089631"

    # Search by title, author, ISBN
    assert len(client.get("/api/library/books?q=Kalejaiye").get_json()["books"]) == 1
    assert len(client.get("/api/library/books?q=9780582089631").get_json()["books"]) == 1

    # Edit & archive book
    assert client.put(f"/api/library/books/{book['id']}", json={"edition": "4th Revised"}).status_code == 200
    assert client.delete(f"/api/library/books/{book['id']}").status_code == 200
    assert len(client.get("/api/library/books").get_json()["books"]) == 0
    assert len(client.get("/api/library/books?include_archived=1").get_json()["books"]) == 1
    _logout(client)

    # Same ISBN-13 is allowed in School B (NOT globally unique across schools!)
    _login(client, "lib_admin_b")
    b_other = client.post(
        "/api/library/books",
        json={"title": "New General Mathematics", "isbn_13": "9780582089631"},
    )
    assert b_other.status_code == 201
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  3. COPIES, CONCURRENT ACCESSION GENERATION & NO RECYCLING
# ══════════════════════════════════════════════════════════════════════════════

def test_03_copies_concurrent_accession_generation_and_withdrawal_integrity(lib_env):
    app, client, _ = lib_env
    _login(client, "lib_admin_a")

    sh = client.post("/api/library/shelves", json={"library_name": "Main Library", "section": "B", "shelf_code": "S01"}).get_json()["shelf"]
    bk = client.post("/api/library/books", json={"title": "Physics for Senior Secondary", "authors": ["A.F. Abbott"]}).get_json()["book"]

    # Rejects borrowed status (Phase 0014 only)
    bad_st = client.post("/api/library/copies", json={"book_id": bk["id"], "status": "borrowed"})
    assert bad_st.status_code == 400
    assert bad_st.get_json()["code"] == "INVALID_COPY_STATUS"

    # Concurrent multi-threaded copy registrations must NEVER produce duplicate accession numbers
    def _register_batch(_):
        c = app.test_client()
        _login(c, "lib_admin_a")
        resp = c.post(
            "/api/library/copies",
            json={"book_id": bk["id"], "quantity": 2, "shelf_id": sh["id"], "acquisition_type": "purchased", "purchase_price": "150.00"},
        )
        assert resp.status_code == 201, resp.get_json()
        return [x["accession_number"] for x in resp.get_json()["copies"]]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        batches = list(pool.map(_register_batch, range(4)))

    all_acc = [acc for b in batches for acc in b]
    assert len(all_acc) == 8
    assert len(set(all_acc)) == 8
    assert sorted(all_acc)[0] == "LIB-000001"
    assert sorted(all_acc)[-1] == "LIB-000008"

    # Lookup by barcode
    lk = client.get("/api/library/copies/lookup?barcode=LIB-000001")
    assert lk.status_code == 200
    first_copy = lk.get_json()["copy"]

    # Withdraw LIB-000001 -> never recycled; next copy gets LIB-000009; accession register keeps LIB-000001!
    assert client.delete(f"/api/library/copies/{first_copy['id']}").status_code == 200
    next_cp = client.post("/api/library/copies", json={"book_id": bk["id"], "quantity": 1}).get_json()["copies"][0]
    assert next_cp["accession_number"] == "LIB-000009"

    reg = client.get("/api/library/accession-register").get_json()["entries"]
    assert any(e["accession_number"] == "LIB-000001" and e["status"] == "withdrawn" for e in reg)
    csv_resp = client.get("/api/library/accession-register?format=csv")
    assert csv_resp.status_code == 200
    assert "LIB-000001" in csv_resp.get_data(as_text=True)
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  4. CSV & XLSX INVENTORY IMPORTS
# ══════════════════════════════════════════════════════════════════════════════

def test_04_csv_and_xlsx_inventory_imports_validation_and_duplicate_handling(lib_env):
    _, client, _ = lib_env
    _login(client, "lib_admin_a")

    client.post("/api/library/categories", json={"name": "Biology", "code": "BIO"})
    client.post("/api/library/shelves", json={"library_name": "Main Library", "section": "A", "shelf_code": "S01"})

    # Template download
    tpl = client.get("/api/library/import/template")
    assert tpl.status_code == 200
    assert "title,subtitle,authors" in tpl.get_data(as_text=True)

    # Invalid file type & missing required column rejected
    assert client.post(
        "/api/library/import/preview",
        data={"file": (io.BytesIO(b"hello"), "bad.txt")},
        content_type="multipart/form-data",
    ).status_code == 400
    assert client.post(
        "/api/library/import/preview",
        data={"file": (io.BytesIO(b"author,isbn_13\nJohn,9780582089631\n"), "no_title.csv")},
        content_type="multipart/form-data",
    ).status_code == 400

    # CSV with 1 valid row + 2 invalid rows (unknown category & unknown shelf)
    csv_payload = (
        "title,authors,category,shelf_location,accession_number,acquisition_type,quantity\n"
        "Senior Biology,D.G. Mackean,Biology,Main Library > A > S01,BIO-1001,purchased,1\n"
        "Bad Cat Book,Author X,NonExistentCat,Main Library > A > S01,BIO-1002,purchased,1\n"
        "Bad Shelf Book,Author Y,Biology,Unknown Shelf,BIO-1003,donated,1\n"
    ).encode("utf-8")
    prev = client.post(
        "/api/library/import/preview",
        data={"file": (io.BytesIO(csv_payload), "inv.csv")},
        content_type="multipart/form-data",
    )
    assert prev.status_code == 200
    p_data = prev.get_json()
    assert p_data["summary"]["valid_rows"] == 1
    assert p_data["summary"]["error_rows"] == 2

    # Confirming batch with invalid rows is rejected all-or-nothing (400, zero records created)
    bad_conf = client.post(
        "/api/library/import/confirm",
        json={"rows": p_data["rows"], "duplicate_strategy": "skip", "import_token": p_data["import_token"]},
    )
    assert bad_conf.status_code == 400
    bad_data = bad_conf.get_json()
    assert bad_data["code"] == "IMPORT_VALIDATION_FAILED"
    assert bad_data["imported_titles"] == 0
    assert bad_data["imported_copies"] == 0
    assert bad_data["rejected_count"] == 2
    assert client.get("/api/library/books?q=Senior Biology").get_json()["books"] == []

    # Corrected valid CSV preview + confirm succeeds atomically
    valid_csv = (
        "title,authors,category,shelf_location,accession_number,acquisition_type,quantity\n"
        "Senior Biology,D.G. Mackean,Biology,Main Library > A > S01,BIO-1001,purchased,1\n"
    ).encode("utf-8")
    v_prev = client.post(
        "/api/library/import/preview",
        data={"file": (io.BytesIO(valid_csv), "valid.csv")},
        content_type="multipart/form-data",
    )
    assert v_prev.status_code == 200
    vp_data = v_prev.get_json()
    assert vp_data["summary"]["valid_rows"] == 1
    assert vp_data["summary"]["error_rows"] == 0

    conf = client.post(
        "/api/library/import/confirm",
        json={"rows": vp_data["rows"], "duplicate_strategy": "skip", "import_token": vp_data["import_token"]},
    )
    assert conf.status_code == 201
    c_data = conf.get_json()
    assert c_data["imported_titles"] == 1
    assert c_data["imported_copies"] == 1
    assert c_data["rejected_count"] == 0

    # Valid XLSX import with a duplicate title (add_copies_to_existing preserves original book without overwriting)
    xlsx_bytes = _build_minimal_xlsx([
        ["title", "authors", "category", "shelf_location", "acquisition_type", "quantity"],
        ["Senior Biology", "Different Author Should Not Overwrite", "Biology", "Main Library > A > S01", "donated", "2"],
        ["Chemistry Essentials", "R. Norris", "Biology", "Main Library > A > S01", "purchased", "1"],
    ])
    x_prev = client.post(
        "/api/library/import/preview",
        data={"file": (io.BytesIO(xlsx_bytes), "inv.xlsx")},
        content_type="multipart/form-data",
    )
    assert x_prev.status_code == 200
    xp_data = x_prev.get_json()
    assert xp_data["summary"]["duplicate_warnings"] == 1

    x_conf = client.post(
        "/api/library/import/confirm",
        json={
            "rows": xp_data["rows"],
            "duplicate_strategy": "add_copies_to_existing",
            "import_token": xp_data["import_token"],
        },
    )
    assert x_conf.status_code == 201
    assert x_conf.get_json()["imported_titles"] == 1  # Only Chemistry Essentials created
    assert x_conf.get_json()["imported_copies"] == 3  # 2 added to Senior Biology + 1 to Chemistry

    # Confirm Senior Biology author was NOT overwritten
    sb = client.get("/api/library/books?q=Senior Biology").get_json()["books"][0]
    assert sb["authors"] == ["D.G. Mackean"]
    assert sb["total_copies"] == 3
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  5. PHYSICAL STOCKTAKING, REPORTS & MIGRATION 0013
# ══════════════════════════════════════════════════════════════════════════════

def test_05_physical_stocktaking_workflow_reports_and_migration_0013(lib_env, tmp_path):
    _, client, _ = lib_env
    _login(client, "lib_admin_a")

    sh1 = client.post("/api/library/shelves", json={"library_name": "Main Library", "section": "A", "shelf_code": "S01"}).get_json()["shelf"]
    sh2 = client.post("/api/library/shelves", json={"library_name": "Main Library", "section": "B", "shelf_code": "S02"}).get_json()["shelf"]
    bk = client.post("/api/library/books", json={"title": "Geography Atlas", "authors": ["ECZ Press"]}).get_json()["book"]

    c_s1 = client.post("/api/library/copies", json={"book_id": bk["id"], "quantity": 3, "shelf_id": sh1["id"]}).get_json()["copies"]
    c_s2 = client.post("/api/library/copies", json={"book_id": bk["id"], "quantity": 1, "shelf_id": sh2["id"]}).get_json()["copies"][0]

    # Start stocktake scoped to Shelf 1 (expects 3 copies)
    st_res = client.post("/api/library/stocktakes", json={"title": "Shelf S01 Audit", "scope_type": "shelf", "scope_value": str(sh1["id"])})
    assert st_res.status_code == 201
    st_id = st_res.get_json()["stocktake"]["id"]
    assert st_res.get_json()["stocktake"]["expected_count"] == 3

    # Overlapping active stocktake on same scope or 'all' is blocked (409)
    assert client.post("/api/library/stocktakes", json={"title": "Overlap", "scope_type": "shelf", "scope_value": str(sh1["id"])}).status_code == 409
    assert client.post("/api/library/stocktakes", json={"title": "Overlap All", "scope_type": "all"}).status_code == 409

    # 1. Scan valid copy (found) + duplicate scan (not double counted)
    sc1 = client.post(f"/api/library/stocktakes/{st_id}/scan", json={"code": c_s1[0]["barcode"]})
    assert sc1.status_code == 201 and sc1.get_json()["scan_result"] == "found"
    dup_sc = client.post(f"/api/library/stocktakes/{st_id}/scan", json={"code": c_s1[0]["barcode"]})
    assert dup_sc.status_code == 200 and dup_sc.get_json()["duplicate_scan"] is True

    # 2. Scan damaged copy
    sc_dmg = client.post(f"/api/library/stocktakes/{st_id}/scan", json={"code": c_s1[1]["barcode"], "observed_condition": "damaged"})
    assert sc_dmg.status_code == 201 and sc_dmg.get_json()["scan_result"] == "damaged"

    # 3. Scan unexpected out-of-scope copy (from Shelf 2)
    sc_unexp = client.post(f"/api/library/stocktakes/{st_id}/scan", json={"code": c_s2["barcode"]})
    assert sc_unexp.status_code == 201 and sc_unexp.get_json()["scan_result"] == "unexpected_scope"

    # 4. Scan unknown barcode (never auto-creates copy!)
    sc_unk = client.post(f"/api/library/stocktakes/{st_id}/scan", json={"code": "UNKNOWN-9999"})
    assert sc_unk.status_code == 201 and sc_unk.get_json()["scan_result"] == "unknown_barcode"

    # Unauthorized user cannot complete stocktake
    _logout(client)
    _login(client, "STF-PLN-02")
    assert client.post(f"/api/library/stocktakes/{st_id}/complete", json={}).status_code == 403
    _logout(client)

    # Admin completes stocktake: copy c_s1[2] is flagged missing, NOT auto-deleted or withdrawn!
    _login(client, "lib_admin_a")
    comp = client.post(f"/api/library/stocktakes/{st_id}/complete", json={"notes": "Audit done"})
    assert comp.status_code == 200
    comp_data = comp.get_json()
    assert comp_data["stocktake"]["status"] == "completed"
    assert comp_data["stocktake"]["scanned_count"] == 2
    assert comp_data["stocktake"]["missing_count"] == 1
    assert comp_data["stocktake"]["damaged_count"] == 1
    assert comp_data["stocktake"]["unexpected_count"] == 2  # 1 out-of-scope + 1 unknown

    # Missing copy still has status 'available' until explicitly reconciled!
    unreconciled = client.get(f"/api/library/copies/{c_s1[2]['id']}").get_json()["copy"]
    assert unreconciled["status"] == "available"

    # Explicit reconciliation updates missing & damaged copies
    rec = client.post(
        f"/api/library/stocktakes/{st_id}/reconcile",
        json={"mark_missing_copy_ids": [c_s1[2]["id"]], "mark_damaged_copy_ids": [c_s1[1]["id"]]},
    )
    assert rec.status_code == 200 and rec.get_json()["updated_count"] == 2
    assert client.get(f"/api/library/copies/{c_s1[2]['id']}").get_json()["copy"]["status"] == "missing"
    assert client.get(f"/api/library/copies/{c_s1[1]['id']}").get_json()["copy"]["status"] == "damaged"

    # Verify all 11 library reports return 200 JSON + CSV
    for rtype in (
        "catalogue", "copies", "accession", "by_category", "by_shelf",
        "by_condition", "acquisitions", "donations", "lost_withdrawn", "missing", "stocktake",
    ):
        assert client.get(f"/api/library/reports/{rtype}").status_code == 200
        assert client.get(f"/api/library/reports/{rtype}?format=csv").status_code == 200
    _logout(client)

    # Verify Alembic migration 0013 revision metadata
    mig_path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0013_phase0013_physical_library_inventory.py"
    spec = importlib.util.spec_from_file_location("mig_0013_lib", mig_path)
    mig_mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mig_mod)
    assert mig_mod.revision == "0013_phase0013_library"
    assert mig_mod.down_revision == "0012_phase0012_1_hardening"


# ══════════════════════════════════════════════════════════════════════════════
#  6. AUDIT 3 — LIBRARIAN DELEGATION SECURITY MATRIX
# ══════════════════════════════════════════════════════════════════════════════

def test_06_librarian_delegation_security_matrix(lib_env):
    app, client, ids = lib_env

    with app.app_context():
        pw = generate_password_hash("Pass1234!")
        inactive_u = User(school_id=ids["school_a_id"], username="STF-INACT", email="inact@lbs.zm", password_hash=pw, role="teacher", is_verified=True)
        other_t_u = User(school_id=ids["school_b_id"], username="STF-SCHB", email="tb@ngh.zm", password_hash=pw, role="teacher", is_verified=True)
        db.session.add_all([inactive_u, other_t_u])
        db.session.flush()
        inactive_t = Teacher(school_id=ids["school_a_id"], user_id=inactive_u.id, staff_no="STF-INACT", first_name="Old", last_name="Staff", phone="0977999001", is_active=False)
        other_t = Teacher(school_id=ids["school_b_id"], user_id=other_t_u.id, staff_no="STF-SCHB", first_name="Other", last_name="Teacher", phone="0977999002", is_active=True)
        db.session.add_all([inactive_t, other_t])
        db.session.commit()
        stu_u = User.query.filter_by(username="LBS-001").first()
        par_u = User.query.filter_by(username="lib_parent_a").first()
        extra = {
            "stu_uid": stu_u.id,
            "par_uid": par_u.id,
            "inactive_tid": inactive_t.id,
            "other_tid": other_t.id,
            "other_uid": other_t_u.id,
        }

    _login(client, "lib_admin_a")
    # Students & parents cannot be appointed
    assert client.post("/api/library/librarians", json={"user_id": extra["stu_uid"]}).status_code == 400
    assert client.post("/api/library/librarians", json={"user_id": extra["par_uid"]}).status_code == 400
    # Inactive staff cannot be appointed
    assert client.post("/api/library/librarians", json={"teacher_id": extra["inactive_tid"]}).status_code == 400
    # Cross-school staff cannot be appointed
    assert client.post("/api/library/librarians", json={"teacher_id": extra["other_tid"]}).status_code == 404
    assert client.post("/api/library/librarians", json={"user_id": extra["other_uid"]}).status_code == 404

    # Appoint eligible teacher STF-LIB-01
    assert client.post("/api/library/librarians", json={"teacher_id": ids["tch_lib_id"]}).status_code == 201
    _logout(client)

    # Librarian cannot appoint/revoke other librarians or hit Admin endpoints, while Teacher Portal stays operational
    _login(client, "STF-LIB-01")
    assert client.post("/api/library/librarians", json={"user_id": ids["tch_plain_user_id"]}).status_code == 403
    assert client.delete(f"/api/library/librarians/{ids['tch_lib_user_id']}").status_code == 403
    assert client.get("/api/admin/overview").status_code == 403
    assert client.get("/api/teacher/overview").status_code == 200
    assert client.get("/api/library/dashboard").status_code == 200
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  7. AUDIT 4 — IMPORT INTEGRITY, TAMPERED PREVIEW, IDEMPOTENCY & CONCURRENCY
# ══════════════════════════════════════════════════════════════════════════════

def test_07_import_integrity_tampered_preview_idempotency_and_concurrency(lib_env):
    app, client, ids = lib_env

    # Create a category, shelf & preview token in School B
    _login(client, "lib_admin_b")
    cat_b = client.post("/api/library/categories", json={"name": "SchoolBOnlyCat"}).get_json()["category"]
    sh_b = client.post("/api/library/shelves", json={"library_name": "SchoolB Lib", "shelf_code": "SB-01"}).get_json()["shelf"]
    prev_b = client.post(
        "/api/library/import/preview",
        data={"file": (io.BytesIO(b"title,authors,quantity\nSchool B Book,Author B,1\n"), "b.csv")},
        content_type="multipart/form-data",
    ).get_json()
    _logout(client)

    # Appoint STF-LIB-01 as librarian in School A so we can test cross-user token rejection
    _login(client, "lib_admin_a")
    assert client.post("/api/library/librarians", json={"teacher_id": ids["tch_lib_id"]}).status_code == 201

    # 1. Missing token rejected (400 MISSING_IMPORT_TOKEN)
    miss_res = client.post(
        "/api/library/import/confirm",
        json={"rows": [{"normalized": {"title": "No Token Book", "quantity": 1}}], "duplicate_strategy": "skip"},
    )
    assert miss_res.status_code == 400
    assert miss_res.get_json()["code"] == "MISSING_IMPORT_TOKEN"

    # 2. Fabricated/unrecognized token rejected (400 INVALID_IMPORT_TOKEN)
    fake_res = client.post(
        "/api/library/import/confirm",
        json={
            "rows": [{"normalized": {"title": "Fake Token Book", "quantity": 1}}],
            "duplicate_strategy": "skip",
            "import_token": "imp_fabricated_client_token",
        },
    )
    assert fake_res.status_code == 400
    assert fake_res.get_json()["code"] == "INVALID_IMPORT_TOKEN"

    # 3. Cross-school token rejected (403 IMPORT_TOKEN_SCOPE_MISMATCH)
    x_school = client.post(
        "/api/library/import/confirm",
        json={"rows": prev_b["rows"], "duplicate_strategy": "skip", "import_token": prev_b["import_token"]},
    )
    assert x_school.status_code == 403
    assert x_school.get_json()["code"] == "IMPORT_TOKEN_SCOPE_MISMATCH"

    # 4. Generate a valid preview token for lib_admin_a, then test tampered payload rejection
    csv_bytes = b"title,authors,quantity\nIdempotent Physics,Author A,2\n"
    prev = client.post(
        "/api/library/import/preview",
        data={"file": (io.BytesIO(csv_bytes), "idem.csv")},
        content_type="multipart/form-data",
    ).get_json()
    assert prev.get("import_token")
    assert prev.get("import_token_expires_at")

    tampered_rows = [
        {
            "row_number": 2,
            "valid": True,
            "normalized": {
                "title": "Tampered Book",
                "authors": ["Hacker"],
                "category_id": cat_b["id"],
                "category_name": "SchoolBOnlyCat",
                "shelf_id": sh_b["id"],
                "shelf_location": sh_b["display_label"],
                "status": "borrowed",
                "quantity": 1,
            },
        }
    ]
    t_res = client.post(
        "/api/library/import/confirm",
        json={"rows": tampered_rows, "duplicate_strategy": "skip", "import_token": prev["import_token"]},
    )
    assert t_res.status_code == 400
    assert t_res.get_json()["code"] == "IMPORT_PAYLOAD_TAMPERED"

    # 5. Cross-user token (same school, different librarian) rejected (403 IMPORT_TOKEN_USER_MISMATCH)
    _logout(client)
    _login(client, "STF-LIB-01")
    x_user = client.post(
        "/api/library/import/confirm",
        json={"rows": prev["rows"], "duplicate_strategy": "create_new_title", "import_token": prev["import_token"]},
    )
    assert x_user.status_code == 403
    assert x_user.get_json()["code"] == "IMPORT_TOKEN_USER_MISMATCH"
    _logout(client)

    # 6. Expired token rejected (400 EXPIRED_IMPORT_TOKEN)
    _login(client, "lib_admin_a")
    exp_prev = client.post(
        "/api/library/import/preview",
        data={"file": (io.BytesIO(b"title,authors,quantity\nExpired Book,Author E,1\n"), "exp.csv")},
        content_type="multipart/form-data",
    ).get_json()
    with app.app_context():
        log_row = ActivityLog.query.filter_by(
            event_type="inventory_import_preview", target_id=exp_prev["import_token"]
        ).first()
        meta = json.loads(log_row.metadata_json)
        meta["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)).isoformat()
        log_row.metadata_json = json.dumps(meta)
        db.session.commit()
    exp_res = client.post(
        "/api/library/import/confirm",
        json={"rows": exp_prev["rows"], "duplicate_strategy": "skip", "import_token": exp_prev["import_token"]},
    )
    assert exp_res.status_code == 400
    assert exp_res.get_json()["code"] == "EXPIRED_IMPORT_TOKEN"

    # 7. Concurrent confirmations with the SAME valid token -> exactly 1 succeeds (201), others 409
    def _race_same_token(_):
        c = app.test_client()
        _login(c, "lib_admin_a")
        return c.post(
            "/api/library/import/confirm",
            json={"rows": prev["rows"], "duplicate_strategy": "create_new_title", "import_token": prev["import_token"]},
        ).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        race_codes = list(pool.map(_race_same_token, range(3)))
    assert race_codes.count(201) == 1
    assert race_codes.count(409) == 2

    # Sequential replay also returns 409 DUPLICATE_IMPORT_CONFIRMATION
    c2 = client.post(
        "/api/library/import/confirm",
        json={"rows": prev["rows"], "duplicate_strategy": "create_new_title", "import_token": prev["import_token"]},
    )
    assert c2.status_code == 409
    assert c2.get_json()["code"] == "DUPLICATE_IMPORT_CONFIRMATION"

    # 8. Zero-row import (all rows skipped) returns 200 and does NOT record an inventory_imported success log
    skip_prev = client.post(
        "/api/library/import/preview",
        data={"file": (io.BytesIO(csv_bytes), "skip_all.csv")},
        content_type="multipart/form-data",
    ).get_json()
    with app.app_context():
        before_logs = ActivityLog.query.filter_by(event_type="inventory_imported").count()
    skip_res = client.post(
        "/api/library/import/confirm",
        json={"rows": skip_prev["rows"], "duplicate_strategy": "skip", "import_token": skip_prev["import_token"]},
    )
    assert skip_res.status_code == 200
    assert skip_res.get_json()["code"] == "NO_RECORDS_IMPORTED"
    assert skip_res.get_json()["imported_titles"] == 0
    assert skip_res.get_json()["imported_copies"] == 0
    with app.app_context():
        after_logs = ActivityLog.query.filter_by(event_type="inventory_imported").count()
        assert after_logs == before_logs
    _logout(client)

    # 9. Concurrent imports with distinct valid server-issued preview tokens never generate duplicate accession numbers
    def _run_concurrent_import(idx: int):
        c = app.test_client()
        _login(c, "lib_admin_a")
        p = c.post(
            "/api/library/import/preview",
            data={"file": (io.BytesIO(f"title,authors,quantity\nConcurrent Book {idx},Author,2\n".encode()), f"c{idx}.csv")},
            content_type="multipart/form-data",
        ).get_json()
        resp = c.post(
            "/api/library/import/confirm",
            json={
                "rows": p["rows"],
                "duplicate_strategy": "create_new_title",
                "import_token": p["import_token"],
            },
        )
        return resp.status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        codes = list(pool.map(_run_concurrent_import, range(3)))
    assert all(code == 201 for code in codes)

    with app.app_context():
        all_accs = [r[0] for r in db.session.query(LibraryBookCopy.accession_number).all()]
        assert len(all_accs) == 8  # 2 from idempotent race + 3*2 from concurrent distinct imports
        assert len(set(all_accs)) == 8


# ══════════════════════════════════════════════════════════════════════════════
#  8. AUDIT 5 — STOCKTAKE DB UNIQUE SCANS, CONCURRENCY & QR LOOKUP
# ══════════════════════════════════════════════════════════════════════════════

def test_08_stocktake_concurrency_db_unique_scans_and_qr_lookup(lib_env):
    app, client, _ = lib_env
    _login(client, "lib_admin_a")

    bk = client.post("/api/library/books", json={"title": "QR & Concurrency Handbook", "authors": ["ECZ"]}).get_json()["book"]
    cp = client.post("/api/library/copies", json={"book_id": bk["id"], "quantity": 1}).get_json()["copies"][0]

    # Verify QR code identifier lookup returns the exact physical copy
    assert cp["qr_code_id"]
    qr_lk = client.get(f"/api/library/copies/lookup?code={cp['qr_code_id']}")
    assert qr_lk.status_code == 200
    assert qr_lk.get_json()["copy"]["id"] == cp["id"]

    st_id = client.post("/api/library/stocktakes", json={"title": "Concurrent Audit", "scope_type": "all"}).get_json()["stocktake"]["id"]
    _logout(client)

    # 1. Concurrent identical scans of the same copy -> 1 recorded (201), others safely duplicate_scan=True (200)
    def _scan_worker(_):
        c = app.test_client()
        _login(c, "lib_admin_a")
        return c.post(f"/api/library/stocktakes/{st_id}/scan", json={"code": cp["qr_code_id"]}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        scan_codes = list(pool.map(_scan_worker, range(4)))
    assert scan_codes.count(201) == 1
    assert scan_codes.count(200) == 3

    # 2. Concurrent complete & cancel race -> exactly 1 succeeds (200), others rejected (400)
    def _finish_worker(action: str):
        c = app.test_client()
        _login(c, "lib_admin_a")
        return c.post(f"/api/library/stocktakes/{st_id}/{action}", json={}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        finish_codes = list(pool.map(_finish_worker, ["complete", "complete", "cancel"]))
    assert finish_codes.count(200) == 1
    assert finish_codes.count(400) == 2

    # History preserved
    _login(client, "lib_admin_a")
    hist = client.get("/api/library/stocktakes").get_json()["stocktakes"]
    assert any(s["id"] == st_id and s["status"] in ("completed", "cancelled") for s in hist)
    _logout(client)


# ══════════════════════════════════════════════════════════════════════════════
#  9. AUDIT 6 — REAL ALEMBIC MIGRATION 0013 UPGRADE & DOWNGRADE VERIFICATION
# ══════════════════════════════════════════════════════════════════════════════

def test_09_migration_0013_real_upgrade_downgrade_and_schema_parity(tmp_path):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mig_path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0013_phase0013_physical_library_inventory.py"
    spec = importlib.util.spec_from_file_location("mig_0013_real", mig_path)
    mig_mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mig_mod)

    assert mig_mod.revision == "0013_phase0013_library"
    assert mig_mod.down_revision == "0012_phase0012_1_hardening"

    expected_tables = {
        "library_staff_permissions",
        "library_accession_sequences",
        "library_categories",
        "library_shelves",
        "library_books",
        "library_book_copies",
        "library_stocktakes",
        "library_stocktake_scans",
    }

    eng = sa.create_engine(f"sqlite:///{tmp_path / 'mig0013_real.db'}")
    with eng.begin() as conn:
        for base_tbl in ("schools", "users", "teachers"):
            conn.execute(sa.text(f"CREATE TABLE {base_tbl} (id INTEGER PRIMARY KEY)"))

        ctx = MigrationContext.configure(conn)
        real_op = Operations(ctx)
        with patch.object(mig_mod, "op", real_op):
            mig_mod.upgrade()

        insp = sa.inspect(conn)
        live_tables = set(insp.get_table_names())
        assert expected_tables.issubset(live_tables)

        # Verify DB-level unique constraint on library_stocktake_scans(stocktake_id, copy_id)
        uqs = {u["name"] for u in insp.get_unique_constraints("library_stocktake_scans")}
        assert "uq_library_stocktake_scans_session_copy" in uqs

        # Verify downgrade drops all 8 library tables while preserving base tables
        with patch.object(mig_mod, "op", real_op):
            mig_mod.downgrade()

        live_after_down = set(sa.inspect(conn).get_table_names())
        assert expected_tables.isdisjoint(live_after_down)
        assert {"schools", "users", "teachers"}.issubset(live_after_down)
    eng.dispose()


# ══════════════════════════════════════════════════════════════════════════════
#  10. INDEPENDENT ISO/IEC 18004 QR VERIFICATION (VERSIONS 1–4, BOTH FORMAT COPIES)
# ══════════════════════════════════════════════════════════════════════════════

def _find_node_executable() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    candidates = [
        Path("C:/Program Files/nodejs/node.exe"),
        *sorted((Path.home() / "AppData/Local/fnm_multishells").glob("*/node.exe")),
        *sorted((Path.home() / "AppData/Roaming/nvm").glob("*/node.exe")),
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def test_10_independent_iso18004_qr_verification():
    node_exe = _find_node_executable()
    if not node_exe:
        pytest.skip("Node.js executable not available in environment")

    qr_ts_path = Path(__file__).resolve().parents[1] / "frontend" / "src" / "components" / "LibraryQrCode.ts"
    samples = [
        "A",                                # V1 min (1 byte)
        "LIB-000001",                       # V1 SchoolStacks accession
        "12345678901234",                   # V1 max (14 bytes)
        "123456789012345",                  # V2 min (15 bytes)
        "SS-LIB-1-LIB-000001",              # V2 SchoolStacks QR ID
        "SS-LIB-12-LIB-000042",             # V2 SchoolStacks QR ID
        "B" * 26,                           # V2 max (26 bytes)
        "C" * 27,                           # V3 min (27 bytes)
        "D" * 42,                           # V3 max (42 bytes)
        "E" * 43,                           # V4 min (43 bytes)
        "F" * 62,                           # V4 max (62 bytes)
    ]
    invalid_samples = [
        "",                                 # empty rejected
        "X" * 63,                           # 63 ASCII bytes rejected
        "é" * 32,                           # 32 chars = 64 UTF-8 bytes rejected (never silently truncated!)
    ]

    node_script = (
        "const fs = require('fs');"
        f"const ts = fs.readFileSync({json.dumps(str(qr_ts_path))}, 'utf8');"
        "const js = ts"
        "  .replace(/interface QrVersionSpec \\{[\\s\\S]*?\\}/, '')"
        "  .replace(/: QrVersionSpec\\[\\]/g, '')"
        "  .replace(/: number\\[\\]\\[\\]/g, '')"
        "  .replace(/: boolean\\[\\]\\[\\]/g, '')"
        "  .replace(/: number\\[\\]/g, '')"
        "  .replace(/: number\\b/g, '')"
        "  .replace(/: boolean\\b/g, '')"
        "  .replace(/: string\\b/g, '')"
        "  .replace(/export const /g, 'const ')"
        "  .replace(/export function /g, 'function ')"
        "  .replace(/rem\\.shift\\(\\)!/g, 'rem.shift()');"
        "eval(js);"
        f"const samples = {json.dumps(samples)};"
        f"const invalid = {json.dumps(invalid_samples)};"
        "const out = { valid: [], rejected: [] };"
        "for (const s of samples) {"
        "  const m = generateQrMatrix(s);"
        "  out.valid.push({ sample: s, size: m.length, svg: buildQrSvgString(s, 110) });"
        "}"
        "for (const bad of invalid) {"
        "  let threw = false;"
        "  try { generateQrMatrix(bad); } catch (e) { threw = e instanceof RangeError; }"
        "  out.rejected.push({ sample: bad, threw });"
        "}"
        "console.log(JSON.stringify(out));"
    )
    proc = subprocess.run([node_exe, "-e", node_script], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)

    # 1. Confirm unsupported / oversized UTF-8 payloads throw RangeError
    for rej in payload["rejected"]:
        assert rej["threw"] is True, f"Expected RangeError for invalid QR payload {rej['sample']!r}"

    # 2. Independent ISO/IEC 18004 decoder tables
    gf_exp = [0] * 512
    gf_log = [0] * 256
    x = 1
    for i in range(255):
        gf_exp[i] = x
        gf_log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        gf_exp[i] = gf_exp[i - 255]

    def gf_mul(a: int, b: int) -> int:
        return 0 if (a == 0 or b == 0) else gf_exp[gf_log[a] + gf_log[b]]

    def rs_syndromes(cw: list[int], ec_len: int) -> list[int]:
        syns = []
        for i in range(ec_len):
            val = 0
            root = gf_exp[i]
            for c in cw:
                val = gf_mul(val, root) ^ c
            syns.append(val)
        return syns

    def mask_cond(m: int, r: int, c: int) -> bool:
        return [
            (r + c) % 2 == 0,
            r % 2 == 0,
            c % 3 == 0,
            (r + c) % 3 == 0,
            ((r // 2) + (c // 3)) % 2 == 0,
            ((r * c) % 2) + ((r * c) % 3) == 0,
            (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
            (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
        ][m]

    def bch_check(fmt15: int) -> tuple[bool, int, int]:
        unmasked = fmt15 ^ 0x5412
        rem = unmasked
        for i in range(14, 9, -1):
            if (rem >> i) & 1:
                rem ^= 0x537 << (i - 10)
        return rem == 0, (unmasked >> 13) & 3, (unmasked >> 10) & 7

    specs_m = {
        21: (1, 1, 16, 10, []),
        25: (2, 1, 28, 16, [6, 18]),
        29: (3, 1, 44, 26, [6, 22]),
        33: (4, 2, 32, 18, [6, 26]),
    }

    for entry in payload["valid"]:
        sample = entry["sample"]
        size = entry["size"]
        svg = entry["svg"]

        vb = re.search(r'viewBox="0 0 (\d+) (\d+)"', svg)
        assert vb is not None
        total = int(vb.group(1))
        quiet = (total - size) // 2
        assert quiet >= 4, f"Quiet zone must be >= 4 modules, got {quiet}"

        grid = [[False] * size for _ in range(size)]
        for m_rect in re.finditer(r'<rect x="(\d+)" y="(\d+)" width="1" height="1" fill="#000"/>', svg):
            cx, cy = int(m_rect.group(1)) - quiet, int(m_rect.group(2)) - quiet
            assert 0 <= cx < size and 0 <= cy < size
            grid[cy][cx] = True

        # Finder patterns (3 corners) & white separators
        for tr, tc in [(0, 0), (0, size - 7), (size - 7, 0)]:
            for r in range(-1, 8):
                for c in range(-1, 8):
                    rr, cc = tr + r, tc + c
                    if 0 <= rr < size and 0 <= cc < size:
                        in_outer = 0 <= r <= 6 and 0 <= c <= 6
                        expected = in_outer and (r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4))
                        assert grid[rr][cc] == expected

        # Timing patterns & dark module
        for i in range(8, size - 8):
            assert grid[6][i] == (i % 2 == 0)
            assert grid[i][6] == (i % 2 == 0)
        assert grid[size - 8][8] is True

        # Format Copy 1 (top-left) & Format Copy 2 (bottom-left + top-right) per ISO/IEC 18004 Fig. 25
        f1_coords = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
        f2_coords = [(size - 1 - i, 8) for i in range(7)] + [(8, size - 8 + i) for i in range(8)]
        fmt1 = 0
        for r, c in f1_coords:
            fmt1 = (fmt1 << 1) | (1 if grid[r][c] else 0)
        fmt2 = 0
        for r, c in f2_coords:
            fmt2 = (fmt2 << 1) | (1 if grid[r][c] else 0)

        ok1, ecc1, mask1 = bch_check(fmt1)
        ok2, ecc2, mask2 = bch_check(fmt2)
        assert ok1 is True and ok2 is True
        assert fmt1 == fmt2, f"Format copies differ for {sample!r}: {fmt1:015b} vs {fmt2:015b}"
        assert ecc1 == 0 and ecc2 == 0  # ECC Level M = 00
        assert mask1 == mask2

        # Alignment patterns (Versions 2–4) & reserved map
        _, num_blocks, data_per_blk, ec_per_blk, align = specs_m[size]
        res = [[False] * size for _ in range(size)]
        for tr, tc in [(0, 0), (0, size - 7), (size - 7, 0)]:
            for r in range(max(0, tr - 1), min(size, tr + 8)):
                for c in range(max(0, tc - 1), min(size, tc + 8)):
                    res[r][c] = True
        for i in range(8, size - 8):
            res[6][i] = res[i][6] = True
        for rc in align:
            for cc in align:
                if not res[rc][cc]:
                    for dr in range(-2, 3):
                        for dc in range(-2, 3):
                            assert grid[rc + dr][cc + dc] == (max(abs(dr), abs(dc)) != 1)
                            res[rc + dr][cc + dc] = True
        for i in range(9):
            res[8][i] = res[i][8] = True
        for i in range(size - 8, size):
            res[8][i] = res[i][8] = True
        res[size - 8][8] = True

        # Unmask, extract zigzag codewords, de-interleave, verify RS syndromes, decode Byte mode
        bits = []
        up = True
        col = size - 1
        while col >= 1:
            if col == 6:
                col -= 1
            for step in range(size):
                r = (size - 1 - step) if up else step
                for c in (col, col - 1):
                    if not res[r][c]:
                        v = grid[r][c]
                        if mask_cond(mask1, r, c):
                            v = not v
                        bits.append(1 if v else 0)
            up = not up
            col -= 2

        total_cw = (data_per_blk + ec_per_blk) * num_blocks
        cws = []
        for i in range(total_cw):
            b = 0
            for j in range(8):
                b = (b << 1) | bits[i * 8 + j]
            cws.append(b)

        d_blocks = [[] for _ in range(num_blocks)]
        e_blocks = [[] for _ in range(num_blocks)]
        idx = 0
        for _ in range(data_per_blk):
            for b in range(num_blocks):
                d_blocks[b].append(cws[idx])
                idx += 1
        for _ in range(ec_per_blk):
            for b in range(num_blocks):
                e_blocks[b].append(cws[idx])
                idx += 1

        for b in range(num_blocks):
            assert all(s == 0 for s in rs_syndromes(d_blocks[b] + e_blocks[b], ec_per_blk))

        dbits = [((cw >> j) & 1) for b in range(num_blocks) for cw in d_blocks[b] for j in range(7, -1, -1)]
        mode = sum(dbits[j] << (3 - j) for j in range(4))
        assert mode == 0b0100
        length = sum(dbits[4 + j] << (7 - j) for j in range(8))
        raw_bytes = bytes(sum(dbits[12 + i * 8 + j] << (7 - j) for j in range(8)) for i in range(length))
        assert raw_bytes.decode("utf-8") == sample
