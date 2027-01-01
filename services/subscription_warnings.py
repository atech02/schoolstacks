"""
services/subscription_warnings.py — Stage 8B WP2: Subscription Expiry Warnings.

Implements idempotent pre-expiry warnings for active schools:
  - Paid subscriptions (`starter`, `growth`, `enterprise`): 0 < remaining <= 7 days (`paid_7d`)
  - Free Trial (`free`): 0 < remaining <= 3 days (`trial_3d`)
  - Channels: In-App Notification + Email ONLY (zero SMS, zero WP1 SMS credit usage)
  - Recipients: Active-school administrator accounts (`school_id` + `role == "admin"`) ONLY;
    never falls back to `school.email`.
  - SMTP guarantee: At-most-once per claim with explicit `uncertain` state on ambiguous
    transport failures or stale >15m `sending` claims (standard SMTP cannot provide exactly-once).
  - Independent transactions: TX1 (parent warning), TX2 (in-app per admin),
    TX3a (email associations + atomic claim before SMTP), SMTP dispatch outside DB lock,
    TX3b (email finalization + linked delivery sync).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
import logging
import smtplib
import socket
from typing import Any, Dict, List, Optional, Tuple

from flask import current_app
from sqlalchemy.exc import IntegrityError

from extensions import db, mail
from models import (
    Notification,
    School,
    SubscriptionExpiryWarning,
    SubscriptionExpiryWarningDelivery,
    SubscriptionExpiryWarningEmailDispatch,
    User,
    _to_utc_aware,
    utc_now,
)
from utils import record_activity, resolve_school_timezone

logger = logging.getLogger(__name__)

PAID_PLANS = ("starter", "growth", "enterprise")
PAID_WARNING_WINDOW = timedelta(days=7)
TRIAL_WARNING_WINDOW = timedelta(days=3)
MAX_EMAIL_ATTEMPTS = 3
STALE_SENDING_TTL = timedelta(minutes=15)
MANUAL_RETRY_AUTH_MARKER = "[MANUAL_RETRY_AUTHORIZED]"

DEFINITIVE_SMTP_ERRORS = (
    smtplib.SMTPAuthenticationError,
    smtplib.SMTPRecipientsRefused,
    smtplib.SMTPSenderRefused,
    smtplib.SMTPDataError,
    smtplib.SMTPHeloError,
)


def normalize_admin_email(raw_email: Optional[str]) -> Optional[str]:
    """
    Normalize an administrator email address for deduplication.
    - Trims surrounding whitespace and lowercases.
    - Rejects empty or malformed addresses.
    - Never substitutes `school.email`.
    """
    if not raw_email or not isinstance(raw_email, str):
        return None
    cleaned = raw_email.strip().lower()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    if cleaned.count("@") != 1:
        return None
    local_part, domain_part = cleaned.split("@", 1)
    if not local_part or not domain_part or "." not in domain_part:
        return None
    if domain_part.startswith(".") or domain_part.endswith("."):
        return None
    return cleaned[:150]


def build_subscription_period_end_key(expiry_dt: Optional[datetime]) -> str:
    """
    Build a canonical, full-precision UTC ISO-8601 expiry period identity key:
      YYYY-MM-DDTHH:MM:SS.ffffffZ
    Preserves microsecond precision supported by Python datetime and PostgreSQL TIMESTAMP.
    """
    utc_dt = _to_utc_aware(expiry_dt)
    if utc_dt is None:
        raise ValueError("Subscription expiry datetime is required.")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def evaluate_school_expiry_warning(
    school: School,
    now_utc: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """
    Determine whether an active school is currently inside a pre-expiry warning window.
    Returns None for inactive, expired, missing-expiry, or outside-window schools.
    """
    if not school or not school.is_active:
        return None

    ref_utc = _to_utc_aware(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    plan_key = (school.plan or "").strip().lower()

    if plan_key in PAID_PLANS:
        expiry_utc = _to_utc_aware(school.subscription_ends_at)
        if expiry_utc is None:
            return None
        remaining = expiry_utc - ref_utc
        if timedelta(0) < remaining <= PAID_WARNING_WINDOW:
            return {
                "warning_type": "paid_7d",
                "plan": plan_key,
                "is_trial": False,
                "expiry_utc": expiry_utc,
                "period_end_key": build_subscription_period_end_key(expiry_utc),
                "remaining": remaining,
            }
        return None

    if plan_key == "free":
        expiry_utc = _to_utc_aware(school.trial_ends_at)
        if expiry_utc is None:
            return None
        remaining = expiry_utc - ref_utc
        if timedelta(0) < remaining <= TRIAL_WARNING_WINDOW:
            return {
                "warning_type": "trial_3d",
                "plan": "free",
                "is_trial": True,
                "expiry_utc": expiry_utc,
                "period_end_key": build_subscription_period_end_key(expiry_utc),
                "remaining": remaining,
            }
        return None

    return None


def _format_expiry_for_school(school: School, expiry_utc: datetime) -> str:
    """Format expiry timestamp in the school's resolved timezone (fallback Africa/Lusaka)."""
    tz = resolve_school_timezone(school)
    local_dt = expiry_utc.astimezone(tz)
    tz_label = local_dt.tzname() or "CAT"
    return local_dt.strftime(f"%d %B %Y at %H:%M {tz_label}")


def _build_warning_copy(school: School, eligibility: Dict[str, Any]) -> Tuple[str, str, str, str]:
    """Return (in_app_message, email_subject, email_text_body, email_html_body)."""
    plan_label = "Free Trial" if eligibility["is_trial"] else f"{eligibility['plan'].title()} Plan"
    kind_label = "Free Trial" if eligibility["is_trial"] else "paid subscription"
    expiry_display = _format_expiry_for_school(school, eligibility["expiry_utc"])

    days_left = max(1, int((eligibility["remaining"].total_seconds() + 86399) // 86400))
    day_word = "day" if days_left == 1 else "days"

    protocol = current_app.config.get("APP_PROTOCOL", "https")
    base_domain = current_app.config.get("BASE_DOMAIN", "localhost")
    billing_url = f"{school.get_url(protocol=protocol, base_domain=base_domain).rstrip('/')}/billing"

    in_app_msg = (
        f"Subscription Reminder: {school.name}'s {plan_label} ({kind_label}) expires in "
        f"{days_left} {day_word} on {expiry_display}. School access will be blocked immediately "
        f"after expiry. Please renew in Billing to avoid service interruption."
    )

    subject = f"EduManage: {school.name} {plan_label} expires on {expiry_display}"
    text_body = (
        f"Hello {school.name} Administrator,\n\n"
        f"This is a reminder that {school.name}'s {plan_label} ({kind_label}) on EduManage "
        f"will expire in {days_left} {day_word}, on {expiry_display}.\n\n"
        f"Important: There is no grace period after expiry. Normal school portal access will be "
        f"blocked automatically once the subscription expires, while administrator billing access "
        f"remains available for renewal.\n\n"
        f"To renew your subscription, please sign in as a school administrator and visit Billing:\n"
        f"{billing_url}\n\n"
        f"Regards,\nEduManage Platform"
    )
    safe_school_name = html.escape(school.name or "")
    safe_billing_url = html.escape(billing_url, quote=True)
    html_body = (
        f"<div style=\"font-family:Inter,Arial,sans-serif;color:#172033;max-width:600px;margin:0 auto;\">"
        f"<h2 style=\"color:#002583;\">Subscription Expiry Reminder</h2>"
        f"<p>Hello <strong>{safe_school_name}</strong> Administrator,</p>"
        f"<p>Your school's <strong>{plan_label}</strong> ({kind_label}) on EduManage will expire in "
        f"<strong>{days_left} {day_word}</strong>, on <strong>{expiry_display}</strong>.</p>"
        f"<p style=\"background:#fff7ed;border-left:4px solid #ffb800;padding:10px 14px;\">"
        f"<strong>Important:</strong> There is no grace period after expiry. Normal school access will "
        f"be blocked automatically once the subscription expires. Administrator access to Billing "
        f"remains available for renewal.</p>"
        f"<p><a href=\"{safe_billing_url}\" style=\"display:inline-block;background:#002583;color:#ffffff;"
        f"padding:10px 20px;border-radius:6px;text-decoration:none;font-weight:600;\">"
        f"Open Billing &amp; Renew</a></p>"
        f"<p style=\"font-size:12px;color:#647084;\">EduManage School Management Platform</p>"
        f"</div>"
    )
    return in_app_msg, subject, text_body, html_body


def _is_smtp_configured() -> bool:
    username = (current_app.config.get("MAIL_USERNAME") or "").strip()
    return bool(username)


def _sync_linked_email_deliveries(
    dispatch: SubscriptionExpiryWarningEmailDispatch,
    *,
    status: str,
    claimed_at: Optional[datetime] = None,
    sent_at: Optional[datetime] = None,
    last_error: Optional[str] = None,
    attempt_count: Optional[int] = None,
) -> None:
    """Synchronize all per-administrator email delivery records linked to a shared dispatch."""
    linked = (
        db.session.query(SubscriptionExpiryWarningDelivery)
        .filter_by(
            warning_id=dispatch.warning_id,
            school_id=dispatch.school_id,
            channel="email",
            email_dispatch_id=dispatch.id,
        )
        .all()
    )
    now = utc_now()
    for deliv in linked:
        deliv.delivery_status = status
        if claimed_at is not None:
            deliv.claimed_at = claimed_at
        if sent_at is not None:
            deliv.sent_at = sent_at
        if attempt_count is not None:
            deliv.attempt_count = attempt_count
        deliv.last_error = last_error
        deliv.updated_at = now


def reconcile_stale_sending_dispatches(
    *,
    now_utc: Optional[datetime] = None,
    stale_ttl: timedelta = STALE_SENDING_TTL,
) -> int:
    """
    Transition stale `sending` email dispatches (claimed longer than `stale_ttl` ago)
    to `uncertain` so crashed mid-SMTP sends are never silently auto-retried.
    """
    ref_naive = (
        _to_utc_aware(now_utc).replace(tzinfo=None)
        if now_utc is not None
        else utc_now()
    )
    cutoff = ref_naive - stale_ttl
    stale_rows = (
        db.session.query(SubscriptionExpiryWarningEmailDispatch)
        .filter(
            SubscriptionExpiryWarningEmailDispatch.delivery_status == "sending",
            SubscriptionExpiryWarningEmailDispatch.claimed_at.isnot(None),
            SubscriptionExpiryWarningEmailDispatch.claimed_at < cutoff,
        )
        .with_for_update()
        .populate_existing()
        .all()
    )
    if not stale_rows:
        return 0

    err_text = "Stale sending claim exceeded TTL; SMTP delivery outcome uncertain."
    for disp in stale_rows:
        disp.delivery_status = "uncertain"
        disp.last_error = err_text
        disp.updated_at = utc_now()
        _sync_linked_email_deliveries(
            disp,
            status="uncertain",
            last_error=err_text,
            attempt_count=disp.attempt_count,
        )
    db.session.commit()
    return len(stale_rows)


def reconcile_email_dispatch(
    school_id: int,
    dispatch_id: int,
    new_status: str,
    *,
    authorize_retry: bool = True,
    commit: bool = True,
) -> SubscriptionExpiryWarningEmailDispatch:
    """
    Explicit, school-scoped internal manual reconciliation of an `uncertain` email dispatch
    to either `sent` or `failed` after operator verification.
    - Preserves original `attempt_count` (never decrements).
    - When `new_status == 'failed'` and `attempt_count >= MAX_EMAIL_ATTEMPTS` and `authorize_retry=True`,
      records an explicit one-time `MANUAL_RETRY_AUTH_MARKER` consumed atomically in TX3a.
    """
    if new_status not in ("sent", "failed"):
        raise ValueError("Manual reconciliation target status must be 'sent' or 'failed'.")

    disp = (
        db.session.query(SubscriptionExpiryWarningEmailDispatch)
        .filter_by(id=dispatch_id, school_id=school_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if disp is None:
        raise ValueError("Email dispatch record not found for this school.")
    if disp.delivery_status != "uncertain":
        raise ValueError(
            f"Only 'uncertain' dispatches can be manually reconciled (current: {disp.delivery_status})."
        )

    now = utc_now()
    disp.delivery_status = new_status
    if new_status == "sent":
        disp.sent_at = now
        disp.last_error = None
    else:
        if authorize_retry and (disp.attempt_count or 0) >= MAX_EMAIL_ATTEMPTS:
            disp.last_error = (
                f"{MANUAL_RETRY_AUTH_MARKER} Manually reconciled as failed; one additional retry authorized."
            )
        else:
            disp.last_error = "Manually reconciled as failed; eligible for retry."
    disp.updated_at = now

    _sync_linked_email_deliveries(
        disp,
        status=new_status,
        sent_at=disp.sent_at,
        last_error=disp.last_error,
        attempt_count=disp.attempt_count,
    )
    if commit:
        db.session.commit()
    return disp


# ── TX1: Parent warning upsert ────────────────────────────────────────────────

def _tx1_get_or_create_warning(
    school_id: int,
    period_end_key: str,
    warning_type: str,
    plan_at_warning: str,
) -> SubscriptionExpiryWarning:
    warning = (
        db.session.query(SubscriptionExpiryWarning)
        .filter_by(
            school_id=school_id,
            period_end_key=period_end_key,
            warning_type=warning_type,
        )
        .first()
    )
    if warning is not None:
        return warning

    try:
        with db.session.begin_nested():
            warning = SubscriptionExpiryWarning(
                school_id=school_id,
                period_end_key=period_end_key,
                warning_type=warning_type,
                plan_at_warning=plan_at_warning,
            )
            db.session.add(warning)
            db.session.flush()
        db.session.commit()
        return warning
    except IntegrityError:
        db.session.rollback()
        warning = (
            db.session.query(SubscriptionExpiryWarning)
            .filter_by(
                school_id=school_id,
                period_end_key=period_end_key,
                warning_type=warning_type,
            )
            .first()
        )
        if warning is None:
            raise
        return warning


# ── TX2: Independent per-admin in-app delivery ────────────────────────────────

def _tx2_deliver_in_app_notifications(
    warning_id: int,
    school_id: int,
    admins: List[User],
    in_app_msg: str,
) -> int:
    sent_count = 0
    for admin in admins:
        try:
            deliv = (
                db.session.query(SubscriptionExpiryWarningDelivery)
                .filter_by(warning_id=warning_id, user_id=admin.id, channel="in_app")
                .with_for_update()
                .populate_existing()
                .first()
            )
            if deliv is None:
                try:
                    with db.session.begin_nested():
                        deliv = SubscriptionExpiryWarningDelivery(
                            warning_id=warning_id,
                            school_id=school_id,
                            user_id=admin.id,
                            recipient_username=admin.username,
                            channel="in_app",
                            email_dispatch_id=None,
                            recipient_email=None,
                            delivery_status="pending",
                            attempt_count=0,
                        )
                        db.session.add(deliv)
                        db.session.flush()
                except IntegrityError:
                    deliv = (
                        db.session.query(SubscriptionExpiryWarningDelivery)
                        .filter_by(warning_id=warning_id, user_id=admin.id, channel="in_app")
                        .with_for_update()
                        .populate_existing()
                        .first()
                    )

            if deliv is None or deliv.delivery_status == "sent":
                db.session.rollback()
                continue

            from services.notifications import build_notification_metadata, encode_notification_message

            now = utc_now()
            structured_msg = encode_notification_message(
                in_app_msg,
                build_notification_metadata(
                    entity_type="subscription",
                    entity_id=warning_id,
                    destination="/billing/plans",
                ),
            )
            db.session.add(
                Notification(
                    school_id=school_id,
                    user_id=admin.id,
                    message=structured_msg,
                    type="subscription_expiry_warning",
                )
            )
            deliv.delivery_status = "sent"
            deliv.attempt_count = (deliv.attempt_count or 0) + 1
            deliv.sent_at = now
            deliv.last_error = None
            deliv.updated_at = now
            db.session.commit()
            sent_count += 1
        except Exception as exc:
            db.session.rollback()
            logger.error(
                "In-app expiry warning delivery failed for school_id=%s user_id=%s: %s",
                school_id,
                admin.id,
                type(exc).__name__,
            )
    return sent_count


# ── TX3a: Email associations + atomic dispatch claims ─────────────────────────

def _tx3a_prepare_and_claim_email_dispatches(
    warning_id: int,
    school_id: int,
    admins: List[User],
) -> Tuple[List[Tuple[int, str]], int]:
    """
    Create/update per-administrator email associations and deduplicated email dispatches,
    then atomically claim eligible dispatches (`sending`) and commit BEFORE any SMTP call.
    Returns (claimed_list[(dispatch_id, normalized_email)], skipped_count).
    """
    skipped_count = 0

    # 1. Ensure every active admin has an email delivery record (linked to shared dispatch or skipped_no_recipient)
    for admin in admins:
        norm_email = normalize_admin_email(admin.email)
        deliv = (
            db.session.query(SubscriptionExpiryWarningDelivery)
            .filter_by(warning_id=warning_id, user_id=admin.id, channel="email")
            .first()
        )
        if not norm_email:
            if deliv is None:
                try:
                    with db.session.begin_nested():
                        db.session.add(
                            SubscriptionExpiryWarningDelivery(
                                warning_id=warning_id,
                                school_id=school_id,
                                user_id=admin.id,
                                recipient_username=admin.username,
                                channel="email",
                                email_dispatch_id=None,
                                recipient_email=None,
                                delivery_status="skipped_no_recipient",
                                attempt_count=0,
                            )
                        )
                        db.session.flush()
                    skipped_count += 1
                except IntegrityError:
                    pass
            elif deliv.delivery_status in ("pending", "failed") and deliv.email_dispatch_id is None:
                deliv.delivery_status = "skipped_no_recipient"
                deliv.updated_at = utc_now()
            continue

        # Upsert deduplicated email dispatch for (warning_id, norm_email)
        dispatch = (
            db.session.query(SubscriptionExpiryWarningEmailDispatch)
            .filter_by(warning_id=warning_id, normalized_email=norm_email)
            .first()
        )
        if dispatch is None:
            try:
                with db.session.begin_nested():
                    dispatch = SubscriptionExpiryWarningEmailDispatch(
                        warning_id=warning_id,
                        school_id=school_id,
                        normalized_email=norm_email,
                        delivery_status="pending",
                        attempt_count=0,
                    )
                    db.session.add(dispatch)
                    db.session.flush()
            except IntegrityError:
                dispatch = (
                    db.session.query(SubscriptionExpiryWarningEmailDispatch)
                    .filter_by(warning_id=warning_id, normalized_email=norm_email)
                    .first()
                )

        if dispatch is None:
            continue

        if deliv is None:
            try:
                with db.session.begin_nested():
                    db.session.add(
                        SubscriptionExpiryWarningDelivery(
                            warning_id=warning_id,
                            school_id=school_id,
                            user_id=admin.id,
                            recipient_username=admin.username,
                            channel="email",
                            email_dispatch_id=dispatch.id,
                            recipient_email=norm_email,
                            delivery_status=dispatch.delivery_status,
                            attempt_count=dispatch.attempt_count,
                            claimed_at=dispatch.claimed_at,
                            sent_at=dispatch.sent_at,
                            last_error=dispatch.last_error,
                        )
                    )
                    db.session.flush()
            except IntegrityError:
                pass
        elif deliv.delivery_status == "skipped_no_recipient" and deliv.email_dispatch_id is None:
            # Admin added a usable email later before warning period ended
            deliv.email_dispatch_id = dispatch.id
            deliv.recipient_email = norm_email
            deliv.delivery_status = dispatch.delivery_status
            deliv.attempt_count = dispatch.attempt_count
            deliv.claimed_at = dispatch.claimed_at
            deliv.sent_at = dispatch.sent_at
            deliv.last_error = dispatch.last_error
            deliv.updated_at = utc_now()

    db.session.commit()

    # 2. Atomically claim eligible email dispatches
    claimed: List[Tuple[int, str]] = []
    smtp_ready = _is_smtp_configured()
    active_admin_ids = {a.id for a in admins}

    dispatch_ids = [
        row[0]
        for row in db.session.query(SubscriptionExpiryWarningEmailDispatch.id)
        .filter_by(warning_id=warning_id, school_id=school_id)
        .all()
    ]

    for disp_id in dispatch_ids:
        disp = (
            db.session.query(SubscriptionExpiryWarningEmailDispatch)
            .filter_by(id=disp_id, school_id=school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if disp is None:
            db.session.rollback()
            continue

        if disp.delivery_status in ("sent", "sending", "uncertain", "skipped_no_recipient"):
            db.session.rollback()
            continue

        has_manual_retry_auth = bool(
            disp.delivery_status == "failed"
            and disp.last_error
            and disp.last_error.startswith(MANUAL_RETRY_AUTH_MARKER)
        )
        if disp.delivery_status == "failed" and (disp.attempt_count or 0) >= MAX_EMAIL_ATTEMPTS and not has_manual_retry_auth:
            db.session.rollback()
            continue

        # Re-verify at least one associated user is still an eligible admin of this active school
        linked_user_ids = [
            row[0]
            for row in db.session.query(SubscriptionExpiryWarningDelivery.user_id)
            .filter_by(
                warning_id=warning_id,
                school_id=school_id,
                channel="email",
                email_dispatch_id=disp.id,
            )
            .all()
            if row[0] is not None
        ]
        still_eligible = any(uid in active_admin_ids for uid in linked_user_ids)
        if not still_eligible:
            disp.delivery_status = "skipped_no_recipient"
            disp.last_error = "No eligible school administrator remains for this email address."
            disp.updated_at = utc_now()
            _sync_linked_email_deliveries(
                disp,
                status="skipped_no_recipient",
                last_error=disp.last_error,
                attempt_count=disp.attempt_count,
            )
            db.session.commit()
            skipped_count += 1
            continue

        if not smtp_ready:
            disp.delivery_status = "skipped_unconfigured"
            disp.last_error = "SMTP is not configured (MAIL_USERNAME unset)."
            disp.updated_at = utc_now()
            _sync_linked_email_deliveries(
                disp,
                status="skipped_unconfigured",
                last_error=disp.last_error,
                attempt_count=disp.attempt_count,
            )
            db.session.commit()
            skipped_count += 1
            continue

        now = utc_now()
        disp.delivery_status = "sending"
        disp.claimed_at = now
        disp.attempt_count = (disp.attempt_count or 0) + 1
        if has_manual_retry_auth:
            # Consume the one-time manual retry authorization atomically in the claim transaction
            disp.last_error = "Manual retry claimed (authorization consumed)."
        disp.updated_at = now
        _sync_linked_email_deliveries(
            disp,
            status="sending",
            claimed_at=now,
            last_error=disp.last_error,
            attempt_count=disp.attempt_count,
        )
        db.session.commit()
        claimed.append((disp.id, disp.normalized_email))

    return claimed, skipped_count


# ── TX3b: Finalize SMTP outcome + sync linked admin deliveries ────────────────

def _tx3b_finalize_email_dispatch(
    school_id: int,
    dispatch_id: int,
    final_status: str,
    error_detail: Optional[str] = None,
) -> None:
    disp = (
        db.session.query(SubscriptionExpiryWarningEmailDispatch)
        .filter_by(id=dispatch_id, school_id=school_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if disp is None:
        db.session.rollback()
        return

    now = utc_now()
    disp.delivery_status = final_status
    if final_status == "sent":
        disp.sent_at = now
        disp.last_error = None
    else:
        disp.last_error = error_detail
    disp.updated_at = now

    _sync_linked_email_deliveries(
        disp,
        status=final_status,
        sent_at=disp.sent_at,
        last_error=disp.last_error,
        attempt_count=disp.attempt_count,
    )
    db.session.commit()


def _send_warning_email(recipient_email: str, subject: str, text_body: str, html_body: str) -> Tuple[str, Optional[str]]:
    """
    Dispatch one transactional email outside any DB lock.
    Returns (final_status, sanitized_error_detail).
    """
    from flask_mail import Message

    try:
        msg = Message(
            subject=subject,
            recipients=[recipient_email],
            body=text_body,
            html=html_body,
        )
        mail.send(msg)
        return "sent", None
    except DEFINITIVE_SMTP_ERRORS as exc:
        logger.warning("Definitive SMTP rejection for subscription warning: %s", type(exc).__name__)
        return "failed", f"SMTP rejection ({type(exc).__name__})"
    except (TimeoutError, socket.timeout, ConnectionError, smtplib.SMTPServerDisconnected, OSError) as exc:
        logger.warning("Ambiguous SMTP transport error for subscription warning: %s", type(exc).__name__)
        return "uncertain", f"SMTP transport uncertainty ({type(exc).__name__})"
    except Exception as exc:
        logger.warning("Unexpected SMTP error for subscription warning: %s", type(exc).__name__)
        return "uncertain", f"SMTP outcome uncertain ({type(exc).__name__})"


def process_subscription_expiry_warnings(
    *,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Main scheduled job entrypoint for Stage 8B WP2 subscription expiry warnings.
    - Reconciles stale `sending` claims (>15m) to `uncertain` first.
    - Evaluates all active schools for `paid_7d` (0 < rem <= 7d) and `trial_3d` (0 < rem <= 3d).
    - Executes independent TX1 (warning), TX2 (in-app), TX3a (email claim), SMTP, TX3b (finalize).
    - Zero SMS calls and zero WP1 SMS credit consumption.
    """
    stale_reconciled = reconcile_stale_sending_dispatches(now_utc=now_utc)

    active_school_ids = [
        row[0]
        for row in db.session.query(School.id)
        .filter_by(is_active=True)
        .order_by(School.id.asc())
        .all()
    ]
    schools_evaluated = 0
    schools_warned = 0
    schools_failed = 0
    in_app_sent_total = 0
    emails_sent_total = 0
    emails_failed_total = 0
    emails_uncertain_total = 0
    emails_skipped_total = 0
    details: List[Dict[str, Any]] = []

    for school_id in active_school_ids:
        try:
            school = db.session.get(School, school_id)
            if school is None or not school.is_active:
                continue
            schools_evaluated += 1
            eligibility = evaluate_school_expiry_warning(school, now_utc=now_utc)
            if eligibility is None:
                continue

            # Strictly active-school administrator accounts only (role == "admin"); never school.email
            admins = (
                User.query.filter_by(school_id=school.id, role="admin")
                .order_by(User.id.asc())
                .all()
            )

            # TX1: Create or fetch parent warning event
            warning = _tx1_get_or_create_warning(
                school_id=school.id,
                period_end_key=eligibility["period_end_key"],
                warning_type=eligibility["warning_type"],
                plan_at_warning=eligibility["plan"],
            )

            in_app_msg, subject, text_body, html_body = _build_warning_copy(school, eligibility)

            # TX2: Independent per-admin in-app notifications
            in_app_sent = _tx2_deliver_in_app_notifications(
                warning_id=warning.id,
                school_id=school.id,
                admins=admins,
                in_app_msg=in_app_msg,
            )
            in_app_sent_total += in_app_sent

            # TX3a: Create email associations + deduplicated dispatches, claim eligible ones
            claimed, skipped_cnt = _tx3a_prepare_and_claim_email_dispatches(
                warning_id=warning.id,
                school_id=school.id,
                admins=admins,
            )
            emails_skipped_total += skipped_cnt

            # SMTP Dispatch (outside DB locks) + TX3b Finalization
            school_emails_sent = 0
            school_emails_failed = 0
            school_emails_uncertain = 0
            for disp_id, norm_email in claimed:
                final_status, err_detail = _send_warning_email(norm_email, subject, text_body, html_body)
                _tx3b_finalize_email_dispatch(
                    school_id=school.id,
                    dispatch_id=disp_id,
                    final_status=final_status,
                    error_detail=err_detail,
                )
                if final_status == "sent":
                    school_emails_sent += 1
                elif final_status == "failed":
                    school_emails_failed += 1
                elif final_status == "uncertain":
                    school_emails_uncertain += 1

            emails_sent_total += school_emails_sent
            emails_failed_total += school_emails_failed
            emails_uncertain_total += school_emails_uncertain

            if in_app_sent > 0 or school_emails_sent > 0:
                schools_warned += 1
                record_activity(
                    "billing",
                    "subscription_expiry_warning_sent",
                    (
                        f"Sent {eligibility['warning_type']} expiry warning for '{school.name}' "
                        f"(in_app={in_app_sent}, email={school_emails_sent})."
                    ),
                    school_id=school.id,
                    status="success",
                    target_type="subscription_expiry_warning",
                    target_id=str(warning.id),
                    commit=True,
                )

            details.append(
                {
                    "school_id": school.id,
                    "school_name": school.name,
                    "warning_type": eligibility["warning_type"],
                    "period_end_key": eligibility["period_end_key"],
                    "in_app_sent": in_app_sent,
                    "emails_sent": school_emails_sent,
                    "emails_failed": school_emails_failed,
                    "emails_uncertain": school_emails_uncertain,
                    "emails_skipped": skipped_cnt,
                }
            )
        except Exception as exc:
            db.session.rollback()
            schools_failed += 1
            logger.error(
                "Subscription expiry warning processing failed for school_id=%s: %s",
                school_id,
                type(exc).__name__,
            )
            continue

    return {
        "status": "completed",
        "stale_reconciled": stale_reconciled,
        "schools_evaluated": schools_evaluated,
        "schools_warned": schools_warned,
        "schools_failed": schools_failed,
        "in_app_sent": in_app_sent_total,
        "emails_sent": emails_sent_total,
        "emails_failed": emails_failed_total,
        "emails_uncertain": emails_uncertain_total,
        "emails_skipped": emails_skipped_total,
        "summary": details,
    }
