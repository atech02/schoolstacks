"""
services/storage_service.py — Persistent Private Object Storage Service (Vercel Blob v12).

Architecture (verified against official @vercel/blob protocol v12):
- API Endpoint: https://vercel.com/api/blob
  - PUT  /?pathname=<encoded>        (private upload)
  - POST /delete                     (delete by URL list)
  - GET  ?url=<encoded_blob_url>     (head/metadata verification)
  - GET  <private_blob_url>          (authenticated private download via Bearer token)
- Required Headers:
  - Authorization: Bearer <BLOB_READ_WRITE_TOKEN>
  - x-api-version: 12
  - x-vercel-blob-access: private
  - x-vercel-blob-store-id: <store_id>
- Large File Uploads (> 4.0 MB, bypassing Vercel's 4.5 MB serverless body limit):
  - Server generates a short-lived, narrowly scoped `vercel_blob_client_<storeId>_...`
    HMAC-SHA256 client upload token locked to exact pathname, max size, content type,
    and private access. BLOB_READ_WRITE_TOKEN is NEVER exposed to the browser.
  - Browser uploads directly to Vercel Blob, then calls the authenticated Flask
    completion endpoint, which verifies the object server-side before committing DB metadata.
- Local dev / unit test mode:
  - When BLOB_READ_WRITE_TOKEN is unset and not running on Vercel (`VERCEL=1`),
    stores files under the configured local upload directory.
"""
import base64
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import os
import secrets
import time
from urllib.parse import urlencode, urlparse
import requests
from flask import current_app
from werkzeug.utils import secure_filename

logger = logging.getLogger(__name__)

VERCEL_BLOB_API_URL = "https://vercel.com/api/blob"
VERCEL_BLOB_API_VERSION = "12"
SERVER_DIRECT_UPLOAD_SAFE_LIMIT = 4 * 1024 * 1024  # 4 MB safe threshold below Vercel's 4.5 MB limit


class StorageError(Exception):
    """Base error for object storage failures."""


class StorageConfigurationError(StorageError):
    """Raised when persistent object storage is required but not configured."""


class StorageFileNotFoundError(StorageError):
    """Raised when a requested file/object does not exist in storage."""


def is_blob_url(stored_ref: str | None) -> bool:
    """Return True if stored_ref is a remote Vercel Blob URL."""
    if not stored_ref:
        return False
    return stored_ref.startswith("https://") or stored_ref.startswith("http://")


def _get_blob_token() -> str:
    return (
        current_app.config.get("BLOB_READ_WRITE_TOKEN")
        or os.environ.get("BLOB_READ_WRITE_TOKEN")
        or ""
    ).strip()


def _parse_store_id(token: str) -> str:
    """Extract store ID from BLOB_READ_WRITE_TOKEN (`vercel_blob_rw_<storeId>_...`) or BLOB_STORE_ID."""
    if token:
        parts = token.split("_")
        if len(parts) >= 4 and parts[3]:
            return parts[3]
    env_store = (
        current_app.config.get("BLOB_STORE_ID")
        or os.environ.get("BLOB_STORE_ID")
        or ""
    ).strip()
    if env_store.startswith("store_"):
        return env_store[len("store_"):]
    return env_store


def _get_blob_api_url() -> str:
    return (
        current_app.config.get("VERCEL_BLOB_API_URL")
        or os.environ.get("VERCEL_BLOB_API_URL")
        or VERCEL_BLOB_API_URL
    ).rstrip("/")


def is_vercel_blob_enabled() -> bool:
    """True when Vercel Blob private storage is configured and active."""
    return bool(_get_blob_token())


def _is_vercel_runtime() -> bool:
    return bool(os.environ.get("VERCEL")) and not current_app.config.get("TESTING")


def _safe_filename(original_name: str, max_len: int = 72) -> str:
    clean = secure_filename(original_name or "file") or "file"
    if len(clean) <= max_len:
        return clean
    base, ext = os.path.splitext(clean)
    return f"{base[: max(1, max_len - len(ext))]}{ext}"


def build_object_pathname(
    school_id: int,
    category: str,
    original_name: str,
    *,
    subpath: str | None = None,
) -> str:
    """
    Build a deterministic, tenant-isolated object pathname:
      schools/<school_id>/<category>[/<subpath>]/<timestamp>_<safe_filename>
    """
    safe_cat = secure_filename(category) or "files"
    safe_name = _safe_filename(original_name)
    ts = int(time.time())
    if subpath:
        clean_parts = [secure_filename(p) for p in subpath.strip("/").split("/") if p.strip()]
        clean_parts = [p for p in clean_parts if p and p not in (".", "..")]
        if clean_parts:
            return f"schools/{int(school_id)}/{safe_cat}/{'/'.join(clean_parts)}/{ts}_{safe_name}"
    return f"schools/{int(school_id)}/{safe_cat}/{ts}_{safe_name}"


def validate_submission_content(raw_bytes: bytes, ext: str) -> None:
    """
    Verify file magic bytes match the declared extension for student assignment submissions
    to block disguised executables, scripts, HTML, or SVG payloads.
    """
    ext_l = (ext or "").lower()
    if not raw_bytes:
        raise ValueError("Uploaded file is empty.")

    if ext_l == "pdf":
        if not raw_bytes.startswith(b"%PDF-"):
            raise ValueError("Uploaded PDF file is invalid or corrupted (missing PDF header).")
    elif ext_l == "png":
        if not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Uploaded PNG file is invalid or corrupted.")
    elif ext_l in ("jpg", "jpeg"):
        if not raw_bytes.startswith(b"\xff\xd8\xff"):
            raise ValueError("Uploaded JPEG file is invalid or corrupted.")
    elif ext_l in ("docx", "pptx", "xlsx", "zip"):
        if not (raw_bytes.startswith(b"PK\x03\x04") or raw_bytes.startswith(b"PK\x05\x06")):
            raise ValueError(f"Uploaded .{ext_l} file does not have a valid document/archive signature.")
    elif ext_l in ("doc", "ppt", "xls"):
        is_ole = raw_bytes.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        is_zip = raw_bytes.startswith(b"PK\x03\x04")
        if not (is_ole or is_zip):
            raise ValueError(f"Uploaded .{ext_l} file does not have a valid Microsoft Office signature.")


def _extract_blob_error_detail(resp) -> tuple[str, str]:
    """
    Safely parse Vercel Blob error response without ever exposing secrets/tokens.
    Returns (error_code, sanitized_user_message).
    """
    code = ""
    raw_msg = ""
    try:
        payload = resp.json()
        err_obj = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(err_obj, dict):
            code = str(err_obj.get("code") or "")
            raw_msg = str(err_obj.get("message") or "")
        elif isinstance(payload, dict):
            code = str(payload.get("code") or "")
            raw_msg = str(payload.get("message") or "")
    except Exception:
        raw_msg = (getattr(resp, "text", "") or "")[:200]

    # Strip anything that looks like a bearer token
    if "vercel_blob_" in raw_msg or "Bearer " in raw_msg:
        raw_msg = "Storage authentication or request validation error."

    status = getattr(resp, "status_code", 0)
    if status in (401, 403):
        return code or "access_denied", "Storage authentication failed. Please contact your system administrator."
    if status == 413:
        return code or "file_too_large", "The selected file exceeds the maximum allowed upload size."
    if status == 429:
        return code or "rate_limited", "Storage service is temporarily busy. Please retry in a moment."
    if status == 400:
        if raw_msg:
            return code or "bad_request", f"File upload rejected by storage: {raw_msg[:180]}"
        return code or "bad_request", "File upload request was rejected by storage. Please check the file format and try again."
    return code or f"http_{status}", "Persistent storage is temporarily unavailable. Please try again."


def _build_api_headers(token: str, store_id: str, extra: dict | None = None) -> dict:
    req_id = f"{store_id or 'blob'}:{int(time.time() * 1000)}:{secrets.token_hex(4)}"
    headers = {
        "Authorization": f"Bearer {token}",
        "x-api-version": VERCEL_BLOB_API_VERSION,
        "x-api-blob-request-id": req_id,
        "x-api-blob-request-attempt": "0",
    }
    if store_id:
        headers["x-vercel-blob-store-id"] = store_id
    if extra:
        headers.update(extra)
    return headers


def validate_upload_metadata(
    filename: str,
    file_size: int | None,
    *,
    max_bytes: int = 15 * 1024 * 1024,
    allowed_extensions: set[str] | None = None,
) -> tuple[str, str]:
    """Validate filename extension and file size; return (ext, content_type)."""
    if not filename:
        raise ValueError("A file attachment is required.")
    ext = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    allowed = allowed_extensions if allowed_extensions is not None else current_app.config.get("ALLOWED_EXTENSIONS", set())
    if not ext or ext not in allowed:
        raise ValueError(
            "Attachment type not allowed. Supported formats: "
            + ", ".join(sorted(e.upper() for e in allowed))
            + "."
        )
    if file_size is not None:
        if file_size <= 0:
            raise ValueError("Uploaded file is empty.")
        if file_size > max_bytes:
            limit_mb = round(max_bytes / (1024 * 1024))
            raise ValueError(f"File size exceeds the {limit_mb} MB limit.")
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return ext, content_type


def upload_file(
    file_storage,
    *,
    school_id: int,
    category: str,
    max_bytes: int = 15 * 1024 * 1024,
    local_dir: str | None = None,
    allowed_extensions: set[str] | None = None,
    subpath: str | None = None,
    validate_content: bool = False,
    forced_content_type: str | None = None,
) -> dict:
    """
    Validate and upload a Werkzeug FileStorage object to persistent Private Vercel Blob
    (or local storage in non-Vercel dev/test environments).
    """
    if not file_storage or not getattr(file_storage, "filename", None):
        raise ValueError("A file attachment is required.")

    original_name = file_storage.filename
    raw_bytes = file_storage.read()
    file_size = len(raw_bytes)
    try:
        file_storage.seek(0)
    except Exception:
        pass

    ext, guessed_ctype = validate_upload_metadata(
        original_name,
        file_size,
        max_bytes=max_bytes,
        allowed_extensions=allowed_extensions,
    )
    if validate_content:
        validate_submission_content(raw_bytes, ext)
    content_type = (
        forced_content_type
        or getattr(file_storage, "mimetype", None)
        or guessed_ctype
        or "application/octet-stream"
    )
    pathname = build_object_pathname(school_id, category, original_name, subpath=subpath)

    token = _get_blob_token()
    if token:
        stored_url = _put_vercel_blob_private(
            pathname=pathname,
            data=raw_bytes,
            content_type=content_type,
            token=token,
        )
        return {
            "stored_ref": stored_url,
            "original_name": original_name,
            "content_type": content_type,
            "ext": ext,
            "file_size": file_size,
            "backend": "vercel_blob",
        }

    if _is_vercel_runtime():
        raise StorageConfigurationError(
            "Persistent object storage is not configured. Set BLOB_READ_WRITE_TOKEN in Vercel environment variables."
        )

    # Local dev / test fallback
    base_dir = local_dir or current_app.config.get("UPLOAD_FOLDER") or "/tmp/uploads"
    full_path = os.path.join(base_dir, pathname.replace("/", os.sep))
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, "wb") as f:
        f.write(raw_bytes)

    return {
        "stored_ref": pathname,
        "original_name": original_name,
        "content_type": content_type,
        "ext": ext,
        "file_size": file_size,
        "backend": "local",
    }


def _put_vercel_blob_private(*, pathname: str, data: bytes, content_type: str, token: str) -> str:
    """
    Upload bytes to a PRIVATE Vercel Blob store using the official v12 REST API:
      PUT https://vercel.com/api/blob/?pathname=<encoded>
      Headers: Authorization, x-api-version: 12, x-vercel-blob-access: private,
               x-vercel-blob-store-id, x-content-type, x-add-random-suffix: 1
    """
    api_base = _get_blob_api_url()
    store_id = _parse_store_id(token)
    query = urlencode({"pathname": pathname.lstrip("/")})
    url = f"{api_base}/?{query}"

    headers = _build_api_headers(
        token,
        store_id,
        extra={
            "x-vercel-blob-access": "private",
            "x-content-type": content_type,
            "x-add-random-suffix": "1",
        },
    )

    try:
        resp = requests.put(url, data=data, headers=headers, timeout=30, allow_redirects=False)
    except requests.RequestException as exc:
        logger.error(
            "storage_op=upload_private filename=%s size=%s content_type=%s status=network_error error=%s",
            os.path.basename(pathname),
            len(data),
            content_type,
            type(exc).__name__,
        )
        raise StorageError("Unable to reach persistent file storage. Please try again.") from exc

    vercel_req_id = getattr(resp, "headers", {}).get("x-vercel-id", "") if hasattr(resp, "headers") else ""
    if 300 <= resp.status_code < 400:
        logger.error(
            "storage_op=upload_private filename=%s http_status=%s error_code=redirect_blocked",
            os.path.basename(pathname),
            resp.status_code,
        )
        raise StorageError("Unexpected redirect from persistent file storage.")
    if resp.status_code not in (200, 201):
        err_code, user_msg = _extract_blob_error_detail(resp)
        logger.error(
            "storage_op=upload_private filename=%s size=%s content_type=%s http_status=%s error_code=%s vercel_request_id=%s detail=%s",
            os.path.basename(pathname),
            len(data),
            content_type,
            resp.status_code,
            err_code,
            vercel_req_id,
            user_msg,
        )
        raise StorageError(user_msg)

    try:
        payload = resp.json()
        blob_url = payload.get("url")
    except ValueError as exc:
        raise StorageError("Invalid response from persistent file storage.") from exc

    if not blob_url:
        raise StorageError("Persistent storage did not return an object reference.")

    logger.info(
        "storage_op=upload_private filename=%s size=%s content_type=%s http_status=%s vercel_request_id=%s result=ok",
        os.path.basename(pathname),
        len(data),
        content_type,
        resp.status_code,
        vercel_req_id,
    )
    return blob_url


def generate_client_upload_token(
    *,
    school_id: int,
    category: str,
    filename: str,
    file_size: int,
    content_type: str | None = None,
    max_bytes: int = 15 * 1024 * 1024,
    ttl_seconds: int = 120,
    allowed_extensions: set[str] | None = None,
    subpath: str | None = None,
) -> dict:
    """
    Generate a short-lived, narrowly scoped Vercel Blob client upload token
    (`vercel_blob_client_<storeId>_...`) for direct browser-to-Blob uploads of files
    larger than Vercel's 4.5 MB serverless request-body limit.

    NEVER returns BLOB_READ_WRITE_TOKEN.
    """
    ext, guessed_ctype = validate_upload_metadata(
        filename,
        file_size,
        max_bytes=max_bytes,
        allowed_extensions=allowed_extensions,
    )
    resolved_ctype = (content_type or guessed_ctype or "application/octet-stream").strip()
    pathname = build_object_pathname(school_id, category, filename, subpath=subpath)

    token = _get_blob_token()
    if not token:
        raise StorageConfigurationError(
            "Persistent object storage is not configured for direct client uploads."
        )

    store_id = _parse_store_id(token)
    if not store_id:
        raise StorageConfigurationError("Invalid Blob storage token configuration.")

    valid_until_ms = int((time.time() + ttl_seconds) * 1000)
    token_payload_obj = {
        "pathname": pathname,
        "validUntil": valid_until_ms,
        "maximumSizeInBytes": int(max_bytes),
        "allowedContentTypes": [resolved_ctype],
        "addRandomSuffix": True,
        "allowOverwrite": False,
    }
    payload_b64 = base64.b64encode(
        json.dumps(token_payload_obj, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    signature_hex = hmac.new(
        token.encode("utf-8"),
        payload_b64.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    inner = f"{signature_hex}.{payload_b64}".encode("utf-8")
    client_token = f"vercel_blob_client_{store_id}_{base64.b64encode(inner).decode('ascii')}"

    api_base = _get_blob_api_url()
    upload_url = f"{api_base}/?{urlencode({'pathname': pathname})}"

    logger.info(
        "storage_op=generate_client_token filename=%s size=%s content_type=%s ttl=%ss",
        os.path.basename(pathname),
        file_size,
        resolved_ctype,
        ttl_seconds,
    )
    return {
        "client_token": client_token,
        "upload_url": upload_url,
        "pathname": pathname,
        "store_id": store_id,
        "api_version": VERCEL_BLOB_API_VERSION,
        "access": "private",
        "content_type": resolved_ctype,
        "ext": ext,
        "max_bytes": max_bytes,
    }


def verify_private_blob(
    blob_url: str,
    *,
    school_id: int,
    category: str,
    max_bytes: int = 15 * 1024 * 1024,
    expected_subpath: str | None = None,
) -> dict:
    """
    Server-side verification of a client-uploaded private Vercel Blob before persisting
    metadata to PostgreSQL. Enforces:
      - Private store hostname (*.private.blob.vercel-storage.com + configured store ID match)
      - Path traversal rejection
      - Tenant-isolated (and optional assignment/student-scoped) pathname prefix
      - Object actually exists in the configured private Blob store via server-side metadata check
      - Size <= max_bytes
    """
    if not is_blob_url(blob_url):
        raise ValueError("Invalid uploaded file reference.")

    parsed = urlparse(blob_url)
    host = (parsed.hostname or "").lower()
    if not host.endswith(".private.blob.vercel-storage.com"):
        raise ValueError("Uploaded file must reside in private Vercel Blob storage.")

    raw_path = parsed.path or ""
    if ".." in raw_path or "%2e" in raw_path.lower() or "//" in raw_path:
        raise ValueError("Uploaded file path is invalid.")

    expected_prefix = f"/schools/{int(school_id)}/{secure_filename(category)}/"
    if expected_subpath:
        clean_parts = [secure_filename(p) for p in expected_subpath.strip("/").split("/") if p.strip()]
        clean_parts = [p for p in clean_parts if p and p not in (".", "..")]
        if clean_parts:
            expected_prefix = f"{expected_prefix}{'/'.join(clean_parts)}/"
    if not raw_path.startswith(expected_prefix):
        raise ValueError("Uploaded file path does not match your authorized workspace and resource scope.")

    token = _get_blob_token()
    if not token:
        raise StorageConfigurationError("BLOB_READ_WRITE_TOKEN is required to verify uploaded files.")

    store_id = _parse_store_id(token)
    if store_id and not host.startswith(f"{store_id.lower()}."):
        raise ValueError("Uploaded file does not belong to the configured private Blob store.")
    api_base = _get_blob_api_url()
    head_url = f"{api_base}?{urlencode({'url': blob_url})}"
    headers = _build_api_headers(token, store_id)

    try:
        resp = requests.get(head_url, headers=headers, timeout=20, allow_redirects=False)
    except requests.RequestException as exc:
        logger.error("storage_op=verify_private status=network_error error=%s", type(exc).__name__)
        raise StorageError("Unable to verify uploaded file with persistent storage.") from exc

    if 300 <= resp.status_code < 400:
        logger.error("storage_op=verify_private http_status=%s error_code=redirect_blocked", resp.status_code)
        raise StorageError("Unexpected redirect from persistent storage.")
    if resp.status_code == 404:
        raise StorageFileNotFoundError("Uploaded file could not be found in private storage.")
    if resp.status_code != 200:
        err_code, user_msg = _extract_blob_error_detail(resp)
        logger.error(
            "storage_op=verify_private http_status=%s error_code=%s detail=%s",
            resp.status_code,
            err_code,
            user_msg,
        )
        raise StorageError(user_msg)

    meta = resp.json()
    size = int(meta.get("size") or 0)
    if size <= 0:
        raise ValueError("Uploaded file is empty.")
    if size > max_bytes:
        delete_file(blob_url)
        limit_mb = round(max_bytes / (1024 * 1024))
        raise ValueError(f"Uploaded file exceeds the {limit_mb} MB limit.")

    return {
        "stored_ref": meta.get("url") or blob_url,
        "pathname": meta.get("pathname") or parsed.path.lstrip("/"),
        "file_size": size,
        "content_type": meta.get("contentType") or "application/octet-stream",
    }


def _default_local_dirs() -> list[str]:
    dirs = [
        current_app.config.get("CLASSROOM_NOTES_UPLOAD"),
        current_app.config.get("UPLOAD_FOLDER"),
        current_app.config.get("ASSIGNMENT_UPLOAD"),
        current_app.config.get("SUBMISSION_UPLOAD"),
        current_app.config.get("AVATAR_UPLOAD"),
        current_app.config.get("REPORT_CARD_ASSETS_UPLOAD"),
    ]
    return [d for d in dirs if d]


def _validate_private_blob_destination(blob_url: str) -> tuple[str, str]:
    """
    Ensure a remote Blob URL is a valid HTTPS URL pointing to the configured
    private Vercel Blob store before ever sending BLOB_READ_WRITE_TOKEN.
    Enforces exact store-ID hostname match and rejects percent-encoded or
    ambiguous path traversal sequences.
    Returns (host, raw_path).
    """
    import re
    from urllib.parse import unquote

    if not blob_url or any(ord(ch) < 32 or ch in ("\x7f", "\\") for ch in blob_url):
        raise ValueError("Invalid stored file reference.")

    parsed = urlparse(blob_url)
    if (parsed.scheme or "").lower() != "https":
        raise ValueError("Private storage references must use HTTPS.")
    if parsed.username or parsed.password:
        raise ValueError("Private storage references must not contain credentials.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid port in storage reference.") from exc
    if port not in (None, 443):
        raise ValueError("Private storage references must use standard HTTPS port 443.")
    if parsed.query or parsed.fragment:
        raise ValueError("Unexpected query or fragment in private storage reference.")

    host = (parsed.hostname or "").lower()
    suffix = ".private.blob.vercel-storage.com"
    if not host.endswith(suffix):
        raise ValueError("Storage reference does not belong to private Vercel Blob storage.")

    prefix_label = host[: -len(suffix)]
    if not prefix_label or "." in prefix_label or not re.fullmatch(r"[a-z0-9-]+", prefix_label):
        raise ValueError("Storage reference hostname is malformed or contains unexpected subdomains.")

    token = _get_blob_token()
    store_id = _parse_store_id(token)
    if store_id:
        expected_host = f"{store_id.lower()}{suffix}"
        if host != expected_host:
            raise ValueError("Storage reference does not match the configured private Blob store.")

    raw_path = parsed.path or ""
    if not raw_path or not raw_path.startswith("/"):
        raise ValueError("Storage reference path is invalid.")
    # Canonical Vercel Blob paths never require percent-encoding; reject '%' to block
    # %2f, %5c, %2e, and double-encoding (%25) traversal ambiguity.
    if "%" in raw_path or "\\" in raw_path or "//" in raw_path:
        raise ValueError("Storage reference path contains disallowed encoding or separators.")
    if unquote(raw_path) != raw_path:
        raise ValueError("Storage reference path is not in canonical form.")
    segments = raw_path.split("/")
    if any(seg in (".", "..") for seg in segments):
        raise ValueError("Storage reference path contains disallowed dot segments.")

    return host, raw_path


def validate_school_blob_ref(
    stored_ref: str | None,
    school_id: int,
    category: str,
    *,
    expected_subpath: str | None = None,
    local_dirs: list[str] | None = None,
) -> str:
    """
    Validate that `stored_ref` belongs strictly to `school_id` and `category`
    (and optional `expected_subpath`) before any authenticated Blob or local
    download/deletion operation.
    """
    from urllib.parse import unquote

    if not stored_ref or not isinstance(stored_ref, str):
        raise ValueError("Storage reference is missing.")
    ref = stored_ref.strip()
    if not ref or any(ord(ch) < 32 or ch in ("\x7f", "\\") for ch in ref):
        raise ValueError("Storage reference contains invalid characters.")

    safe_cat = secure_filename(category)
    if not safe_cat:
        raise ValueError("Invalid storage category.")

    rel_prefix = f"schools/{int(school_id)}/{safe_cat}/"
    if expected_subpath:
        clean_parts = [secure_filename(p) for p in expected_subpath.strip("/").split("/") if p.strip()]
        clean_parts = [p for p in clean_parts if p and p not in (".", "..")]
        if not clean_parts:
            raise ValueError("Invalid storage subpath.")
        rel_prefix = f"{rel_prefix}{'/'.join(clean_parts)}/"

    if is_blob_url(ref):
        _, raw_path = _validate_private_blob_destination(ref)
        expected_blob_prefix = f"/{rel_prefix}"
        if not raw_path.startswith(expected_blob_prefix) or len(raw_path) <= len(expected_blob_prefix):
            raise ValueError("Storage reference does not match authorized school and category scope.")
        return ref

    # Local dev / test reference validation
    if ref.startswith("/") or (len(ref) >= 2 and ref[0].isalpha() and ref[1] == ":"):
        raise ValueError("Absolute filesystem paths are not permitted as storage references.")
    if "%" in ref or "//" in ref or unquote(ref) != ref:
        raise ValueError("Encoded or non-canonical paths are not permitted in storage references.")
    if any(seg in (".", "..") for seg in ref.split("/")):
        raise ValueError("Path traversal is not permitted in storage references.")
    if not ref.startswith(rel_prefix) or len(ref) <= len(rel_prefix):
        raise ValueError("Local storage reference does not match authorized school and category scope.")

    candidate_dirs = [d for d in (local_dirs or []) if d] or _default_local_dirs()
    for root in candidate_dirs:
        root_real = os.path.realpath(root)
        target_real = os.path.realpath(os.path.join(root_real, ref.replace("/", os.sep)))
        try:
            if os.path.commonpath([root_real, target_real]) == root_real and target_real != root_real:
                return ref
        except ValueError:
            continue

    raise ValueError("Local storage reference resolves outside configured upload directories.")


def download_file(
    stored_ref: str,
    *,
    local_dirs: list[str] | None = None,
    school_id: int | None = None,
    category: str | None = None,
    expected_subpath: str | None = None,
) -> tuple[io.BytesIO, str]:
    """
    Fetch file bytes from Private Vercel Blob (using server-side Bearer auth)
    or local storage (for dev/test or legacy local paths).

    Never exposes raw private URLs to clients.
    """
    if not stored_ref:
        raise StorageFileNotFoundError("No file reference recorded.")

    if school_id is not None and category is not None:
        stored_ref = validate_school_blob_ref(
            stored_ref,
            school_id,
            category,
            expected_subpath=expected_subpath,
            local_dirs=local_dirs,
        )

    if is_blob_url(stored_ref):
        _validate_private_blob_destination(stored_ref)
        token = _get_blob_token()
        if not token:
            raise StorageConfigurationError(
                "BLOB_READ_WRITE_TOKEN is required to download private stored files."
            )
        store_id = _parse_store_id(token)
        headers = _build_api_headers(token, store_id)
        try:
            resp = requests.get(stored_ref, headers=headers, timeout=30, allow_redirects=False)
        except requests.RequestException as exc:
            logger.error("storage_op=download_private status=network_error error=%s", type(exc).__name__)
            raise StorageError("Unable to retrieve file from persistent storage.") from exc

        if 300 <= resp.status_code < 400:
            logger.error("storage_op=download_private http_status=%s error_code=redirect_blocked", resp.status_code)
            raise StorageError("Unexpected redirect from persistent storage.")
        if resp.status_code == 404:
            raise StorageFileNotFoundError("Requested file was not found in persistent storage.")
        if resp.status_code != 200:
            err_code, user_msg = _extract_blob_error_detail(resp)
            logger.error(
                "storage_op=download_private http_status=%s error_code=%s detail=%s",
                resp.status_code,
                err_code,
                user_msg,
            )
            raise StorageError(user_msg)

        content_type = resp.headers.get("Content-Type", "application/octet-stream")
        return io.BytesIO(resp.content), content_type

    # Local dev / test / legacy filesystem lookup (strictly confined to configured upload roots)
    candidate_dirs = [d for d in (local_dirs or []) if d]
    if not candidate_dirs:
        candidate_dirs = _default_local_dirs()

    normalized_ref = stored_ref.lstrip("/\\")
    for root in candidate_dirs:
        root_abs = os.path.abspath(root)
        target_abs = os.path.abspath(os.path.join(root_abs, normalized_ref.replace("/", os.sep)))
        if not target_abs.startswith(root_abs + os.sep) and target_abs != root_abs:
            continue
        if os.path.isfile(target_abs):
            with open(target_abs, "rb") as f:
                raw = f.read()
            ctype = mimetypes.guess_type(target_abs)[0] or "application/octet-stream"
            return io.BytesIO(raw), ctype

    raise StorageFileNotFoundError("File not found in storage.")


def delete_file(
    stored_ref: str | None,
    *,
    local_dirs: list[str] | None = None,
    school_id: int | None = None,
    category: str | None = None,
    expected_subpath: str | None = None,
) -> bool:
    """
    Delete a file from Private Vercel Blob (`POST https://vercel.com/api/blob/delete`)
    or local storage. Logs cleanup failures safely for retry without crashing DB transactions.
    """
    if not stored_ref:
        return True

    if school_id is not None and category is not None:
        try:
            stored_ref = validate_school_blob_ref(
                stored_ref,
                school_id,
                category,
                expected_subpath=expected_subpath,
                local_dirs=local_dirs,
            )
        except ValueError:
            logger.warning(
                "storage_op=delete_blocked school_id=%s category=%s reason=invalid_or_cross_tenant_ref",
                school_id,
                category,
            )
            return False

    if is_blob_url(stored_ref):
        try:
            _validate_private_blob_destination(stored_ref)
        except ValueError:
            logger.warning("storage_op=delete_private result=blocked reason=invalid_blob_destination")
            return False
        token = _get_blob_token()
        if not token:
            logger.warning("storage_op=delete_private result=skipped reason=missing_token")
            return False
        store_id = _parse_store_id(token)
        api_base = _get_blob_api_url()
        url = f"{api_base}/delete"
        headers = _build_api_headers(token, store_id, extra={"Content-Type": "application/json"})
        try:
            resp = requests.post(
                url,
                json={"urls": [stored_ref]},
                headers=headers,
                timeout=20,
                allow_redirects=False,
            )
            if 300 <= resp.status_code < 400:
                logger.warning("storage_op=delete_private http_status=%s error_code=redirect_blocked", resp.status_code)
                return False
            if resp.status_code in (200, 204, 404):
                logger.info("storage_op=delete_private http_status=%s result=ok", resp.status_code)
                return True
            err_code, user_msg = _extract_blob_error_detail(resp)
            logger.warning(
                "storage_op=delete_private http_status=%s error_code=%s detail=%s",
                resp.status_code,
                err_code,
                user_msg,
            )
            return False
        except requests.RequestException as exc:
            logger.warning("storage_op=delete_private status=network_error error=%s", type(exc).__name__)
            return False

    # Local dev / test delete
    candidate_dirs = [d for d in (local_dirs or []) if d]
    if not candidate_dirs:
        candidate_dirs = _default_local_dirs()

    normalized_ref = stored_ref.lstrip("/\\")
    for root in candidate_dirs:
        root_abs = os.path.abspath(root)
        target_abs = os.path.abspath(os.path.join(root_abs, normalized_ref.replace("/", os.sep)))
        if not target_abs.startswith(root_abs + os.sep):
            continue
        if os.path.isfile(target_abs):
            try:
                os.remove(target_abs)
                return True
            except OSError as exc:
                logger.warning("storage_op=delete_local error=%s", type(exc).__name__)
                return False
    return True


def validate_avatar_image(file_storage, *, max_bytes: int = 2 * 1024 * 1024) -> tuple[bytes, str, str]:
    """
    Validate an uploaded profile picture image (extension, file size <= 2 MB, and magic-byte signature).
    Returns (raw_bytes, ext, content_type).
    """
    if not file_storage or not getattr(file_storage, "filename", None):
        raise ValueError("Please select an image file to upload.")

    filename = file_storage.filename
    ext = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    allowed = current_app.config.get("AVATAR_ALLOWED_EXTENSIONS", {"png", "jpg", "jpeg", "webp"})
    if not ext or ext not in allowed:
        raise ValueError("Invalid image format. Supported formats: PNG, JPG, JPEG, WEBP.")

    raw_bytes = file_storage.read()
    try:
        file_storage.seek(0)
    except Exception:
        pass

    size = len(raw_bytes)
    if size <= 0:
        raise ValueError("Uploaded image file is empty.")
    if size > max_bytes:
        limit_mb = round(max_bytes / (1024 * 1024), 1)
        raise ValueError(f"Profile picture exceeds the {limit_mb:g} MB limit.")

    # Verify actual image magic bytes to block disguised executables/HTML/scripts
    is_png = raw_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    is_jpeg = raw_bytes.startswith(b"\xff\xd8\xff")
    is_webp = len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP"
    if not (is_png or is_jpeg or is_webp):
        raise ValueError("Uploaded file is not a valid PNG, JPEG, or WEBP image.")

    if is_png:
        ctype = "image/png"
    elif is_jpeg:
        ctype = "image/jpeg"
    else:
        ctype = "image/webp"

    return raw_bytes, ext, ctype


def upload_avatar_image(file_storage, *, school_id: int | None) -> dict:
    """Validate and store a profile picture in Private Vercel Blob (or local AVATAR_UPLOAD in dev/test)."""
    max_bytes = int(current_app.config.get("AVATAR_MAX_BYTES", 2 * 1024 * 1024))
    validate_avatar_image(file_storage, max_bytes=max_bytes)
    local_dir = current_app.config.get("AVATAR_UPLOAD") or os.path.join(
        current_app.config.get("UPLOAD_FOLDER", "/tmp/uploads"), "avatars"
    )
    return upload_file(
        file_storage,
        school_id=int(school_id or 0),
        category="avatars",
        max_bytes=max_bytes,
        local_dir=local_dir,
    )
