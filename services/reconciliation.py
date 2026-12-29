"""
services/reconciliation.py — Auditable Superadmin Reconciliation Service (Stage 8C / WP-8C-2).

Provides tenant-isolated, row-locked, transactional manual reconciliation for:
  1. Uncertain SMS credit reservations (`SMSCreditReservation`, reusing
     `settle_sms_reservation` and `release_sms_reservation` in `services/sms_service.py`).
  2. Uncertain subscription-expiry warning email dispatches (`SubscriptionExpiryWarningEmailDispatch`,
     reusing `reconcile_email_dispatch` in `services/subscription_warnings.py`).

Safety & atomicity guarantees:
- Every lookup and mutation is strictly scoped by BOTH `school_id` and record ID.
- Row locks are acquired via `SELECT ... FOR UPDATE` (`with_for_update().populate_existing()`)
  inside the active transaction before validating current state and applying transitions.
- Linked school-owned records (`SMSMonthlyUsage`, `SMSMessage`, `SubscriptionExpiryWarning`)
  are verified to belong to the supplied `school_id`.
- State mutation and `ActivityLog` creation (`record_activity(..., commit=False)`) share a
  single database transaction and commit or roll back atomically together.
- Never sends SMS messages, never resends emails, never contacts external providers, and
  never logs secrets or unnecessary personal data.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

from extensions import db
from models import (
    SMSCreditReservation,
    SMSMessage,
    SMSMonthlyUsage,
    School,
    SubscriptionExpiryWarning,
    SubscriptionExpiryWarningEmailDispatch,
    utc_now,
)
from services.sms_service import release_sms_reservation, settle_sms_reservation
from services.subscription_warnings import reconcile_email_dispatch
from utils import record_activity

logger = logging.getLogger(__name__)

MAX_RECONCILIATION_PAGE_SIZE = 50
MAX_NOTE_LENGTH = 240
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# Controlled server-validated action -> permitted reason codes
SMS_RECONCILIATION_ACTIONS: dict[str, dict[str, str]] = {
    "settle": {
        "provider_confirmed_sent": "Provider logs or dashboard confirmed the SMS was accepted/sent.",
        "carrier_delivery_verified": "Carrier or recipient delivery was independently verified.",
    },
    "release": {
        "provider_confirmed_not_sent": "Provider logs or dashboard confirmed the SMS was never sent.",
        "provider_timeout_no_record": "Timeout verified with no provider message record after grace window.",
    },
}

EMAIL_RECONCILIATION_ACTIONS: dict[str, dict[str, str]] = {
    "mark_sent": {
        "smtp_provider_confirmed_delivery": "SMTP provider logs confirmed message delivery.",
        "recipient_admin_confirmed_receipt": "School administrator confirmed receipt of the warning email.",
    },
    "mark_failed": {
        "smtp_provider_confirmed_failure": "SMTP provider logs confirmed bounce or delivery failure.",
        "smtp_timeout_no_delivery_record": "SMTP timeout verified with no delivery record; allow retry.",
        "stale_claim_verified_unsent": "Stale sending claim verified unsent after TTL.",
    },
}


class ReconciliationError(Exception):
    """Structured reconciliation error mapped safely to HTTP responses."""

    def __init__(self, message: str, *, code: str, http_status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.http_status = http_status


def _sanitize_note(raw_note: Any) -> Optional[str]:
    if raw_note is None:
        return None
    text = _CONTROL_CHARS_RE.sub(" ", str(raw_note)).strip()
    if not text:
        return None
    if len(text) > MAX_NOTE_LENGTH:
        raise ReconciliationError(
            f"Explanation note must not exceed {MAX_NOTE_LENGTH} characters.",
            code="NOTE_TOO_LONG",
            http_status=400,
        )
    return text


def _mask_email(email: Optional[str]) -> str:
    """Return a minimally identifying masked admin email for display without unnecessary PII."""
    raw = (email or "").strip()
    if "@" not in raw:
        return "—"
    local, domain = raw.split("@", 1)
    if len(local) <= 2:
        masked_local = local[0] + "*" if local else "*"
    else:
        masked_local = f"{local[0]}***{local[-1]}"
    return f"{masked_local}@{domain}"


def _serialize_sms_reservation(res: SMSCreditReservation, school_name: Optional[str] = None) -> dict[str, Any]:
    return {
        "id": res.id,
        "school_id": res.school_id,
        "school_name": school_name or (res.school.name if res.school else f"School #{res.school_id}"),
        "usage_id": res.usage_id,
        "sms_message_id": res.sms_message_id,
        "reserved_credits": float(res.reserved_credits or 0),
        "settled_credits": float(res.settled_credits or 0),
        "status": res.status,
        "created_at": res.created_at.isoformat() if res.created_at else None,
        "updated_at": res.updated_at.isoformat() if res.updated_at else None,
    }


def _serialize_email_dispatch(
    disp: SubscriptionExpiryWarningEmailDispatch,
    school_name: Optional[str] = None,
    warning_type: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "id": disp.id,
        "school_id": disp.school_id,
        "school_name": school_name or (disp.school.name if disp.school else f"School #{disp.school_id}"),
        "warning_id": disp.warning_id,
        "warning_type": warning_type or (disp.warning.warning_type if disp.warning else None),
        "recipient_masked": _mask_email(disp.normalized_email),
        "delivery_status": disp.delivery_status,
        "attempt_count": int(disp.attempt_count or 0),
        "claimed_at": disp.claimed_at.isoformat() if disp.claimed_at else None,
        "sent_at": disp.sent_at.isoformat() if disp.sent_at else None,
        "created_at": disp.created_at.isoformat() if disp.created_at else None,
        "updated_at": disp.updated_at.isoformat() if disp.updated_at else None,
    }


# ── Listing (Read-Only, Bounded) ─────────────────────────────────────────────


def list_uncertain_sms_reservations(
    *,
    school_id: Optional[int] = None,
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    page = max(1, int(page or 1))
    per_page = max(1, min(MAX_RECONCILIATION_PAGE_SIZE, int(per_page or 25)))

    query = (
        db.session.query(SMSCreditReservation, School.name)
        .join(School, School.id == SMSCreditReservation.school_id)
        .filter(SMSCreditReservation.status == "uncertain")
    )
    if school_id is not None:
        query = query.filter(SMSCreditReservation.school_id == int(school_id))

    total = query.count()
    rows = (
        query.order_by(SMSCreditReservation.updated_at.desc(), SMSCreditReservation.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "items": [_serialize_sms_reservation(res, sname) for res, sname in rows],
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": (total + per_page - 1) // per_page if total else 0,
        },
        "supported_actions": SMS_RECONCILIATION_ACTIONS,
    }


def list_uncertain_email_dispatches(
    *,
    school_id: Optional[int] = None,
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    page = max(1, int(page or 1))
    per_page = max(1, min(MAX_RECONCILIATION_PAGE_SIZE, int(per_page or 25)))

    query = (
        db.session.query(
            SubscriptionExpiryWarningEmailDispatch,
            School.name,
            SubscriptionExpiryWarning.warning_type,
        )
        .join(School, School.id == SubscriptionExpiryWarningEmailDispatch.school_id)
        .join(
            SubscriptionExpiryWarning,
            db.and_(
                SubscriptionExpiryWarning.id == SubscriptionExpiryWarningEmailDispatch.warning_id,
                SubscriptionExpiryWarning.school_id == SubscriptionExpiryWarningEmailDispatch.school_id,
            ),
        )
        .filter(SubscriptionExpiryWarningEmailDispatch.delivery_status == "uncertain")
    )
    if school_id is not None:
        query = query.filter(SubscriptionExpiryWarningEmailDispatch.school_id == int(school_id))

    total = query.count()
    rows = (
        query.order_by(
            SubscriptionExpiryWarningEmailDispatch.updated_at.desc(),
            SubscriptionExpiryWarningEmailDispatch.id.desc(),
        )
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "items": [
            _serialize_email_dispatch(disp, sname, wtype)
            for disp, sname, wtype in rows
        ],
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": (total + per_page - 1) // per_page if total else 0,
        },
        "supported_actions": EMAIL_RECONCILIATION_ACTIONS,
    }


# ── Transactional, Row-Locked Reconciliation Mutations ───────────────────────


def reconcile_uncertain_sms_reservation(
    *,
    school_id: int,
    reservation_id: int,
    action: str,
    reason_code: str,
    actor_user,
    note: Optional[str] = None,
) -> dict[str, Any]:
    """
    Atomically reconcile an `uncertain` SMS credit reservation for a specific school.
    - Locks reservation row with SELECT ... FOR UPDATE scoped by (id, school_id).
    - Verifies linked SMSMonthlyUsage (and SMSMessage, if linked) belong to `school_id`.
    - Delegates credit ledger update to `settle_sms_reservation(..., commit=False)` or
      `release_sms_reservation(..., commit=False)`.
    - Writes an ActivityLog audit record (`commit=False`) in the exact same transaction.
    - Commits or rolls back both mutation and audit log atomically.
    """
    action_norm = (action or "").strip().lower()
    reason_norm = (reason_code or "").strip().lower()

    if action_norm not in SMS_RECONCILIATION_ACTIONS:
        raise ReconciliationError(
            "Unsupported SMS reconciliation action. Allowed actions: settle, release.",
            code="INVALID_ACTION",
            http_status=400,
        )
    if not reason_norm or reason_norm not in SMS_RECONCILIATION_ACTIONS[action_norm]:
        raise ReconciliationError(
            "Invalid or missing reason_code for the requested SMS reconciliation action.",
            code="INVALID_REASON_CODE",
            http_status=400,
        )

    clean_note = _sanitize_note(note)

    try:
        res = (
            db.session.query(SMSCreditReservation)
            .filter_by(id=int(reservation_id), school_id=int(school_id))
            .with_for_update()
            .populate_existing()
            .first()
        )
        if res is None:
            raise ReconciliationError(
                "SMS credit reservation not found for this school.",
                code="RESERVATION_NOT_FOUND",
                http_status=404,
            )

        previous_state = res.status
        if previous_state in ("settled", "released"):
            raise ReconciliationError(
                f"SMS credit reservation has already been reconciled (status: {previous_state}).",
                code="ALREADY_RECONCILED",
                http_status=409,
            )
        if previous_state != "uncertain":
            raise ReconciliationError(
                f"Only 'uncertain' SMS reservations can be reconciled (current status: {previous_state}).",
                code="INVALID_TRANSITION",
                http_status=409,
            )

        # Verify linked usage record ownership
        usage = (
            db.session.query(SMSMonthlyUsage)
            .filter_by(id=res.usage_id, school_id=int(school_id))
            .first()
        )
        if usage is None:
            raise ReconciliationError(
                "Associated SMS monthly usage record not found for this school.",
                code="LINKED_RECORD_MISMATCH",
                http_status=404,
            )

        # Verify linked SMSMessage ownership if present
        if res.sms_message_id is not None:
            msg = (
                db.session.query(SMSMessage)
                .filter_by(id=res.sms_message_id, school_id=int(school_id))
                .first()
            )
            if msg is None:
                raise ReconciliationError(
                    "Associated SMS message record does not belong to this school.",
                    code="LINKED_RECORD_MISMATCH",
                    http_status=404,
                )

        if action_norm == "settle":
            updated = settle_sms_reservation(
                int(school_id),
                int(reservation_id),
                res.reserved_credits,
                commit=False,
            )
        else:
            updated = release_sms_reservation(
                int(school_id),
                int(reservation_id),
                commit=False,
            )

        resulting_state = updated.status
        reconciled_at = utc_now().isoformat()

        meta = {
            "record_type": "sms_credit_reservation",
            "record_id": updated.id,
            "school_id": int(school_id),
            "previous_state": previous_state,
            "resulting_state": resulting_state,
            "action": action_norm,
            "reason_code": reason_norm,
            "reserved_credits": float(updated.reserved_credits or 0),
            "settled_credits": float(updated.settled_credits or 0),
            "reconciled_at": reconciled_at,
        }
        if clean_note:
            meta["note"] = clean_note

        record_activity(
            category="subscription",
            event_type="sms_reservation_reconciled",
            description=(
                f"Superadmin reconciled SMS reservation #{updated.id} "
                f"({previous_state} -> {resulting_state}, action={action_norm}, reason={reason_norm})."
            ),
            school_id=int(school_id),
            actor_user=actor_user,
            status="success",
            target_type="sms_credit_reservation",
            target_id=str(updated.id),
            metadata=meta,
            commit=False,
        )

        db.session.commit()
        return {
            "record": _serialize_sms_reservation(updated),
            "previous_state": previous_state,
            "resulting_state": resulting_state,
            "action": action_norm,
            "reason_code": reason_norm,
            "reconciled_at": reconciled_at,
        }
    except ReconciliationError:
        db.session.rollback()
        raise
    except ValueError as exc:
        db.session.rollback()
        logger.warning(
            "SMS reconciliation transition rejected (%s) for reservation_id=%s school_id=%s",
            exc.__class__.__name__,
            reservation_id,
            school_id,
        )
        raise ReconciliationError(
            "SMS credit reservation cannot be reconciled in its current state.",
            code="INVALID_TRANSITION",
            http_status=409,
        )
    except Exception as exc:
        db.session.rollback()
        logger.error(
            "Unexpected error reconciling SMS reservation (%s) for reservation_id=%s school_id=%s",
            exc.__class__.__name__,
            reservation_id,
            school_id,
        )
        raise ReconciliationError(
            "Unable to reconcile SMS reservation due to an internal error.",
            code="RECONCILIATION_FAILED",
            http_status=500,
        )


def reconcile_uncertain_email_dispatch(
    *,
    school_id: int,
    dispatch_id: int,
    action: str,
    reason_code: str,
    actor_user,
    note: Optional[str] = None,
) -> dict[str, Any]:
    """
    Atomically reconcile an `uncertain` subscription-expiry warning email dispatch.
    - Locks dispatch row with SELECT ... FOR UPDATE scoped by (id, school_id).
    - Verifies linked SubscriptionExpiryWarning belongs to `school_id`.
    - Delegates state transition to `reconcile_email_dispatch(..., commit=False)`.
    - Never resends email; preserves at-most-once delivery and admin-only recipient rules.
    - Writes an ActivityLog audit record (`commit=False`) in the exact same transaction.
    - Commits or rolls back both mutation and audit log atomically.
    """
    action_norm = (action or "").strip().lower()
    reason_norm = (reason_code or "").strip().lower()

    if action_norm not in EMAIL_RECONCILIATION_ACTIONS:
        raise ReconciliationError(
            "Unsupported email reconciliation action. Allowed actions: mark_sent, mark_failed.",
            code="INVALID_ACTION",
            http_status=400,
        )
    if not reason_norm or reason_norm not in EMAIL_RECONCILIATION_ACTIONS[action_norm]:
        raise ReconciliationError(
            "Invalid or missing reason_code for the requested email reconciliation action.",
            code="INVALID_REASON_CODE",
            http_status=400,
        )

    clean_note = _sanitize_note(note)
    target_status = "sent" if action_norm == "mark_sent" else "failed"

    try:
        disp = (
            db.session.query(SubscriptionExpiryWarningEmailDispatch)
            .filter_by(id=int(dispatch_id), school_id=int(school_id))
            .with_for_update()
            .populate_existing()
            .first()
        )
        if disp is None:
            raise ReconciliationError(
                "Email dispatch record not found for this school.",
                code="DISPATCH_NOT_FOUND",
                http_status=404,
            )

        previous_state = disp.delivery_status
        if previous_state in ("sent", "failed"):
            raise ReconciliationError(
                f"Email dispatch has already been reconciled (status: {previous_state}).",
                code="ALREADY_RECONCILED",
                http_status=409,
            )
        if previous_state != "uncertain":
            raise ReconciliationError(
                f"Only 'uncertain' email dispatches can be reconciled (current status: {previous_state}).",
                code="INVALID_TRANSITION",
                http_status=409,
            )

        # Verify linked SubscriptionExpiryWarning ownership
        warning = (
            db.session.query(SubscriptionExpiryWarning)
            .filter_by(id=disp.warning_id, school_id=int(school_id))
            .first()
        )
        if warning is None:
            raise ReconciliationError(
                "Associated subscription expiry warning does not belong to this school.",
                code="LINKED_RECORD_MISMATCH",
                http_status=404,
            )

        updated = reconcile_email_dispatch(
            int(school_id),
            int(dispatch_id),
            target_status,
            authorize_retry=(target_status == "failed"),
            commit=False,
        )

        resulting_state = updated.delivery_status
        reconciled_at = utc_now().isoformat()

        meta = {
            "record_type": "subscription_expiry_warning_email_dispatch",
            "record_id": updated.id,
            "warning_id": updated.warning_id,
            "school_id": int(school_id),
            "previous_state": previous_state,
            "resulting_state": resulting_state,
            "action": action_norm,
            "reason_code": reason_norm,
            "attempt_count": int(updated.attempt_count or 0),
            "reconciled_at": reconciled_at,
        }
        if clean_note:
            meta["note"] = clean_note

        record_activity(
            category="subscription",
            event_type="expiry_warning_email_reconciled",
            description=(
                f"Superadmin reconciled expiry-warning email dispatch #{updated.id} "
                f"({previous_state} -> {resulting_state}, action={action_norm}, reason={reason_norm})."
            ),
            school_id=int(school_id),
            actor_user=actor_user,
            status="success",
            target_type="subscription_expiry_warning_email_dispatch",
            target_id=str(updated.id),
            metadata=meta,
            commit=False,
        )

        db.session.commit()
        return {
            "record": _serialize_email_dispatch(updated, warning_type=warning.warning_type),
            "previous_state": previous_state,
            "resulting_state": resulting_state,
            "action": action_norm,
            "reason_code": reason_norm,
            "reconciled_at": reconciled_at,
        }
    except ReconciliationError:
        db.session.rollback()
        raise
    except ValueError as exc:
        db.session.rollback()
        logger.warning(
            "Email reconciliation transition rejected (%s) for dispatch_id=%s school_id=%s",
            exc.__class__.__name__,
            dispatch_id,
            school_id,
        )
        raise ReconciliationError(
            "Email dispatch cannot be reconciled in its current state.",
            code="INVALID_TRANSITION",
            http_status=409,
        )
    except Exception as exc:
        db.session.rollback()
        logger.error(
            "Unexpected error reconciling email dispatch (%s) for dispatch_id=%s school_id=%s",
            exc.__class__.__name__,
            dispatch_id,
            school_id,
        )
        raise ReconciliationError(
            "Unable to reconcile email dispatch due to an internal error.",
            code="RECONCILIATION_FAILED",
            http_status=500,
        )
