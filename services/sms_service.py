"""
services/sms_service.py — Spindle SMS REST API Integration Service.

Official Spindle SMS REST API:
- Base URL: https://sms.spindlesoftware.com/api (configurable via SPINDLE_SMS_BASE_URL)
- Authentication: X-API-Key header
- Endpoints:
    - GET  /v1/balance
    - GET  /v1/account
    - POST /v1/sms/send
    - POST /v1/sender-id

Design guarantees:
- Spindle SMS is the sole active SMS provider.
- Safe dry-run by default (SMS_DRY_RUN=true, SMS_ENABLED=false, or missing SPINDLE_SMS_API_KEY).
- Never sends real SMS when dry-run is active or SMS is disabled.
- Never classifies HTTP 200 (accepted/queued) as handset delivery (delivered_at remains NULL).
- Never auto-retries HTTP 202 (held_for_review), 400/402 (insufficient credits), 403 (sender/account),
  422 (fraud/scam filter), or 429 (rate/daily limit).
- Enforces 918-character limit, GSM-7/Unicode segmentation, and 30 send requests/minute pacing.
- Preserves historical sms_messages records (including legacy provider="easysendsms").
"""

from collections import deque
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import logging
import math
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import requests
from flask import current_app
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import (
    Parent,
    ParentStudent,
    School,
    SMSCreditReservation,
    SMSMessage,
    SMSMonthlyUsage,
    SMSSettings,
    Student,
    utc_now,
)

logger = logging.getLogger(__name__)

# ── SPINDLE SMS CONSTANTS ─────────────────────────────────────────────────────
DEFAULT_SPINDLE_BASE_URL = "https://sms.spindlesoftware.com/api"
SPINDLE_MAX_CHARS = 918
SPINDLE_MAX_PARTS = 6
SPINDLE_MAX_SEND_RPM = 30
SPINDLE_SENDER_ID_RE = re.compile(r"^[A-Za-z0-9]{1,11}$")

# Simple in-memory caches (TTL 60 seconds)
_BALANCE_CACHE: Dict[str, Any] = {"data": None, "cached_at": 0.0}
_ACCOUNT_CACHE: Dict[str, Any] = {"data": None, "cached_at": 0.0}
CACHE_TTL_SECONDS = 60

# In-memory sliding window for 30 req/min send pacing
_SEND_TIMESTAMPS: deque = deque()


def reset_sms_caches() -> None:
    """Clear in-memory balance/account caches and rate-limit timestamps (useful for tests)."""
    _BALANCE_CACHE["data"] = None
    _BALANCE_CACHE["cached_at"] = 0.0
    _ACCOUNT_CACHE["data"] = None
    _ACCOUNT_CACHE["cached_at"] = 0.0
    _SEND_TIMESTAMPS.clear()


# ── PHONE NORMALIZATION ───────────────────────────────────────────────────────

class NormalizedPhone(str):
    """
    String subclass representing a normalized phone number.
    - Works seamlessly as a string (`+260977112233`).
    - `.api_format` yields clean digits without `+` (`260977112233`).
    - Supports tuple unpacking: `is_valid, phone = normalise_phone_number(raw)`.
    """

    def __new__(cls, value: str, is_valid: bool = True):
        obj = super().__new__(cls, value)
        obj.is_valid = is_valid
        obj.api_format = value.lstrip("+")
        return obj

    def __iter__(self):
        return iter((self.is_valid, str(self)))


def normalise_phone_number(phone: Optional[str]) -> NormalizedPhone:
    """
    Normalise phone numbers for Spindle SMS.
    - Strips '+', '00', spaces, hyphens, dots, and parentheses.
    - Converts Zambian local numbers (097..., 096..., 095..., 077..., 076..., 075...) to +260XXXXXXXXX.
    - Accepts valid international E.164 numbers (7 to 15 digits).
    """
    if not phone or not isinstance(phone, str):
        return NormalizedPhone("", False)

    cleaned = re.sub(r"[\s\-\.\(\)]+", "", phone.strip())
    if cleaned.startswith("+"):
        cleaned = cleaned[1:]
    elif cleaned.startswith("00"):
        cleaned = cleaned[2:]

    if not cleaned.isdigit():
        return NormalizedPhone(cleaned, False)

    # Zambian 10-digit local format: 0971234567 -> 260971234567
    if len(cleaned) == 10 and cleaned.startswith("0") and cleaned[1:3] in ("95", "96", "97", "75", "76", "77"):
        return NormalizedPhone("+260" + cleaned[1:], True)

    # Zambian 9-digit local format without leading 0
    if len(cleaned) == 9 and cleaned[:2] in ("95", "96", "97", "75", "76", "77"):
        return NormalizedPhone("+260" + cleaned, True)

    # Zambian 12-digit international format: 260971234567
    if len(cleaned) == 12 and cleaned.startswith("260") and cleaned[3:5] in ("95", "96", "97", "75", "76", "77"):
        return NormalizedPhone("+" + cleaned, True)

    # General international E.164 bounds (7 to 15 digits)
    if 7 <= len(cleaned) <= 15 and not cleaned.startswith("0"):
        return NormalizedPhone("+" + cleaned, True)

    return NormalizedPhone(cleaned, False)


normalize_phone_number = normalise_phone_number


def phone_lookup_variants(phone: Optional[str]) -> List[str]:
    """
    Return canonical phone-number variants for deduplication/cooldown DB lookups.
    Matches both Spindle format (`260977112233`) and legacy E.164 format (`+260977112233`)
    so historical and current records are consistently deduplicated.
    """
    if not phone or not isinstance(phone, str):
        return []
    raw = phone.strip()
    norm = normalise_phone_number(raw)
    variants = []
    if norm.is_valid:
        for v in (norm.api_format, str(norm)):
            if v and v not in variants:
                variants.append(v)
    if raw and raw not in variants:
        variants.append(raw)
    return variants


def render_sms_template(
    template: Optional[str],
    values: Dict[str, Any],
    default_template: str = "",
) -> str:
    """
    Safely substitute explicitly approved placeholders in an admin-configured SMS template.
    - Never calls str.format() (prevents KeyError/ValueError crashes and attribute traversal).
    - Supports `{key}` and `{key:.2f}` for numeric values.
    - Leaves unknown or malformed placeholders intact as literal text.
    """
    text = (template or "").strip() or (default_template or "")
    for key, raw_val in (values or {}).items():
        if raw_val is None:
            str_val = ""
            num_val = "0.00"
        elif isinstance(raw_val, (int, float)):
            str_val = str(raw_val)
            num_val = f"{float(raw_val):.2f}"
        else:
            str_val = str(raw_val)
            try:
                num_val = f"{float(raw_val):.2f}"
            except (ValueError, TypeError):
                num_val = str_val
        text = text.replace(f"{{{key}:.2f}}", num_val)
        text = text.replace(f"{{{key}}}", str_val)
    return text


# ── URL, SENDER ID & SEGMENTATION HELPERS ─────────────────────────────────────

def normalize_spindle_base_url(raw_url: Optional[str]) -> str:
    """
    Normalize Spindle API base URL so endpoint paths never produce `/api/api` or `/v1/v1`.
    Example inputs:
      - https://sms.spindlesoftware.com/api       -> https://sms.spindlesoftware.com/api
      - https://sms.spindlesoftware.com/api/      -> https://sms.spindlesoftware.com/api
      - https://sms.spindlesoftware.com/api/v1    -> https://sms.spindlesoftware.com/api
      - https://sms.spindlesoftware.com/api/api   -> https://sms.spindlesoftware.com/api
      - https://sms.spindlesoftware.com           -> https://sms.spindlesoftware.com/api
    """
    url = (raw_url or DEFAULT_SPINDLE_BASE_URL).strip().rstrip("/")
    if not url:
        return DEFAULT_SPINDLE_BASE_URL
    # Strip trailing /v1 if accidentally included in base URL
    if url.lower().endswith("/v1"):
        url = url[:-3].rstrip("/")
    # Collapse duplicate /api/api suffix
    while url.lower().endswith("/api/api"):
        url = url[:-4].rstrip("/")
    # Ensure /api suffix exists
    if not url.lower().endswith("/api"):
        url = f"{url}/api"
    return url


def is_unicode_text(text: str) -> bool:
    """Check if message contains characters outside basic ASCII / GSM-7."""
    try:
        text.encode("ascii")
        return False
    except UnicodeEncodeError:
        return True


def estimate_sms_segments(text: str) -> Dict[str, Any]:
    """
    Estimate SMS parts/credits for a single recipient under Spindle rules:
    - GSM-7: 160 chars for 1 part, 153 chars/part for multipart.
    - Unicode: 70 chars for 1 part, 67 chars/part for multipart.
    - Maximum allowed length: 918 characters (6 GSM parts).
    """
    msg = text or ""
    char_count = len(msg)
    unicode_flag = is_unicode_text(msg)
    if char_count == 0:
        segments = 0
    elif unicode_flag:
        segments = 1 if char_count <= 70 else math.ceil(char_count / 67)
    else:
        segments = 1 if char_count <= 160 else math.ceil(char_count / 153)

    return {
        "char_count": char_count,
        "is_unicode": unicode_flag,
        "segments": segments,
        "max_chars": SPINDLE_MAX_CHARS,
        "exceeds_limit": char_count > SPINDLE_MAX_CHARS,
    }


def validate_sender_id(sender_id: Optional[str]) -> Tuple[bool, str]:
    """Validate Spindle Sender ID rules: alphanumeric only, 1–11 characters, no spaces."""
    cleaned = (sender_id or "").strip()
    if not cleaned:
        return False, "Sender ID is required."
    if not SPINDLE_SENDER_ID_RE.match(cleaned):
        return False, "Sender ID must be 1 to 11 alphanumeric characters with no spaces or symbols."
    return True, cleaned


# ── SPINDLE SMS CLIENT ────────────────────────────────────────────────────────

class SpindleSMSClient:
    """
    Official Spindle SMS REST API Client.
    Authentication: X-API-Key header.
    """

    provider_key = "spindle"
    display_name = "Spindle SMS"
    supports_dlr = False

    def __init__(self, app=None):
        cfg = {}
        try:
            cfg = app.config if app else current_app.config
        except RuntimeError:
            cfg = {}

        def _get_cfg(key: str, default=None):
            val = cfg.get(key)
            if val is not None and val != "":
                return val
            env_val = os.getenv(key)
            if env_val is not None and env_val != "":
                return env_val
            return default

        self.api_key = str(_get_cfg("SPINDLE_SMS_API_KEY", "") or "").strip()
        self.base_url = normalize_spindle_base_url(str(_get_cfg("SPINDLE_SMS_BASE_URL", DEFAULT_SPINDLE_BASE_URL)))
        self.default_sender_id = str(_get_cfg("SPINDLE_SMS_SENDER_ID", "PVT") or "PVT").strip() or "PVT"

        enabled_raw = _get_cfg("SMS_ENABLED", "false")
        self.is_enabled = str(enabled_raw).strip().lower() in ("true", "1", "yes")

        dry_run_raw = _get_cfg("SMS_DRY_RUN", "true")
        self.dry_run = str(dry_run_raw).strip().lower() in ("true", "1", "yes") or not bool(self.api_key)

        try:
            self.zmw_per_credit = max(0.0, float(_get_cfg("SPINDLE_SMS_ZMW_PER_CREDIT", "0.0") or "0.0"))
        except (ValueError, TypeError):
            self.zmw_per_credit = 0.0

        try:
            self.daily_school_credit_limit = max(
                0.0, float(_get_cfg("SPINDLE_SMS_DAILY_SCHOOL_CREDIT_LIMIT", "0") or "0")
            )
        except (ValueError, TypeError):
            self.daily_school_credit_limit = 0.0

        self.currency = "Credits"
        self.timeout = 15

    @property
    def send_url(self) -> str:
        return f"{self.base_url}/v1/sms/send"

    @property
    def balance_url(self) -> str:
        return f"{self.base_url}/v1/balance"

    @property
    def account_url(self) -> str:
        return f"{self.base_url}/v1/account"

    @property
    def sender_id_url(self) -> str:
        return f"{self.base_url}/v1/sender-id"

    def _headers(self) -> Dict[str, str]:
        return {
            "X-API-Key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _sanitize_error_text(self, text: Optional[str]) -> str:
        """Ensure the configured API key can never appear in logs or returned error messages."""
        clean = str(text or "").strip()
        if self.api_key and self.api_key in clean:
            clean = clean.replace(self.api_key, "[REDACTED]")
        return clean

    def _check_rate_limit_slot(self, pace: bool = False) -> Tuple[bool, Optional[str]]:
        """
        Enforce Spindle's 30 send requests/minute limit in-process.
        If pace=False and the window is full, returns (False, error_message) without blocking.
        If pace=True and the window is full, sleeps until the oldest slot expires (capped).
        """
        now = time.monotonic()
        while _SEND_TIMESTAMPS and (now - _SEND_TIMESTAMPS[0]) >= 60.0:
            _SEND_TIMESTAMPS.popleft()

        if len(_SEND_TIMESTAMPS) >= SPINDLE_MAX_SEND_RPM:
            wait_sec = max(0.0, 60.0 - (now - _SEND_TIMESTAMPS[0]))
            if pace and wait_sec <= 5.0:
                time.sleep(wait_sec + 0.05)
                now = time.monotonic()
                while _SEND_TIMESTAMPS and (now - _SEND_TIMESTAMPS[0]) >= 60.0:
                    _SEND_TIMESTAMPS.popleft()
            else:
                return False, f"Spindle send rate limit reached ({SPINDLE_MAX_SEND_RPM} requests/minute). Please retry shortly."

        _SEND_TIMESTAMPS.append(now)
        return True, None

    @staticmethod
    def _extract_provider_message_id(data: Dict[str, Any]) -> Optional[str]:
        """Safely extract provider message ID if Spindle includes one in response or provider_response."""
        for key in ("message_id", "id", "sms_id"):
            val = data.get(key)
            if val:
                return str(val).strip()[:100]
        prov = data.get("provider_response")
        if isinstance(prov, dict):
            for key in ("message_id", "id", "sms_id", "batch_id"):
                val = prov.get(key)
                if val:
                    return str(val).strip()[:100]
        return None

    def send_batch(
        self,
        contacts: List[str],
        message: str,
        sender_id: Optional[str] = None,
        max_retries: int = 1,
        pace: bool = False,
    ) -> Dict[str, Any]:
        """
        Send an SMS to one or more recipients via POST /v1/sms/send.
        Returns a structured outcome dictionary supporting:
          - 200 -> status='sent' (accepted/queued, NOT handset delivered)
          - 202 -> status='held_for_review' (never auto-retried)
          - 207 -> partial=True with accepted_contacts & failed_contacts
          - 400 / 402 -> status='failed' (validation / insufficient credits)
          - 403 -> status='failed' (unapproved sender / suspended account)
          - 422 -> status='blocked' (safety/scam filter reasons, 0 credits)
          - 429 -> status='failed', rate_limited=True (no blind retry)
          - 5xx / network -> safely retried up to max_retries then status='failed'
        """
        text = (message or "").strip()
        if not text:
            return {
                "success": False,
                "status": "failed",
                "message_id": None,
                "credits_used": 0.0,
                "balance_remaining": None,
                "error": "Message body cannot be empty.",
                "dry_run": self.dry_run,
                "partial": False,
                "accepted_contacts": [],
                "failed_contacts": list(contacts or []),
            }

        seg_info = estimate_sms_segments(text)
        if seg_info["exceeds_limit"]:
            return {
                "success": False,
                "status": "failed",
                "message_id": None,
                "credits_used": 0.0,
                "balance_remaining": None,
                "error": f"Message exceeds Spindle maximum length of {SPINDLE_MAX_CHARS} characters ({seg_info['char_count']} characters provided).",
                "dry_run": self.dry_run,
                "partial": False,
                "accepted_contacts": [],
                "failed_contacts": list(contacts or []),
                "segments": seg_info["segments"],
            }

        valid_phones: List[str] = []
        invalid_phones: List[str] = []
        seen = set()
        for raw in (contacts or []):
            is_valid, norm = normalise_phone_number(raw)
            if not is_valid:
                invalid_phones.append(str(raw))
                continue
            api_num = str(norm).lstrip("+")
            if api_num not in seen:
                seen.add(api_num)
                valid_phones.append(api_num)

        if not valid_phones:
            return {
                "success": False,
                "status": "failed",
                "message_id": None,
                "credits_used": 0.0,
                "balance_remaining": None,
                "error": "No valid recipient phone numbers provided.",
                "dry_run": self.dry_run,
                "partial": False,
                "accepted_contacts": [],
                "failed_contacts": invalid_phones,
            }

        raw_sender = (sender_id or self.default_sender_id or "PVT").strip()
        sender_ok, sender_result = validate_sender_id(raw_sender)
        if not sender_ok:
            return {
                "success": False,
                "status": "failed",
                "message_id": None,
                "credits_used": 0.0,
                "balance_remaining": None,
                "error": sender_result,
                "dry_run": self.dry_run,
                "partial": False,
                "accepted_contacts": [],
                "failed_contacts": valid_phones + invalid_phones,
            }
        effective_sender = sender_result

        if not self.is_enabled:
            logger.info("Spindle SMS sending is globally disabled (SMS_ENABLED=false).")
            return {
                "success": False,
                "status": "disabled",
                "message_id": None,
                "credits_used": 0.0,
                "balance_remaining": None,
                "error": "SMS sending is currently disabled on this platform.",
                "dry_run": self.dry_run,
                "partial": False,
                "accepted_contacts": [],
                "failed_contacts": valid_phones + invalid_phones,
            }

        # Safe dry-run simulation: NEVER calls requests.post
        if self.dry_run or not self.api_key:
            sim_id = f"sim_spindle_{uuid.uuid4().hex[:16]}"
            logger.info(
                "[SPINDLE SMS DRY RUN] Recipients: %d | Sender: %s | Segments: %d",
                len(valid_phones),
                effective_sender,
                seg_info["segments"],
            )
            return {
                "success": True,
                "status": "sent",
                "message_id": sim_id,
                "credits_used": 0.0,
                "estimated_credits": float(seg_info["segments"] * len(valid_phones)),
                "balance_remaining": None,
                "error": None,
                "dry_run": True,
                "partial": bool(invalid_phones),
                "accepted_contacts": valid_phones,
                "failed_contacts": invalid_phones,
                "segments": seg_info["segments"],
            }

        slot_ok, slot_err = self._check_rate_limit_slot(pace=pace)
        if not slot_ok:
            return {
                "success": False,
                "status": "failed",
                "rate_limited": True,
                "message_id": None,
                "credits_used": 0.0,
                "balance_remaining": None,
                "error": slot_err,
                "dry_run": False,
                "partial": False,
                "accepted_contacts": [],
                "failed_contacts": valid_phones + invalid_phones,
            }

        payload = {
            "sender_id": effective_sender,
            "contacts": valid_phones,
            "message": text,
        }

        last_error = None
        any_uncertain = False
        for attempt in range(max_retries + 1):
            try:
                resp = requests.post(
                    self.send_url,
                    json=payload,
                    headers=self._headers(),
                    timeout=self.timeout,
                    allow_redirects=False,
                )
                try:
                    data = resp.json() or {}
                except Exception:
                    data = {}

                # Block unexpected redirects so X-API-Key can never leak across hosts
                if 300 <= resp.status_code < 400:
                    return {
                        "success": False,
                        "status": "failed",
                        "uncertain": bool(any_uncertain),
                        "http_status": resp.status_code,
                        "redirect_blocked": True,
                        "message_id": None,
                        "credits_used": 0.0,
                        "balance_remaining": None,
                        "error": f"Blocked unexpected redirect (HTTP {resp.status_code}) from Spindle SMS endpoint.",
                        "dry_run": False,
                        "partial": False,
                        "accepted_contacts": [],
                        "failed_contacts": valid_phones + invalid_phones,
                    }

                # HTTP 200: Accepted / Queued by Spindle (NOT handset delivery!)
                if resp.status_code == 200:
                    if data.get("success") is False:
                        err_msg = data.get("message") or data.get("error") or "Spindle rejected the SMS request."
                        return {
                            "success": False,
                            "status": "failed",
                            "uncertain": bool(any_uncertain),
                            "message_id": None,
                            "credits_used": 0.0,
                            "balance_remaining": data.get("balance_remaining"),
                            "error": str(err_msg),
                            "dry_run": False,
                            "partial": False,
                            "accepted_contacts": [],
                            "failed_contacts": valid_phones + invalid_phones,
                        }
                    raw_credits = data.get("credits_used")
                    try:
                        credits_dec = (
                            _to_credit_decimal(raw_credits)
                            if raw_credits is not None
                            else _to_credit_decimal(seg_info["segments"] * len(valid_phones))
                        )
                    except (ValueError, TypeError, InvalidOperation):
                        credits_dec = _to_credit_decimal(seg_info["segments"] * len(valid_phones))
                    return {
                        "success": True,
                        "status": "sent",
                        "prior_timeout": bool(any_uncertain),
                        "message_id": self._extract_provider_message_id(data),
                        "credits_used": float(credits_dec),
                        "credits_used_exact": str(credits_dec),
                        "balance_remaining": data.get("balance_remaining"),
                        "error": None,
                        "dry_run": False,
                        "partial": bool(invalid_phones),
                        "accepted_contacts": valid_phones,
                        "failed_contacts": invalid_phones,
                        "segments": seg_info["segments"],
                    }

                # HTTP 202: Held for safety review — NEVER auto-retry!
                if resp.status_code == 202:
                    raw_credits = data.get("credits_used")
                    try:
                        credits_reserved = _to_credit_decimal(raw_credits) if raw_credits is not None else Decimal("0.0000")
                    except (ValueError, TypeError, InvalidOperation):
                        credits_reserved = Decimal("0.0000")
                    review_msg = data.get("message") or "Message held for safety review by Spindle SMS."
                    return {
                        "success": True,
                        "status": "held_for_review",
                        "prior_timeout": bool(any_uncertain),
                        "message_id": self._extract_provider_message_id(data),
                        "credits_used": float(credits_reserved),
                        "credits_used_exact": str(credits_reserved),
                        "balance_remaining": data.get("balance_remaining"),
                        "error": str(review_msg),
                        "dry_run": False,
                        "partial": False,
                        "accepted_contacts": valid_phones,
                        "failed_contacts": invalid_phones,
                        "segments": seg_info["segments"],
                    }

                # HTTP 207: Partial success — separate accepted vs failed contacts
                if resp.status_code == 207:
                    raw_failed = data.get("failed_contacts") or []
                    failed_set = set()
                    for fc in raw_failed:
                        if isinstance(fc, dict):
                            fc_num = str(fc.get("contact") or fc.get("phone") or "").lstrip("+")
                        else:
                            fc_num = str(fc).lstrip("+")
                        if fc_num:
                            failed_set.add(fc_num)
                    accepted = [p for p in valid_phones if p not in failed_set]
                    failed_all = [p for p in valid_phones if p in failed_set] + invalid_phones
                    raw_credits = data.get("credits_used")
                    try:
                        credits_dec = (
                            _to_credit_decimal(raw_credits)
                            if raw_credits is not None
                            else _to_credit_decimal(seg_info["segments"] * len(accepted))
                        )
                    except (ValueError, TypeError, InvalidOperation):
                        credits_dec = _to_credit_decimal(seg_info["segments"] * len(accepted))
                    return {
                        "success": len(accepted) > 0,
                        "status": "sent" if accepted else "failed",
                        "prior_timeout": bool(any_uncertain),
                        "uncertain": bool(any_uncertain and not accepted),
                        "message_id": self._extract_provider_message_id(data),
                        "credits_used": float(credits_dec),
                        "credits_used_exact": str(credits_dec),
                        "balance_remaining": data.get("balance_remaining"),
                        "error": data.get("message") or (f"Partial delivery: {len(failed_all)} contact(s) failed." if failed_all else None),
                        "dry_run": False,
                        "partial": True,
                        "accepted_contacts": accepted,
                        "failed_contacts": failed_all,
                        "segments": seg_info["segments"],
                    }

                # HTTP 422: Blocked by scam/fraud safety filter — 0 credits, NO retry
                if resp.status_code == 422:
                    reasons = data.get("reasons")
                    if isinstance(reasons, list) and reasons:
                        reason_text = self._sanitize_error_text("; ".join(str(r) for r in reasons))
                    else:
                        reason_text = self._sanitize_error_text(
                            data.get("message") or data.get("error") or "Message blocked by Spindle safety filter."
                        )
                    return {
                        "success": False,
                        "status": "blocked",
                        "uncertain": bool(any_uncertain),
                        "http_status": 422,
                        "message_id": None,
                        "credits_used": 0.0,
                        "balance_remaining": data.get("balance_remaining"),
                        "error": f"Blocked by safety filter: {reason_text}",
                        "dry_run": False,
                        "partial": False,
                        "accepted_contacts": [],
                        "failed_contacts": valid_phones + invalid_phones,
                    }

                # HTTP 429: Rate limit or PVT daily limit — NO blind retry
                if resp.status_code == 429:
                    err_msg = self._sanitize_error_text(
                        data.get("message") or data.get("error") or "Spindle rate limit or shared sender daily cap exceeded."
                    )
                    return {
                        "success": False,
                        "status": "failed",
                        "uncertain": bool(any_uncertain),
                        "http_status": 429,
                        "rate_limited": True,
                        "message_id": None,
                        "credits_used": 0.0,
                        "balance_remaining": data.get("balance_remaining"),
                        "error": f"Rate limited (HTTP 429): {err_msg}",
                        "dry_run": False,
                        "partial": False,
                        "accepted_contacts": [],
                        "failed_contacts": valid_phones + invalid_phones,
                    }

                # HTTP 400 / 402: Validation error or insufficient credits — NO retry
                if resp.status_code in (400, 402):
                    default_msg = "Insufficient Spindle SMS credits." if resp.status_code == 402 else "Invalid SMS request."
                    err_msg = self._sanitize_error_text(data.get("message") or data.get("error") or default_msg)
                    return {
                        "success": False,
                        "status": "failed",
                        "uncertain": bool(any_uncertain),
                        "http_status": resp.status_code,
                        "message_id": None,
                        "credits_used": 0.0,
                        "balance_remaining": data.get("balance_remaining"),
                        "error": f"Spindle Error (HTTP {resp.status_code}): {err_msg}",
                        "dry_run": False,
                        "partial": False,
                        "accepted_contacts": [],
                        "failed_contacts": valid_phones + invalid_phones,
                    }

                # HTTP 401 / 403: Auth, unapproved sender ID, or suspended account — NO retry
                if resp.status_code in (401, 403):
                    default_msg = (
                        "Spindle API authentication failed."
                        if resp.status_code == 401
                        else "Sender ID is not approved or Spindle account is suspended."
                    )
                    err_msg = self._sanitize_error_text(data.get("message") or data.get("error") or default_msg)
                    return {
                        "success": False,
                        "status": "failed",
                        "uncertain": bool(any_uncertain),
                        "http_status": resp.status_code,
                        "message_id": None,
                        "credits_used": 0.0,
                        "balance_remaining": None,
                        "error": f"Spindle Error (HTTP {resp.status_code}): {err_msg}",
                        "dry_run": False,
                        "partial": False,
                        "accepted_contacts": [],
                        "failed_contacts": valid_phones + invalid_phones,
                    }

                # Other 4xx — NO retry
                if 400 <= resp.status_code < 500:
                    err_msg = self._sanitize_error_text(data.get("message") or data.get("error") or f"HTTP {resp.status_code}")
                    return {
                        "success": False,
                        "status": "failed",
                        "uncertain": bool(any_uncertain),
                        "http_status": resp.status_code,
                        "message_id": None,
                        "credits_used": 0.0,
                        "balance_remaining": None,
                        "error": f"Spindle Error (HTTP {resp.status_code}): {err_msg}",
                        "dry_run": False,
                        "partial": False,
                        "accepted_contacts": [],
                        "failed_contacts": valid_phones + invalid_phones,
                    }

                # 5xx server error — retryable up to max_retries (never clears prior timeout uncertainty)
                server_detail = self._sanitize_error_text(data.get("message") or data.get("error") or "Temporary failure")
                last_error = f"Spindle server error (HTTP {resp.status_code}): {server_detail}"
                logger.warning("Spindle 5xx on attempt %d: %s", attempt + 1, last_error)

            except requests.exceptions.Timeout:
                any_uncertain = True
                last_error = f"Spindle SMS request timed out after {self.timeout}s"
                logger.warning("Spindle timeout on attempt %d", attempt + 1)
            except requests.exceptions.RequestException as exc:
                any_uncertain = True
                last_error = f"Spindle SMS network error: {type(exc).__name__}"
                logger.warning("Spindle connection error on attempt %d: %s", attempt + 1, type(exc).__name__)

            if attempt < max_retries:
                time.sleep(0.5 * (attempt + 1))

        return {
            "success": False,
            "status": "failed",
            "uncertain": bool(any_uncertain),
            "message_id": None,
            "credits_used": 0.0,
            "credits_used_exact": "0.0000",
            "balance_remaining": None,
            "error": last_error or "Failed to send SMS via Spindle after retries.",
            "dry_run": False,
            "partial": False,
            "accepted_contacts": [],
            "failed_contacts": valid_phones + invalid_phones,
        }

    def send_single(
        self,
        to_phone: str,
        message: str,
        sender_id: Optional[str] = None,
        max_retries: int = 1,
        pace: bool = False,
    ) -> Dict[str, Any]:
        """Send an SMS to a single recipient via POST /v1/sms/send."""
        res = self.send_batch(
            contacts=[to_phone],
            message=message,
            sender_id=sender_id,
            max_retries=max_retries,
            pace=pace,
        )
        # Preserve convenient `cost` key equal to `credits_used` for ledger persistence
        res["cost"] = res.get("credits_used", 0.0)
        return res

    def get_balance(self, force_refresh: bool = False) -> Dict[str, Any]:
        """
        Read-only account credit balance inquiry:
        GET /v1/balance -> {"success": true, "sms_balance": 1000}
        """
        now = time.time()
        if (
            not force_refresh
            and _BALANCE_CACHE["data"]
            and (now - _BALANCE_CACHE["cached_at"]) < CACHE_TTL_SECONDS
        ):
            return _BALANCE_CACHE["data"]

        if self.dry_run or not self.api_key:
            res = {
                "success": True,
                "status": "OK",
                "balance": 0.0,
                "sms_balance": 0.0,
                "currency": "Credits",
                "provider": self.display_name,
                "provider_key": self.provider_key,
                "dry_run": True,
                "provider_connected": False,
                "api_key_configured": bool(self.api_key),
                "is_enabled": self.is_enabled,
                "supports_dlr": False,
                "zmw_per_credit": self.zmw_per_credit,
            }
            _BALANCE_CACHE["data"] = res
            _BALANCE_CACHE["cached_at"] = now
            return res

        try:
            resp = requests.get(
                self.balance_url,
                headers={"X-API-Key": self.api_key, "Accept": "application/json"},
                timeout=self.timeout,
                allow_redirects=False,
            )
            if 300 <= resp.status_code < 400:
                return {
                    "success": False,
                    "status": "ERROR",
                    "http_status": resp.status_code,
                    "redirect_blocked": True,
                    "balance": 0.0,
                    "sms_balance": 0.0,
                    "currency": "Credits",
                    "error": f"Blocked unexpected redirect (HTTP {resp.status_code}) while checking Spindle balance.",
                    "provider": self.display_name,
                    "provider_key": self.provider_key,
                    "dry_run": self.dry_run,
                    "provider_connected": False,
                    "api_key_configured": bool(self.api_key),
                    "is_enabled": self.is_enabled,
                    "supports_dlr": False,
                    "zmw_per_credit": self.zmw_per_credit,
                }
            if resp.status_code == 200:
                data = resp.json() or {}
                raw_bal = data.get("sms_balance")
                if raw_bal is None:
                    raw_bal = data.get("balance", 0)
                try:
                    bal_num = float(raw_bal)
                except (ValueError, TypeError):
                    bal_num = 0.0
                res = {
                    "success": True,
                    "status": "OK",
                    "http_status": 200,
                    "balance": bal_num,
                    "sms_balance": bal_num,
                    "currency": "Credits",
                    "provider": self.display_name,
                    "provider_key": self.provider_key,
                    "dry_run": False,
                    "provider_connected": True,
                    "api_key_configured": True,
                    "is_enabled": self.is_enabled,
                    "supports_dlr": False,
                    "zmw_per_credit": self.zmw_per_credit,
                }
                _BALANCE_CACHE["data"] = res
                _BALANCE_CACHE["cached_at"] = now
                return res

            err_data = {}
            try:
                err_data = resp.json() or {}
            except Exception:
                pass
            raw_err = err_data.get("message") or err_data.get("error") or f"HTTP {resp.status_code}"
            err_msg = self._sanitize_error_text(raw_err)
            return {
                "success": False,
                "status": "ERROR",
                "http_status": resp.status_code,
                "balance": 0.0,
                "sms_balance": 0.0,
                "currency": "Credits",
                "error": f"Failed to retrieve Spindle balance (HTTP {resp.status_code}): {err_msg}",
                "provider": self.display_name,
                "provider_key": self.provider_key,
                "dry_run": self.dry_run,
                "provider_connected": False,
                "api_key_configured": bool(self.api_key),
                "is_enabled": self.is_enabled,
                "supports_dlr": False,
                "zmw_per_credit": self.zmw_per_credit,
            }
        except Exception as exc:
            return {
                "success": False,
                "status": "ERROR",
                "http_status": None,
                "balance": 0.0,
                "sms_balance": 0.0,
                "currency": "Credits",
                "error": f"Network error checking Spindle balance: {type(exc).__name__}",
                "provider": self.display_name,
                "provider_key": self.provider_key,
                "dry_run": self.dry_run,
                "provider_connected": False,
                "api_key_configured": bool(self.api_key),
                "is_enabled": self.is_enabled,
                "supports_dlr": False,
                "zmw_per_credit": self.zmw_per_credit,
            }

    def get_account_info(self, force_refresh: bool = False) -> Dict[str, Any]:
        """
        Read-only account metadata inquiry:
        GET /v1/account -> sms_balance, low_balance, sender_ids, shared_sender.
        """
        now = time.time()
        if (
            not force_refresh
            and _ACCOUNT_CACHE["data"]
            and (now - _ACCOUNT_CACHE["cached_at"]) < CACHE_TTL_SECONDS
        ):
            return _ACCOUNT_CACHE["data"]

        if self.dry_run or not self.api_key:
            res = {
                "success": True,
                "provider": self.display_name,
                "provider_connected": False,
                "dry_run": True,
                "sms_balance": 0.0,
                "low_balance": False,
                "sender_ids": [],
                "approved_sender_ids": [],
                "shared_sender": {
                    "sender_id": "PVT",
                    "daily_recipients": None,
                    "used_today": None,
                },
            }
            _ACCOUNT_CACHE["data"] = res
            _ACCOUNT_CACHE["cached_at"] = now
            return res

        try:
            resp = requests.get(
                self.account_url,
                headers={"X-API-Key": self.api_key, "Accept": "application/json"},
                timeout=self.timeout,
                allow_redirects=False,
            )
            if 300 <= resp.status_code < 400:
                return {
                    "success": False,
                    "http_status": resp.status_code,
                    "redirect_blocked": True,
                    "provider": self.display_name,
                    "provider_connected": False,
                    "dry_run": False,
                    "sms_balance": 0.0,
                    "low_balance": False,
                    "sender_ids": [],
                    "approved_sender_ids": [],
                    "shared_sender": None,
                    "error": f"Blocked unexpected redirect (HTTP {resp.status_code}) while checking Spindle account.",
                }
            if resp.status_code == 200:
                data = resp.json() or {}
                sender_ids = data.get("sender_ids") or []
                approved = [
                    s.get("sender_id")
                    for s in sender_ids
                    if isinstance(s, dict) and str(s.get("status", "")).lower() == "approved" and s.get("sender_id")
                ]
                raw_bal = data.get("sms_balance", 0)
                try:
                    bal_num = float(raw_bal)
                except (ValueError, TypeError):
                    bal_num = 0.0
                res = {
                    "success": True,
                    "http_status": 200,
                    "provider": self.display_name,
                    "provider_connected": True,
                    "dry_run": False,
                    "account_name": data.get("name"),
                    "sms_balance": bal_num,
                    "low_balance": bool(data.get("low_balance", False)),
                    "sender_ids": sender_ids,
                    "approved_sender_ids": approved,
                    "shared_sender": data.get("shared_sender") or None,
                }
                _ACCOUNT_CACHE["data"] = res
                _ACCOUNT_CACHE["cached_at"] = now
                return res

            err_data = {}
            try:
                err_data = resp.json() or {}
            except Exception:
                pass
            raw_err = err_data.get("message") or err_data.get("error") or f"HTTP {resp.status_code}"
            err_msg = self._sanitize_error_text(raw_err)
            return {
                "success": False,
                "http_status": resp.status_code,
                "provider": self.display_name,
                "provider_connected": False,
                "dry_run": False,
                "sms_balance": 0.0,
                "low_balance": False,
                "sender_ids": [],
                "approved_sender_ids": [],
                "shared_sender": None,
                "error": f"Failed to retrieve Spindle account (HTTP {resp.status_code}): {err_msg}",
            }
        except Exception as exc:
            return {
                "success": False,
                "http_status": None,
                "provider": self.display_name,
                "provider_connected": False,
                "dry_run": False,
                "sms_balance": 0.0,
                "low_balance": False,
                "sender_ids": [],
                "approved_sender_ids": [],
                "shared_sender": None,
                "error": f"Network error checking Spindle account: {type(exc).__name__}",
            }

    def request_sender_id(self, sender_id: str) -> Dict[str, Any]:
        """Request approval for a new custom Sender ID via POST /v1/sender-id."""
        ok, cleaned_or_err = validate_sender_id(sender_id)
        if not ok:
            return {"success": False, "error": cleaned_or_err}

        if self.dry_run or not self.api_key:
            return {
                "success": True,
                "sender_id": cleaned_or_err,
                "status": "pending_review",
                "dry_run": True,
                "message": f"[Dry-Run] Sender ID '{cleaned_or_err}' validated for Spindle submission.",
            }

        try:
            resp = requests.post(
                self.sender_id_url,
                json={"sender_id": cleaned_or_err},
                headers=self._headers(),
                timeout=self.timeout,
                allow_redirects=False,
            )
            if 300 <= resp.status_code < 400:
                return {
                    "success": False,
                    "http_status": resp.status_code,
                    "redirect_blocked": True,
                    "sender_id": cleaned_or_err,
                    "dry_run": False,
                    "error": f"Blocked unexpected redirect (HTTP {resp.status_code}) while requesting Sender ID.",
                }
            try:
                data = resp.json() or {}
            except Exception:
                data = {}
            if resp.status_code in (200, 201, 202):
                return {
                    "success": True,
                    "http_status": resp.status_code,
                    "sender_id": cleaned_or_err,
                    "status": data.get("status") or "pending",
                    "dry_run": False,
                    "message": data.get("message") or f"Sender ID '{cleaned_or_err}' submitted for review.",
                }
            raw_err = data.get("message") or data.get("error") or f"HTTP {resp.status_code}"
            err_msg = self._sanitize_error_text(raw_err)
            return {
                "success": False,
                "http_status": resp.status_code,
                "sender_id": cleaned_or_err,
                "dry_run": False,
                "error": f"Failed to request Sender ID (HTTP {resp.status_code}): {err_msg}",
            }
        except Exception as exc:
            return {
                "success": False,
                "http_status": None,
                "sender_id": cleaned_or_err,
                "dry_run": False,
                "error": f"Network error requesting Sender ID: {type(exc).__name__}",
            }


# ── PROVIDER FACTORY & SERVICE FUNCTIONS ──────────────────────────────────────

def get_sms_client(app=None) -> SpindleSMSClient:
    """Return the active SMS provider client (Spindle SMS is the sole active provider)."""
    return SpindleSMSClient(app=app)


def get_sms_balance(force_refresh: bool = False) -> Dict[str, Any]:
    """Retrieve current Spindle SMS credit balance with caching."""
    return get_sms_client().get_balance(force_refresh=force_refresh)


def get_sms_account_info(force_refresh: bool = False) -> Dict[str, Any]:
    """Retrieve current Spindle SMS account info (low_balance, sender_ids, shared_sender)."""
    return get_sms_client().get_account_info(force_refresh=force_refresh)


def send_sms(
    to_phone: str,
    message: str,
    sender_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Low-level dispatch for a single SMS via Spindle SMS."""
    return get_sms_client().send_single(
        to_phone=to_phone,
        message=message,
        sender_id=sender_id,
    )


# ── STAGE 8B WP1: PERSISTENT MONTHLY SMS CREDIT LEDGER & ATOMIC RESERVATIONS ──

CREDIT_QUANT = Decimal("0.0001")
SMS_IDEMPOTENCY_KEY_MAX_LEN = 100

_ALLOWED_RESERVATION_TRANSITIONS = {
    "reserved": {"settled", "released", "held_for_review", "uncertain"},
    "held_for_review": {"settled", "released"},
    "uncertain": {"settled", "released"},
    "settled": set(),
    "released": set(),
}


def normalize_sms_idempotency_key(raw_key: Optional[str]) -> Optional[str]:
    """
    Deterministic, collision-safe normalization for caller-supplied SMS idempotency keys.
    - Strips surrounding whitespace.
    - Returns None for None or whitespace-only input.
    - Keys > 100 chars are compacted to a deterministic 100-char `<prefix>:<sha256[:32]>` form
      so both SMSCreditReservation (120) and SMSMessage (100) stay consistent without silent truncation.
    """
    if raw_key is None:
        return None
    clean = str(raw_key).strip()
    if not clean:
        return None
    if len(clean) <= SMS_IDEMPOTENCY_KEY_MAX_LEN:
        return clean
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:32]
    head_len = SMS_IDEMPOTENCY_KEY_MAX_LEN - 1 - len(digest)  # 67 chars
    return f"{clean[:head_len]}:{digest}"


def build_school_scoped_sms_message_key(school_id: int, normalized_key: Optional[str]) -> Optional[str]:
    """
    Derive a deterministic, collision-safe school-scoped key (<= 100 chars) for
    `SMSMessage.idempotency_key` (which carries a global unique constraint), while
    `SMSCreditReservation` preserves the normalized caller key under `UNIQUE(school_id, idempotency_key)`.
    """
    if not normalized_key:
        return None
    prefix = f"s{int(school_id)}:"
    candidate = f"{prefix}{normalized_key}"
    if len(candidate) <= SMS_IDEMPOTENCY_KEY_MAX_LEN:
        return candidate
    digest = hashlib.sha256(normalized_key.encode("utf-8")).hexdigest()[:32]
    head_len = max(1, SMS_IDEMPOTENCY_KEY_MAX_LEN - len(prefix) - 1 - len(digest))
    return f"{prefix}{normalized_key[:head_len]}:{digest}"


def _to_credit_decimal(value: Any) -> Decimal:
    """Convert a credit amount to a non-negative 4-decimal Decimal without float drift."""
    if value is None or isinstance(value, bool):
        raise ValueError("Invalid credit value.")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid credit value: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError("Credit value must be finite.")
    if dec < Decimal("0"):
        raise ValueError("Credit value cannot be negative.")
    return dec.quantize(CREDIT_QUANT, rounding=ROUND_HALF_UP)


def get_sms_period_key(school: Optional[School] = None, now_utc=None) -> str:
    """Return the school-local calendar month key (`YYYY-MM`, defaulting to Africa/Lusaka)."""
    from utils import get_school_today

    local_today = get_school_today(school=school, now_utc=now_utc)
    return local_today.strftime("%Y-%m")


def get_plan_sms_allowance(plan: Optional[str]) -> Decimal:
    """Resolve the authoritative monthly SMS credit allowance for a subscription plan."""
    from config import Config

    plan_key = (plan or "free").strip().lower()
    allowances = None
    try:
        allowances = current_app.config.get("PLAN_SMS_ALLOWANCES")
    except RuntimeError:
        allowances = None
    if not isinstance(allowances, dict):
        allowances = Config.PLAN_SMS_ALLOWANCES
    raw = allowances.get(plan_key)
    if raw is None:
        return Decimal("0.0000")
    return _to_credit_decimal(raw)


def get_or_create_monthly_sms_usage(
    school_id: int,
    *,
    period_key: Optional[str] = None,
    lock: bool = False,
    now_utc=None,
) -> Optional[SMSMonthlyUsage]:
    """
    Fetch or atomically create a school's monthly SMS usage record.
    - Upgrade raises `allowance_credits` immediately without resetting consumed/reserved credits.
    - Downgrade does NOT reduce `allowance_credits` in the current calendar month.
    - No rollover: each calendar month starts fresh with `consumed=0`, `reserved=0`.
    """
    school = db.session.get(School, school_id)
    if not school:
        return None

    eff_period = period_key or get_sms_period_key(school=school, now_utc=now_utc)
    plan_key = (school.plan or "free").strip().lower()
    plan_allowance = get_plan_sms_allowance(plan_key)

    def _query_usage():
        q = db.session.query(SMSMonthlyUsage).filter_by(
            school_id=school_id, period_key=eff_period
        )
        if lock:
            q = q.with_for_update().populate_existing()
        return q.first()

    usage = _query_usage()
    if usage is None:
        try:
            with db.session.begin_nested():
                usage = SMSMonthlyUsage(
                    school_id=school_id,
                    period_key=eff_period,
                    plan_at_snapshot=plan_key,
                    allowance_credits=plan_allowance,
                    bonus_credits=Decimal("0.0000"),
                    reserved_credits=Decimal("0.0000"),
                    consumed_credits=Decimal("0.0000"),
                    released_credits=Decimal("0.0000"),
                )
                db.session.add(usage)
                db.session.flush()
            if lock:
                usage = _query_usage()
        except IntegrityError:
            # Concurrent insert won the race on (school_id, period_key); re-select locked row.
            usage = _query_usage()

    if usage is None:
        return None

    # Mid-month upgrade increases allowance immediately; downgrade applies next month.
    existing_allowance = _to_credit_decimal(usage.allowance_credits)
    if plan_allowance > existing_allowance:
        usage.allowance_credits = plan_allowance
        usage.plan_at_snapshot = plan_key
        usage.updated_at = utc_now()

    return usage


def get_school_monthly_sms_summary(
    school_id: int,
    *,
    period_key: Optional[str] = None,
    now_utc=None,
) -> Optional[Dict[str, Any]]:
    """
    Return a school-scoped read-only snapshot of monthly SMS allowance and balances.
    - Reflects mid-month plan upgrades immediately without mutating the database.
    - Never prematurely applies a mid-month downgrade to the current period.
    - Reports `subscription_active` so inactive/expired schools are never mistaken as eligible to send.
    """
    school = db.session.get(School, school_id)
    if not school:
        return None
    eff_period = period_key or get_sms_period_key(school=school, now_utc=now_utc)
    sub_active = bool(school.is_active and school.subscription_active())
    current_plan = (school.plan or "free").strip().lower()
    current_plan_allowance = get_plan_sms_allowance(current_plan)

    usage = (
        db.session.query(SMSMonthlyUsage)
        .filter_by(school_id=school_id, period_key=eff_period)
        .first()
    )
    if usage is None:
        return {
            "school_id": school_id,
            "period_key": eff_period,
            "plan": current_plan,
            "subscription_active": sub_active,
            "allowance_credits": current_plan_allowance,
            "bonus_credits": Decimal("0.0000"),
            "reserved_credits": Decimal("0.0000"),
            "consumed_credits": Decimal("0.0000"),
            "released_credits": Decimal("0.0000"),
            "available_credits": current_plan_allowance if sub_active else Decimal("0.0000"),
        }

    stored_allowance = _to_credit_decimal(usage.allowance_credits)
    bonus = _to_credit_decimal(usage.bonus_credits)
    reserved = _to_credit_decimal(usage.reserved_credits)
    consumed = _to_credit_decimal(usage.consumed_credits)
    released = _to_credit_decimal(usage.released_credits)

    if sub_active and current_plan_allowance > stored_allowance:
        effective_allowance = current_plan_allowance
        effective_plan = current_plan
    else:
        effective_allowance = stored_allowance
        effective_plan = usage.plan_at_snapshot

    effective_available = (
        (effective_allowance + bonus) - consumed - reserved
        if sub_active
        else Decimal("0.0000")
    )
    return {
        "school_id": school_id,
        "period_key": usage.period_key,
        "plan": effective_plan,
        "subscription_active": sub_active,
        "allowance_credits": effective_allowance,
        "bonus_credits": bonus,
        "reserved_credits": reserved,
        "consumed_credits": consumed,
        "released_credits": released,
        "available_credits": effective_available,
    }


def reserve_sms_credits(
    school_id: int,
    credits_needed: Any,
    idempotency_key: str,
    *,
    period_key: Optional[str] = None,
    now_utc=None,
    check_daily_cap: bool = False,
    daily_limit: Any = 0,
    commit: bool = True,
    is_normalized: bool = False,
) -> Dict[str, Any]:
    """
    Phase A (Atomic Reserve):
    - Enforces active subscription (`School.subscription_active()`).
    - Locks the school's `SMSMonthlyUsage` row (`SELECT ... FOR UPDATE` on PostgreSQL).
    - Enforces monthly available credits (`allowance + bonus - consumed - reserved`).
    - Optionally checks the secondary per-school daily credit cap without double-counting.
    - Creates an idempotent `SMSCreditReservation` and commits before any external HTTP call.
    - When `is_normalized=True` (internal boundary from `send_school_sms`), skips redundant
      re-normalization while still validating non-empty string length bounds.
    """
    if is_normalized:
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or idempotency_key != idempotency_key.strip()
            or len(idempotency_key) > SMS_IDEMPOTENCY_KEY_MAX_LEN
        ):
            raise ValueError("Pre-normalized idempotency_key is invalid.")
        clean_key = idempotency_key
    else:
        clean_key = normalize_sms_idempotency_key(idempotency_key)
        if not clean_key:
            raise ValueError("idempotency_key is required for SMS credit reservation.")
    needed = _to_credit_decimal(credits_needed)
    if needed <= Decimal("0.0000"):
        raise ValueError("Reserved credits must be greater than zero.")

    school = db.session.get(School, school_id)
    if not school or not school.is_active or not school.subscription_active():
        return {
            "ok": False,
            "duplicate": False,
            "code": "SUBSCRIPTION_INACTIVE",
            "error": "School subscription is inactive or expired. SMS sending is blocked.",
            "reservation": None,
            "usage": None,
        }

    # Check existing school-scoped idempotency reservation first (locked)
    existing_res = (
        db.session.query(SMSCreditReservation)
        .filter_by(school_id=school_id, idempotency_key=clean_key)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if existing_res is not None and existing_res.status in (
        "reserved",
        "settled",
        "held_for_review",
        "uncertain",
    ):
        existing_usage = (
            db.session.query(SMSMonthlyUsage)
            .filter_by(id=existing_res.usage_id, school_id=school_id)
            .first()
        )
        return {
            "ok": True,
            "duplicate": True,
            "code": "IDEMPOTENT_DUPLICATE",
            "error": None,
            "reservation": existing_res,
            "usage": existing_usage,
        }

    usage = get_or_create_monthly_sms_usage(
        school_id, period_key=period_key, lock=True, now_utc=now_utc
    )
    if usage is None:
        return {
            "ok": False,
            "duplicate": False,
            "code": "SCHOOL_NOT_FOUND",
            "error": "School account not found.",
            "reservation": None,
            "usage": None,
        }

    available = usage.available_credits
    if available < needed:
        if commit:
            db.session.rollback()
        return {
            "ok": False,
            "duplicate": False,
            "code": "MONTHLY_SMS_ALLOWANCE_EXCEEDED",
            "error": (
                f"Monthly SMS credit allowance reached "
                f"({available.normalize()} credits remaining, {needed.normalize()} required)."
            ),
            "available_credits": available,
            "reservation": None,
            "usage": usage,
        }

    # Secondary velocity safeguard: existing per-school daily credit cap (no double-counting)
    if check_daily_cap and daily_limit and float(daily_limit) > 0:
        daily_cap_dec = _to_credit_decimal(daily_limit)
        day_start = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
        used_today_raw = (
            db.session.query(db.func.coalesce(db.func.sum(SMSMessage.cost), 0.0))
            .filter(
                SMSMessage.school_id == school_id,
                SMSMessage.status.in_(("sent", "delivered", "held_for_review")),
                SMSMessage.created_at >= day_start,
            )
            .scalar()
            or 0.0
        )
        used_today = _to_credit_decimal(used_today_raw)
        if used_today + needed > daily_cap_dec:
            if commit:
                db.session.rollback()
            return {
                "ok": False,
                "duplicate": False,
                "code": "DAILY_SMS_LIMIT_EXCEEDED",
                "error": (
                    f"Daily school SMS credit limit ({int(daily_cap_dec)} credits) reached."
                ),
                "reservation": None,
                "usage": usage,
            }

    usage.reserved_credits = _to_credit_decimal(usage.reserved_credits) + needed
    usage.updated_at = utc_now()

    if existing_res is not None and existing_res.status == "released":
        # Explicit retry of a previously definitively failed/released idempotency key
        existing_res.usage_id = usage.id
        existing_res.reserved_credits = needed
        existing_res.settled_credits = Decimal("0.0000")
        existing_res.status = "reserved"
        existing_res.provider_message_id = None
        existing_res.updated_at = utc_now()
        reservation = existing_res
    else:
        reservation = SMSCreditReservation(
            school_id=school_id,
            usage_id=usage.id,
            idempotency_key=clean_key,
            reserved_credits=needed,
            settled_credits=Decimal("0.0000"),
            status="reserved",
        )
        db.session.add(reservation)

    try:
        db.session.flush()
        if commit:
            db.session.commit()
    except IntegrityError:
        db.session.rollback()
        race_res = (
            db.session.query(SMSCreditReservation)
            .filter_by(school_id=school_id, idempotency_key=clean_key)
            .first()
        )
        race_usage = (
            db.session.query(SMSMonthlyUsage)
            .filter_by(id=race_res.usage_id, school_id=school_id)
            .first()
            if race_res
            else None
        )
        return {
            "ok": True,
            "duplicate": True,
            "code": "IDEMPOTENT_DUPLICATE",
            "error": None,
            "reservation": race_res,
            "usage": race_usage,
        }

    return {
        "ok": True,
        "duplicate": False,
        "code": "RESERVED",
        "error": None,
        "reservation": reservation,
        "usage": usage,
    }


def _load_locked_reservation_and_usage(
    school_id: int, reservation_id: int, target_status: str
) -> Tuple[SMSCreditReservation, SMSMonthlyUsage]:
    res = (
        db.session.query(SMSCreditReservation)
        .filter_by(id=reservation_id, school_id=school_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if res is None:
        raise ValueError("SMS credit reservation not found for this school.")

    allowed = _ALLOWED_RESERVATION_TRANSITIONS.get(res.status, set())
    if target_status not in allowed:
        raise ValueError(
            f"Invalid SMS credit reservation state transition: {res.status} -> {target_status}."
        )

    usage = (
        db.session.query(SMSMonthlyUsage)
        .filter_by(id=res.usage_id, school_id=school_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if usage is None:
        raise ValueError("Associated monthly SMS usage record not found for this school.")

    return res, usage


def settle_sms_reservation(
    school_id: int,
    reservation_id: int,
    actual_credits: Any,
    *,
    provider_message_id: Optional[str] = None,
    sms_message_id: Optional[int] = None,
    commit: bool = True,
) -> SMSCreditReservation:
    """
    Phase C (Confirmed Acceptance/Send):
    Atomically move actual provider usage into consumed credits and release any unused reserve.
    """
    actual = _to_credit_decimal(actual_credits)
    res, usage = _load_locked_reservation_and_usage(school_id, reservation_id, "settled")

    reserved = _to_credit_decimal(res.reserved_credits)
    unused = max(Decimal("0.0000"), reserved - actual)

    usage.reserved_credits = max(
        Decimal("0.0000"), _to_credit_decimal(usage.reserved_credits) - reserved
    )
    usage.consumed_credits = _to_credit_decimal(usage.consumed_credits) + actual
    usage.released_credits = _to_credit_decimal(usage.released_credits) + unused
    usage.updated_at = utc_now()

    res.settled_credits = actual
    res.status = "settled"
    if provider_message_id:
        res.provider_message_id = provider_message_id
    if sms_message_id is not None:
        res.sms_message_id = sms_message_id
    res.updated_at = utc_now()

    if commit:
        db.session.commit()
    return res


def release_sms_reservation(
    school_id: int,
    reservation_id: int,
    *,
    sms_message_id: Optional[int] = None,
    commit: bool = True,
) -> SMSCreditReservation:
    """
    Phase C (Definitive Failure / Rejection / Cancellation):
    Atomically release reserved credits back to available balance without charging consumption.
    """
    res, usage = _load_locked_reservation_and_usage(school_id, reservation_id, "released")

    reserved = _to_credit_decimal(res.reserved_credits)
    usage.reserved_credits = max(
        Decimal("0.0000"), _to_credit_decimal(usage.reserved_credits) - reserved
    )
    usage.released_credits = _to_credit_decimal(usage.released_credits) + reserved
    usage.updated_at = utc_now()

    res.settled_credits = Decimal("0.0000")
    res.status = "released"
    if sms_message_id is not None:
        res.sms_message_id = sms_message_id
    res.updated_at = utc_now()

    if commit:
        db.session.commit()
    return res


def mark_sms_reservation_held(
    school_id: int,
    reservation_id: int,
    *,
    provider_message_id: Optional[str] = None,
    sms_message_id: Optional[int] = None,
    commit: bool = True,
) -> SMSCreditReservation:
    """
    Phase C (HTTP 202 Held for Safety Review):
    Retain reserved credits in `reserved_credits` until provider confirms or rejects.
    """
    res, _ = _load_locked_reservation_and_usage(school_id, reservation_id, "held_for_review")
    res.status = "held_for_review"
    if provider_message_id:
        res.provider_message_id = provider_message_id
    if sms_message_id is not None:
        res.sms_message_id = sms_message_id
    res.updated_at = utc_now()

    if commit:
        db.session.commit()
    return res


def mark_sms_reservation_uncertain(
    school_id: int,
    reservation_id: int,
    *,
    sms_message_id: Optional[int] = None,
    commit: bool = True,
) -> SMSCreditReservation:
    """
    Phase C (Timeout / Ambiguous Network Outcome):
    Retain reserved credits in `reserved_credits` until reconciled; never auto-release.
    """
    res, _ = _load_locked_reservation_and_usage(school_id, reservation_id, "uncertain")
    res.status = "uncertain"
    if sms_message_id is not None:
        res.sms_message_id = sms_message_id
    res.updated_at = utc_now()

    if commit:
        db.session.commit()
    return res


def send_school_sms(
    school_id: int,
    to_phone: Optional[str] = None,
    message: Optional[str] = None,
    category: str = "general",
    student_id: Optional[int] = None,
    recipient_name: Optional[str] = None,
    recipient_user_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
    sender_id_override: Optional[str] = None,
    commit: bool = True,
    pace: bool = False,
    **kwargs,
) -> SMSMessage:
    """
    High-level, transaction-safe SMS dispatch function for SchoolStacks via Spindle SMS.
    - Enforces idempotency deduplication (never duplicates sent/queued/held_for_review).
    - Retries failed/disabled/blocked records in-place without IntegrityError.
    - Never sets delivered_at for Spindle messages (200 = network accepted, not handset delivered).
    - Enforces persistent monthly SMS credit ledger (two-phase reserve -> dispatch -> settle)
      when live sending is active (`not client.dry_run`).
    - Preserves existing per-school daily credit cap as a secondary velocity guard.
    - Stores credits_used in SMSMessage.cost.
    """
    to_phone = kwargs.get("recipient_phone") or to_phone or ""
    message = kwargs.get("message_text") or message or ""
    category = kwargs.get("message_type") or category
    sender_id_override = kwargs.get("sender_id") or sender_id_override

    # 1. Normalize idempotency key once and check existing school-scoped SMSMessage
    norm_idemp_key = normalize_sms_idempotency_key(idempotency_key)
    scoped_msg_key = build_school_scoped_sms_message_key(school_id, norm_idemp_key)

    existing = None
    if norm_idemp_key:
        existing = SMSMessage.query.filter_by(
            school_id=school_id, idempotency_key=scoped_msg_key
        ).first()
        if existing is None:
            # Backward-compatible lookup for historical records stored without the school prefix
            existing = SMSMessage.query.filter_by(
                school_id=school_id, idempotency_key=norm_idemp_key
            ).first()
        if existing and existing.status in ("sent", "delivered", "queued", "held_for_review"):
            logger.info("Idempotent duplicate SMS detected: %s. Returning existing record.", norm_idemp_key)
            return existing

    def _save_or_retry_record(
        *,
        phone_val: str,
        status_val: str,
        provider_message_id: Optional[str] = None,
        cost_val: float = 0.0,
        error_msg: Optional[str] = None,
        sent_at_val=None,
        do_commit: Optional[bool] = None,
    ) -> SMSMessage:
        should_commit = commit if do_commit is None else do_commit
        if existing is not None:
            existing.recipient_phone = phone_val
            existing.recipient_name = recipient_name or existing.recipient_name
            existing.recipient_user_id = recipient_user_id or existing.recipient_user_id
            existing.student_id = student_id or existing.student_id
            existing.message_body = message
            existing.category = category
            existing.provider = "spindle"
            existing.status = status_val
            existing.provider_message_id = provider_message_id
            existing.cost = cost_val
            existing.error_message = error_msg
            existing.sent_at = sent_at_val
            existing.delivered_at = None  # Spindle does not provide handset DLR
            existing.retry_count = (existing.retry_count or 0) + 1
            existing.updated_at = utc_now()
            sms_rec = existing
        else:
            sms_rec = SMSMessage(
                school_id=school_id,
                recipient_phone=phone_val,
                recipient_name=recipient_name,
                recipient_user_id=recipient_user_id,
                student_id=student_id,
                message_body=message,
                category=category,
                provider="spindle",
                status=status_val,
                provider_message_id=provider_message_id,
                cost=cost_val,
                error_message=error_msg,
                sent_at=sent_at_val,
                delivered_at=None,
                idempotency_key=scoped_msg_key,
            )
            db.session.add(sms_rec)
        if should_commit:
            db.session.commit()
        return sms_rec

    # 2. Normalise phone number
    is_valid, norm_phone = normalise_phone_number(to_phone)
    if not is_valid:
        return _save_or_retry_record(
            phone_val=to_phone or "unknown",
            status_val="failed",
            cost_val=0.0,
            error_msg="Invalid recipient phone number format.",
        )

    # 3. Check school & global SMS enablement
    settings = SMSSettings.query.filter_by(school_id=school_id).first()
    school_sms_enabled = settings.is_enabled if settings else False

    client = get_sms_client()
    if not client.is_enabled or not school_sms_enabled:
        return _save_or_retry_record(
            phone_val=str(norm_phone).lstrip("+"),
            status_val="disabled",
            cost_val=0.0,
            error_msg="SMS sending is not enabled for this school.",
        )

    effective_sender = sender_id_override or (settings.sender_id if settings else None) or client.default_sender_id
    est_credits = _to_credit_decimal(estimate_sms_segments(message)["segments"] or 1)

    # Phase A: Atomic monthly credit reservation + secondary daily cap (live mode only; dry-run never consumes credits)
    reservation_id: Optional[int] = None
    if not client.dry_run:
        res_idemp_key = norm_idemp_key or f"auto_{school_id}_{uuid.uuid4().hex}"
        reserve_out = reserve_sms_credits(
            school_id=school_id,
            credits_needed=est_credits,
            idempotency_key=res_idemp_key,
            check_daily_cap=bool(client.daily_school_credit_limit > 0),
            daily_limit=client.daily_school_credit_limit,
            commit=True,
            is_normalized=True,
        )
        if not reserve_out["ok"]:
            return _save_or_retry_record(
                phone_val=str(norm_phone).lstrip("+"),
                status_val="failed",
                cost_val=0.0,
                error_msg=reserve_out["error"],
            )
        if reserve_out.get("duplicate"):
            dup_res = reserve_out.get("reservation")
            if dup_res and dup_res.sms_message_id:
                linked_msg = (
                    db.session.query(SMSMessage)
                    .filter_by(id=dup_res.sms_message_id, school_id=school_id)
                    .first()
                )
                if linked_msg is not None:
                    return linked_msg
            if existing is not None:
                return existing
            return _save_or_retry_record(
                phone_val=str(norm_phone).lstrip("+"),
                status_val="failed",
                cost_val=0.0,
                error_msg="Duplicate SMS request blocked: existing credit reservation is already active or uncertain.",
            )
        reservation_id = reserve_out["reservation"].id

    # Phase B: Dispatch via SpindleSMSClient OUTSIDE any database lock
    result = client.send_single(
        to_phone=str(norm_phone).lstrip("+"),
        message=message,
        sender_id=effective_sender,
        pace=pace,
    )

    status_val = result.get("status") or ("sent" if result.get("success") else "failed")
    sent_at_val = utc_now() if status_val in ("sent", "held_for_review") else None
    actual_exact = result.get("credits_used_exact")
    if actual_exact is not None:
        actual_dec = _to_credit_decimal(actual_exact)
    else:
        actual_dec = _to_credit_decimal(result.get("credits_used", result.get("cost", 0.0)) or 0.0)

    # Dry-run path: save simulated SMSMessage without touching monthly credit ledger
    if reservation_id is None:
        return _save_or_retry_record(
            phone_val=str(norm_phone).lstrip("+"),
            status_val=status_val,
            provider_message_id=result.get("message_id"),
            cost_val=float(actual_dec),
            error_msg=result.get("error"),
            sent_at_val=sent_at_val,
        )

    # Phase C: Short atomic settlement/release transaction
    try:
        sms_rec = _save_or_retry_record(
            phone_val=str(norm_phone).lstrip("+"),
            status_val=status_val,
            provider_message_id=result.get("message_id"),
            cost_val=float(actual_dec),
            error_msg=result.get("error"),
            sent_at_val=sent_at_val,
            do_commit=False,
        )
        db.session.flush()

        if status_val == "sent":
            settle_sms_reservation(
                school_id=school_id,
                reservation_id=reservation_id,
                actual_credits=actual_dec,
                provider_message_id=result.get("message_id"),
                sms_message_id=sms_rec.id,
                commit=False,
            )
        elif status_val == "held_for_review":
            mark_sms_reservation_held(
                school_id=school_id,
                reservation_id=reservation_id,
                provider_message_id=result.get("message_id"),
                sms_message_id=sms_rec.id,
                commit=False,
            )
        elif result.get("uncertain"):
            mark_sms_reservation_uncertain(
                school_id=school_id,
                reservation_id=reservation_id,
                sms_message_id=sms_rec.id,
                commit=False,
            )
        else:
            release_sms_reservation(
                school_id=school_id,
                reservation_id=reservation_id,
                sms_message_id=sms_rec.id,
                commit=False,
            )

        if commit:
            db.session.commit()
        return sms_rec
    except Exception as exc:
        db.session.rollback()
        logger.error(
            "SMS credit settlement transaction failed for school_id=%s reservation_id=%s: %s",
            school_id,
            reservation_id,
            type(exc).__name__,
        )
        raise


def send_parent_notification(
    school_id: int,
    parent_id: Optional[int],
    student_id: Optional[int],
    message: str,
    category: str = "general",
    idempotency_key: Optional[str] = None,
) -> Optional[SMSMessage]:
    """Send a targeted notification SMS to a student's parent/guardian."""
    parent = None
    if parent_id:
        parent = Parent.query.filter_by(id=parent_id, school_id=school_id).first()
    elif student_id:
        link = ParentStudent.query.filter_by(student_id=student_id, school_id=school_id).first()
        if link:
            parent = Parent.query.filter_by(id=link.parent_id, school_id=school_id).first()
        else:
            student = Student.query.filter_by(id=student_id, school_id=school_id).first()
            if student and student.parent_id:
                parent = Parent.query.filter_by(id=student.parent_id, school_id=school_id).first()

    if not parent or not parent.phone:
        logger.warning("Cannot send parent SMS: no parent phone found (student_id=%s, parent_id=%s)", student_id, parent_id)
        return None

    return send_school_sms(
        school_id=school_id,
        to_phone=parent.phone,
        message=message,
        category=category,
        student_id=student_id,
        recipient_name=f"{parent.first_name} {parent.last_name}".strip(),
        recipient_user_id=parent.user_id,
        idempotency_key=idempotency_key,
    )


def send_fees_reminder(
    school_id: int,
    student_id: int,
    invoice_id: Any,
    amount_due: float,
    due_date: str,
    currency: str = "ZMW",
) -> Optional[SMSMessage]:
    """Dispatch a standardized fee balance reminder SMS to the parent."""
    if amount_due <= 0:
        return None

    school = db.session.get(School, school_id)
    student = Student.query.filter_by(id=student_id, school_id=school_id).first()
    if not school or not student:
        return None

    settings = SMSSettings.query.filter_by(school_id=school_id).first()
    if settings and settings.fee_custom_message:
        msg = (
            settings.fee_custom_message
            .replace("{student_name}", f"{student.first_name} {student.last_name}")
            .replace("{amount}", f"{currency} {amount_due:,.2f}")
            .replace("{balance}", f"{amount_due:,.2f}")
            .replace("{due_date}", str(due_date))
            .replace("{school_name}", school.name)
        )
    else:
        msg = (
            f"{school.name}: Dear Parent/Guardian, please note that fees for "
            f"{student.first_name} {student.last_name} have an outstanding balance of "
            f"{currency} {amount_due:,.2f} due on {due_date}. Thank you."
        )

    idemp_key = f"fee_rem_{school_id}_{student_id}_{invoice_id}_{due_date}"
    return send_parent_notification(
        school_id=school_id,
        parent_id=student.parent_id,
        student_id=student_id,
        message=msg,
        category="fee_reminder",
        idempotency_key=idemp_key,
    )


def send_absence_alert(
    school_id: int,
    student_id: int,
    attendance_date: str,
    consecutive_days: int = 1,
) -> Optional[SMSMessage]:
    """Dispatch an automated absence/absenteeism alert SMS to the student's guardian."""
    school = db.session.get(School, school_id)
    student = Student.query.filter_by(id=student_id, school_id=school_id).first()
    if not school or not student:
        return None

    settings = SMSSettings.query.filter_by(school_id=school_id).first()
    if settings and settings.absenteeism_custom_message:
        msg = (
            settings.absenteeism_custom_message
            .replace("{student_name}", f"{student.first_name} {student.last_name}")
            .replace("{days}", str(consecutive_days))
            .replace("{date}", str(attendance_date))
            .replace("{school_name}", school.name)
        )
    else:
        if consecutive_days >= 3:
            msg = (
                f"URGENT - {school.name}: {student.first_name} {student.last_name} has been "
                f"absent for {consecutive_days} consecutive school days (latest: {attendance_date}). "
                f"Please contact the school office immediately."
            )
        else:
            msg = (
                f"{school.name}: {student.first_name} {student.last_name} was marked absent "
                f"for {consecutive_days} consecutive days ({attendance_date}). Please confirm their wellbeing."
            )

    idemp_key = f"abs_alert_{school_id}_{student_id}_{attendance_date}_{consecutive_days}"
    return send_parent_notification(
        school_id=school_id,
        parent_id=student.parent_id,
        student_id=student_id,
        message=msg,
        category="absenteeism",
        idempotency_key=idemp_key,
    )


def send_test_sms(
    school_id: int,
    to_phone: str,
    message: Optional[str] = None,
) -> SMSMessage:
    """Send a test SMS from the Admin portal."""
    school = db.session.get(School, school_id)
    school_name = school.name if school else "SchoolStacks"
    text = message or f"{school_name}: Test SMS sent via Spindle SMS gateway. Configuration verified."
    return send_school_sms(
        school_id=school_id,
        to_phone=to_phone,
        message=text,
        category="test",
        recipient_name="Admin Test",
    )
