"""
blueprints/billing.py
Lipila payment integration for:
  A. School SaaS Subscriptions (Starter, Growth, Enterprise in ZMW)
  B. Parent & Student School Fee Collections (Mobile Money & Hosted Card in ZMW)
Includes webhook verification, status reconciliation, idempotency, and a
development-only Sandbox Simulator.
"""
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    current_app,
    g,
    jsonify,
    abort,
)
from flask_login import login_required, current_user
from extensions import db, csrf
from models import School, Subscription, Student, Term, Payment, Parent, ParentStudent, User, utc_now
from utils import (
    admin_required,
    amounts_match_zmw,
    get_current_school_id,
    calculate_balance,
    generate_unique_reference,
    parse_zmw_amount,
    plan_feature_required,
    send_notification,
)
from services.lipila import LipilaClient, LipilaError, normalize_zambia_phone

logger = logging.getLogger(__name__)

billing = Blueprint("billing", __name__, url_prefix="/billing")


def _get_current_school_or_403():
    school_id = get_current_school_id(required=True)
    school = School.query.filter_by(id=school_id, is_active=True).first()
    if not school:
        abort(403)
    return school


def _authorize_student_fee_access(student_id: int) -> tuple[Student, School]:
    """
    Verify that current_user is authorized to view/pay fees for student_id.
    Superadmin is authorized across active schools without requiring a session school_id;
    all tenant roles are strictly isolated to their own school and ownership rules.
    """
    if current_user.is_superadmin:
        student = db.session.get(Student, student_id)
        if not student:
            abort(404)
        school = School.query.filter_by(id=student.school_id, is_active=True).first()
        if not school:
            abort(403)
        return student, school

    school_id = get_current_school_id(required=True)
    school = School.query.filter_by(id=school_id, is_active=True).first()
    if not school:
        abort(403)

    student = Student.query.filter_by(id=student_id, school_id=school.id).first()
    if not student:
        abort(404)

    if current_user.role == "student":
        own = Student.query.filter_by(
            school_id=school.id, admission_no=current_user.username
        ).first()
        if (
            (not own or own.id != student.id)
            and current_user.student_id != student.id
            and student.user_id != current_user.id
        ):
            abort(403)
    elif current_user.role == "parent":
        parent = Parent.query.filter_by(
            school_id=school.id, user_id=current_user.id
        ).first()
        if not parent:
            abort(403)
        link = ParentStudent.query.filter_by(
            school_id=school.id, parent_id=parent.id, student_id=student.id
        ).first()
        if not link and student.parent_id != parent.id:
            abort(403)
    elif current_user.role == "admin":
        if current_user.school_id != school.id:
            abort(403)
    else:
        abort(403)

    return student, school


def _settle_subscription(sub: Subscription, new_status: str, transaction_id: str = None, is_simulated: bool = False):
    """
    Atomically and idempotently transition a pending Subscription record to active or failed.
    Locks and re-reads the row (`SELECT ... FOR UPDATE`) and applies an atomic conditional
    `WHERE status = 'pending'` update so concurrent callbacks/reconciliations never double-settle.
    """
    from utils import record_activity

    sub_id = sub.id if isinstance(sub, Subscription) else int(sub)
    locked = (
        db.session.query(Subscription)
        .filter_by(id=sub_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if not locked:
        return sub

    if locked.status in ("active", "completed"):
        if new_status == "failed":
            logger.warning(
                "Blocked attempt to downgrade active subscription ref=%s to failed.",
                locked.lipila_reference_id,
            )
        return locked

    if locked.status == "failed":
        if new_status == "completed":
            logger.warning(
                "Guarded unexpected failed->completed transition for subscription ref=%s tx_id=%s",
                locked.lipila_reference_id,
                transaction_id,
            )
            record_activity(
                "subscription",
                "subscription_transition_blocked",
                f"Blocked unexpected failed->completed transition for subscription ({locked.lipila_reference_id}).",
                school_id=locked.school_id,
                status="warning",
                target_type="subscription",
                target_id=locked.lipila_reference_id,
                commit=True,
            )
        return locked

    if locked.status != "pending":
        return locked

    now = utc_now()
    eff_tx_id = transaction_id or locked.lipila_transaction_id
    eff_sim = bool(is_simulated or locked.is_sandbox_simulated)

    if new_status == "completed":
        days = 365 if locked.billing_cycle == "yearly" else 30
        period_end = now + timedelta(days=days)
        updated_rows = (
            db.session.query(Subscription)
            .filter(Subscription.id == sub_id, Subscription.status == "pending")
            .update(
                {
                    Subscription.status: "active",
                    Subscription.reconciled_at: now,
                    Subscription.period_start: now,
                    Subscription.period_end: period_end,
                    Subscription.lipila_transaction_id: eff_tx_id,
                    Subscription.is_sandbox_simulated: eff_sim,
                },
                synchronize_session=False,
            )
        )
        if updated_rows != 1:
            db.session.expire_all()
            return db.session.get(Subscription, sub_id)

        locked = db.session.query(Subscription).filter_by(id=sub_id).populate_existing().first()
        school = (
            db.session.query(School)
            .filter_by(id=locked.school_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if school:
            school.plan = locked.plan
            school.billing_cycle = locked.billing_cycle
            school.lipila_subscription_ref = locked.lipila_reference_id
            school.subscription_ends_at = period_end
        record_activity(
            "subscription",
            "subscription_confirmed",
            f"Subscription payment confirmed for {locked.plan.title()} ({locked.billing_cycle}) — K{float(locked.amount or 0):.2f} ({locked.lipila_reference_id}).",
            school_id=locked.school_id,
            status="success",
            target_type="subscription",
            target_id=locked.lipila_reference_id,
            commit=False,
        )
        db.session.commit()
        logger.info("Subscription activated ref=%s school_id=%s plan=%s", locked.lipila_reference_id, locked.school_id, locked.plan)
    elif new_status == "failed":
        updated_rows = (
            db.session.query(Subscription)
            .filter(Subscription.id == sub_id, Subscription.status == "pending")
            .update(
                {
                    Subscription.status: "failed",
                    Subscription.reconciled_at: now,
                    Subscription.lipila_transaction_id: eff_tx_id,
                    Subscription.is_sandbox_simulated: eff_sim,
                },
                synchronize_session=False,
            )
        )
        if updated_rows != 1:
            db.session.expire_all()
            return db.session.get(Subscription, sub_id)

        locked = db.session.query(Subscription).filter_by(id=sub_id).populate_existing().first()
        record_activity(
            "subscription",
            "subscription_failed",
            f"Subscription payment failed for {locked.plan.title()} ({locked.billing_cycle}) — K{float(locked.amount or 0):.2f} ({locked.lipila_reference_id}).",
            school_id=locked.school_id,
            status="failed",
            target_type="subscription",
            target_id=locked.lipila_reference_id,
            commit=False,
        )
        db.session.commit()
        logger.info("Subscription payment failed ref=%s school_id=%s", locked.lipila_reference_id, locked.school_id)

    return locked


def _settle_fee_payment(payment: Payment, new_status: str, transaction_id: str = None, is_simulated: bool = False):
    """
    Atomically and idempotently transition a pending student Fee Payment record to completed or failed.
    Locks and re-reads the row (`SELECT ... FOR UPDATE`) and executes an atomic conditional
    `WHERE status = 'pending'` update so only one transaction can ever generate the receipt reference,
    emit student/parent notifications, and log confirmation.
    """
    from models import Notification
    from utils import record_activity

    payment_id = payment.id if isinstance(payment, Payment) else int(payment)
    locked = (
        db.session.query(Payment)
        .filter_by(id=payment_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if not locked:
        return payment

    if locked.status == "completed":
        if new_status == "failed":
            logger.warning(
                "Blocked attempt to downgrade completed fee payment ref=%s to failed.",
                locked.lipila_reference_id,
            )
        return locked

    if locked.status == "failed":
        if new_status == "completed":
            logger.warning(
                "Guarded unexpected failed->completed transition for fee payment ref=%s tx_id=%s",
                locked.lipila_reference_id,
                transaction_id,
            )
            record_activity(
                "payment",
                "fee_payment_transition_blocked",
                f"Blocked unexpected failed->completed transition for fee payment ({locked.lipila_reference_id}).",
                school_id=locked.school_id,
                status="warning",
                target_type="payment",
                target_id=locked.lipila_reference_id,
                commit=True,
            )
        return locked

    if locked.status != "pending":
        return locked

    now = utc_now()
    eff_tx_id = transaction_id or locked.lipila_transaction_id
    eff_sim = bool(is_simulated or locked.is_sandbox_simulated)

    if new_status == "completed":
        receipt_ref = locked.reference or generate_unique_reference(locked.school_id)
        bank_ref = locked.bank_reference or transaction_id or locked.lipila_reference_id
        updated_rows = (
            db.session.query(Payment)
            .filter(Payment.id == payment_id, Payment.status == "pending")
            .update(
                {
                    Payment.status: "completed",
                    Payment.reconciled_at: now,
                    Payment.payment_date: now,
                    Payment.reference: receipt_ref,
                    Payment.bank_reference: bank_ref,
                    Payment.lipila_transaction_id: eff_tx_id,
                    Payment.is_sandbox_simulated: eff_sim,
                },
                synchronize_session=False,
            )
        )
        if updated_rows != 1:
            db.session.expire_all()
            return db.session.get(Payment, payment_id)

        locked = db.session.query(Payment).filter_by(id=payment_id).populate_existing().first()

        from services.notifications import build_notification_metadata, encode_notification_message

        def _notify_fee_once(uid: int | None, msg: str, *, child_id: int | None = None):
            if not uid or not msg:
                return
            dest_params = {"child_id": child_id} if child_id else None
            meta = build_notification_metadata(
                entity_type="payment",
                entity_id=locked.id,
                destination_params=dest_params,
            )
            encoded = encode_notification_message(msg, meta)
            candidates = [encoded] if encoded == msg else [encoded, msg]
            existing = Notification.query.filter(
                Notification.school_id == locked.school_id,
                Notification.user_id == uid,
                Notification.type == "fee",
                Notification.message.in_(candidates),
            ).first()
            if not existing:
                send_notification(
                    uid,
                    locked.school_id,
                    msg,
                    "fee",
                    entity_type="payment",
                    entity_id=locked.id,
                    destination_params=dest_params,
                )

        student = Student.query.filter_by(id=locked.student_id, school_id=locked.school_id).first()
        if student:
            stu_uid = student.user_id
            if not stu_uid:
                stu_user = User.query.filter_by(
                    school_id=locked.school_id, username=student.admission_no
                ).first()
                if stu_user:
                    stu_uid = stu_user.id
            if stu_uid:
                _notify_fee_once(
                    stu_uid,
                    f"Fee payment of K{float(locked.amount_paid):.2f} received (Receipt: {locked.reference}).",
                )

            parent_user_ids: set[int] = set()
            for lk in ParentStudent.query.filter_by(
                school_id=locked.school_id, student_id=student.id
            ).all():
                if lk.parent and lk.parent.user_id:
                    parent_user_ids.add(lk.parent.user_id)
            if student.parent_id:
                legacy_parent = Parent.query.filter_by(
                    id=student.parent_id, school_id=locked.school_id
                ).first()
                if legacy_parent and legacy_parent.user_id:
                    parent_user_ids.add(legacy_parent.user_id)

            student_name = f"{student.first_name} {student.last_name}".strip()
            parent_msg = (
                f"Fee payment of K{float(locked.amount_paid):.2f} confirmed for "
                f"{student_name} (Receipt: {locked.reference})."
            )
            for p_uid in parent_user_ids:
                _notify_fee_once(p_uid, parent_msg, child_id=student.id)

        adm_label = student.admission_no if student else f"ID:{locked.student_id}"
        record_activity(
            "payment",
            "fee_payment_confirmed",
            f"School fee payment confirmed ({adm_label}) — K{float(locked.amount_paid or 0):.2f} (Receipt: {locked.reference}).",
            school_id=locked.school_id,
            status="success",
            target_type="payment",
            target_id=locked.reference or locked.lipila_reference_id,
            commit=False,
        )
        db.session.commit()
        logger.info(
            "Fee payment completed ref=%s receipt=%s student_id=%s amount=%.2f",
            locked.lipila_reference_id,
            locked.reference,
            locked.student_id,
            locked.amount_paid,
        )
    elif new_status == "failed":
        updated_rows = (
            db.session.query(Payment)
            .filter(Payment.id == payment_id, Payment.status == "pending")
            .update(
                {
                    Payment.status: "failed",
                    Payment.reconciled_at: now,
                    Payment.lipila_transaction_id: eff_tx_id,
                    Payment.is_sandbox_simulated: eff_sim,
                },
                synchronize_session=False,
            )
        )
        if updated_rows != 1:
            db.session.expire_all()
            return db.session.get(Payment, payment_id)

        locked = db.session.query(Payment).filter_by(id=payment_id).populate_existing().first()
        record_activity(
            "payment",
            "fee_payment_failed",
            f"School fee payment failed — K{float(locked.amount_paid or 0):.2f} ({locked.lipila_reference_id}).",
            school_id=locked.school_id,
            status="failed",
            target_type="payment",
            target_id=locked.lipila_reference_id,
            commit=False,
        )
        db.session.commit()
        logger.info("Fee payment failed ref=%s student_id=%s", locked.lipila_reference_id, locked.student_id)

    return locked


# ══════════════════════════════════════════════════════════════════
#  A. SCHOOL SAAS SUBSCRIPTIONS
# ══════════════════════════════════════════════════════════════════

@billing.route("/plans")
@login_required
def plans():
    school = _get_current_school_or_403()
    prices = current_app.config["PLAN_PRICES"]
    limits = current_app.config["PLAN_LIMITS"]
    features = current_app.config["PLAN_FEATURES"]
    subs = (
        Subscription.query.filter_by(school_id=school.id)
        .order_by(Subscription.created_at.desc())
        .limit(10)
        .all()
    )
    client = LipilaClient()
    return render_template(
        "billing/plans.html",
        school=school,
        prices=prices,
        limits=limits,
        features=features,
        subs=subs,
        simulator_mode=client.simulator_enabled,
    )


@billing.route("/checkout/<plan>/<cycle>", methods=["POST"])
@login_required
@admin_required
def checkout(plan, cycle):
    school = _get_current_school_or_403()
    prices = current_app.config["PLAN_PRICES"]

    if plan not in prices or plan == "free" or cycle not in ("monthly", "yearly"):
        flash("Invalid subscription plan or billing cycle selected.", "danger")
        return redirect(url_for("billing.plans"))

    amount_key = "amount_yearly" if cycle == "yearly" else "amount_monthly"
    amount = float(prices[plan].get(amount_key, 0))
    currency = prices[plan].get("currency", "ZMW")
    if amount <= 0:
        flash("Invalid plan price configuration.", "danger")
        return redirect(url_for("billing.plans"))

    payment_method = request.form.get("payment_method", "mobile_money").strip().lower()
    phone_number = request.form.get("phone_number", "").strip() or school.phone or ""

    if payment_method not in ("mobile_money", "card"):
        flash("Please select Mobile Money or Card payment.", "danger")
        return redirect(url_for("billing.plans"))

    client = LipilaClient()
    reference_id = client.generate_reference("SUB")

    sub = Subscription(
        school_id=school.id,
        lipila_reference_id=reference_id,
        payment_method=payment_method,
        account_number=normalize_zambia_phone(phone_number) if phone_number else None,
        plan=plan,
        billing_cycle=cycle,
        amount=amount,
        currency=currency,
        status="pending",
        is_sandbox_simulated=client.simulator_enabled,
    )
    db.session.add(sub)
    db.session.commit()

    is_prod_lipila = bool(current_app.config.get("IS_PRODUCTION")) or (
        str(current_app.config.get("LIPILA_ENV") or "").strip().lower() == "production"
    )
    callback_url = (current_app.config.get("LIPILA_CALLBACK_URL") or "").strip()
    if not callback_url and not is_prod_lipila:
        callback_url = url_for("billing.webhook_lipila", _external=True)
    back_url = url_for("billing.payment_status", reference_id=reference_id, _external=True)
    narration = f"EduManage {plan.title()} ({cycle}) - {school.name}"

    try:
        if payment_method == "mobile_money":
            res = client.initiate_mobile_money_collection(
                reference_id=reference_id,
                amount=amount,
                phone_number=phone_number,
                narration=narration,
                email=school.email,
                callback_url=callback_url,
            )
        else:
            res = client.initiate_card_collection(
                reference_id=reference_id,
                amount=amount,
                customer_info={
                    "first_name": school.name,
                    "last_name": "Admin",
                    "phone_number": phone_number,
                    "email": school.email,
                    "address": school.address or "Lusaka, Zambia",
                },
                narration=narration,
                back_url=back_url,
                callback_url=callback_url,
                reference_data=f"school_id={school.id};plan={plan};cycle={cycle}",
            )

        sub.lipila_transaction_id = res.get("transaction_id")
        sub.is_sandbox_simulated = bool(res.get("is_simulated"))
        db.session.commit()

        if res.get("redirect_url"):
            return redirect(res["redirect_url"], code=303)

        flash(res.get("message", "Payment initiated. Please confirm on your device."), "info")
        return redirect(url_for("billing.payment_status", reference_id=reference_id))

    except LipilaError as exc:
        sub.status = "failed"
        db.session.commit()
        flash(str(exc), "danger")
        return redirect(url_for("billing.plans"))


# ══════════════════════════════════════════════════════════════════
#  B. PARENT / STUDENT SCHOOL FEE PAYMENTS
# ══════════════════════════════════════════════════════════════════

@billing.route("/fee-checkout/<int:student_id>/<int:term_id>", methods=["GET", "POST"])
@login_required
@plan_feature_required("starter")
def fee_checkout(student_id, term_id):
    student, school = _authorize_student_fee_access(student_id)
    term = Term.query.filter_by(id=term_id, school_id=school.id).first_or_404()
    balance = calculate_balance(student.id, term.id, school.id)
    client = LipilaClient()

    if request.method == "POST":
        if balance <= 0:
            flash("This term's fees are already paid in full.", "info")
            return redirect(
                url_for("parent.fees", student_id=student.id)
                if current_user.role == "parent"
                else url_for("student.fees")
            )

        amount_raw = request.form.get("amount", "")
        payment_method = request.form.get("payment_method", "mobile_money").strip().lower()
        phone_number = request.form.get("phone_number", "").strip()

        try:
            amount_dec = parse_zmw_amount(amount_raw, allow_zero=False)
            amount = float(amount_dec)
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("billing.fee_checkout", student_id=student.id, term_id=term.id))

        balance_dec = Decimal(str(balance)).quantize(Decimal("0.01"))
        if amount_dec <= Decimal("0.00") or amount_dec > balance_dec:
            flash(f"Amount must be between K0.01 and K{balance:.2f}.", "danger")
            return redirect(url_for("billing.fee_checkout", student_id=student.id, term_id=term.id))

        if payment_method not in ("mobile_money", "card"):
            flash("Please select Mobile Money or Card payment.", "danger")
            return redirect(url_for("billing.fee_checkout", student_id=student.id, term_id=term.id))

        reference_id = client.generate_reference("FEE")
        narration = f"School Fees {term.name} - {student.admission_no}"

        payment = Payment(
            school_id=school.id,
            student_id=student.id,
            term_id=term.id,
            amount_paid=amount,
            currency="ZMW",
            reference=None,  # Generated only after verified payment completion
            lipila_reference_id=reference_id,
            payment_method=payment_method,
            account_number=normalize_zambia_phone(phone_number) if phone_number else None,
            narration=narration,
            status="pending",
            is_sandbox_simulated=client.simulator_enabled,
        )
        db.session.add(payment)
        db.session.commit()

        is_prod_lipila = bool(current_app.config.get("IS_PRODUCTION")) or (
            str(current_app.config.get("LIPILA_ENV") or "").strip().lower() == "production"
        )
        callback_url = (current_app.config.get("LIPILA_CALLBACK_URL") or "").strip()
        if not callback_url and not is_prod_lipila:
            callback_url = url_for("billing.webhook_lipila", _external=True)
        back_url = url_for("billing.payment_status", reference_id=reference_id, _external=True)

        try:
            if payment_method == "mobile_money":
                res = client.initiate_mobile_money_collection(
                    reference_id=reference_id,
                    amount=amount,
                    phone_number=phone_number,
                    narration=narration,
                    email=current_user.email or school.email,
                    callback_url=callback_url,
                )
            else:
                res = client.initiate_card_collection(
                    reference_id=reference_id,
                    amount=amount,
                    customer_info={
                        "first_name": student.first_name,
                        "last_name": student.last_name,
                        "phone_number": phone_number,
                        "email": current_user.email or school.email,
                        "address": student.address or school.address or "Lusaka, Zambia",
                    },
                    narration=narration,
                    back_url=back_url,
                    callback_url=callback_url,
                    reference_data=f"school_id={school.id};student_id={student.id};term_id={term.id}",
                )

            payment.lipila_transaction_id = res.get("transaction_id")
            payment.is_sandbox_simulated = bool(res.get("is_simulated"))
            db.session.commit()

            if res.get("redirect_url"):
                return redirect(res["redirect_url"], code=303)

            flash(res.get("message", "Payment initiated. Please confirm on your phone."), "info")
            return redirect(url_for("billing.payment_status", reference_id=reference_id))

        except LipilaError as exc:
            payment.status = "failed"
            db.session.commit()
            flash(str(exc), "danger")
            return redirect(url_for("billing.fee_checkout", student_id=student.id, term_id=term.id))

    return render_template(
        "billing/fee_checkout.html",
        student=student,
        term=term,
        school=school,
        balance=balance,
        simulator_mode=client.simulator_enabled,
    )


# ══════════════════════════════════════════════════════════════════
#  STATUS RECONCILIATION & SANDBOX SIMULATOR
# ══════════════════════════════════════════════════════════════════

def _lookup_transaction(reference_id: str):
    """Find either a Subscription or a Payment by lipila_reference_id."""
    sub = Subscription.query.filter_by(lipila_reference_id=reference_id).first()
    if sub:
        return "subscription", sub
    pay = Payment.query.filter_by(lipila_reference_id=reference_id).first()
    if pay:
        return "fee", pay
    return None, None


def _verify_record_access(kind: str, record):
    """Ensure the current user is strictly authorized to access this transaction record."""
    if current_user.is_superadmin:
        return
    school_id = get_current_school_id(required=True)
    if record.school_id != school_id:
        abort(403)
    if kind == "subscription":
        if current_user.role != "admin":
            abort(403)
        return
    if kind == "fee":
        if current_user.role == "admin":
            return
        if current_user.role in ("student", "parent"):
            _authorize_student_fee_access(record.student_id)
            return
        abort(403)
    abort(403)


def _amounts_match_decimal(remote_amount, expected_amount) -> bool:
    """Return True only when remote_amount is a valid <=2-decimal ZMW amount matching expected_amount to 0.01."""
    return amounts_match_zmw(remote_amount, expected_amount)


@billing.route("/status/<reference_id>")
@login_required
def payment_status(reference_id):
    """
    Display transaction status. Never trusts query parameters to mark a payment as paid.
    Performs remote Lipila status polling OUTSIDE any database transaction or row lock,
    then re-locks and re-verifies state before atomic settlement.
    """
    kind, record = _lookup_transaction(reference_id)
    if not record:
        abort(404)
    _verify_record_access(kind, record)

    client = LipilaClient()
    should_poll = record.status == "pending" and not client.simulator_enabled and bool(client.api_key)
    expected_amount = record.amount if kind == "subscription" else record.amount_paid
    expected_currency = (record.currency or "ZMW").upper()

    if should_poll:
        # Release read transaction before outbound HTTP request
        db.session.rollback()
        status_info = None
        try:
            status_info = client.check_transaction_status(reference_id)
        except LipilaError:
            status_info = None

        if status_info is not None:
            remote_status = status_info.get("status", "pending")
            remote_amount = status_info.get("amount")
            remote_currency = (status_info.get("currency") or "").strip().upper()

            if remote_status in ("completed", "failed"):
                if db.engine.dialect.name == "sqlite":
                    db.session.execute(db.text("BEGIN IMMEDIATE"))
                try:
                    kind, record = _lookup_transaction(reference_id)
                    if not record:
                        db.session.rollback()
                        abort(404)
                    _verify_record_access(kind, record)
                    expected_amount = record.amount if kind == "subscription" else record.amount_paid
                    expected_currency = (record.currency or "ZMW").upper()

                    if remote_status == "completed":
                        currency_ok = (not remote_currency) or (remote_currency == expected_currency)
                        if currency_ok and _amounts_match_decimal(remote_amount, expected_amount):
                            if kind == "subscription":
                                record = _settle_subscription(record, "completed", status_info.get("transaction_id"))
                            else:
                                record = _settle_fee_payment(record, "completed", status_info.get("transaction_id"))
                        else:
                            db.session.rollback()
                    elif remote_status == "failed":
                        if kind == "subscription":
                            record = _settle_subscription(record, "failed", status_info.get("transaction_id"))
                        else:
                            record = _settle_fee_payment(record, "failed", status_info.get("transaction_id"))
                except Exception:
                    db.session.rollback()
                    raise

        kind, record = _lookup_transaction(reference_id)
        if not record:
            abort(404)
        _verify_record_access(kind, record)

    return render_template(
        "billing/status.html",
        kind=kind,
        record=record,
        reference_id=reference_id,
        simulator_mode=client.simulator_enabled,
    )


@billing.route("/reconcile/<reference_id>", methods=["POST"])
@login_required
def reconcile_status(reference_id):
    """Explicit server-to-server status reconciliation with Lipila (no DB lock held across HTTP)."""
    kind, record = _lookup_transaction(reference_id)
    if not record:
        abort(404)
    _verify_record_access(kind, record)

    if record.status in ("completed", "active"):
        flash("Payment is already confirmed.", "success")
        return redirect(url_for("billing.payment_status", reference_id=reference_id))

    client = LipilaClient()
    if client.simulator_enabled and not client.api_key:
        flash("In Sandbox Simulator mode, use the Sandbox Simulator screen to complete or fail the test payment.", "info")
        return redirect(url_for("billing.sandbox_checkout", reference_id=reference_id))

    # End read transaction before outbound HTTP request
    db.session.rollback()

    try:
        status_info = client.check_transaction_status(reference_id)
    except LipilaError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("billing.payment_status", reference_id=reference_id))

    remote_status = status_info.get("status", "pending")
    remote_amount = status_info.get("amount")
    remote_currency = (status_info.get("currency") or "").strip().upper()

    if remote_status not in ("completed", "failed"):
        flash("Payment is still pending confirmation. Please complete the prompt on your phone.", "warning")
        return redirect(url_for("billing.payment_status", reference_id=reference_id))

    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))
    try:
        kind, record = _lookup_transaction(reference_id)
        if not record:
            db.session.rollback()
            abort(404)
        _verify_record_access(kind, record)

        if record.status in ("completed", "active"):
            db.session.rollback()
            flash("Payment is already confirmed.", "success")
            return redirect(url_for("billing.payment_status", reference_id=reference_id))

        expected_amount = record.amount if kind == "subscription" else record.amount_paid
        expected_currency = (record.currency or "ZMW").upper()

        if remote_status == "completed":
            if remote_currency and remote_currency != expected_currency:
                db.session.rollback()
                flash("Payment currency mismatch detected during reconciliation.", "danger")
                return redirect(url_for("billing.payment_status", reference_id=reference_id))
            if not _amounts_match_decimal(remote_amount, expected_amount):
                db.session.rollback()
                flash("Payment amount missing or mismatched during reconciliation.", "danger")
                return redirect(url_for("billing.payment_status", reference_id=reference_id))

            prev_status = record.status
            if kind == "subscription":
                record = _settle_subscription(record, "completed", status_info.get("transaction_id"))
            else:
                record = _settle_fee_payment(record, "completed", status_info.get("transaction_id"))

            if prev_status == "failed" or record.status == "failed":
                flash("Transaction was previously marked failed and requires manual review.", "danger")
            elif kind == "subscription":
                flash("Subscription payment verified and activated!", "success")
            else:
                flash(f"Fee payment verified! Receipt {record.reference} generated.", "success")
        elif remote_status == "failed":
            if kind == "subscription":
                _settle_subscription(record, "failed", status_info.get("transaction_id"))
            else:
                _settle_fee_payment(record, "failed", status_info.get("transaction_id"))
            flash("Payment was declined or failed.", "danger")
    except Exception:
        db.session.rollback()
        raise

    return redirect(url_for("billing.payment_status", reference_id=reference_id))


@billing.route("/sandbox/<reference_id>", methods=["GET", "POST"])
@login_required
def sandbox_checkout(reference_id):
    """
    Development/Testing Sandbox Simulator.
    Strictly disabled in production environments and restricted to pending transactions.
    """
    client = LipilaClient()
    if current_app.config.get("IS_PRODUCTION") or not client.simulator_enabled:
        abort(403)

    kind, record = _lookup_transaction(reference_id)
    if not record:
        abort(404)
    _verify_record_access(kind, record)

    if request.method == "POST":
        action = (request.form.get("action") or "").strip().lower()
        if action not in ("approve", "decline"):
            flash("Invalid sandbox action.", "danger")
            return redirect(url_for("billing.payment_status", reference_id=reference_id))

        db.session.rollback()
        if db.engine.dialect.name == "sqlite":
            db.session.execute(db.text("BEGIN IMMEDIATE"))
        try:
            ModelCls = Subscription if kind == "subscription" else Payment
            locked = (
                db.session.query(ModelCls)
                .filter_by(lipila_reference_id=reference_id)
                .with_for_update()
                .populate_existing()
                .first()
            )
            if not locked:
                db.session.rollback()
                abort(404)
            _verify_record_access(kind, locked)
            if locked.status != "pending":
                db.session.rollback()
                flash(f"Sandbox action is only allowed for pending transactions (current status: {locked.status}).", "warning")
                return redirect(url_for("billing.payment_status", reference_id=reference_id))

            sim_tx_id = locked.lipila_transaction_id or f"SIM-{reference_id}"
            if action == "approve":
                if kind == "subscription":
                    _settle_subscription(locked, "completed", sim_tx_id, is_simulated=True)
                    flash("TEST MODE: Simulated subscription payment approved.", "success")
                else:
                    locked = _settle_fee_payment(locked, "completed", sim_tx_id, is_simulated=True)
                    flash(f"TEST MODE: Simulated fee payment approved (Test Receipt: {locked.reference}).", "success")
            elif action == "decline":
                if kind == "subscription":
                    _settle_subscription(locked, "failed", sim_tx_id, is_simulated=True)
                else:
                    _settle_fee_payment(locked, "failed", sim_tx_id, is_simulated=True)
                flash("TEST MODE: Simulated payment declined.", "warning")
        except Exception:
            db.session.rollback()
            raise

        return redirect(url_for("billing.payment_status", reference_id=reference_id))

    return render_template(
        "billing/sandbox_simulator.html",
        kind=kind,
        record=record,
        reference_id=reference_id,
    )


# ── Checkout Success / Expired / Cancel ───────────────────────────
@billing.route("/success")
@login_required
def success():
    reference_id = request.args.get("reference_id") or request.args.get("referenceId")
    if reference_id:
        return redirect(url_for("billing.payment_status", reference_id=reference_id))
    return render_template("billing/success.html")


@billing.route("/expired")
def expired():
    school = getattr(g, "school", None)
    return render_template("billing/expired.html", school=school)


@billing.route("/cancel", methods=["POST"])
@login_required
@admin_required
def cancel():
    school = _get_current_school_or_403()
    if school.plan == "free":
        flash("You are currently on the Free plan.", "info")
        return redirect(url_for("billing.plans"))

    school.plan = "free"
    school.lipila_subscription_ref = None
    school.stripe_subscription_id = None
    db.session.commit()
    flash("Your subscription has been cancelled and reverted to the Free tier.", "info")
    return redirect(url_for("billing.plans"))


# ══════════════════════════════════════════════════════════════════
#  LIPILA WEBHOOK ENDPOINT
# ══════════════════════════════════════════════════════════════════

@billing.route("/webhook/lipila", methods=["POST"])
@billing.route("/webhook", methods=["POST"])
@csrf.exempt
def webhook_lipila():
    """
    Asynchronous Lipila payment callback handler.
    Verifies authenticity, locks the target row inside a DB transaction, validates
    strict 2-decimal ZMW amount & currency, guards state transitions, and atomically
    settles pending subscriptions or school fee payments.
    """
    client = LipilaClient()
    if not client.verify_webhook_request(request.data, request.headers):
        logger.warning("Rejected unverified Lipila webhook call.")
        return jsonify({"error": "Invalid webhook signature or credentials"}), 401

    payload = request.get_json(silent=True) or {}
    reference_id = (
        payload.get("referenceId")
        or payload.get("reference_id")
        or payload.get("collectionRequest", {}).get("referenceId")
        or ""
    ).strip()

    if not reference_id:
        return jsonify({"error": "Missing referenceId"}), 400

    raw_status = str(
        payload.get("status")
        or payload.get("transactionStatus")
        or "pending"
    )
    norm_status = client._normalize_status(raw_status)

    db.session.rollback()
    if db.engine.dialect.name == "sqlite":
        db.session.execute(db.text("BEGIN IMMEDIATE"))

    try:
        sub = (
            db.session.query(Subscription)
            .filter_by(lipila_reference_id=reference_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if sub:
            kind, record = "subscription", sub
        else:
            pay = (
                db.session.query(Payment)
                .filter_by(lipila_reference_id=reference_id)
                .with_for_update()
                .populate_existing()
                .first()
            )
            kind, record = ("fee", pay) if pay else (None, None)

        if not record:
            db.session.rollback()
            logger.warning("Lipila webhook received for unknown referenceId=%s", reference_id)
            return jsonify({"error": "Transaction reference not found"}), 404

        # Idempotency check on locked row: completed/active records are immutable
        if record.status in ("completed", "active"):
            if norm_status == "failed":
                logger.warning(
                    "Ignored late failed webhook for already-completed %s ref=%s",
                    kind,
                    reference_id,
                )
            db.session.rollback()
            return jsonify({"status": "already_processed", "referenceId": reference_id}), 200

        tx_id = payload.get("transactionId") or payload.get("id") or record.lipila_transaction_id
        expected_amount = record.amount if kind == "subscription" else record.amount_paid
        expected_currency = (record.currency or "ZMW").upper()

        webhook_amount = payload.get("amount")
        webhook_currency = (payload.get("currency") or expected_currency).upper()

        if webhook_currency != expected_currency:
            db.session.rollback()
            logger.error("Lipila webhook currency mismatch ref=%s got=%s expected=%s", reference_id, webhook_currency, expected_currency)
            return jsonify({"error": "Currency mismatch"}), 400

        if norm_status == "completed":
            if webhook_amount is None or isinstance(webhook_amount, bool) or str(webhook_amount).strip() == "":
                db.session.rollback()
                logger.error(
                    "Lipila webhook missing amount for completed settlement ref=%s",
                    reference_id,
                )
                return jsonify({"error": "Missing payment amount"}), 400
            if not _amounts_match_decimal(webhook_amount, expected_amount):
                db.session.rollback()
                logger.error(
                    "Lipila webhook amount mismatch ref=%s got=%s expected=%s",
                    reference_id,
                    webhook_amount,
                    expected_amount,
                )
                return jsonify({"error": "Amount mismatch"}), 400
        elif webhook_amount is not None and str(webhook_amount).strip() != "":
            if not _amounts_match_decimal(webhook_amount, expected_amount):
                db.session.rollback()
                logger.error(
                    "Lipila webhook amount mismatch ref=%s got=%s expected=%s",
                    reference_id,
                    webhook_amount,
                    expected_amount,
                )
                return jsonify({"error": "Amount mismatch"}), 400

        # Guard unexpected failed -> completed transitions (logged & audited, never overwritten)
        if record.status == "failed":
            if norm_status == "completed":
                if kind == "subscription":
                    _settle_subscription(record, "completed", tx_id, is_simulated=record.is_sandbox_simulated)
                else:
                    _settle_fee_payment(record, "completed", tx_id, is_simulated=record.is_sandbox_simulated)
                return jsonify({
                    "error": "Transaction was previously marked failed and cannot be settled automatically.",
                    "status": "transition_blocked",
                    "referenceId": reference_id,
                }), 409
            db.session.rollback()
            return jsonify({"status": "already_failed", "referenceId": reference_id, "settledStatus": "failed"}), 200

        if norm_status == "completed":
            if kind == "subscription":
                record = _settle_subscription(record, "completed", tx_id, is_simulated=record.is_sandbox_simulated)
            else:
                record = _settle_fee_payment(record, "completed", tx_id, is_simulated=record.is_sandbox_simulated)
        elif norm_status == "failed":
            if kind == "subscription":
                record = _settle_subscription(record, "failed", tx_id, is_simulated=record.is_sandbox_simulated)
            else:
                record = _settle_fee_payment(record, "failed", tx_id, is_simulated=record.is_sandbox_simulated)
        else:
            db.session.rollback()
            return jsonify({"status": "ok", "referenceId": reference_id, "settledStatus": record.status}), 200

        return jsonify({"status": "ok", "referenceId": reference_id, "settledStatus": record.status}), 200
    except Exception:
        db.session.rollback()
        raise
