"""
services/lipila.py — Lipila Payment Gateway Client (Zambia)
Supports Mobile Money (MTN MoMo, Airtel Money, Zamtel Kwacha) and Card Collections,
Transaction Status Reconciliation, Webhook Verification, and a strictly guarded
Development/Testing Sandbox Simulator.
"""
import hmac
import hashlib
import ipaddress
import logging
import re
import secrets
from datetime import datetime, timezone
from urllib.parse import urlparse
import requests
from flask import current_app, url_for

logger = logging.getLogger(__name__)

ZAMBIA_PHONE_RE = re.compile(r"^(?:260|0)?(9[567]\d{7}|7[567]\d{7})$")

_PLACEHOLDER_MARKERS = (
    "replace_with",
    "your_",
    "changeme",
    "placeholder",
    "example",
)

_UNSAFE_PROD_CALLBACK_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "127.0.0.1",
    "0.0.0.0",
    "::1",
    "::",
}

_UNSAFE_PROD_CALLBACK_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
)


def is_placeholder_secret(value: str | None) -> bool:
    """Return True if a secret value is missing, empty, whitespace-only, or matches a known placeholder."""
    raw = str(value or "").strip().lower()
    if not raw:
        return True
    return any(marker in raw for marker in _PLACEHOLDER_MARKERS)


_is_placeholder_secret = is_placeholder_secret


def _is_unsafe_production_ip(host: str) -> bool:
    """Return True if `host` is an IP literal in a non-global, private, loopback, link-local, or reserved range."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False

    # Check IPv4-mapped IPv6 addresses (e.g. ::ffff:127.0.0.1, ::ffff:169.254.169.254)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        mapped = ip.ipv4_mapped
        if (
            mapped.is_loopback
            or mapped.is_private
            or mapped.is_link_local
            or mapped.is_unspecified
            or mapped.is_reserved
            or mapped.is_multicast
            or not mapped.is_global
        ):
            return True

    return bool(
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_reserved
        or ip.is_multicast
        or not ip.is_global
    )


def validate_lipila_callback_url(callback_url: str | None, *, require_https: bool) -> str:
    """
    Validate Lipila webhook callback URL before initiating payment (ACT-L3 / ACT-L3-F2).
    - Purely lexical/standard-library validation (no DNS resolution or outbound network calls).
    - In production (`require_https=True`): requires non-empty HTTPS URL with a valid public
      hostname or public global IP, no embedded credentials, no control characters/backslashes,
      no IPv6 zone identifiers, and rejects loopback, RFC1918/ULA private, link-local, cloud
      metadata (169.254.169.254), unspecified, reserved, multicast, `.local`, and `.internal`
      destinations.
    - In non-production (`require_https=False`): allows empty (when optional) or valid http/https
      URL with no embedded credentials, control characters, backslashes, or malformed hostnames.
    - Never silently rewrites invalid URLs and never logs sensitive URL components.
    """
    url = str(callback_url or "").strip()
    if not url:
        if require_https:
            raise LipilaError("LIPILA_CALLBACK_URL must be configured with a valid HTTPS URL in production.")
        return ""

    if any(ord(ch) < 32 or ch in ("\x7f", "\\") for ch in url):
        raise LipilaError("Invalid Lipila callback URL configuration.")

    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise LipilaError("Malformed Lipila callback URL configuration.") from exc

    scheme = (parsed.scheme or "").lower()
    if parsed.username or parsed.password:
        raise LipilaError("Lipila callback URL must not contain embedded credentials.")

    # Reject IPv6 zone identifiers (e.g., https://[fe80::1%25eth0]/...)
    if "%" in (parsed.netloc or ""):
        raise LipilaError("Lipila callback URL contains an invalid host identifier.")

    raw_host = (parsed.hostname or "").strip()
    if not raw_host:
        raise LipilaError("Lipila callback URL is missing a valid hostname.")

    # Validate port if present
    try:
        _ = parsed.port
    except ValueError as exc:
        raise LipilaError("Lipila callback URL contains an invalid port.") from exc

    # Normalize trailing dot and validate IDNA encoding
    host_no_dot = raw_host.rstrip(".")
    if not host_no_dot:
        raise LipilaError("Lipila callback URL is missing a valid hostname.")

    is_ip_literal = False
    try:
        ipaddress.ip_address(host_no_dot)
        host_ascii = host_no_dot.lower()
        is_ip_literal = True
    except ValueError:
        try:
            host_ascii = host_no_dot.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise LipilaError("Lipila callback URL contains an invalid hostname.") from exc
        if not host_ascii or " " in host_ascii:
            raise LipilaError("Lipila callback URL contains an invalid hostname.")

    if require_https:
        if scheme != "https":
            raise LipilaError("Lipila callback URL must use HTTPS in production.")
        if host_ascii in _UNSAFE_PROD_CALLBACK_HOSTS or any(
            host_ascii.endswith(sfx) for sfx in _UNSAFE_PROD_CALLBACK_SUFFIXES
        ):
            raise LipilaError("Lipila callback URL must not point to a local or internal host in production.")
        if is_ip_literal:
            if _is_unsafe_production_ip(host_ascii):
                raise LipilaError("Lipila callback URL must not point to a private or reserved IP address in production.")
        elif "." not in host_ascii:
            raise LipilaError("Lipila callback URL must use a valid public domain in production.")
    else:
        if scheme not in ("http", "https"):
            raise LipilaError("Lipila callback URL must use http or https.")

    return url


def normalize_zambia_phone(phone: str) -> str:
    """Normalize a Zambian mobile number to international format 260XXXXXXXXX."""
    if not phone:
        return ""
    cleaned = re.sub(r"[\s\-\+\(\)]", "", str(phone))
    m = ZAMBIA_PHONE_RE.match(cleaned)
    if not m:
        return ""
    return f"260{m.group(1)}"


class LipilaError(Exception):
    """Operational error communicating with Lipila API."""


class LipilaClient:
    """Client for Lipila Collections API (v1)."""

    def __init__(self, app=None):
        cfg = (app or current_app).config
        self.env = str(cfg.get("LIPILA_ENV") or "sandbox").strip().lower() or "sandbox"
        self.is_production = bool(cfg.get("IS_PRODUCTION", False))
        self.api_key = str(cfg.get("LIPILA_API_KEY") or "").strip()
        self.webhook_secret = str(cfg.get("LIPILA_WEBHOOK_SECRET") or "").strip()
        self.currency = str(cfg.get("LIPILA_CURRENCY") or "ZMW").strip() or "ZMW"
        live_url = str(cfg.get("LIPILA_LIVE_URL") or "https://api.lipila.io/api/v1").strip()
        sandbox_url = str(cfg.get("LIPILA_SANDBOX_URL") or "https://api.lipila.dev/api/v1").strip()
        self.base_url = (
            live_url
            if self.env == "production" or self.is_production
            else sandbox_url
        ).rstrip("/")
        self.simulator_enabled = (
            not self.is_production
            and self.env != "production"
            and bool(cfg.get("LIPILA_SIMULATOR_ENABLED", False))
        )
        self.timeout = 20

    @staticmethod
    def generate_reference(prefix: str = "LPL") -> str:
        """Generate a unique, collision-resistant transaction reference."""
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        rand = secrets.token_hex(4).upper()
        return f"{prefix}-{ts}-{rand}"

    def _headers(self, callback_url: str = None) -> dict:
        headers = {
            "accept": "application/json",
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
        }
        if callback_url:
            headers["callbackUrl"] = callback_url
        return headers

    def initiate_mobile_money_collection(
        self,
        *,
        reference_id: str,
        amount: float,
        phone_number: str,
        narration: str,
        email: str = "",
        callback_url: str = "",
    ) -> dict:
        """
        Initiate a Lipila Mobile Money collection (MTN, Airtel, Zamtel).
        Returns normalized dict:
          {
            "reference_id": str,
            "transaction_id": str | None,
            "status": "pending" | "failed",
            "is_simulated": bool,
            "redirect_url": str | None,
            "message": str,
          }
        """
        normalized_phone = normalize_zambia_phone(phone_number)
        if not normalized_phone:
            raise LipilaError("Enter a valid Zambian mobile money number (e.g. 097..., 096..., 095...).")

        if amount <= 0:
            raise LipilaError("Payment amount must be greater than zero.")

        # Development/Test Sandbox Simulator when no real API key is configured
        if self.simulator_enabled:
            logger.info(
                "Lipila Sandbox Simulator: initiated MoMo collection ref=%s amount=%.2f %s",
                reference_id,
                amount,
                self.currency,
            )
            return {
                "reference_id": reference_id,
                "transaction_id": f"SIM-MOMO-{secrets.token_hex(4).upper()}",
                "status": "pending",
                "is_simulated": True,
                "redirect_url": url_for("billing.sandbox_checkout", reference_id=reference_id),
                "message": "TEST MODE: Simulated Mobile Money prompt created.",
            }

        if not self.api_key:
            raise LipilaError("Lipila API key is not configured.")

        require_https = self.is_production or self.env == "production"
        validated_callback = validate_lipila_callback_url(callback_url, require_https=require_https)

        payload = {
            "referenceId": reference_id,
            "amount": round(float(amount), 2),
            "narration": narration[:120],
            "accountNumber": normalized_phone,
            "currency": self.currency,
            "email": email or "payments@edumanage.zm",
        }

        try:
            resp = requests.post(
                f"{self.base_url}/collections/mobile-money",
                json=payload,
                headers=self._headers(validated_callback),
                timeout=self.timeout,
                allow_redirects=False,
            )
            if 300 <= resp.status_code < 400:
                logger.warning("Lipila MoMo redirect blocked ref=%s status=%s", reference_id, resp.status_code)
                raise LipilaError("Payment gateway returned an unexpected redirect response.")
            data = resp.json() if resp.content else {}
        except requests.Timeout as exc:
            logger.error("Lipila MoMo collection timeout ref=%s", reference_id)
            raise LipilaError("Payment gateway request timed out. Please check payment status shortly.") from exc
        except requests.RequestException as exc:
            logger.error("Lipila MoMo collection request failed ref=%s: %s", reference_id, type(exc).__name__)
            raise LipilaError("Unable to reach payment gateway. Please try again.") from exc
        except ValueError as exc:
            logger.error("Lipila MoMo collection non-JSON response ref=%s status=%s", reference_id, resp.status_code)
            raise LipilaError("Unexpected response from payment gateway.") from exc

        if resp.status_code not in (200, 201, 202):
            err_msg = data.get("message") or data.get("error") or "Mobile money request rejected."
            logger.warning("Lipila MoMo error ref=%s code=%s msg=%s", reference_id, resp.status_code, err_msg)
            raise LipilaError(err_msg)

        tx_id = data.get("transactionId") or data.get("id") or reference_id
        raw_status = str(data.get("status", "pending")).lower()
        norm_status = self._normalize_status(raw_status)

        return {
            "reference_id": reference_id,
            "transaction_id": tx_id,
            "status": norm_status,
            "is_simulated": False,
            "redirect_url": None,
            "message": data.get("message", "A Mobile Money PIN prompt has been sent to your phone."),
        }

    def initiate_card_collection(
        self,
        *,
        reference_id: str,
        amount: float,
        customer_info: dict,
        narration: str,
        back_url: str,
        callback_url: str = "",
        reference_data: str = "",
    ) -> dict:
        """
        Initiate a Lipila Hosted Card Collection (`POST /collections/card`).
        Never collects or stores card numbers/CVVs on our server.
        """
        if amount <= 0:
            raise LipilaError("Payment amount must be greater than zero.")

        if self.simulator_enabled:
            logger.info(
                "Lipila Sandbox Simulator: initiated Card collection ref=%s amount=%.2f %s",
                reference_id,
                amount,
                self.currency,
            )
            return {
                "reference_id": reference_id,
                "transaction_id": f"SIM-CARD-{secrets.token_hex(4).upper()}",
                "status": "pending",
                "is_simulated": True,
                "redirect_url": url_for("billing.sandbox_checkout", reference_id=reference_id),
                "message": "TEST MODE: Redirecting to Sandbox Card Simulator.",
            }

        if not self.api_key:
            raise LipilaError("Lipila API key is not configured.")

        require_https = self.is_production or self.env == "production"
        validated_callback = validate_lipila_callback_url(callback_url, require_https=require_https)

        phone = normalize_zambia_phone(customer_info.get("phone_number", "")) or "260970000000"
        payload = {
            "customerInfo": {
                "firstName": (customer_info.get("first_name") or "School")[:50],
                "lastName": (customer_info.get("last_name") or "Customer")[:50],
                "phoneNumber": phone,
                "city": customer_info.get("city") or "Lusaka",
                "country": customer_info.get("country") or "Zambia",
                "address": customer_info.get("address") or "Lusaka, Zambia",
                "email": customer_info.get("email") or "billing@edumanage.zm",
                "zip": customer_info.get("zip") or "10101",
            },
            "collectionRequest": {
                "referenceId": reference_id,
                "amount": round(float(amount), 2),
                "narration": narration[:120],
                "accountNumber": phone,
                "currency": self.currency,
                "backUrl": back_url,
                "referenceData": reference_data,
            },
        }

        try:
            resp = requests.post(
                f"{self.base_url}/collections/card",
                json=payload,
                headers=self._headers(validated_callback),
                timeout=self.timeout,
                allow_redirects=False,
            )
            if 300 <= resp.status_code < 400:
                logger.warning("Lipila Card redirect blocked ref=%s status=%s", reference_id, resp.status_code)
                raise LipilaError("Payment gateway returned an unexpected redirect response.")
            data = resp.json() if resp.content else {}
        except requests.Timeout as exc:
            logger.error("Lipila Card collection timeout ref=%s", reference_id)
            raise LipilaError("Card checkout request timed out. Please try again.") from exc
        except requests.RequestException as exc:
            logger.error("Lipila Card collection failed ref=%s: %s", reference_id, type(exc).__name__)
            raise LipilaError("Unable to connect to card payment gateway.") from exc
        except ValueError as exc:
            raise LipilaError("Unexpected response from card payment gateway.") from exc

        if resp.status_code not in (200, 201, 202):
            err_msg = data.get("message") or data.get("error") or "Card checkout request failed."
            logger.warning("Lipila Card error ref=%s code=%s msg=%s", reference_id, resp.status_code, err_msg)
            raise LipilaError(err_msg)

        redirect_url = (
            data.get("redirectUrl")
            or data.get("checkoutUrl")
            or data.get("paymentUrl")
            or data.get("url")
        )
        tx_id = data.get("transactionId") or data.get("id") or reference_id
        raw_status = str(data.get("status", "pending")).lower()

        return {
            "reference_id": reference_id,
            "transaction_id": tx_id,
            "status": self._normalize_status(raw_status),
            "is_simulated": False,
            "redirect_url": redirect_url,
            "message": data.get("message", "Redirecting to Lipila secure card checkout."),
        }

    def check_transaction_status(self, reference_id: str) -> dict:
        """
        Query Lipila `GET /collections/check-status` to verify authoritative transaction status.
        Returns:
          {
            "reference_id": str,
            "transaction_id": str | None,
            "status": "pending" | "completed" | "failed",
            "amount": float | None,
            "currency": str | None,
          }
        """
        if not reference_id:
            raise LipilaError("Missing referenceId for status check.")

        if self.simulator_enabled and not self.api_key:
            # In simulator mode without live API keys, status is stored in DB via sandbox_checkout action
            return {
                "reference_id": reference_id,
                "transaction_id": None,
                "status": "pending",
                "amount": None,
                "currency": self.currency,
                "is_simulated": True,
            }

        try:
            resp = requests.get(
                f"{self.base_url}/collections/check-status",
                params={"referenceId": reference_id},
                headers=self._headers(),
                timeout=self.timeout,
                allow_redirects=False,
            )
            if 300 <= resp.status_code < 400:
                logger.warning("Lipila status check redirect blocked ref=%s status=%s", reference_id, resp.status_code)
                raise LipilaError("Payment gateway returned an unexpected redirect response.")
            data = resp.json() if resp.content else {}
        except requests.Timeout as exc:
            logger.warning("Lipila status check timeout ref=%s", reference_id)
            raise LipilaError("Status check timed out.") from exc
        except requests.RequestException as exc:
            logger.warning("Lipila status check failed ref=%s: %s", reference_id, type(exc).__name__)
            raise LipilaError("Could not verify transaction status with Lipila.") from exc
        except ValueError as exc:
            raise LipilaError("Invalid JSON response during status check.") from exc

        if resp.status_code != 200:
            err_msg = data.get("message") or data.get("error") or "Status lookup failed."
            raise LipilaError(err_msg)

        raw_status = str(data.get("status") or data.get("transactionStatus") or "pending").lower()
        amount_val = data.get("amount")
        try:
            amount_val = float(amount_val) if amount_val is not None else None
        except (TypeError, ValueError):
            amount_val = None

        return {
            "reference_id": data.get("referenceId") or reference_id,
            "transaction_id": data.get("transactionId") or data.get("id"),
            "status": self._normalize_status(raw_status),
            "amount": amount_val,
            "currency": data.get("currency") or self.currency,
            "is_simulated": False,
        }

    def verify_webhook_request(self, raw_body: bytes, headers: dict) -> bool:
        """
        Verify webhook callback authenticity (ACT-L2 / ACT-L2-F1).
        - Requires a dedicated, non-placeholder `LIPILA_WEBHOOK_SECRET`.
        - NEVER falls back to `LIPILA_API_KEY` and NEVER accepts `x-api-key` or static
          body-unbound `X-Webhook-Secret` headers as webhook proof.
        - Enforces HMAC-SHA256 (`X-Lipila-Signature` / `X-Webhook-Signature`, optional
          `sha256=` prefix) against the exact `raw_body` using constant-time `hmac.compare_digest`.
        - Fails closed on missing, empty, whitespace-only, or placeholder webhook secrets.
        - Preserves unsigned local webhook compatibility ONLY in explicitly gated non-production
          sandbox simulator mode when no webhook secret is configured.
        """
        sig_header = ""
        if headers:
            for k, v in headers.items():
                if str(k).lower() in ("x-lipila-signature", "x-webhook-signature"):
                    candidate = str(v or "").strip()
                    if candidate:
                        sig_header = candidate
                        break

        secret = self.webhook_secret
        is_prod_mode = self.is_production or self.env == "production"

        if not secret or is_placeholder_secret(secret):
            if is_prod_mode:
                return False
            # Allow unsigned local webhook ONLY in non-production simulator mode when no secret is set
            return (
                self.simulator_enabled
                and not self.is_production
                and self.env != "production"
                and not secret
            )

        if not sig_header:
            return False

        expected_sig = hmac.new(
            secret.encode("utf-8"),
            raw_body or b"",
            hashlib.sha256,
        ).hexdigest()
        # Support optional 'sha256=' prefix
        clean_sig = sig_header.split("=", 1)[-1].strip() if sig_header.lower().startswith("sha256=") else sig_header
        return hmac.compare_digest(clean_sig.lower(), expected_sig.lower())

    @staticmethod
    def _normalize_status(raw_status: str) -> str:
        s = (raw_status or "").strip().lower()
        if s in ("successful", "success", "completed", "paid", "succeeded", "approved", "00"):
            return "completed"
        if s in ("failed", "declined", "rejected", "cancelled", "canceled", "expired", "error"):
            return "failed"
        return "pending"
