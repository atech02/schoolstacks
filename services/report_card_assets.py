"""
services/report_card_assets.py — Stage 8B WP3: School-managed report-card signatures & stamp.

Provides:
  - Strict slot allowlisting (`headteacher_signature`, `school_stamp`, `class_teacher_signature`)
  - Pure-Python structural image validation for PNG (IHDR/IEND + <= 4096x4096),
    JPEG (SOI/SOF/EOI), and WEBP (RIFF length + VP8/VP8L/VP8X chunk)
  - Transactional private Blob upload, replacement, and deletion with rollback safety
    and ActivityLog auditing (never logging image bytes, base64, tokens, or private URLs)
  - Safe server-side rendering loader returning validated base64 data URIs for PDF/print
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import struct
from typing import Any

from flask import current_app
from sqlalchemy.exc import IntegrityError
from werkzeug.utils import secure_filename

from extensions import db
from models import SchoolReportCardAsset, utc_now
from services import storage_service
from utils import record_activity

logger = logging.getLogger(__name__)

REPORT_CARD_ASSET_CATEGORY = "report_card_assets"
REPORT_CARD_ASSET_SLOTS = (
    "headteacher_signature",
    "school_stamp",
    "class_teacher_signature",
)
REPORT_CARD_ASSET_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
REPORT_CARD_PNG_MAX_DIM = 4096
REPORT_CARD_MAX_DIM = 4096


class ReportCardAssetConflictError(Exception):
    """Raised when a concurrent first-row upload/update race cannot be reconciled safely."""

_EXT_TO_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
}

_SLOT_COLUMNS = {
    "headteacher_signature": (
        "headteacher_signature_ref",
        "headteacher_signature_mime",
        "headteacher_signature_updated_at",
    ),
    "school_stamp": (
        "school_stamp_ref",
        "school_stamp_mime",
        "school_stamp_updated_at",
    ),
    "class_teacher_signature": (
        "class_teacher_signature_ref",
        "class_teacher_signature_mime",
        "class_teacher_signature_updated_at",
    ),
}

_JPEG_SOF_MARKERS = {
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
}


def _local_asset_dirs() -> list[str]:
    dirs = [
        current_app.config.get("REPORT_CARD_ASSETS_UPLOAD"),
        current_app.config.get("UPLOAD_FOLDER"),
    ]
    return [d for d in dirs if d]


def _local_asset_dir() -> str:
    return (
        current_app.config.get("REPORT_CARD_ASSETS_UPLOAD")
        or os.path.join(current_app.config.get("UPLOAD_FOLDER", "/tmp/uploads"), "report_card_assets")
    )


def _max_asset_bytes(override: int | None = None) -> int:
    if override is not None:
        return int(override)
    try:
        return int(current_app.config.get("REPORT_CARD_ASSET_MAX_BYTES", REPORT_CARD_ASSET_MAX_BYTES))
    except RuntimeError:
        return REPORT_CARD_ASSET_MAX_BYTES


def validate_asset_slot(slot: str | None) -> str:
    cleaned = (slot or "").strip().lower()
    if cleaned not in REPORT_CARD_ASSET_SLOTS:
        raise ValueError(
            "Invalid report-card asset slot. Allowed values: "
            + ", ".join(REPORT_CARD_ASSET_SLOTS)
            + "."
        )
    return cleaned


def _validate_png_structure(raw: bytes) -> None:
    if len(raw) < 33 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG image signature.")

    offset = 8
    total = len(raw)
    saw_ihdr = False
    saw_iend = False

    while offset + 12 <= total:
        chunk_len = struct.unpack(">I", raw[offset : offset + 4])[0]
        chunk_type = raw[offset + 4 : offset + 8]
        data_start = offset + 8
        data_end = data_start + chunk_len
        crc_end = data_end + 4
        if crc_end > total:
            raise ValueError("Malformed or truncated PNG chunk.")

        if not saw_ihdr:
            if chunk_type != b"IHDR" or chunk_len != 13:
                raise ValueError("PNG image is missing a valid IHDR header.")
            width, height = struct.unpack(">II", raw[data_start : data_start + 8])
            if width <= 0 or height <= 0:
                raise ValueError("PNG image has invalid dimensions.")
            if width > REPORT_CARD_PNG_MAX_DIM or height > REPORT_CARD_PNG_MAX_DIM:
                raise ValueError(
                    f"PNG dimensions ({width}x{height}) exceed the maximum {REPORT_CARD_PNG_MAX_DIM}x{REPORT_CARD_PNG_MAX_DIM} limit."
                )
            saw_ihdr = True

        if chunk_type == b"IEND":
            if chunk_len != 0:
                raise ValueError("Malformed PNG IEND trailer.")
            if crc_end != total:
                raise ValueError("PNG image contains unexpected trailing data after IEND.")
            saw_iend = True
            break

        offset = crc_end

    if not saw_ihdr or not saw_iend:
        raise ValueError("PNG image is incomplete (missing IHDR or IEND).")


def _validate_jpeg_structure(raw: bytes) -> None:
    """
    Pure-Python structural validation for JPEG (SOI, SOF dimensions <= 4096x4096,
    bounded marker lengths, strict EOI with no trailing bytes).
    Note: structural validation is not full pixel decoding.
    """
    total = len(raw)
    if total < 4 or raw[:2] != b"\xff\xd8":
        raise ValueError("Invalid JPEG image signature.")

    offset = 2
    saw_sof = False
    saw_eoi = False

    while offset < total:
        # Advance to next 0xFF marker prefix
        if raw[offset] != 0xFF:
            raise ValueError("Malformed JPEG segment structure.")
        while offset < total and raw[offset] == 0xFF:
            offset += 1
        if offset >= total:
            break

        marker = raw[offset]
        offset += 1

        if marker == 0xD9:  # EOI
            if offset != total:
                raise ValueError("JPEG image contains unexpected trailing data after EOI.")
            saw_eoi = True
            break
        if marker == 0x00 or marker == 0x01 or (0xD0 <= marker <= 0xD7) or marker == 0xD8:
            continue

        if offset + 2 > total:
            raise ValueError("Truncated JPEG marker length.")
        seg_len = struct.unpack(">H", raw[offset : offset + 2])[0]
        if seg_len < 2 or offset + seg_len > total:
            raise ValueError("Invalid JPEG segment length.")

        if marker in _JPEG_SOF_MARKERS:
            if seg_len < 7:
                raise ValueError("Malformed JPEG SOF segment.")
            height, width = struct.unpack(">HH", raw[offset + 3 : offset + 7])
            if width <= 0 or height <= 0:
                raise ValueError("JPEG image has invalid dimensions.")
            if width > REPORT_CARD_MAX_DIM or height > REPORT_CARD_MAX_DIM:
                raise ValueError(
                    f"JPEG dimensions ({width}x{height}) exceed the maximum {REPORT_CARD_MAX_DIM}x{REPORT_CARD_MAX_DIM} limit."
                )
            saw_sof = True

        offset += seg_len

        if marker == 0xDA:  # Start of Scan (SOS) — entropy-coded data follows until EOI
            # Scan forward for unstuffed marker 0xFF followed by non-0x00 and non-RST
            while offset < total - 1:
                if raw[offset] == 0xFF:
                    nxt = raw[offset + 1]
                    if nxt == 0x00 or (0xD0 <= nxt <= 0xD7):
                        offset += 2
                        continue
                    if nxt == 0xFF:
                        offset += 1
                        continue
                    if nxt == 0xD9:
                        offset += 2
                        if offset != total:
                            raise ValueError("JPEG image contains unexpected trailing data after EOI.")
                        saw_eoi = True
                        break
                    # Another marker after scan (e.g., progressive JPEG)
                    break
                offset += 1
            if saw_eoi:
                break

    if not saw_sof or not saw_eoi:
        raise ValueError("JPEG image is incomplete or invalid (missing SOF or EOI).")


def _validate_webp_structure(raw: bytes) -> None:
    """
    Pure-Python structural validation for WEBP (strict RIFF size, VP8/VP8L/VP8X
    chunk bounds, VP8 keyframe sync bytes 0x9d 0x01 0x2a, and <= 4096x4096 dimensions).
    Note: structural validation is not full pixel decoding.
    """
    total = len(raw)
    if total < 20 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        raise ValueError("Invalid WEBP image signature.")

    riff_size = struct.unpack("<I", raw[4:8])[0]
    expected_total = 8 + riff_size + (riff_size % 2)
    if riff_size < 12 or expected_total != total:
        raise ValueError("WEBP RIFF header length does not match file size.")
    if riff_size % 2 == 1 and raw[-1] != 0:
        raise ValueError("WEBP RIFF trailing padding byte is invalid.")

    fourcc = raw[12:16]
    if fourcc not in (b"VP8 ", b"VP8L", b"VP8X"):
        raise ValueError("Unsupported or invalid WEBP bitstream chunk.")

    chunk_size = struct.unpack("<I", raw[16:20])[0]
    if chunk_size <= 0 or (20 + chunk_size) > total:
        raise ValueError("Malformed or truncated WEBP image chunk.")

    if fourcc == b"VP8X":
        if chunk_size < 10 or 30 > total:
            raise ValueError("Malformed WEBP VP8X header.")
        width = 1 + (raw[24] | (raw[25] << 8) | (raw[26] << 16))
        height = 1 + (raw[27] | (raw[28] << 8) | (raw[29] << 16))
    elif fourcc == b"VP8L":
        if chunk_size < 5 or 25 > total or raw[20] != 0x2F:
            raise ValueError("Malformed WEBP VP8L bitstream.")
        bits = struct.unpack("<I", raw[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
    else:  # b"VP8 " lossy keyframe
        if chunk_size < 10 or 30 > total:
            raise ValueError("Malformed WEBP VP8 bitstream.")
        if (raw[20] & 1) != 0:
            raise ValueError("WEBP VP8 frame must be a keyframe.")
        if raw[23:26] != b"\x9d\x01\x2a":
            raise ValueError("Invalid WEBP VP8 keyframe sync bytes.")
        width = struct.unpack("<H", raw[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", raw[28:30])[0] & 0x3FFF

    if width <= 0 or height <= 0:
        raise ValueError("WEBP image has invalid dimensions.")
    if width > REPORT_CARD_MAX_DIM or height > REPORT_CARD_MAX_DIM:
        raise ValueError(
            f"WEBP dimensions ({width}x{height}) exceed the maximum {REPORT_CARD_MAX_DIM}x{REPORT_CARD_MAX_DIM} limit."
        )


def validate_report_card_image_bytes(
    raw_bytes: bytes,
    *,
    expected_ext: str | None = None,
    expected_mime: str | None = None,
    max_bytes: int | None = None,
) -> tuple[bytes, str]:
    """
    Strictly validate raster image bytes for report-card assets (PNG, JPEG, WEBP).
    Returns (raw_bytes, detected_mime).
    """
    if not raw_bytes:
        raise ValueError("Uploaded image file is empty.")

    limit = _max_asset_bytes(max_bytes)
    if len(raw_bytes) > limit:
        limit_mb = round(limit / (1024 * 1024), 1)
        raise ValueError(f"Image exceeds the {limit_mb:g} MB maximum size limit.")

    # Explicitly reject text/markup payloads (SVG, HTML, XML, scripts)
    head_sample = raw_bytes[:512].lstrip().lower()
    if head_sample.startswith((b"<svg", b"<?xml", b"<!doctype", b"<html", b"<script")):
        raise ValueError("SVG, XML, and HTML files are not permitted. Upload a PNG, JPEG, or WEBP image.")

    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        _validate_png_structure(raw_bytes)
        detected_mime = "image/png"
    elif raw_bytes.startswith(b"\xff\xd8\xff"):
        _validate_jpeg_structure(raw_bytes)
        detected_mime = "image/jpeg"
    elif len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        _validate_webp_structure(raw_bytes)
        detected_mime = "image/webp"
    else:
        raise ValueError("Unsupported or invalid image format. Only valid PNG, JPEG, and WEBP images are allowed.")

    if expected_ext is not None:
        ext_l = expected_ext.strip().lower().lstrip(".")
        mapped = _EXT_TO_MIME.get(ext_l)
        if not mapped:
            raise ValueError("Invalid file extension. Supported formats: PNG, JPG, JPEG, WEBP.")
        if mapped != detected_mime:
            raise ValueError("File extension does not match the actual image format.")

    if expected_mime is not None:
        declared = expected_mime.split(";", 1)[0].strip().lower()
        if declared and declared != detected_mime:
            raise ValueError("Declared MIME type does not match the actual image content.")

    return raw_bytes, detected_mime


def validate_report_card_upload(file_storage, *, max_bytes: int | None = None) -> tuple[bytes, str, str, str]:
    """
    Validate a Werkzeug FileStorage upload for WP3.
    Returns (raw_bytes, ext, detected_mime, sanitized_filename).
    Never trusts client-supplied MIME over server-detected MIME.
    """
    if not file_storage or not getattr(file_storage, "filename", None):
        raise ValueError("Please select an image file to upload.")

    original_name = str(file_storage.filename)
    ext = original_name.rsplit(".", 1)[1].lower() if "." in original_name else ""
    if ext not in _EXT_TO_MIME:
        raise ValueError("Invalid image format. Supported formats: PNG, JPG, JPEG, WEBP.")

    raw_bytes = file_storage.read()
    try:
        file_storage.seek(0)
    except Exception:
        pass

    _, detected_mime = validate_report_card_image_bytes(
        raw_bytes,
        expected_ext=ext,
        max_bytes=max_bytes,
    )

    # Reject explicitly spoofed client MIME headers (e.g., image/svg+xml or image/jpeg sent for a PNG)
    client_mime = (getattr(file_storage, "mimetype", None) or "").split(";", 1)[0].strip().lower()
    if client_mime and client_mime not in ("application/octet-stream", detected_mime):
        if not (client_mime == "image/jpg" and detected_mime == "image/jpeg"):
            raise ValueError("Uploaded file Content-Type does not match the actual image format.")

    safe_name = secure_filename(original_name) or f"asset.{ext}"
    return raw_bytes, ext, detected_mime, safe_name


def _preview_url_for(slot: str, ref: str | None, updated_at=None) -> str | None:
    if not ref:
        return None
    stamp = updated_at.isoformat() if updated_at else ""
    ver = hashlib.sha1(f"{ref}|{stamp}".encode("utf-8")).hexdigest()[:10]
    return f"/api/admin/report-card-assets/{slot}/image?v={ver}"


def serialize_report_card_assets(asset: SchoolReportCardAsset | None, school_id: int) -> dict[str, Any]:
    """
    Return safe API representation of a school's report-card assets.
    NEVER includes raw private Blob URLs or local filesystem paths.
    """
    def _slot_dict(slot: str) -> dict[str, Any]:
        if asset is None:
            return {
                "slot": slot,
                "has_image": False,
                "mime_type": None,
                "updated_at": None,
                "preview_url": None,
            }
        ref_col, mime_col, ts_col = _SLOT_COLUMNS[slot]
        ref = getattr(asset, ref_col)
        mime = getattr(asset, mime_col)
        ts = getattr(asset, ts_col)
        return {
            "slot": slot,
            "has_image": bool(ref),
            "mime_type": mime if ref else None,
            "updated_at": ts.isoformat() if (ref and ts) else None,
            "preview_url": _preview_url_for(slot, ref, ts),
        }

    return {
        "school_id": int(school_id),
        "assets": {
            "headteacher_signature": _slot_dict("headteacher_signature"),
            "school_stamp": _slot_dict("school_stamp"),
            "class_teacher_signature": _slot_dict("class_teacher_signature"),
        },
        "metadata": {
            "headteacher_name": (asset.headteacher_name or "") if asset else "",
            "headteacher_title": (asset.headteacher_title or "") if asset else "",
            "class_teacher_name": (asset.class_teacher_name or "") if asset else "",
            "class_teacher_title": (asset.class_teacher_title or "") if asset else "",
        },
        "updated_at": asset.updated_at.isoformat() if (asset and asset.updated_at) else None,
    }


def get_school_report_card_assets(school_id: int) -> dict[str, Any]:
    row = SchoolReportCardAsset.query.filter_by(school_id=int(school_id)).first()
    return serialize_report_card_assets(row, int(school_id))


def upload_or_replace_report_card_asset(
    school_id: int,
    slot: str,
    file_storage,
    *,
    actor_user=None,
) -> dict[str, Any]:
    """
    Validate, upload to private Blob (or local dev store), commit DB + ActivityLog,
    and only then best-effort delete the validated previous object.
    """
    clean_slot = validate_asset_slot(slot)
    raw_bytes, ext, detected_mime, safe_name = validate_report_card_upload(file_storage)
    max_bytes = _max_asset_bytes()

    stored = storage_service.upload_file(
        file_storage,
        school_id=int(school_id),
        category=REPORT_CARD_ASSET_CATEGORY,
        subpath=clean_slot,
        max_bytes=max_bytes,
        local_dir=_local_asset_dir(),
        allowed_extensions=set(_EXT_TO_MIME.keys()),
        forced_content_type=detected_mime,
    )
    new_ref = stored["stored_ref"]
    ref_col, mime_col, ts_col = _SLOT_COLUMNS[clean_slot]

    old_ref = None
    row = None
    for attempt in range(2):
        row = (
            SchoolReportCardAsset.query.filter_by(school_id=int(school_id))
            .with_for_update()
            .first()
        )
        created_new_row = row is None
        now = utc_now()
        if created_new_row:
            row = SchoolReportCardAsset(school_id=int(school_id), created_at=now, updated_at=now)
            db.session.add(row)

        old_ref = getattr(row, ref_col)
        had_previous = bool(old_ref)

        setattr(row, ref_col, new_ref)
        setattr(row, mime_col, detected_mime)
        setattr(row, ts_col, now)
        row.updated_at = now
        if actor_user is not None and getattr(actor_user, "id", None):
            row.updated_by_user_id = actor_user.id

        event_type = "report_card_asset_replaced" if had_previous else "report_card_asset_uploaded"
        action_word = "replaced" if had_previous else "uploaded"
        try:
            record_activity(
                "academic",
                event_type,
                f"Report-card asset '{clean_slot}' {action_word} ({detected_mime}, {len(raw_bytes)} bytes).",
                school_id=int(school_id),
                actor_user=actor_user,
                target_type="school_report_card_assets",
                target_id=str(int(school_id)),
                metadata={
                    "asset_slot": clean_slot,
                    "mime_type": detected_mime,
                    "file_size": len(raw_bytes),
                    "sanitized_filename": safe_name,
                    "had_previous_asset": had_previous,
                },
                commit=False,
            )
            db.session.commit()
            break
        except IntegrityError:
            db.session.rollback()
            if attempt == 0 and created_new_row:
                winner = SchoolReportCardAsset.query.filter_by(school_id=int(school_id)).first()
                if winner is not None:
                    if getattr(winner, ref_col):
                        # Same-slot concurrent first-row race: preserve winner's ref,
                        # clean up only this loser's newly uploaded object, return 409.
                        storage_service.delete_file(
                            new_ref,
                            local_dirs=_local_asset_dirs(),
                            school_id=int(school_id),
                            category=REPORT_CARD_ASSET_CATEGORY,
                            expected_subpath=clean_slot,
                        )
                        raise ReportCardAssetConflictError(
                            "Another administrator just uploaded this report-card asset. Please refresh and try again."
                        )
                    # Different slot created the row first: safely retry with FOR UPDATE on existing row.
                    continue
            storage_service.delete_file(
                new_ref,
                local_dirs=_local_asset_dirs(),
                school_id=int(school_id),
                category=REPORT_CARD_ASSET_CATEGORY,
                expected_subpath=clean_slot,
            )
            raise ReportCardAssetConflictError(
                "Concurrent report-card asset update conflict. Please retry."
            )
        except Exception:
            db.session.rollback()
            storage_service.delete_file(
                new_ref,
                local_dirs=_local_asset_dirs(),
                school_id=int(school_id),
                category=REPORT_CARD_ASSET_CATEGORY,
                expected_subpath=clean_slot,
            )
            raise

    if old_ref and old_ref != new_ref:
        storage_service.delete_file(
            old_ref,
            local_dirs=_local_asset_dirs(),
            school_id=int(school_id),
            category=REPORT_CARD_ASSET_CATEGORY,
            expected_subpath=clean_slot,
        )

    return serialize_report_card_assets(row, int(school_id))


def delete_report_card_asset(
    school_id: int,
    slot: str,
    *,
    actor_user=None,
) -> dict[str, Any]:
    clean_slot = validate_asset_slot(slot)
    ref_col, mime_col, ts_col = _SLOT_COLUMNS[clean_slot]

    row = (
        SchoolReportCardAsset.query.filter_by(school_id=int(school_id))
        .with_for_update()
        .first()
    )
    if row is None or not getattr(row, ref_col):
        return serialize_report_card_assets(row, int(school_id))

    old_ref = getattr(row, ref_col)
    old_mime = getattr(row, mime_col)
    now = utc_now()

    setattr(row, ref_col, None)
    setattr(row, mime_col, None)
    setattr(row, ts_col, None)
    row.updated_at = now
    if actor_user is not None and getattr(actor_user, "id", None):
        row.updated_by_user_id = actor_user.id

    record_activity(
        "academic",
        "report_card_asset_deleted",
        f"Report-card asset '{clean_slot}' deleted.",
        school_id=int(school_id),
        actor_user=actor_user,
        target_type="school_report_card_assets",
        target_id=str(int(school_id)),
        metadata={
            "asset_slot": clean_slot,
            "previous_mime_type": old_mime,
            "had_previous_asset": True,
        },
        commit=False,
    )
    db.session.commit()

    storage_service.delete_file(
        old_ref,
        local_dirs=_local_asset_dirs(),
        school_id=int(school_id),
        category=REPORT_CARD_ASSET_CATEGORY,
        expected_subpath=clean_slot,
    )

    return serialize_report_card_assets(row, int(school_id))


def update_report_card_metadata(
    school_id: int,
    payload: dict[str, Any],
    *,
    actor_user=None,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Invalid metadata payload.")

    allowed_fields = (
        "headteacher_name",
        "headteacher_title",
        "class_teacher_name",
        "class_teacher_title",
    )

    # Validate payload fields up front before touching the DB
    cleaned_updates: dict[str, str | None] = {}
    for field in allowed_fields:
        if field not in payload:
            continue
        raw_val = payload.get(field)
        if raw_val is None:
            cleaned = None
        else:
            if not isinstance(raw_val, str):
                raise ValueError(f"Field '{field}' must be text.")
            cleaned = raw_val.strip()
            if len(cleaned) > 120:
                raise ValueError(f"Field '{field}' must be 120 characters or fewer.")
            cleaned = cleaned or None
        cleaned_updates[field] = cleaned

    row = None
    for attempt in range(2):
        row = (
            SchoolReportCardAsset.query.filter_by(school_id=int(school_id))
            .with_for_update()
            .first()
        )
        created_new_row = row is None
        now = utc_now()
        if created_new_row:
            row = SchoolReportCardAsset(school_id=int(school_id), created_at=now, updated_at=now)
            db.session.add(row)

        changed_fields: list[str] = []
        for field, cleaned in cleaned_updates.items():
            if getattr(row, field) != cleaned:
                setattr(row, field, cleaned)
                changed_fields.append(field)

        row.updated_at = now
        if actor_user is not None and getattr(actor_user, "id", None):
            row.updated_by_user_id = actor_user.id

        try:
            if changed_fields:
                record_activity(
                    "academic",
                    "report_card_asset_metadata_updated",
                    f"Report-card signature metadata updated ({', '.join(changed_fields)}).",
                    school_id=int(school_id),
                    actor_user=actor_user,
                    target_type="school_report_card_assets",
                    target_id=str(int(school_id)),
                    metadata={"changed_fields": changed_fields},
                    commit=False,
                )
            db.session.commit()
            break
        except IntegrityError:
            db.session.rollback()
            if attempt == 0 and created_new_row:
                if SchoolReportCardAsset.query.filter_by(school_id=int(school_id)).first() is not None:
                    continue
            raise ReportCardAssetConflictError(
                "Concurrent report-card metadata update conflict. Please retry."
            )

    return serialize_report_card_assets(row, int(school_id))


def fetch_report_card_asset_bytes(school_id: int, slot: str) -> tuple[bytes, str]:
    """
    Securely retrieve and revalidate a school's report-card asset image bytes
    for authenticated admin preview streaming.
    """
    clean_slot = validate_asset_slot(slot)
    ref_col, mime_col, _ = _SLOT_COLUMNS[clean_slot]

    row = SchoolReportCardAsset.query.filter_by(school_id=int(school_id)).first()
    if row is None:
        raise storage_service.StorageFileNotFoundError("Asset not configured.")
    ref = getattr(row, ref_col)
    if not ref:
        raise storage_service.StorageFileNotFoundError("Asset not configured.")

    buf, _ = storage_service.download_file(
        ref,
        local_dirs=_local_asset_dirs(),
        school_id=int(school_id),
        category=REPORT_CARD_ASSET_CATEGORY,
        expected_subpath=clean_slot,
    )
    raw = buf.read()
    expected_mime = getattr(row, mime_col)
    _, detected_mime = validate_report_card_image_bytes(raw, expected_mime=expected_mime)
    return raw, detected_mime


def load_report_card_render_assets(school_id: int) -> dict[str, Any]:
    """
    Load validated base64 data URIs and display labels for report-card PDF/print rendering.
    Degrades independently per slot on missing, invalid, or unreachable assets.
    Never exposes raw Blob URLs or logs sensitive details.
    """
    result: dict[str, Any] = {
        "headteacher_signature_uri": None,
        "headteacher_name": "",
        "headteacher_title": "",
        "school_stamp_uri": None,
        "class_teacher_signature_uri": None,
        "class_teacher_name": "",
        "class_teacher_title": "",
    }
    if not school_id:
        return result

    row = SchoolReportCardAsset.query.filter_by(school_id=int(school_id)).first()
    if row is None:
        return result

    result["headteacher_name"] = (row.headteacher_name or "").strip()
    result["headteacher_title"] = (row.headteacher_title or "").strip()
    result["class_teacher_name"] = (row.class_teacher_name or "").strip()
    result["class_teacher_title"] = (row.class_teacher_title or "").strip()

    slot_uri_keys = (
        ("headteacher_signature", "headteacher_signature_uri"),
        ("school_stamp", "school_stamp_uri"),
        ("class_teacher_signature", "class_teacher_signature_uri"),
    )

    for slot, uri_key in slot_uri_keys:
        ref_col, mime_col, _ = _SLOT_COLUMNS[slot]
        ref = getattr(row, ref_col)
        if not ref:
            continue
        try:
            buf, _ = storage_service.download_file(
                ref,
                local_dirs=_local_asset_dirs(),
                school_id=int(school_id),
                category=REPORT_CARD_ASSET_CATEGORY,
                expected_subpath=slot,
            )
            raw = buf.read()
            expected_mime = getattr(row, mime_col)
            _, detected_mime = validate_report_card_image_bytes(raw, expected_mime=expected_mime)
            b64 = base64.b64encode(raw).decode("ascii")
            result[uri_key] = f"data:{detected_mime};base64,{b64}"
        except Exception as exc:
            logger.warning(
                "report_card_asset_render_degraded school_id=%s slot=%s error_type=%s",
                int(school_id),
                slot,
                type(exc).__name__,
            )
            result[uri_key] = None

    return result
