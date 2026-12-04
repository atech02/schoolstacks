"""
services/storage_service.py — Persistent Private Object Storage Service (Vercel Blob).

Architecture:
- Production / Vercel Blob mode (when BLOB_READ_WRITE_TOKEN is configured):
  Uploads objects to a PRIVATE Vercel Blob store via the official Vercel Blob REST API
  (`https://blob.vercel-storage.com`) with `x-access: private` and
  `Authorization: Bearer <BLOB_READ_WRITE_TOKEN>`.
  Private blob URLs are NEVER exposed to clients. All downloads are streamed through
  authenticated Flask endpoints that verify school/tenant isolation, role, class,
  parent-child linkage, and teacher ownership.
- Local development / unit test mode (when BLOB_READ_WRITE_TOKEN is unset and not on Vercel):
  Stores files under the configured local upload directory using the same tenant-scoped
  key layout (`schools/<school_id>/<category>/<filename>`), preserving identical API
  semantics and error handling.
- Safety on Vercel without credentials:
  If running on Vercel (`VERCEL=1`) without `BLOB_READ_WRITE_TOKEN`, uploads fail
  explicitly with `StorageConfigurationError` instead of silently writing to ephemeral `/tmp`.
"""
import io
import os
import mimetypes
import logging
import time
from urllib.parse import quote
import requests
from flask import current_app
from werkzeug.utils import secure_filename

logger = logging.getLogger(__name__)

VERCEL_BLOB_API_URL = "https://blob.vercel-storage.com"
VERCEL_BLOB_API_VERSION = "7"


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
    token = (
        current_app.config.get("BLOB_READ_WRITE_TOKEN")
        or os.environ.get("BLOB_READ_WRITE_TOKEN")
        or ""
    ).strip()
    return token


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


def build_object_pathname(school_id: int, category: str, original_name: str) -> str:
    """
    Build a deterministic, tenant-isolated object pathname:
      schools/<school_id>/<category>/<timestamp>_<safe_filename>
    """
    safe_cat = secure_filename(category) or "files"
    safe_name = _safe_filename(original_name)
    ts = int(time.time())
    return f"schools/{int(school_id)}/{safe_cat}/{ts}_{safe_name}"


def upload_file(
    file_storage,
    *,
    school_id: int,
    category: str,
    max_bytes: int = 15 * 1024 * 1024,
    local_dir: str | None = None,
) -> dict:
    """
    Validate and upload a Werkzeug FileStorage object to persistent Private Vercel Blob
    (or local storage in non-Vercel dev/test environments).

    Returns:
        {
            "stored_ref": str,       # Private Vercel Blob URL or local relative key
            "original_name": str,    # Original user filename
            "content_type": str,     # MIME type
            "ext": str,              # Lowercase extension without dot
            "file_size": int,        # Size in bytes
            "backend": str,          # "vercel_blob" | "local"
        }
    """
    if not file_storage or not getattr(file_storage, "filename", None):
        raise ValueError("A file attachment is required.")

    original_name = file_storage.filename
    ext = original_name.rsplit(".", 1)[1].lower() if "." in original_name else ""
    allowed = current_app.config.get("ALLOWED_EXTENSIONS", set())
    if not ext or ext not in allowed:
        raise ValueError(
            "Attachment type not allowed. Supported formats: "
            + ", ".join(sorted(e.upper() for e in allowed))
            + "."
        )

    raw_bytes = file_storage.read()
    file_size = len(raw_bytes)
    try:
        file_storage.seek(0)
    except Exception:
        pass

    if file_size == 0:
        raise ValueError("Uploaded file is empty.")
    if file_size > max_bytes:
        limit_mb = round(max_bytes / (1024 * 1024))
        raise ValueError(f"File size exceeds the {limit_mb} MB limit.")

    content_type = (
        getattr(file_storage, "mimetype", None)
        or mimetypes.guess_type(original_name)[0]
        or "application/octet-stream"
    )
    pathname = build_object_pathname(school_id, category, original_name)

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
    """Upload bytes to a PRIVATE Vercel Blob store via REST API."""
    api_base = _get_blob_api_url()
    encoded_path = quote(pathname.lstrip("/"), safe="/")
    url = f"{api_base}/{encoded_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "x-api-version": VERCEL_BLOB_API_VERSION,
        "x-content-type": content_type,
        "x-access": "private",
        "x-add-random-suffix": "1",
    }
    try:
        resp = requests.put(url, data=data, headers=headers, timeout=30)
    except requests.RequestException as exc:
        logger.error("Vercel Blob upload network error for %s: %s", pathname, exc)
        raise StorageError("Unable to reach persistent file storage. Please try again.") from exc

    if resp.status_code not in (200, 201):
        logger.error(
            "Vercel Blob upload failed (HTTP %s) for %s: %s",
            resp.status_code,
            pathname,
            resp.text[:300],
        )
        raise StorageError(f"Persistent storage upload failed (HTTP {resp.status_code}).")

    try:
        payload = resp.json()
        blob_url = payload.get("url")
    except ValueError as exc:
        raise StorageError("Invalid response from persistent file storage.") from exc

    if not blob_url:
        raise StorageError("Persistent storage did not return an object reference.")

    return blob_url


def download_file(stored_ref: str, *, local_dirs: list[str] | None = None) -> tuple[io.BytesIO, str]:
    """
    Fetch file bytes from Private Vercel Blob (using server-side Bearer auth)
    or local storage (for dev/test or legacy local paths).

    Never returns or redirects to a raw storage URL; returns (BytesIO, content_type)
    so the authenticated Flask route streams the bytes directly to the authorised user.
    """
    if not stored_ref:
        raise StorageFileNotFoundError("No file reference recorded.")

    if is_blob_url(stored_ref):
        token = _get_blob_token()
        if not token:
            raise StorageConfigurationError(
                "BLOB_READ_WRITE_TOKEN is required to download private stored files."
            )
        headers = {
            "Authorization": f"Bearer {token}",
            "x-api-version": VERCEL_BLOB_API_VERSION,
        }
        try:
            resp = requests.get(stored_ref, headers=headers, timeout=30)
        except requests.RequestException as exc:
            logger.error("Vercel Blob download network error: %s", exc)
            raise StorageError("Unable to retrieve file from persistent storage.") from exc

        if resp.status_code == 404:
            raise StorageFileNotFoundError("Requested file was not found in persistent storage.")
        if resp.status_code != 200:
            logger.error("Vercel Blob download failed (HTTP %s)", resp.status_code)
            raise StorageError(f"Persistent storage download failed (HTTP {resp.status_code}).")

        content_type = resp.headers.get("Content-Type", "application/octet-stream")
        return io.BytesIO(resp.content), content_type

    # Local dev / test / legacy filesystem lookup (strictly confined to configured upload roots)
    candidate_dirs = [d for d in (local_dirs or []) if d]
    if not candidate_dirs:
        candidate_dirs = [
            current_app.config.get("CLASSROOM_NOTES_UPLOAD"),
            current_app.config.get("UPLOAD_FOLDER"),
            current_app.config.get("ASSIGNMENT_UPLOAD"),
        ]
        candidate_dirs = [d for d in candidate_dirs if d]

    normalized_ref = stored_ref.lstrip("/\\")
    for root in candidate_dirs:
        root_abs = os.path.abspath(root)
        target_abs = os.path.abspath(os.path.join(root_abs, normalized_ref.replace("/", os.sep)))
        # Prevent path traversal outside root_abs
        if not target_abs.startswith(root_abs + os.sep) and target_abs != root_abs:
            continue
        if os.path.isfile(target_abs):
            with open(target_abs, "rb") as f:
                raw = f.read()
            ctype = mimetypes.guess_type(target_abs)[0] or "application/octet-stream"
            return io.BytesIO(raw), ctype

    raise StorageFileNotFoundError("File not found in storage.")


def delete_file(stored_ref: str | None, *, local_dirs: list[str] | None = None) -> bool:
    """
    Delete a file from Private Vercel Blob or local storage.
    Returns True if deleted (or already absent), False if deletion failed.
    Never raises on missing files so cleanup and DB deletion remain safe.
    """
    if not stored_ref:
        return True

    if is_blob_url(stored_ref):
        token = _get_blob_token()
        if not token:
            logger.warning("Cannot delete Vercel Blob object without BLOB_READ_WRITE_TOKEN.")
            return False
        api_base = _get_blob_api_url()
        url = f"{api_base}/delete"
        headers = {
            "Authorization": f"Bearer {token}",
            "x-api-version": VERCEL_BLOB_API_VERSION,
            "Content-Type": "application/json",
        }
        try:
            resp = requests.post(url, json={"urls": [stored_ref]}, headers=headers, timeout=20)
            if resp.status_code in (200, 204, 404):
                return True
            logger.warning("Vercel Blob delete returned HTTP %s: %s", resp.status_code, resp.text[:200])
            return False
        except requests.RequestException as exc:
            logger.warning("Vercel Blob delete error: %s", exc)
            return False

    # Local dev / test delete
    candidate_dirs = [d for d in (local_dirs or []) if d]
    if not candidate_dirs:
        candidate_dirs = [
            current_app.config.get("CLASSROOM_NOTES_UPLOAD"),
            current_app.config.get("UPLOAD_FOLDER"),
            current_app.config.get("ASSIGNMENT_UPLOAD"),
        ]
        candidate_dirs = [d for d in candidate_dirs if d]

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
                logger.warning("Failed to delete local file %s: %s", target_abs, exc)
                return False
    return True
