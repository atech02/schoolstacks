"""
services/readiness.py — Read-Only Production Readiness Diagnostics (Stage 8C / WP-8C-1).

Provides superadmin-facing, strictly read-only configuration and operational readiness
diagnostics across five categories:
  1. lipila         — Lipila Payment Integration
  2. spindle_sms    — Spindle SMS Integration
  3. vercel_blob    — Vercel Blob Storage
  4. scheduler_cron — Scheduler & Cron Configuration
  5. app_config     — Application Environment & Configuration

Safety invariants:
- Strictly read-only: performs ZERO database writes/queries, ZERO outbound network calls,
  ZERO SMS/email/payment/Blob/scheduler side effects.
- Secret-safe: NEVER returns API keys, tokens, passwords, webhook secrets, connection
  strings, or raw exception messages.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from config import EnvironmentConfigurationError, VALID_APP_ENVS

logger = logging.getLogger(__name__)

STATUS_READY = "ready"
STATUS_WARNING = "warning"
STATUS_NOT_CONFIGURED = "not_configured"
STATUS_ERROR = "error"

_DEFAULT_INSECURE_SECRET_KEY = "dev-edumanage-secret-key-change-in-prod"


def _is_valid_https_url(raw_url: str) -> bool:
    url = (raw_url or "").strip()
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and bool(parsed.netloc)


def _category_result(
    *,
    category_id: str,
    name: str,
    status: str,
    explanation: str,
    remediation: str,
    details: dict[str, Any],
    evaluated_at: str,
) -> dict[str, Any]:
    return {
        "id": category_id,
        "name": name,
        "status": status,
        "explanation": explanation,
        "remediation": remediation,
        "details": details,
        "evaluated_at": evaluated_at,
    }


def evaluate_lipila_readiness(cfg: dict[str, Any], evaluated_at: str | None = None) -> dict[str, Any]:
    """Evaluate Lipila payment gateway configuration without contacting Lipila."""
    from services.lipila import LipilaError, is_placeholder_secret, validate_lipila_callback_url

    ts = evaluated_at or datetime.now(timezone.utc).isoformat()
    is_prod = bool(cfg.get("IS_PRODUCTION", False))
    lipila_env = str(cfg.get("LIPILA_ENV") or "sandbox").strip().lower()
    has_api_key = bool(str(cfg.get("LIPILA_API_KEY") or "").strip())
    webhook_secret_raw = str(cfg.get("LIPILA_WEBHOOK_SECRET") or "").strip()
    webhook_secret_is_placeholder = bool(webhook_secret_raw) and is_placeholder_secret(webhook_secret_raw)
    has_webhook_secret = bool(webhook_secret_raw) and not webhook_secret_is_placeholder
    callback_raw = str(cfg.get("LIPILA_CALLBACK_URL") or "").strip()
    callback_configured = bool(callback_raw)
    callback_https = False
    if callback_configured:
        try:
            validate_lipila_callback_url(callback_raw, require_https=True)
            callback_https = True
        except LipilaError:
            callback_https = False
    live_url_valid = _is_valid_https_url(str(cfg.get("LIPILA_LIVE_URL") or ""))
    sandbox_url_valid = _is_valid_https_url(str(cfg.get("LIPILA_SANDBOX_URL") or ""))
    simulator_enabled = bool(cfg.get("LIPILA_SIMULATOR_ENABLED", False))
    currency = str(cfg.get("LIPILA_CURRENCY") or "ZMW").strip().upper()

    is_live_mode = is_prod or lipila_env == "production"
    endpoint_valid = live_url_valid if is_live_mode else sandbox_url_valid

    details = {
        "lipila_env": lipila_env,
        "live_mode": is_live_mode,
        "api_key_configured": has_api_key,
        "webhook_secret_configured": has_webhook_secret,
        "webhook_secret_placeholder": webhook_secret_is_placeholder,
        "callback_url_configured": callback_configured,
        "callback_url_https": callback_https,
        "endpoint_url_valid": endpoint_valid,
        "simulator_enabled": simulator_enabled,
        "currency": currency,
    }

    if is_prod and simulator_enabled:
        return _category_result(
            category_id="lipila",
            name="Lipila Payment Integration",
            status=STATUS_ERROR,
            explanation="Lipila sandbox simulator is enabled in a production environment.",
            remediation="Ensure IS_PRODUCTION=True, LIPILA_ENV=production, and configure LIPILA_API_KEY so the simulator is disabled.",
            details=details,
            evaluated_at=ts,
        )

    if not endpoint_valid:
        return _category_result(
            category_id="lipila",
            name="Lipila Payment Integration",
            status=STATUS_ERROR,
            explanation="Configured Lipila API endpoint URL is missing or does not use HTTPS.",
            remediation="Set LIPILA_LIVE_URL (or LIPILA_SANDBOX_URL in non-production) to a valid HTTPS Lipila API URL.",
            details=details,
            evaluated_at=ts,
        )

    if not has_api_key:
        if is_live_mode:
            explanation = "Lipila API key is not configured; live payment collections cannot be processed."
            remediation = "Configure LIPILA_API_KEY, LIPILA_WEBHOOK_SECRET, and an HTTPS LIPILA_CALLBACK_URL in deployment environment variables."
        elif simulator_enabled:
            explanation = "Lipila API key is not configured; non-production sandbox simulator mode is active."
            remediation = "Configure LIPILA_API_KEY and LIPILA_WEBHOOK_SECRET when ready to test against Lipila sandbox or live APIs."
        else:
            explanation = "Lipila API key is not configured and the sandbox simulator is disabled."
            remediation = "Configure LIPILA_API_KEY and LIPILA_WEBHOOK_SECRET in your environment settings."
        return _category_result(
            category_id="lipila",
            name="Lipila Payment Integration",
            status=STATUS_NOT_CONFIGURED,
            explanation=explanation,
            remediation=remediation,
            details=details,
            evaluated_at=ts,
        )

    if not has_webhook_secret:
        if webhook_secret_is_placeholder:
            explanation = "Lipila webhook secret is set to a placeholder value and will be rejected by webhook signature verification."
            remediation = "Replace LIPILA_WEBHOOK_SECRET with a dedicated, non-placeholder secret in your environment variables."
        else:
            explanation = "Lipila API key is configured, but LIPILA_WEBHOOK_SECRET is missing; payment webhooks cannot be cryptographically verified."
            remediation = "Set LIPILA_WEBHOOK_SECRET in your environment variables to enable webhook signature verification."
        return _category_result(
            category_id="lipila",
            name="Lipila Payment Integration",
            status=STATUS_WARNING,
            explanation=explanation,
            remediation=remediation,
            details=details,
            evaluated_at=ts,
        )

    if is_live_mode and (not callback_configured or not callback_https):
        return _category_result(
            category_id="lipila",
            name="Lipila Payment Integration",
            status=STATUS_WARNING,
            explanation="Lipila live credentials are configured, but LIPILA_CALLBACK_URL is missing or not HTTPS.",
            remediation="Configure LIPILA_CALLBACK_URL with your HTTPS webhook callback endpoint.",
            details=details,
            evaluated_at=ts,
        )

    mode_label = "live production" if is_live_mode else "sandbox"
    return _category_result(
        category_id="lipila",
        name="Lipila Payment Integration",
        status=STATUS_READY,
        explanation=f"Lipila payment integration is configured for {mode_label} mode ({currency}).",
        remediation="No action required. Verify webhook delivery in staging before enabling live billing traffic.",
        details=details,
        evaluated_at=ts,
    )


def evaluate_spindle_sms_readiness(cfg: dict[str, Any], evaluated_at: str | None = None) -> dict[str, Any]:
    """Evaluate Spindle SMS configuration without making provider requests or touching the SMS ledger."""
    from services.sms_service import SPINDLE_SENDER_ID_RE

    ts = evaluated_at or datetime.now(timezone.utc).isoformat()
    provider = str(cfg.get("SMS_PROVIDER") or "spindle").strip().lower()
    sms_enabled = bool(cfg.get("SMS_ENABLED", False))
    sms_dry_run = bool(cfg.get("SMS_DRY_RUN", True))
    has_api_key = bool(str(cfg.get("SPINDLE_SMS_API_KEY") or "").strip())
    base_url_raw = str(cfg.get("SPINDLE_SMS_BASE_URL") or "").strip()
    sender_id_raw = str(cfg.get("SPINDLE_SMS_SENDER_ID") or "").strip()
    sender_id_configured = bool(sender_id_raw)
    sender_id_valid = bool(sender_id_raw and SPINDLE_SENDER_ID_RE.match(sender_id_raw))

    base_url_valid = _is_valid_https_url(base_url_raw) and "/dashboard" not in base_url_raw.lower()

    if provider != "spindle" or not base_url_valid:
        mode = "misconfigured"
    elif sender_id_configured and not sender_id_valid:
        mode = "misconfigured"
    elif not sms_enabled:
        mode = "disabled"
    elif sms_dry_run:
        mode = "dry_run"
    elif not has_api_key or not sender_id_valid:
        mode = "misconfigured"
    else:
        mode = "live"

    details = {
        "provider": provider,
        "mode": mode,
        "sms_enabled": sms_enabled,
        "sms_dry_run": sms_dry_run,
        "api_key_configured": has_api_key,
        "base_url_valid": base_url_valid,
        "sender_id_configured": sender_id_configured,
        "sender_id_valid": sender_id_valid,
    }

    if provider != "spindle":
        return _category_result(
            category_id="spindle_sms",
            name="Spindle SMS Integration",
            status=STATUS_ERROR,
            explanation=f"Unsupported SMS_PROVIDER '{provider}'; SchoolStacks requires 'spindle'.",
            remediation="Set SMS_PROVIDER=spindle in your environment variables.",
            details=details,
            evaluated_at=ts,
        )

    if not base_url_valid:
        return _category_result(
            category_id="spindle_sms",
            name="Spindle SMS Integration",
            status=STATUS_ERROR,
            explanation="SPINDLE_SMS_BASE_URL is invalid; expected an HTTPS Spindle API endpoint (not the web dashboard URL).",
            remediation="Set SPINDLE_SMS_BASE_URL=https://sms.spindlesoftware.com/api.",
            details=details,
            evaluated_at=ts,
        )

    if sender_id_configured and not sender_id_valid:
        return _category_result(
            category_id="spindle_sms",
            name="Spindle SMS Integration",
            status=STATUS_ERROR,
            explanation="SPINDLE_SMS_SENDER_ID has an invalid format; Spindle requires 1–11 alphanumeric characters with no spaces or symbols.",
            remediation="Set SPINDLE_SMS_SENDER_ID to a valid 1–11 character alphanumeric sender ID (e.g., Spindle).",
            details=details,
            evaluated_at=ts,
        )

    if not sms_enabled:
        return _category_result(
            category_id="spindle_sms",
            name="Spindle SMS Integration",
            status=STATUS_NOT_CONFIGURED,
            explanation="SMS delivery is intentionally disabled (SMS_ENABLED=false). No outbound SMS messages will be sent.",
            remediation="Keep SMS_ENABLED=false for safe local/staging isolation, or set SMS_ENABLED=true and SMS_DRY_RUN=false with a valid SPINDLE_SMS_API_KEY when authorized for live delivery.",
            details=details,
            evaluated_at=ts,
        )

    if sms_dry_run:
        return _category_result(
            category_id="spindle_sms",
            name="Spindle SMS Integration",
            status=STATUS_WARNING,
            explanation="Spindle SMS is enabled in dry-run mode (SMS_DRY_RUN=true). Outbound SMS calls are simulated and no live messages are delivered.",
            remediation="Set SMS_DRY_RUN=false and verify SPINDLE_SMS_API_KEY and SPINDLE_SMS_SENDER_ID when ready for live SMS delivery.",
            details=details,
            evaluated_at=ts,
        )

    if not has_api_key:
        return _category_result(
            category_id="spindle_sms",
            name="Spindle SMS Integration",
            status=STATUS_ERROR,
            explanation="Live SMS delivery is enabled (SMS_ENABLED=true, SMS_DRY_RUN=false), but SPINDLE_SMS_API_KEY is missing.",
            remediation="Configure SPINDLE_SMS_API_KEY in deployment environment variables, or disable live sending with SMS_DRY_RUN=true.",
            details=details,
            evaluated_at=ts,
        )

    if not sender_id_valid:
        return _category_result(
            category_id="spindle_sms",
            name="Spindle SMS Integration",
            status=STATUS_ERROR,
            explanation="Live SMS delivery is enabled, but SPINDLE_SMS_SENDER_ID is missing or invalid.",
            remediation="Set SPINDLE_SMS_SENDER_ID to a valid 1–11 character alphanumeric sender ID (e.g., Spindle).",
            details=details,
            evaluated_at=ts,
        )

    return _category_result(
        category_id="spindle_sms",
        name="Spindle SMS Integration",
        status=STATUS_READY,
        explanation="Spindle SMS is configured for live message delivery.",
        remediation="No action required. Monthly per-school SMS allowances remain enforced by the SMS ledger.",
        details=details,
        evaluated_at=ts,
    )


def evaluate_vercel_blob_readiness(cfg: dict[str, Any], evaluated_at: str | None = None) -> dict[str, Any]:
    """Evaluate private Vercel Blob storage configuration without accessing Blob."""
    ts = evaluated_at or datetime.now(timezone.utc).isoformat()
    has_token = bool(str(cfg.get("BLOB_READ_WRITE_TOKEN") or "").strip())
    has_store_id = bool(str(cfg.get("BLOB_STORE_ID") or "").strip())
    is_staging = bool(cfg.get("IS_STAGING", False))
    is_prod = bool(cfg.get("IS_PRODUCTION", False))

    details = {
        "token_configured": has_token,
        "store_id_configured": has_store_id,
        "staging_isolation_required": is_staging,
        "is_production": is_prod,
    }

    staging_note = (
        " Staging must use a dedicated private Blob store and must never reuse Production Blob credentials."
        if is_staging
        else ""
    )

    if not has_token and not has_store_id:
        return _category_result(
            category_id="vercel_blob",
            name="Vercel Blob Storage",
            status=STATUS_NOT_CONFIGURED,
            explanation="Private Vercel Blob storage is not configured (BLOB_READ_WRITE_TOKEN and BLOB_STORE_ID are missing).",
            remediation=f"Configure BLOB_READ_WRITE_TOKEN and BLOB_STORE_ID for private report-card asset storage.{staging_note}",
            details=details,
            evaluated_at=ts,
        )

    if not has_token:
        return _category_result(
            category_id="vercel_blob",
            name="Vercel Blob Storage",
            status=STATUS_WARNING,
            explanation="BLOB_STORE_ID is set, but BLOB_READ_WRITE_TOKEN is missing; private Blob uploads and downloads will fail.",
            remediation=f"Configure BLOB_READ_WRITE_TOKEN in your environment variables.{staging_note}",
            details=details,
            evaluated_at=ts,
        )

    if not has_store_id:
        return _category_result(
            category_id="vercel_blob",
            name="Vercel Blob Storage",
            status=STATUS_WARNING,
            explanation="BLOB_READ_WRITE_TOKEN is set, but BLOB_STORE_ID is missing; private Blob store verification cannot complete.",
            remediation=f"Configure BLOB_STORE_ID matching your private Vercel Blob store.{staging_note}",
            details=details,
            evaluated_at=ts,
        )

    if is_staging:
        return _category_result(
            category_id="vercel_blob",
            name="Vercel Blob Storage",
            status=STATUS_READY,
            explanation="Private Vercel Blob credentials are present for staging. Confirm they belong to a dedicated staging Blob store.",
            remediation="Ensure staging BLOB_READ_WRITE_TOKEN and BLOB_STORE_ID are isolated from Production (see docs/STAGING_ENVIRONMENT.md).",
            details=details,
            evaluated_at=ts,
        )

    return _category_result(
        category_id="vercel_blob",
        name="Vercel Blob Storage",
        status=STATUS_READY,
        explanation="Private Vercel Blob storage credentials (BLOB_READ_WRITE_TOKEN and BLOB_STORE_ID) are configured.",
        remediation="No action required. Keep Production Blob credentials strictly isolated from staging and local development.",
        details=details,
        evaluated_at=ts,
    )


def evaluate_scheduler_cron_readiness(app, evaluated_at: str | None = None) -> dict[str, Any]:
    """Evaluate scheduler and cron configuration without starting or triggering jobs."""
    from app import should_start_scheduler

    ts = evaluated_at or datetime.now(timezone.utc).isoformat()
    cfg = app.config
    app_env = str(cfg.get("APP_ENV") or cfg.get("ENV") or "development").strip().lower()
    is_prod = bool(cfg.get("IS_PRODUCTION", False))
    is_staging = bool(cfg.get("IS_STAGING", False))
    testing = bool(cfg.get("TESTING", False))
    enable_flag = cfg.get("ENABLE_SCHEDULER")
    cron_secret_configured = bool(str(cfg.get("CRON_SECRET") or "").strip())

    try:
        expected_to_run = should_start_scheduler(app)
    except EnvironmentConfigurationError:
        return _category_result(
            category_id="scheduler_cron",
            name="Scheduler & Cron Configuration",
            status=STATUS_ERROR,
            explanation="Scheduler policy could not be resolved because environment flags are contradictory.",
            remediation="Resolve conflicting APP_ENV / IS_PRODUCTION / IS_STAGING settings before enabling scheduled jobs.",
            details={
                "app_env": app_env,
                "testing": testing,
                "enable_scheduler": bool(enable_flag) if enable_flag is not None else None,
                "expected_to_run": False,
                "cron_secret_configured": cron_secret_configured,
            },
            evaluated_at=ts,
        )

    details = {
        "app_env": app_env,
        "testing": testing,
        "enable_scheduler": bool(enable_flag) if enable_flag is not None else (not is_staging),
        "expected_to_run": expected_to_run,
        "cron_secret_configured": cron_secret_configured,
    }

    if testing:
        return _category_result(
            category_id="scheduler_cron",
            name="Scheduler & Cron Configuration",
            status=STATUS_WARNING,
            explanation="Application is running in TESTING mode; background scheduler is intentionally disabled.",
            remediation="No action required during automated testing. Background jobs run only outside TESTING mode.",
            details=details,
            evaluated_at=ts,
        )

    if is_staging and not expected_to_run:
        if not cron_secret_configured:
            return _category_result(
                category_id="scheduler_cron",
                name="Scheduler & Cron Configuration",
                status=STATUS_WARNING,
                explanation="Background scheduler is intentionally disabled by default in staging, and CRON_SECRET is not configured for manual cron endpoint testing.",
                remediation="Keep ENABLE_SCHEDULER=false in staging unless testing scheduled jobs; set CRON_SECRET if exercising cron routes.",
                details=details,
                evaluated_at=ts,
            )
        return _category_result(
            category_id="scheduler_cron",
            name="Scheduler & Cron Configuration",
            status=STATUS_READY,
            explanation="Background scheduler is intentionally disabled by default in staging (WP-8C-3 policy), and CRON_SECRET is configured.",
            remediation="No action required. Set ENABLE_SCHEDULER=true only when explicitly testing background jobs in staging.",
            details=details,
            evaluated_at=ts,
        )

    if is_prod and not cron_secret_configured:
        return _category_result(
            category_id="scheduler_cron",
            name="Scheduler & Cron Configuration",
            status=STATUS_WARNING,
            explanation="CRON_SECRET is not configured; production scheduled cron endpoints cannot authenticate automated triggers.",
            remediation="Configure a strong CRON_SECRET in Vercel Production environment variables.",
            details=details,
            evaluated_at=ts,
        )

    if not cron_secret_configured:
        return _category_result(
            category_id="scheduler_cron",
            name="Scheduler & Cron Configuration",
            status=STATUS_WARNING,
            explanation=f"Scheduler is {'enabled' if expected_to_run else 'disabled'} in {app_env}, but CRON_SECRET is not configured.",
            remediation="Set CRON_SECRET if you plan to invoke protected cron endpoints.",
            details=details,
            evaluated_at=ts,
        )

    state_text = "enabled" if expected_to_run else "explicitly disabled"
    return _category_result(
        category_id="scheduler_cron",
        name="Scheduler & Cron Configuration",
        status=STATUS_READY,
        explanation=f"Background scheduler is {state_text} for {app_env}, and CRON_SECRET is configured.",
        remediation="No action required.",
        details=details,
        evaluated_at=ts,
    )


def evaluate_app_configuration_readiness(app, evaluated_at: str | None = None) -> dict[str, Any]:
    """Evaluate WP-8C-3 environment isolation, schema-sync policy, and core security config."""
    from app import (
        _validate_app_environment_consistency,
        should_run_auto_schema_sync,
        should_start_scheduler,
    )

    ts = evaluated_at or datetime.now(timezone.utc).isoformat()
    cfg = app.config
    raw_app_env = str(cfg.get("APP_ENV") or cfg.get("ENV") or "development").strip().lower()
    db_source = str(cfg.get("DATABASE_URL_SOURCE") or "UNSPECIFIED").strip()
    secret_key = str(cfg.get("SECRET_KEY") or "").strip()
    secret_key_custom = bool(secret_key) and secret_key != _DEFAULT_INSECURE_SECRET_KEY
    session_cookie_secure = bool(cfg.get("SESSION_COOKIE_SECURE", False))
    sms_enabled = bool(cfg.get("SMS_ENABLED", False))
    sms_dry_run = bool(cfg.get("SMS_DRY_RUN", True))
    auto_schema_flag = bool(cfg.get("AUTO_SCHEMA_SYNC", False))
    staging_allow_sync = bool(cfg.get("STAGING_ALLOW_AUTO_SCHEMA_SYNC", False))

    try:
        app_env, is_prod, is_staging = _validate_app_environment_consistency(app)
        auto_schema_effective = should_run_auto_schema_sync(app)
        scheduler_expected = should_start_scheduler(app)
    except EnvironmentConfigurationError as exc:
        return _category_result(
            category_id="app_config",
            name="Application Environment & Configuration",
            status=STATUS_ERROR,
            explanation=f"Environment configuration conflict detected: {exc}",
            remediation="Align APP_ENV, FLASK_ENV, IS_PRODUCTION, IS_STAGING, and STAGING_DATABASE_URL (see docs/STAGING_ENVIRONMENT.md).",
            details={
                "app_env": raw_app_env if raw_app_env in VALID_APP_ENVS else "invalid",
                "environment_consistent": False,
                "database_url_source": db_source,
                "auto_schema_sync_effective": False,
                "auto_schema_sync_flag": auto_schema_flag,
                "staging_allow_auto_schema_sync": staging_allow_sync,
                "scheduler_expected_to_run": False,
                "secret_key_custom": secret_key_custom,
                "session_cookie_secure": session_cookie_secure,
                "sms_enabled": sms_enabled,
                "sms_dry_run": sms_dry_run,
            },
            evaluated_at=ts,
        )

    details = {
        "app_env": app_env,
        "is_production": is_prod,
        "is_staging": is_staging,
        "environment_consistent": True,
        "database_url_source": db_source,
        "auto_schema_sync_effective": auto_schema_effective,
        "auto_schema_sync_flag": auto_schema_flag,
        "staging_allow_auto_schema_sync": staging_allow_sync,
        "scheduler_expected_to_run": scheduler_expected,
        "secret_key_custom": secret_key_custom,
        "session_cookie_secure": session_cookie_secure,
        "sms_enabled": sms_enabled,
        "sms_dry_run": sms_dry_run,
    }

    if is_prod and not secret_key_custom:
        return _category_result(
            category_id="app_config",
            name="Application Environment & Configuration",
            status=STATUS_ERROR,
            explanation="Production is running with the default or empty SECRET_KEY.",
            remediation="Set a strong random SECRET_KEY in production environment variables immediately.",
            details=details,
            evaluated_at=ts,
        )

    if is_staging and db_source != "STAGING_DATABASE_URL":
        return _category_result(
            category_id="app_config",
            name="Application Environment & Configuration",
            status=STATUS_ERROR,
            explanation="Staging environment is not bound to STAGING_DATABASE_URL.",
            remediation="Configure STAGING_DATABASE_URL so staging remains strictly isolated from Production.",
            details=details,
            evaluated_at=ts,
        )

    if is_prod and not session_cookie_secure:
        return _category_result(
            category_id="app_config",
            name="Application Environment & Configuration",
            status=STATUS_WARNING,
            explanation="Production SESSION_COOKIE_SECURE is disabled; session cookies should require HTTPS.",
            remediation="Ensure SESSION_COOKIE_SECURE=True in production.",
            details=details,
            evaluated_at=ts,
        )

    if is_staging and staging_allow_sync:
        return _category_result(
            category_id="app_config",
            name="Application Environment & Configuration",
            status=STATUS_WARNING,
            explanation="Staging automatic schema sync (STAGING_ALLOW_AUTO_SCHEMA_SYNC) is currently enabled.",
            remediation="Set STAGING_ALLOW_AUTO_SCHEMA_SYNC=0 after initial bootstrap and use Alembic migrations (`flask db upgrade`).",
            details=details,
            evaluated_at=ts,
        )

    return _category_result(
        category_id="app_config",
        name="Application Environment & Configuration",
        status=STATUS_READY,
        explanation=(
            f"Environment '{app_env}' is consistent (database source: {db_source}; "
            f"auto schema sync: {'enabled' if auto_schema_effective else 'disabled'})."
        ),
        remediation="No action required.",
        details=details,
        evaluated_at=ts,
    )


def evaluate_production_readiness(app) -> dict[str, Any]:
    """
    Run all five read-only production readiness diagnostics and return a safe structured payload.
    Unexpected errors in any single evaluator are caught and reported safely without leaking secrets.
    """
    evaluated_at = datetime.now(timezone.utc).isoformat()
    cfg = app.config

    evaluators = [
        ("lipila", "Lipila Payment Integration", lambda: evaluate_lipila_readiness(cfg, evaluated_at)),
        ("spindle_sms", "Spindle SMS Integration", lambda: evaluate_spindle_sms_readiness(cfg, evaluated_at)),
        ("vercel_blob", "Vercel Blob Storage", lambda: evaluate_vercel_blob_readiness(cfg, evaluated_at)),
        ("scheduler_cron", "Scheduler & Cron Configuration", lambda: evaluate_scheduler_cron_readiness(app, evaluated_at)),
        ("app_config", "Application Environment & Configuration", lambda: evaluate_app_configuration_readiness(app, evaluated_at)),
    ]

    categories: list[dict[str, Any]] = []
    for cat_id, cat_name, fn in evaluators:
        try:
            categories.append(fn())
        except Exception as exc:
            logger.error(
                "Readiness diagnostic '%s' failed with %s",
                cat_id,
                exc.__class__.__name__,
            )
            categories.append(
                _category_result(
                    category_id=cat_id,
                    name=cat_name,
                    status=STATUS_ERROR,
                    explanation="An unexpected internal error occurred while evaluating this diagnostic category.",
                    remediation="Inspect server logs for the diagnostic category error and verify environment configuration.",
                    details={},
                    evaluated_at=evaluated_at,
                )
            )

    counts = {
        STATUS_READY: 0,
        STATUS_WARNING: 0,
        STATUS_NOT_CONFIGURED: 0,
        STATUS_ERROR: 0,
    }
    for item in categories:
        st = item.get("status", STATUS_ERROR)
        if st in counts:
            counts[st] += 1
        else:
            counts[STATUS_ERROR] += 1

    if counts[STATUS_ERROR] > 0:
        overall_status = STATUS_ERROR
    elif counts[STATUS_WARNING] > 0 or counts[STATUS_NOT_CONFIGURED] > 0:
        overall_status = STATUS_WARNING
    else:
        overall_status = STATUS_READY

    raw_env = str(cfg.get("APP_ENV") or cfg.get("ENV") or "development").strip().lower()
    safe_env = raw_env if raw_env in VALID_APP_ENVS else "invalid"

    return {
        "overall_status": overall_status,
        "environment": safe_env,
        "evaluated_at": evaluated_at,
        "summary": {
            **counts,
            "total": len(categories),
        },
        "categories": categories,
    }
