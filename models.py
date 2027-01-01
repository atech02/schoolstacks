"""
models.py — Multi-tenant SaaS schema
Every resource table carries school_id so one database serves many schools.
"""
from datetime import datetime, timezone, date, timedelta
from decimal import Decimal
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from extensions import db
from sqlalchemy.orm import synonym


def utc_now():
    """Return timezone-naive UTC datetime for SQLite compatibility without Python 3.12 deprecation warnings."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_utc_aware(dt: datetime | None) -> datetime | None:
    """Normalize a naive (assumed UTC) or aware datetime to timezone-aware UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ══════════════════════════════════════════════════════════════════
#  SAAS LAYER
# ══════════════════════════════════════════════════════════════════

class School(db.Model):
    """One row = one paying/trialling customer (a school)."""
    __tablename__ = "schools"

    id        = db.Column(db.Integer, primary_key=True)
    name      = db.Column(db.String(150), nullable=False)
    subdomain = db.Column(db.String(50), unique=True, nullable=False, index=True)
    email     = db.Column(db.String(150), nullable=False)
    phone     = db.Column(db.String(30))
    address   = db.Column(db.Text)
    logo_url  = db.Column(db.String(300))

    # Billing (Lipila + preserved historical Stripe columns)
    plan                    = db.Column(db.String(20), default="free")     # free/starter/growth/enterprise
    stripe_customer_id      = db.Column(db.String(100))                    # legacy preserved
    stripe_subscription_id  = db.Column(db.String(100))                    # legacy preserved
    lipila_customer_ref     = db.Column(db.String(100), index=True)
    lipila_subscription_ref = db.Column(db.String(100), index=True)
    billing_cycle           = db.Column(db.String(10), default="monthly")  # monthly/yearly
    trial_ends_at           = db.Column(db.DateTime, default=lambda: utc_now() + timedelta(days=14))
    subscription_ends_at    = db.Column(db.DateTime)

    # Status & Activity Tracking
    currency          = db.Column(db.String(10), default="ZMW")
    grading_scale     = db.Column(db.String(20), default="ECZ_CBC", server_default="ECZ_CBC")  # ECZ_CBC / ECZ_GCE
    boarding_enabled  = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    is_active         = db.Column(db.Boolean, default=True)
    is_email_verified = db.Column(db.Boolean, default=False)
    created_at        = db.Column(db.DateTime, default=utc_now)
    last_activity_at  = db.Column(db.DateTime, index=True)
    suspended_at      = db.Column(db.DateTime)
    suspension_reason = db.Column(db.Text)

    def get_url(self, protocol="https", base_domain="yoursaas.com"):
        if (
            base_domain in ("localhost", "127.0.0.1")
            or base_domain.endswith(".web.app")
            or base_domain.endswith(".firebaseapp.com")
            or base_domain.endswith(".vercel.app")
        ):
            return f"{protocol}://{base_domain}/s/{self.subdomain}"
        return f"{protocol}://{self.subdomain}.{base_domain}"

    def is_on_trial(self):
        trial_end = _to_utc_aware(self.trial_ends_at)
        if not trial_end:
            return False
        return datetime.now(timezone.utc) < trial_end

    def subscription_active(self):
        now_utc = datetime.now(timezone.utc)
        plan = (self.plan or "").strip().lower()
        if plan == "free":
            # 14-day Free Trial only — no permanent free access after expiry
            trial_end = _to_utc_aware(self.trial_ends_at)
            return bool(trial_end and now_utc < trial_end)
        if plan in ("starter", "growth", "enterprise"):
            # Zero-day grace period on paid subscriptions
            sub_end = _to_utc_aware(self.subscription_ends_at)
            if sub_end is not None:
                return now_utc < sub_end
            # Allow active trial only if upgraded before a paid period end is set
            return self.is_on_trial()
        # Unknown or missing plan never silently grants access
        return False


class Subscription(db.Model):
    """Subscription & SaaS billing history for a school (Lipila + legacy Stripe)."""
    __tablename__ = "subscriptions"

    id                     = db.Column(db.Integer, primary_key=True)
    school_id              = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    stripe_subscription_id = db.Column(db.String(100))  # legacy preserved
    stripe_invoice_id      = db.Column(db.String(100))  # legacy preserved
    lipila_reference_id    = db.Column(db.String(100), unique=True, index=True)
    lipila_transaction_id  = db.Column(db.String(100), index=True)
    payment_method         = db.Column(db.String(30), default="mobile_money")  # mobile_money / card
    account_number         = db.Column(db.String(50))
    plan                   = db.Column(db.String(20))
    billing_cycle          = db.Column(db.String(10))
    amount                 = db.Column(db.Float)
    currency               = db.Column(db.String(10), default="ZMW")
    status                 = db.Column(db.String(30), default="pending", index=True)  # pending/active/completed/failed/canceled/past_due
    is_sandbox_simulated   = db.Column(db.Boolean, default=False)
    period_start           = db.Column(db.DateTime)
    period_end             = db.Column(db.DateTime)
    reconciled_at          = db.Column(db.DateTime)
    created_at             = db.Column(db.DateTime, default=utc_now)
    updated_at             = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    school = db.relationship("School", backref="subscriptions")


SUBSCRIPTION_WARNING_TYPES = ("paid_7d", "trial_3d")
SUBSCRIPTION_WARNING_CHANNELS = ("in_app", "email")
SUBSCRIPTION_WARNING_STATUSES = (
    "pending",
    "sending",
    "sent",
    "failed",
    "uncertain",
    "skipped_unconfigured",
    "skipped_no_recipient",
)


class SubscriptionExpiryWarning(db.Model):
    """One pre-expiry warning event per school, full-precision expiry period, and warning type (Stage 8B WP2)."""
    __tablename__ = "subscription_expiry_warnings"

    id              = db.Column(db.Integer, primary_key=True)
    school_id       = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    period_end_key  = db.Column(db.String(32), nullable=False)  # YYYY-MM-DDTHH:MM:SS.ffffffZ
    warning_type    = db.Column(db.String(20), nullable=False)  # paid_7d | trial_3d
    plan_at_warning = db.Column(db.String(20), nullable=False)
    created_at      = db.Column(db.DateTime, default=utc_now, nullable=False)
    updated_at      = db.Column(db.DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    school = db.relationship("School")

    __table_args__ = (
        db.UniqueConstraint("school_id", "period_end_key", "warning_type", name="uq_sub_warn_school_period_type"),
        db.UniqueConstraint("id", "school_id", name="uq_sub_warn_id_school"),
        db.CheckConstraint("warning_type IN ('paid_7d', 'trial_3d')", name="ck_sub_warn_valid_type"),
    )


class SubscriptionExpiryWarningEmailDispatch(db.Model):
    """One deduplicated SMTP dispatch per warning and normalized admin email address (Stage 8B WP2)."""
    __tablename__ = "subscription_expiry_warning_email_dispatches"

    id               = db.Column(db.Integer, primary_key=True)
    warning_id       = db.Column(db.Integer, nullable=False, index=True)
    school_id        = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    normalized_email = db.Column(db.String(150), nullable=False)
    delivery_status  = db.Column(db.String(30), nullable=False, default="pending")
    attempt_count    = db.Column(db.Integer, nullable=False, default=0)
    claimed_at       = db.Column(db.DateTime, nullable=True)
    sent_at          = db.Column(db.DateTime, nullable=True)
    last_error       = db.Column(db.Text, nullable=True)
    created_at       = db.Column(db.DateTime, default=utc_now, nullable=False)
    updated_at       = db.Column(db.DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    school = db.relationship("School")
    warning = db.relationship(
        "SubscriptionExpiryWarning",
        foreign_keys=[warning_id, school_id],
        primaryjoin=(
            "and_(SubscriptionExpiryWarningEmailDispatch.warning_id == SubscriptionExpiryWarning.id, "
            "SubscriptionExpiryWarningEmailDispatch.school_id == SubscriptionExpiryWarning.school_id)"
        ),
        backref=db.backref("email_dispatches", lazy="dynamic", overlaps="school"),
        overlaps="school",
    )

    __table_args__ = (
        db.ForeignKeyConstraint(
            ["warning_id", "school_id"],
            ["subscription_expiry_warnings.id", "subscription_expiry_warnings.school_id"],
            name="fk_sub_warn_dispatch_warn_school",
        ),
        db.UniqueConstraint("warning_id", "normalized_email", name="uq_sub_warn_dispatch_warn_email"),
        db.UniqueConstraint("id", "warning_id", "school_id", name="uq_sub_warn_dispatch_id_warn_school"),
        db.Index("ix_sub_warn_dispatch_status_claimed", "delivery_status", "claimed_at"),
        db.CheckConstraint("attempt_count >= 0", name="ck_sub_warn_dispatch_attempts_nonneg"),
        db.CheckConstraint(
            "delivery_status IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'skipped_unconfigured', 'skipped_no_recipient')",
            name="ck_sub_warn_dispatch_valid_status",
        ),
    )


class SubscriptionExpiryWarningDelivery(db.Model):
    """Independent per-administrator, per-channel delivery history record (Stage 8B WP2)."""
    __tablename__ = "subscription_expiry_warning_deliveries"

    id                 = db.Column(db.Integer, primary_key=True)
    warning_id         = db.Column(db.Integer, nullable=False, index=True)
    school_id          = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    user_id            = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    recipient_username = db.Column(db.String(80), nullable=True)  # Snapshot preserved if User is later deleted
    channel            = db.Column(db.String(16), nullable=False)  # in_app | email
    email_dispatch_id  = db.Column(db.Integer, nullable=True, index=True)
    recipient_email    = db.Column(db.String(150), nullable=True)  # Normalized snapshot
    delivery_status    = db.Column(db.String(30), nullable=False, default="pending")
    attempt_count      = db.Column(db.Integer, nullable=False, default=0)
    claimed_at         = db.Column(db.DateTime, nullable=True)
    sent_at            = db.Column(db.DateTime, nullable=True)
    last_error         = db.Column(db.Text, nullable=True)
    created_at         = db.Column(db.DateTime, default=utc_now, nullable=False)
    updated_at         = db.Column(db.DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    school = db.relationship("School")
    user = db.relationship("User", passive_deletes=True)
    warning = db.relationship(
        "SubscriptionExpiryWarning",
        foreign_keys=[warning_id, school_id],
        primaryjoin=(
            "and_(SubscriptionExpiryWarningDelivery.warning_id == SubscriptionExpiryWarning.id, "
            "SubscriptionExpiryWarningDelivery.school_id == SubscriptionExpiryWarning.school_id)"
        ),
        backref=db.backref("deliveries", lazy="dynamic", overlaps="school"),
        overlaps="school",
    )
    email_dispatch = db.relationship(
        "SubscriptionExpiryWarningEmailDispatch",
        foreign_keys=[email_dispatch_id, warning_id, school_id],
        primaryjoin=(
            "and_(SubscriptionExpiryWarningDelivery.email_dispatch_id == SubscriptionExpiryWarningEmailDispatch.id, "
            "SubscriptionExpiryWarningDelivery.warning_id == SubscriptionExpiryWarningEmailDispatch.warning_id, "
            "SubscriptionExpiryWarningDelivery.school_id == SubscriptionExpiryWarningEmailDispatch.school_id)"
        ),
        backref=db.backref("deliveries", lazy="dynamic", overlaps="deliveries,school,warning"),
        overlaps="deliveries,school,warning",
    )

    __table_args__ = (
        db.ForeignKeyConstraint(
            ["warning_id", "school_id"],
            ["subscription_expiry_warnings.id", "subscription_expiry_warnings.school_id"],
            name="fk_sub_warn_delivery_warn_school",
        ),
        db.ForeignKeyConstraint(
            ["email_dispatch_id", "warning_id", "school_id"],
            [
                "subscription_expiry_warning_email_dispatches.id",
                "subscription_expiry_warning_email_dispatches.warning_id",
                "subscription_expiry_warning_email_dispatches.school_id",
            ],
            name="fk_sub_warn_delivery_dispatch_warn_school",
        ),
        db.UniqueConstraint("warning_id", "user_id", "channel", name="uq_sub_warn_delivery_warn_user_chan"),
        db.Index("ix_sub_warn_delivery_school_chan_status", "school_id", "channel", "delivery_status"),
        db.CheckConstraint("channel IN ('in_app', 'email')", name="ck_sub_warn_delivery_valid_channel"),
        db.CheckConstraint("attempt_count >= 0", name="ck_sub_warn_delivery_attempts_nonneg"),
        db.CheckConstraint(
            "delivery_status IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'skipped_unconfigured', 'skipped_no_recipient')",
            name="ck_sub_warn_delivery_valid_status",
        ),
        db.CheckConstraint(
            "(channel = 'in_app' AND email_dispatch_id IS NULL AND delivery_status IN ('pending', 'sent', 'failed')) "
            "OR (channel = 'email' AND (email_dispatch_id IS NOT NULL OR delivery_status IN ('skipped_no_recipient', 'skipped_unconfigured')))",
            name="ck_sub_warn_delivery_channel_dispatch_combo",
        ),
    )


# ══════════════════════════════════════════════════════════════════
#  AUTH
# ══════════════════════════════════════════════════════════════════

class User(db.Model, UserMixin):
    __tablename__ = "users"

    id            = db.Column(db.Integer, primary_key=True)
    school_id     = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=True, index=True)  # NULL = superadmin
    username      = db.Column(db.String(50), nullable=False)
    email         = db.Column(db.String(150))
    password_hash = db.Column(db.String(255), nullable=False)
    role          = db.Column(db.String(20), nullable=False)  # superadmin/admin/teacher/student/parent
    student_id    = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=True)
    is_verified   = db.Column(db.Boolean, default=False)
    created_at    = db.Column(db.DateTime, default=utc_now)
    last_login_at = db.Column(db.DateTime, index=True)
    must_change_password = db.Column(db.Boolean, default=False)

    # Unified personal profile & avatar fields (optional / nullable for backward compatibility)
    first_name     = db.Column(db.String(50), nullable=True)
    middle_name    = db.Column(db.String(50), nullable=True)
    last_name      = db.Column(db.String(50), nullable=True)
    phone          = db.Column(db.String(30), nullable=True)
    dob            = db.Column(db.Date, nullable=True)
    gender         = db.Column(db.String(20), nullable=True)
    street_address = db.Column(db.String(255), nullable=True)
    city           = db.Column(db.String(100), nullable=True)
    country        = db.Column(db.String(100), nullable=True)
    date_of_entry  = db.Column(db.Date, nullable=True)
    avatar_path    = db.Column(db.String(300), nullable=True)

    __table_args__ = (
        db.UniqueConstraint("school_id", "username", name="uq_school_username"),
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def is_superadmin(self):
        return self.role == "superadmin"

    school = db.relationship("School", backref="users", foreign_keys=[school_id])


# ══════════════════════════════════════════════════════════════════
#  SCHOOL DATA  (all carry school_id)
# ══════════════════════════════════════════════════════════════════

class SchoolClass(db.Model):
    __tablename__ = "classes"

    id               = db.Column(db.Integer, primary_key=True)
    school_id        = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    name             = db.Column(db.String(50), nullable=False)
    capacity         = db.Column(db.Integer)
    class_teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id"))
    grade_level      = db.Column(db.String(50))
    academic_year    = db.Column(db.String(50))
    grading_scale    = db.Column(db.String(20), nullable=True)  # Optional override: ECZ_CBC / ECZ_GCE
    is_active        = db.Column(db.Boolean, default=True)

    class_teacher = db.relationship("Teacher", foreign_keys=[class_teacher_id])
    students = db.relationship("Student", backref="school_class", cascade="all, delete", lazy=True)
    school   = db.relationship("School", backref="classes")


class Student(db.Model):
    __tablename__ = "students"

    id             = db.Column(db.Integer, primary_key=True)
    school_id      = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    user_id        = db.Column(db.Integer, db.ForeignKey("users.id"))
    admission_no   = db.Column(db.String(50), nullable=False)
    first_name     = db.Column(db.String(50), nullable=False)
    middle_name    = db.Column(db.String(50), nullable=True)
    last_name      = db.Column(db.String(50), nullable=False)
    dob            = db.Column(db.Date)
    gender         = db.Column(db.String(10))
    phone          = db.Column(db.String(30))
    address        = db.Column(db.Text)
    street_address = db.Column(db.String(255), nullable=True)
    city           = db.Column(db.String(100), nullable=True)
    country        = db.Column(db.String(100), nullable=True)
    date_of_entry  = db.Column(db.Date, nullable=True)
    avatar_path    = db.Column(db.String(300), nullable=True)
    status         = db.Column(db.String(30), default="active")  # active, transferred, graduated, archived
    parent_id      = db.Column(db.Integer, db.ForeignKey("parents.id"))
    class_id       = db.Column(db.Integer, db.ForeignKey("classes.id"))
    created_at     = db.Column(db.DateTime, default=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "admission_no", name="uq_school_admission"),
    )

    attendance_records = db.relationship("Attendance", backref="student", lazy=True)
    results            = db.relationship("Result",     backref="student", lazy=True)
    school             = db.relationship("School",     backref="students")

    @property
    def full_name(self):
        parts = [self.first_name, self.middle_name, self.last_name]
        return " ".join(p.strip() for p in parts if p and p.strip())


class Teacher(db.Model):
    __tablename__ = "teachers"

    id                     = db.Column(db.Integer, primary_key=True)
    school_id              = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    user_id                = db.Column(db.Integer, db.ForeignKey("users.id"))
    staff_no               = db.Column(db.String(20), nullable=False)
    first_name             = db.Column(db.String(50), nullable=False)
    middle_name            = db.Column(db.String(50), nullable=True)
    last_name              = db.Column(db.String(50), nullable=False)
    dob                    = db.Column(db.Date, nullable=True)
    gender                 = db.Column(db.String(20), nullable=True)
    email                  = db.Column(db.String(150))
    subject_specialization = db.Column(db.String(100))
    phone                  = db.Column(db.String(20))
    street_address         = db.Column(db.String(255), nullable=True)
    city                   = db.Column(db.String(100), nullable=True)
    country                = db.Column(db.String(100), nullable=True)
    hire_date              = db.Column(db.Date)
    date_of_entry          = db.Column(db.Date, nullable=True)
    avatar_path            = db.Column(db.String(300), nullable=True)
    is_active              = db.Column(db.Boolean, default=True)

    school = db.relationship("School", backref="teachers")

    @property
    def full_name(self):
        parts = [self.first_name, self.middle_name, self.last_name]
        return " ".join(p.strip() for p in parts if p and p.strip())


class TeacherAssignment(db.Model):
    __tablename__ = "teacher_assignments"

    id         = db.Column(db.Integer, primary_key=True)
    school_id  = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id"), nullable=False)
    class_id   = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=False)
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id"), nullable=False)

    teacher      = db.relationship("Teacher")
    school_class = db.relationship("SchoolClass")
    subject      = db.relationship("Subject")


class Parent(db.Model):
    __tablename__ = "parents"

    id             = db.Column(db.Integer, primary_key=True)
    school_id      = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    user_id        = db.Column(db.Integer, db.ForeignKey("users.id"))
    first_name     = db.Column(db.String(50), nullable=False)
    middle_name    = db.Column(db.String(50), nullable=True)
    last_name      = db.Column(db.String(50), nullable=False)
    dob            = db.Column(db.Date, nullable=True)
    gender         = db.Column(db.String(20), nullable=True)
    phone          = db.Column(db.String(20))
    email          = db.Column(db.String(100))
    address        = db.Column(db.Text)
    street_address = db.Column(db.String(255), nullable=True)
    city           = db.Column(db.String(100), nullable=True)
    country        = db.Column(db.String(100), nullable=True)
    date_of_entry  = db.Column(db.Date, nullable=True)
    avatar_path    = db.Column(db.String(300), nullable=True)

    school = db.relationship("School", backref="parents")
    user   = db.relationship("User")

    @property
    def full_name(self):
        parts = [self.first_name, self.middle_name, self.last_name]
        return " ".join(p.strip() for p in parts if p and p.strip())


class ParentStudent(db.Model):
    __tablename__ = "parent_students"

    id                = db.Column(db.Integer, primary_key=True)
    school_id         = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    parent_id         = db.Column(db.Integer, db.ForeignKey("parents.id"))
    student_id        = db.Column(db.Integer, db.ForeignKey("students.id"))
    relationship_type = db.Column(db.String(50), nullable=True)

    parent  = db.relationship("Parent")
    student = db.relationship("Student")


class Subject(db.Model):
    __tablename__ = "subjects"

    id          = db.Column(db.Integer, primary_key=True)
    school_id   = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    name        = db.Column(db.String(100), nullable=False)
    code        = db.Column(db.String(20))
    description = db.Column(db.Text)
    is_active   = db.Column(db.Boolean, default=True)

    school = db.relationship("School", backref="subjects")


class Grade(db.Model):
    __tablename__ = "grades"

    id        = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=True)
    grade     = db.Column(db.String(5), nullable=False)
    min_score = db.Column(db.Float, nullable=False)
    max_score = db.Column(db.Float, nullable=False)


class Attendance(db.Model):
    __tablename__ = "attendance"

    id             = db.Column(db.Integer, primary_key=True)
    school_id      = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    student_id     = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=False)
    class_id       = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=False)
    date           = db.Column(db.Date, nullable=False)
    status         = db.Column(db.String(20), nullable=False)
    remarks        = db.Column(db.String(255), nullable=True)
    recorded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at     = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "student_id", "date", name="uq_school_attendance"),
    )

    recorded_by = db.relationship("User", foreign_keys=[recorded_by_id])


class FeeStructure(db.Model):
    __tablename__ = "fee_structures"

    id          = db.Column(db.Integer, primary_key=True)
    school_id   = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    class_id    = db.Column(db.Integer, db.ForeignKey("classes.id"))
    term_id     = db.Column(db.Integer, db.ForeignKey("terms.id"))
    amount      = db.Column(db.Float, nullable=False)
    name        = db.Column(db.String(100), nullable=True)
    category    = db.Column(db.String(50), nullable=True, default="Tuition")
    description = db.Column(db.Text, nullable=True)
    due_date    = db.Column(db.Date, nullable=True)
    is_active   = db.Column(db.Boolean, default=True, server_default=db.true())

    __table_args__ = (
        db.Index("ix_fee_structures_school_class_term", "school_id", "class_id", "term_id"),
    )

    school_class = db.relationship("SchoolClass")
    term         = db.relationship("Term")


class Payment(db.Model):
    __tablename__ = "payments"

    id                    = db.Column(db.Integer, primary_key=True)
    school_id             = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    student_id            = db.Column(db.Integer, db.ForeignKey("students.id"), index=True)
    term_id               = db.Column(db.Integer, db.ForeignKey("terms.id"), index=True)
    amount_paid           = db.Column(db.Float, nullable=False)
    currency              = db.Column(db.String(10), default="ZMW")
    payment_date          = db.Column(db.DateTime, default=utc_now)
    reference             = db.Column(db.String(100), index=True)
    bank_reference        = db.Column(db.String(100))
    lipila_reference_id   = db.Column(db.String(100), unique=True, index=True)
    lipila_transaction_id = db.Column(db.String(100), index=True)
    payment_method        = db.Column(db.String(30), default="manual")  # manual / mobile_money / card
    account_number        = db.Column(db.String(50))
    narration             = db.Column(db.String(255))
    status                = db.Column(db.String(30), default="completed", index=True)  # pending / completed / failed
    is_sandbox_simulated  = db.Column(db.Boolean, default=False)
    reconciled_at         = db.Column(db.DateTime)
    updated_at            = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "reference", name="uq_school_payment_ref"),
    )

    student = db.relationship("Student")
    term    = db.relationship("Term")
    school  = db.relationship("School")


class Material(db.Model):
    __tablename__ = "materials"

    id          = db.Column(db.Integer, primary_key=True)
    school_id   = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    title       = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    filename    = db.Column(db.String(255), nullable=False)
    class_id    = db.Column(db.Integer, db.ForeignKey("classes.id"))
    subject_id  = db.Column(db.Integer, db.ForeignKey("subjects.id"))
    teacher_id  = db.Column(db.Integer, db.ForeignKey("teachers.id"))
    term_id     = db.Column(db.Integer, db.ForeignKey("terms.id"), nullable=True)
    is_archived = db.Column(db.Boolean, default=False)
    file_size   = db.Column(db.Integer, nullable=True)
    upload_date = db.Column(db.DateTime, default=utc_now)

    school_class = db.relationship("SchoolClass")
    subject      = db.relationship("Subject")
    teacher      = db.relationship("Teacher")
    term         = db.relationship("Term")


class Announcement(db.Model):
    __tablename__ = "announcements"

    id          = db.Column(db.Integer, primary_key=True)
    school_id   = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    title       = db.Column(db.String(200), nullable=False)
    message     = db.Column(db.Text, nullable=False)
    class_id    = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=True)
    user_id     = db.Column(db.Integer, db.ForeignKey("users.id"))
    priority    = db.Column(db.String(20), default="Normal")
    expiry_date = db.Column(db.Date)
    created_at  = db.Column(db.DateTime, default=utc_now)

    school_class = db.relationship("SchoolClass")


class Assignment(db.Model):
    __tablename__ = "assignments"

    id                    = db.Column(db.Integer, primary_key=True)
    school_id             = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    title                 = db.Column(db.String(100), nullable=False)
    description           = db.Column(db.Text)
    teacher_id            = db.Column(db.Integer, db.ForeignKey("teachers.id"))
    subject_id            = db.Column(db.Integer, db.ForeignKey("subjects.id"))
    class_id              = db.Column(db.Integer, db.ForeignKey("classes.id"))
    assignment_date       = db.Column(db.Date)
    deadline              = db.Column(db.DateTime)
    attachment_path       = db.Column(db.String(300))
    attachment_name       = db.Column(db.String(255))
    attachment_type       = db.Column(db.String(100))
    allow_resubmission    = db.Column(db.Boolean, default=True)
    allow_late_submission = db.Column(db.Boolean, default=True)
    allow_zip             = db.Column(db.Boolean, default=False)
    max_marks             = db.Column(db.Float, default=100.0)
    max_file_size_mb      = db.Column(db.Integer, default=15)
    max_attachments       = db.Column(db.Integer, default=5)
    created_at            = db.Column(db.DateTime, default=utc_now)

    subject      = db.relationship("Subject")
    school_class = db.relationship("SchoolClass")
    teacher      = db.relationship("Teacher")


class CalendarEvent(db.Model):
    """
    Phase 0010: School-scoped academic calendar events, holidays, meetings,
    and important dates with configurable reminder intervals and audience targeting.
    """
    __tablename__ = "calendar_events"

    id                    = db.Column(db.Integer, primary_key=True)
    school_id             = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    title                 = db.Column(db.String(150), nullable=False)
    description           = db.Column(db.Text)
    category              = db.Column(db.String(40), nullable=False, default="event")  # event | holiday | academic | exam | meeting | sports | other
    start_datetime        = db.Column(db.DateTime, nullable=False, index=True)
    end_datetime          = db.Column(db.DateTime, nullable=False)
    all_day               = db.Column(db.Boolean, default=False)
    location              = db.Column(db.String(150))
    audience              = db.Column(db.String(30), nullable=False, default="all")  # all | teachers | students | parents | class
    class_id              = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=True, index=True)
    reminder_hours_before = db.Column(db.Integer, default=24)
    created_by_user_id    = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at            = db.Column(db.DateTime, default=utc_now)
    updated_at            = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    school_class = db.relationship("SchoolClass")
    created_by   = db.relationship("User", foreign_keys=[created_by_user_id])


class Submission(db.Model):
    __tablename__ = "submissions"

    id                = db.Column(db.Integer, primary_key=True)
    school_id         = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    assignment_id     = db.Column(db.Integer, db.ForeignKey("assignments.id"), index=True)
    student_id        = db.Column(db.Integer, db.ForeignKey("students.id"), index=True)
    file_path         = db.Column(db.String(300))
    file_name         = db.Column(db.String(255))
    file_type         = db.Column(db.String(50))
    file_size         = db.Column(db.Integer)
    comment           = db.Column(db.Text)
    status            = db.Column(db.String(30), default="submitted")  # submitted | graded | returned
    is_late           = db.Column(db.Boolean, default=False)
    version_number    = db.Column(db.Integer, default=1)
    is_latest         = db.Column(db.Boolean, default=True)
    allow_resubmit    = db.Column(db.Boolean, default=False)
    submitted_at      = db.Column(db.DateTime, default=utc_now)
    marks             = db.Column(db.Float)
    feedback          = db.Column(db.Text)
    graded_at         = db.Column(db.DateTime)
    graded_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    returned_at       = db.Column(db.DateTime)
    receipt_code      = db.Column(db.String(64))

    assignment  = db.relationship("Assignment")
    student     = db.relationship("Student")
    attachments = db.relationship(
        "SubmissionAttachment",
        backref="submission",
        lazy="select",
        cascade="all, delete-orphan",
        order_by="SubmissionAttachment.id.asc()",
    )


class SubmissionAttachment(db.Model):
    __tablename__ = "submission_attachments"

    id            = db.Column(db.Integer, primary_key=True)
    school_id     = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    submission_id = db.Column(db.Integer, db.ForeignKey("submissions.id"), nullable=False, index=True)
    file_path     = db.Column(db.String(300), nullable=False)
    file_name     = db.Column(db.String(255), nullable=False)
    file_type     = db.Column(db.String(50))
    content_type  = db.Column(db.String(120))
    file_size     = db.Column(db.Integer)
    uploaded_at   = db.Column(db.DateTime, default=utc_now)


class AcademicYear(db.Model):
    __tablename__ = "academic_years"

    id        = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    year      = db.Column(db.String(20), nullable=False)


class Term(db.Model):
    __tablename__ = "terms"

    id               = db.Column(db.Integer, primary_key=True)
    school_id        = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    name             = db.Column(db.String(50), nullable=False)
    start_date       = db.Column(db.Date, nullable=False)
    end_date         = db.Column(db.Date, nullable=False)
    is_active        = db.Column(db.Boolean, default=True)
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id"))

    academic_year = db.relationship("AcademicYear")


class Exam(db.Model):
    __tablename__ = "exams"

    id         = db.Column(db.Integer, primary_key=True)
    school_id  = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    name       = db.Column(db.String(100), nullable=False)
    term_id    = db.Column(db.Integer, db.ForeignKey("terms.id"))
    class_id   = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=True)
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id"), nullable=True)
    start_date = db.Column(db.Date)
    end_date   = db.Column(db.Date)
    date       = db.Column(db.Date)
    start_time = db.Column(db.String(10))
    end_time   = db.Column(db.String(10))
    venue      = db.Column(db.String(100))
    exam_type     = db.Column(db.String(50), default="Main")
    grading_scale = db.Column(db.String(20), nullable=True)  # Optional override: ECZ_CBC / ECZ_GCE
    status        = db.Column(db.String(30), default="scheduled")  # scheduled / completed / cancelled

    term         = db.relationship("Term")
    school_class = db.relationship("SchoolClass", foreign_keys=[class_id])
    subject      = db.relationship("Subject", foreign_keys=[subject_id])


class Result(db.Model):
    __tablename__ = "results"

    id         = db.Column(db.Integer, primary_key=True)
    school_id  = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id"))
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id"))
    exam_id    = db.Column(db.Integer, db.ForeignKey("exams.id"))
    marks      = db.Column(db.Float, nullable=False)
    status     = db.Column(db.String(20), default="draft", server_default="draft", index=True)  # draft / submitted / approved / published
    remarks    = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    subject = db.relationship("Subject")
    exam    = db.relationship("Exam")


class ReportCardRemark(db.Model):
    """Per-student, per-term administrative/teacher report card summary remarks."""
    __tablename__ = "report_card_remarks"

    id                   = db.Column(db.Integer, primary_key=True)
    school_id            = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    student_id           = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=False, index=True)
    term_id              = db.Column(db.Integer, db.ForeignKey("terms.id"), nullable=False, index=True)
    class_teacher_remark = db.Column(db.Text, nullable=True)
    headteacher_remark   = db.Column(db.Text, nullable=True)
    updated_by_user_id   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at           = db.Column(db.DateTime, default=utc_now)
    updated_at           = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "student_id", "term_id", name="uq_report_card_remarks_student_term"),
    )


REPORT_CARD_ASSET_ALLOWED_MIMES = ("image/png", "image/jpeg", "image/webp")


class SchoolReportCardAsset(db.Model):
    """One-row-per-school official report-card signatures and stamp configuration (Stage 8B WP3)."""
    __tablename__ = "school_report_card_assets"

    id                               = db.Column(db.Integer, primary_key=True)
    school_id                        = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)

    headteacher_signature_ref        = db.Column(db.String(500), nullable=True)
    headteacher_signature_mime       = db.Column(db.String(50), nullable=True)
    headteacher_signature_updated_at = db.Column(db.DateTime, nullable=True)
    headteacher_name                 = db.Column(db.String(120), nullable=True)
    headteacher_title                = db.Column(db.String(120), nullable=True)

    school_stamp_ref                 = db.Column(db.String(500), nullable=True)
    school_stamp_mime                = db.Column(db.String(50), nullable=True)
    school_stamp_updated_at          = db.Column(db.DateTime, nullable=True)

    class_teacher_signature_ref        = db.Column(db.String(500), nullable=True)
    class_teacher_signature_mime       = db.Column(db.String(50), nullable=True)
    class_teacher_signature_updated_at = db.Column(db.DateTime, nullable=True)
    class_teacher_name                 = db.Column(db.String(120), nullable=True)
    class_teacher_title                = db.Column(db.String(120), nullable=True)

    updated_by_user_id               = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at                       = db.Column(db.DateTime, default=utc_now, nullable=False)
    updated_at                       = db.Column(db.DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    school     = db.relationship("School", foreign_keys=[school_id])
    updated_by = db.relationship("User", foreign_keys=[updated_by_user_id])

    __table_args__ = (
        db.UniqueConstraint("school_id", name="uq_school_report_card_assets_school_id"),
        db.CheckConstraint(
            "headteacher_signature_mime IS NULL OR headteacher_signature_mime IN ('image/png', 'image/jpeg', 'image/webp')",
            name="ck_rc_assets_ht_mime",
        ),
        db.CheckConstraint(
            "school_stamp_mime IS NULL OR school_stamp_mime IN ('image/png', 'image/jpeg', 'image/webp')",
            name="ck_rc_assets_stamp_mime",
        ),
        db.CheckConstraint(
            "class_teacher_signature_mime IS NULL OR class_teacher_signature_mime IN ('image/png', 'image/jpeg', 'image/webp')",
            name="ck_rc_assets_ct_mime",
        ),
    )


class Timetable(db.Model):
    __tablename__ = "timetables"

    id         = db.Column(db.Integer, primary_key=True)
    school_id  = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    class_id   = db.Column(db.Integer, db.ForeignKey("classes.id"))
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id"))
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id"))
    term_id    = db.Column(db.Integer, db.ForeignKey("terms.id"), nullable=True)
    day        = db.Column(db.String(20))
    start_time = db.Column(db.String(10))
    end_time   = db.Column(db.String(10))
    room       = db.Column(db.String(50))
    is_active  = db.Column(db.Boolean, default=True)

    subject      = db.relationship("Subject")
    teacher      = db.relationship("Teacher")
    school_class = db.relationship("SchoolClass")
    term         = db.relationship("Term")


class Notification(db.Model):
    __tablename__ = "notifications"

    id         = db.Column(db.Integer, primary_key=True)
    school_id  = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    user_id    = db.Column(db.Integer, db.ForeignKey("users.id"))
    message    = db.Column(db.Text, nullable=False)
    type       = db.Column(db.String(50))
    is_read    = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utc_now)

    user = db.relationship("User")

    @property
    def display_message(self) -> str:
        """Return human-readable message with any structured metadata trailer stripped."""
        from services.notifications import strip_notification_metadata

        return strip_notification_metadata(self.message)


class ActivityLog(db.Model):
    """Structured audit and school activity trail for platform monitoring."""
    __tablename__ = "activity_logs"

    id             = db.Column(db.Integer, primary_key=True)
    school_id      = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=True, index=True)
    actor_user_id  = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    actor_username = db.Column(db.String(80))
    actor_role     = db.Column(db.String(30), index=True)
    category       = db.Column(db.String(40), nullable=False, index=True)
    event_type     = db.Column(db.String(80), nullable=False, index=True)
    status         = db.Column(db.String(30), default="success", index=True)
    description    = db.Column(db.Text, nullable=False)
    target_type    = db.Column(db.String(50))
    target_id      = db.Column(db.String(100))
    metadata_json  = db.Column(db.Text)
    created_at     = db.Column(db.DateTime, default=utc_now, index=True)

    school = db.relationship("School", backref="activity_logs", foreign_keys=[school_id])
    actor  = db.relationship("User", foreign_keys=[actor_user_id])


# ══════════════════════════════════════════════════════════════════
#  CLASS TEACHER ALLOCATION & SMS COMMUNICATION LAYER
# ══════════════════════════════════════════════════════════════════

class ClassTeacherAllocation(db.Model):
    """Historical and active Class Teacher allocations per academic year."""
    __tablename__ = "class_teacher_allocations"

    id                  = db.Column(db.Integer, primary_key=True)
    school_id           = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    class_id            = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=True, index=True)
    teacher_id          = db.Column(db.Integer, db.ForeignKey("teachers.id"), nullable=False, index=True)
    academic_year       = db.Column(db.String(50), nullable=False, index=True)
    academic_year_id    = db.Column(db.Integer, db.ForeignKey("academic_years.id"), nullable=True)
    section             = db.Column(db.String(20), nullable=True)
    status              = db.Column(db.String(20), default="active", index=True)  # active, transferred, revoked
    assigned_date       = db.Column(db.Date, default=date.today)
    ended_date          = db.Column(db.Date, nullable=True)
    previous_teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id"), nullable=True)
    assigned_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    override_reason     = db.Column(db.Text, nullable=True)
    created_at          = db.Column(db.DateTime, default=utc_now)
    updated_at          = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    school_class        = db.relationship("SchoolClass", foreign_keys=[class_id])
    teacher             = db.relationship("Teacher", foreign_keys=[teacher_id])
    previous_teacher    = db.relationship("Teacher", foreign_keys=[previous_teacher_id])
    assigned_by         = db.relationship("User", foreign_keys=[assigned_by_user_id])

    assignment_date     = synonym("assigned_date")
    created_by_id       = synonym("assigned_by_user_id")

    def __init__(self, **kwargs):
        if "is_override" in kwargs:
            kwargs.pop("is_override")
        super().__init__(**kwargs)

    @property
    def is_override(self):
        return bool(self.override_reason)


class SubstituteAllocation(db.Model):
    """Temporary substitute teacher allocation for classroom attendance."""
    __tablename__ = "substitute_allocations"

    id                    = db.Column(db.Integer, primary_key=True)
    school_id             = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    class_id            = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=True, index=True)
    primary_teacher_id    = db.Column(db.Integer, db.ForeignKey("teachers.id"), nullable=True)
    substitute_teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id"), nullable=False)
    start_date            = db.Column(db.Date, nullable=False)
    end_date              = db.Column(db.Date, nullable=False)
    reason                = db.Column(db.Text, nullable=False)
    authorized_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    is_active             = db.Column(db.Boolean, default=True)
    created_at            = db.Column(db.DateTime, default=utc_now)
    updated_at            = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    school_class          = db.relationship("SchoolClass", foreign_keys=[class_id])
    primary_teacher       = db.relationship("Teacher", foreign_keys=[primary_teacher_id])
    substitute_teacher    = db.relationship("Teacher", foreign_keys=[substitute_teacher_id])
    authorized_by         = db.relationship("User", foreign_keys=[authorized_by_user_id])

    original_teacher_id   = synonym("primary_teacher_id")
    authorized_by_id      = synonym("authorized_by_user_id")


class SMSSettings(db.Model):
    """School-level SMS and Parent Communication configuration."""
    __tablename__ = "sms_settings"

    id                                 = db.Column(db.Integer, primary_key=True)
    school_id                          = db.Column(db.Integer, db.ForeignKey("schools.id"), unique=True, nullable=False, index=True)
    is_enabled                         = db.Column(db.Boolean, default=False)
    sender_id                          = db.Column(db.String(30), nullable=True)
    fee_reminders_enabled              = db.Column(db.Boolean, default=True)
    fee_reminder_days                  = db.Column(db.String(50), default="7,0,-7")
    fee_custom_message                 = db.Column(db.Text, nullable=True)
    absenteeism_alerts_enabled         = db.Column(db.Boolean, default=True)
    absenteeism_consecutive_threshold  = db.Column(db.Integer, default=2)
    absenteeism_urgent_threshold       = db.Column(db.Integer, default=3)
    absenteeism_intervention_threshold = db.Column(db.Integer, default=5)
    absenteeism_window_days            = db.Column(db.Integer, default=30)
    absenteeism_custom_message         = db.Column(db.Text, nullable=True)
    enable_subject_attendance          = db.Column(db.Boolean, default=False)
    attendance_correction_window_hours = db.Column(db.Integer, default=24)
    provider                           = db.Column(db.String(50), default="spindle")
    created_at                         = db.Column(db.DateTime, default=utc_now)
    updated_at                         = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    school                             = db.relationship("School", backref=db.backref("sms_settings", uselist=False))

    sms_enabled                  = synonym("is_enabled")
    fee_reminder_template        = synonym("fee_custom_message")
    absenteeism_template         = synonym("absenteeism_custom_message")
    absenteeism_consecutive_days = synonym("absenteeism_consecutive_threshold")
    absenteeism_cumulative_days  = synonym("absenteeism_intervention_threshold")

    def __init__(self, **kwargs):
        if "sms_enabled" in kwargs:
            kwargs["is_enabled"] = kwargs.pop("sms_enabled")
        if "fee_reminder_template" in kwargs:
            kwargs["fee_custom_message"] = kwargs.pop("fee_reminder_template")
        if "fee_reminder_intervals" in kwargs:
            intervals = kwargs.pop("fee_reminder_intervals")
            kwargs["fee_reminder_days"] = ",".join(str(x) for x in intervals) if isinstance(intervals, list) else str(intervals)
        if "absenteeism_template" in kwargs:
            kwargs["absenteeism_custom_message"] = kwargs.pop("absenteeism_template")
        if "absenteeism_consecutive_days" in kwargs:
            kwargs["absenteeism_consecutive_threshold"] = kwargs.pop("absenteeism_consecutive_days")
        if "absenteeism_cumulative_days" in kwargs:
            kwargs["absenteeism_intervention_threshold"] = kwargs.pop("absenteeism_cumulative_days")
        super().__init__(**kwargs)

    @property
    def sms_enabled(self):
        return self.is_enabled

    @sms_enabled.setter
    def sms_enabled(self, val):
        self.is_enabled = val

    @property
    def fee_reminder_template(self):
        return self.fee_custom_message

    @fee_reminder_template.setter
    def fee_reminder_template(self, val):
        self.fee_custom_message = val

    @property
    def fee_reminder_intervals(self):
        if not self.fee_reminder_days:
            return [7, 0, -7]
        try:
            return [int(x.strip()) for x in self.fee_reminder_days.split(",") if x.strip()]
        except Exception:
            return [7, 0, -7]

    @fee_reminder_intervals.setter
    def fee_reminder_intervals(self, val):
        if isinstance(val, list):
            self.fee_reminder_days = ",".join(str(x) for x in val)
        else:
            self.fee_reminder_days = str(val)

    @property
    def absenteeism_template(self):
        return self.absenteeism_custom_message

    @absenteeism_template.setter
    def absenteeism_template(self, val):
        self.absenteeism_custom_message = val

    @property
    def absenteeism_consecutive_days(self):
        return self.absenteeism_consecutive_threshold

    @absenteeism_consecutive_days.setter
    def absenteeism_consecutive_days(self, val):
        self.absenteeism_consecutive_threshold = val

    @property
    def absenteeism_cumulative_days(self):
        return self.absenteeism_intervention_threshold

    @absenteeism_cumulative_days.setter
    def absenteeism_cumulative_days(self, val):
        self.absenteeism_intervention_threshold = val


class SMSMessage(db.Model):
    """Outbound SMS message ledger with delivery status and provider correlation."""
    __tablename__ = "sms_messages"

    id                  = db.Column(db.Integer, primary_key=True)
    school_id           = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    recipient_phone     = db.Column(db.String(30), nullable=False)
    recipient_name      = db.Column(db.String(100), nullable=True)
    recipient_user_id   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    student_id          = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=True)
    message_body        = db.Column(db.Text, nullable=False)
    category            = db.Column(db.String(50), nullable=False, index=True)  # fee_reminder, absenteeism, general, test
    status              = db.Column(db.String(30), default="queued", index=True)  # queued, sent, delivered, failed, rejected
    provider_message_id = db.Column(db.String(100), nullable=True, index=True)
    cost                = db.Column(db.Float, default=0.0)
    error_message       = db.Column(db.Text, nullable=True)
    retry_count         = db.Column(db.Integer, default=0)
    sent_at             = db.Column(db.DateTime, nullable=True)
    delivered_at        = db.Column(db.DateTime, nullable=True)
    provider            = db.Column(db.String(50), default="spindle")
    idempotency_key     = db.Column(db.String(100), unique=True, nullable=True, index=True)
    created_at          = db.Column(db.DateTime, default=utc_now, index=True)
    updated_at          = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    school              = db.relationship("School")
    student             = db.relationship("Student")
    recipient_user      = db.relationship("User")

    message_type        = synonym("category")

    def __init__(self, **kwargs):
        if "recipient_type" in kwargs:
            kwargs.pop("recipient_type")
        super().__init__(**kwargs)

    def __getitem__(self, key):
        if key == "success":
            return self.status in ("sent", "delivered", "queued", "held_for_review")
        if key == "error":
            return self.error_message
        if key == "dry_run":
            if self.provider_message_id and str(self.provider_message_id).startswith("sim_spindle_"):
                return True
            import os
            cfg = {}
            try:
                from flask import current_app
                cfg = current_app.config
            except RuntimeError:
                cfg = {}
            api_key = str(cfg.get("SPINDLE_SMS_API_KEY") or os.getenv("SPINDLE_SMS_API_KEY") or "").strip()
            if not api_key:
                return True
            enabled_raw = cfg.get("SMS_ENABLED")
            if enabled_raw is None:
                enabled_raw = os.getenv("SMS_ENABLED", "false")
            if str(enabled_raw).strip().lower() not in ("true", "1", "yes"):
                return True
            dry_raw = cfg.get("SMS_DRY_RUN")
            if dry_raw is None:
                dry_raw = os.getenv("SMS_DRY_RUN", "true")
            return str(dry_raw).strip().lower() in ("true", "1", "yes")
        return getattr(self, key, None)

    def get(self, key, default=None):
        try:
            val = self[key]
            return val if val is not None else default
        except Exception:
            return default


SMS_RESERVATION_STATUSES = (
    "reserved",
    "settled",
    "released",
    "held_for_review",
    "uncertain",
)


class SMSMonthlyUsage(db.Model):
    """Persistent school-local monthly SMS credit ledger (Stage 8B WP1)."""
    __tablename__ = "sms_monthly_usage"

    id                = db.Column(db.Integer, primary_key=True)
    school_id         = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    period_key        = db.Column(db.String(7), nullable=False)  # YYYY-MM in school-local timezone
    plan_at_snapshot  = db.Column(db.String(20), nullable=False, default="free")
    allowance_credits = db.Column(db.Numeric(12, 4), nullable=False, default=Decimal("0.0000"))
    bonus_credits     = db.Column(db.Numeric(12, 4), nullable=False, default=Decimal("0.0000"))
    reserved_credits  = db.Column(db.Numeric(12, 4), nullable=False, default=Decimal("0.0000"))
    consumed_credits  = db.Column(db.Numeric(12, 4), nullable=False, default=Decimal("0.0000"))
    released_credits  = db.Column(db.Numeric(12, 4), nullable=False, default=Decimal("0.0000"))
    created_at        = db.Column(db.DateTime, default=utc_now, nullable=False)
    updated_at        = db.Column(db.DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    school = db.relationship("School")

    __table_args__ = (
        db.UniqueConstraint("school_id", "period_key", name="uq_sms_monthly_usage_school_period"),
        db.CheckConstraint("allowance_credits >= 0", name="ck_sms_monthly_allowance_nonneg"),
        db.CheckConstraint("bonus_credits >= 0", name="ck_sms_monthly_bonus_nonneg"),
        db.CheckConstraint("reserved_credits >= 0", name="ck_sms_monthly_reserved_nonneg"),
        db.CheckConstraint("consumed_credits >= 0", name="ck_sms_monthly_consumed_nonneg"),
        db.CheckConstraint("released_credits >= 0", name="ck_sms_monthly_released_nonneg"),
    )

    @property
    def available_credits(self) -> Decimal:
        allowance = Decimal(str(self.allowance_credits or 0))
        bonus = Decimal(str(self.bonus_credits or 0))
        consumed = Decimal(str(self.consumed_credits or 0))
        reserved = Decimal(str(self.reserved_credits or 0))
        return (allowance + bonus) - consumed - reserved


class SMSCreditReservation(db.Model):
    """Per-dispatch atomic SMS credit reservation and settlement record (Stage 8B WP1)."""
    __tablename__ = "sms_credit_reservations"

    id                  = db.Column(db.Integer, primary_key=True)
    school_id           = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    usage_id            = db.Column(db.Integer, db.ForeignKey("sms_monthly_usage.id"), nullable=False, index=True)
    sms_message_id      = db.Column(db.Integer, db.ForeignKey("sms_messages.id"), nullable=True, index=True)
    idempotency_key     = db.Column(db.String(120), nullable=False)
    reserved_credits    = db.Column(db.Numeric(12, 4), nullable=False, default=Decimal("0.0000"))
    settled_credits     = db.Column(db.Numeric(12, 4), nullable=False, default=Decimal("0.0000"))
    status              = db.Column(db.String(30), nullable=False, default="reserved")
    provider_message_id = db.Column(db.String(100), nullable=True)
    created_at          = db.Column(db.DateTime, default=utc_now, nullable=False)
    updated_at          = db.Column(db.DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    school      = db.relationship("School")
    usage       = db.relationship("SMSMonthlyUsage", backref=db.backref("reservations", lazy="dynamic"))
    sms_message = db.relationship("SMSMessage")

    __table_args__ = (
        db.UniqueConstraint("school_id", "idempotency_key", name="uq_sms_credit_res_school_idemp"),
        db.Index("ix_sms_credit_res_school_status", "school_id", "status"),
        db.CheckConstraint("reserved_credits >= 0", name="ck_sms_credit_res_reserved_nonneg"),
        db.CheckConstraint("settled_credits >= 0", name="ck_sms_credit_res_settled_nonneg"),
        db.CheckConstraint(
            "status IN ('reserved', 'settled', 'released', 'held_for_review', 'uncertain')",
            name="ck_sms_credit_res_valid_status",
        ),
    )


class SMSDeliveryEvent(db.Model):
    """Historical delivery event callbacks preserved for backward compatibility."""
    __tablename__ = "sms_delivery_events"

    id                  = db.Column(db.Integer, primary_key=True)
    sms_message_id      = db.Column(db.Integer, db.ForeignKey("sms_messages.id"), nullable=True, index=True)
    provider_message_id = db.Column(db.String(100), nullable=True, index=True)
    status              = db.Column(db.String(30), nullable=False)
    raw_payload         = db.Column(db.Text, nullable=True)
    created_at          = db.Column(db.DateTime, default=utc_now)

    def __init__(self, **kwargs):
        if "event_type" in kwargs:
            kwargs["status"] = kwargs.pop("event_type")
        if "provider_status" in kwargs:
            kwargs["status"] = kwargs.pop("provider_status")
        if "payload" in kwargs:
            import json
            kwargs["raw_payload"] = json.dumps(kwargs.pop("payload"))
        super().__init__(**kwargs)

    @property
    def event_type(self):
        return self.status


class ParentCommunicationLog(db.Model):
    """Audit log of phone calls and direct communication with guardians."""
    __tablename__ = "parent_communication_logs"

    id             = db.Column(db.Integer, primary_key=True)
    school_id      = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    student_id     = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=False, index=True)
    parent_id      = db.Column(db.Integer, db.ForeignKey("parents.id"), nullable=True)
    staff_user_id  = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    channel        = db.Column(db.String(20), default="phone")  # phone, in_person
    phone_number   = db.Column(db.String(30), nullable=True)
    reason         = db.Column(db.String(100), nullable=False)  # absenteeism, fees, academic, behavior, general
    outcome        = db.Column(db.String(100), nullable=False)  # spoke_with_parent, left_voicemail, no_answer, wrong_number, resolved
    follow_up_date = db.Column(db.Date, nullable=True)
    remarks        = db.Column(db.Text, nullable=True)
    created_at     = db.Column(db.DateTime, default=utc_now)

    student        = db.relationship("Student")
    parent         = db.relationship("Parent")
    staff_user     = db.relationship("User")

    phone_called   = synonym("phone_number")
    status         = synonym("outcome")
    staff_id       = synonym("staff_user_id")

    def __init__(self, **kwargs):
        if "direction" in kwargs:
            kwargs.pop("direction")
        super().__init__(**kwargs)


class AbsenteeismIntervention(db.Model):
    """Students flagged for repeated unexplained absenteeism requiring administrative action."""
    __tablename__ = "absenteeism_interventions"

    id                  = db.Column(db.Integer, primary_key=True)
    school_id           = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    student_id          = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=False, index=True)
    class_id            = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=True, index=True)
    consecutive_days    = db.Column(db.Integer, default=0)
    cumulative_days     = db.Column(db.Integer, default=0)
    threshold_level     = db.Column(db.String(50), nullable=False)  # consecutive_2, consecutive_3, cumulative_5
    status              = db.Column(db.String(30), default="open", index=True)  # open, in_review, action_taken, resolved
    flagged_date        = db.Column(db.Date, default=date.today)
    last_alert_sent_at  = db.Column(db.DateTime, nullable=True)
    action_taken        = db.Column(db.Text, nullable=True)
    resolved_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    resolved_at         = db.Column(db.DateTime, nullable=True)
    created_at          = db.Column(db.DateTime, default=utc_now)

    student             = db.relationship("Student")
    school_class        = db.relationship("SchoolClass")
    resolved_by         = db.relationship("User", foreign_keys=[resolved_by_user_id])

    trigger_type         = synonym("threshold_level")
    consecutive_absences = synonym("consecutive_days")
    cumulative_absences  = synonym("cumulative_days")


class SubjectAttendance(db.Model):
    """Optional lesson-specific attendance recorded by subject teachers."""
    __tablename__ = "subject_attendance"

    id             = db.Column(db.Integer, primary_key=True)
    school_id      = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    student_id     = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=False)
    class_id       = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=False)
    subject_id     = db.Column(db.Integer, db.ForeignKey("subjects.id"), nullable=False)
    date           = db.Column(db.Date, nullable=False)
    period         = db.Column(db.String(20), nullable=True)
    status         = db.Column(db.String(20), nullable=False)  # Present, Late, Absent, Excused, Sick
    remarks        = db.Column(db.String(255), nullable=True)
    recorded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at     = db.Column(db.DateTime, default=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "student_id", "subject_id", "date", name="uq_subject_attendance"),
    )


class AttendanceSession(db.Model):
    """
    Authoritative daily class attendance session lock.
    Guarantees at the database level (UniqueConstraint on school_id, class_id, date)
    that a daily register can only be submitted once per class per date, even under
    simultaneous concurrent requests.
    """
    __tablename__ = "attendance_sessions"

    id                  = db.Column(db.Integer, primary_key=True)
    school_id           = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    class_id            = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=False, index=True)
    date                = db.Column(db.Date, nullable=False, index=True)
    academic_year_id    = db.Column(db.Integer, db.ForeignKey("academic_years.id"), nullable=True)
    term_id             = db.Column(db.Integer, db.ForeignKey("terms.id"), nullable=True)
    recorded_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    present_count       = db.Column(db.Integer, default=0)
    absent_count        = db.Column(db.Integer, default=0)
    total_students      = db.Column(db.Integer, default=0)
    created_at          = db.Column(db.DateTime, default=utc_now)
    updated_at          = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "class_id", "date", name="uq_attendance_session_school_class_date"),
    )

    school_class = db.relationship("SchoolClass")
    recorded_by  = db.relationship("User", foreign_keys=[recorded_by_user_id])


class ClassroomNote(db.Model):
    """
    Dedicated teacher-authored classroom learning notes, separate from Assignments
    and general Study Materials. Owned strictly by the authoring teacher (teacher_id),
    and visible to students/parents enrolled in the assigned class when published.
    """
    __tablename__ = "classroom_notes"

    id               = db.Column(db.Integer, primary_key=True)
    school_id        = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    teacher_id       = db.Column(db.Integer, db.ForeignKey("teachers.id"), nullable=True, index=True)
    created_by_id    = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    class_id         = db.Column(db.Integer, db.ForeignKey("classes.id"), nullable=False, index=True)
    subject_id       = db.Column(db.Integer, db.ForeignKey("subjects.id"), nullable=False, index=True)
    title            = db.Column(db.String(150), nullable=False)
    description      = db.Column(db.Text, nullable=True)
    topic            = db.Column(db.String(150), nullable=True)
    attachment_path  = db.Column(db.String(300), nullable=True)
    attachment_name  = db.Column(db.String(255), nullable=True)
    attachment_type  = db.Column(db.String(50), nullable=True)
    file_size        = db.Column(db.Integer, nullable=True)
    publication_date = db.Column(db.Date, nullable=True)
    is_published     = db.Column(db.Boolean, default=True, nullable=False)
    is_archived      = db.Column(db.Boolean, default=False, nullable=False)
    created_at       = db.Column(db.DateTime, default=utc_now)
    updated_at       = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    school_class = db.relationship("SchoolClass")
    subject      = db.relationship("Subject")
    teacher      = db.relationship("Teacher")
    created_by   = db.relationship("User", foreign_keys=[created_by_id])


# ══════════════════════════════════════════════════════════════════════════════
#  PHASE 0013 — PHYSICAL LIBRARY INVENTORY (PHYSICAL BOOKS ONLY)
# ══════════════════════════════════════════════════════════════════════════════

class LibraryStaffPermission(db.Model):
    """
    School-scoped appointment of an existing staff/teacher account as Librarian.
    Revoking sets is_active=False without deleting the user account or library history.
    """
    __tablename__ = "library_staff_permissions"

    id                 = db.Column(db.Integer, primary_key=True)
    school_id          = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    user_id            = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    teacher_id         = db.Column(db.Integer, db.ForeignKey("teachers.id"), nullable=True, index=True)
    role_label         = db.Column(db.String(50), nullable=False, default="librarian", server_default="librarian")
    is_active          = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    granted_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    granted_at         = db.Column(db.DateTime, default=utc_now)
    revoked_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    revoked_at         = db.Column(db.DateTime, nullable=True)
    notes              = db.Column(db.Text, nullable=True)

    __table_args__ = (
        db.UniqueConstraint("school_id", "user_id", name="uq_library_staff_permissions_school_user"),
    )

    user       = db.relationship("User", foreign_keys=[user_id])
    teacher    = db.relationship("Teacher", foreign_keys=[teacher_id])
    granted_by = db.relationship("User", foreign_keys=[granted_by_user_id])
    revoked_by = db.relationship("User", foreign_keys=[revoked_by_user_id])


class LibraryAccessionSequence(db.Model):
    """Concurrency-safe, monotonically increasing per-school accession number sequence."""
    __tablename__ = "library_accession_sequences"

    id          = db.Column(db.Integer, primary_key=True)
    school_id   = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, unique=True, index=True)
    prefix      = db.Column(db.String(20), nullable=False, default="LIB", server_default="LIB")
    next_number = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    pad_width   = db.Column(db.Integer, nullable=False, default=6, server_default="6")
    updated_at  = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)


class LibraryCategory(db.Model):
    """School-scoped editable book category."""
    __tablename__ = "library_categories"

    id                 = db.Column(db.Integer, primary_key=True)
    school_id          = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    name               = db.Column(db.String(100), nullable=False)
    code               = db.Column(db.String(30), nullable=True)
    description        = db.Column(db.Text, nullable=True)
    is_active          = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at         = db.Column(db.DateTime, default=utc_now)
    updated_at         = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "name", name="uq_library_categories_school_name"),
    )


class LibraryShelf(db.Model):
    """School-scoped physical shelf location (Library > Section > Room > Rack > Shelf)."""
    __tablename__ = "library_shelves"

    id                 = db.Column(db.Integer, primary_key=True)
    school_id          = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    library_name       = db.Column(db.String(100), nullable=False, default="Main Library", server_default="Main Library")
    section            = db.Column(db.String(100), nullable=True)
    room               = db.Column(db.String(100), nullable=True)
    rack               = db.Column(db.String(50), nullable=True)
    shelf_code         = db.Column(db.String(50), nullable=False)
    display_label      = db.Column(db.String(255), nullable=False)
    capacity           = db.Column(db.Integer, nullable=True)
    notes              = db.Column(db.Text, nullable=True)
    is_active          = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at         = db.Column(db.DateTime, default=utc_now)
    updated_at         = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "display_label", name="uq_library_shelves_school_label"),
    )


class LibraryBook(db.Model):
    """Catalogue-level record for a physical book title (separate from individual physical copies)."""
    __tablename__ = "library_books"

    id                    = db.Column(db.Integer, primary_key=True)
    school_id             = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    title                 = db.Column(db.String(255), nullable=False, index=True)
    subtitle              = db.Column(db.String(255), nullable=True)
    isbn_10               = db.Column(db.String(20), nullable=True, index=True)
    isbn_13               = db.Column(db.String(20), nullable=True, index=True)
    authors_json          = db.Column(db.Text, nullable=False, default="[]", server_default="[]")
    authors_text          = db.Column(db.String(500), nullable=False, default="", server_default="", index=True)
    publisher             = db.Column(db.String(150), nullable=True)
    publication_year      = db.Column(db.Integer, nullable=True)
    edition               = db.Column(db.String(60), nullable=True)
    language              = db.Column(db.String(60), nullable=True, default="English", server_default="English")
    category_id           = db.Column(db.Integer, db.ForeignKey("library_categories.id"), nullable=True, index=True)
    subject_name          = db.Column(db.String(120), nullable=True)
    description           = db.Column(db.Text, nullable=True)
    cover_image_path      = db.Column(db.String(500), nullable=True)
    classification_number = db.Column(db.String(80), nullable=True)
    is_archived           = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_by_user_id    = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at            = db.Column(db.DateTime, default=utc_now)
    updated_at            = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    category   = db.relationship("LibraryCategory", foreign_keys=[category_id])
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])
    copies     = db.relationship("LibraryBookCopy", backref="book", lazy="dynamic")


class LibraryBookCopy(db.Model):
    """Individual physical copy & permanent accession register record (no borrowing status in Phase 0013)."""
    __tablename__ = "library_book_copies"

    id                    = db.Column(db.Integer, primary_key=True)
    school_id             = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    book_id               = db.Column(db.Integer, db.ForeignKey("library_books.id"), nullable=False, index=True)
    accession_number      = db.Column(db.String(64), nullable=False)
    barcode               = db.Column(db.String(80), nullable=False)
    qr_code_id            = db.Column(db.String(100), nullable=True)
    acquisition_date      = db.Column(db.Date, nullable=True)
    acquisition_type      = db.Column(db.String(30), nullable=False, default="purchased", server_default="purchased")
    supplier_or_donor     = db.Column(db.String(150), nullable=True)
    purchase_price        = db.Column(db.Numeric(12, 2), nullable=True)
    currency              = db.Column(db.String(10), nullable=False, default="ZMW", server_default="ZMW")
    condition             = db.Column(db.String(30), nullable=False, default="good", server_default="good")
    shelf_id              = db.Column(db.Integer, db.ForeignKey("library_shelves.id"), nullable=True, index=True)
    status                = db.Column(db.String(30), nullable=False, default="available", server_default="available")
    notes                 = db.Column(db.Text, nullable=True)
    is_archived           = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    registered_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    registered_at         = db.Column(db.DateTime, default=utc_now)
    updated_at            = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "accession_number", name="uq_library_copies_school_accession"),
        db.UniqueConstraint("school_id", "barcode", name="uq_library_copies_school_barcode"),
        db.Index("ix_library_copies_school_status", "school_id", "status"),
    )

    shelf         = db.relationship("LibraryShelf", foreign_keys=[shelf_id])
    registered_by = db.relationship("User", foreign_keys=[registered_by_user_id])


class LibraryStocktake(db.Model):
    """Physical inventory stocktake session."""
    __tablename__ = "library_stocktakes"

    id                   = db.Column(db.Integer, primary_key=True)
    school_id            = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    reference_code       = db.Column(db.String(64), nullable=False)
    title                = db.Column(db.String(150), nullable=False)
    scope_type           = db.Column(db.String(30), nullable=False, default="all", server_default="all")
    scope_value          = db.Column(db.String(150), nullable=True)
    scope_label          = db.Column(db.String(255), nullable=False, default="Entire Library Inventory", server_default="Entire Library Inventory")
    status               = db.Column(db.String(30), nullable=False, default="in_progress", server_default="in_progress")
    started_by_user_id   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    completed_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    started_at           = db.Column(db.DateTime, default=utc_now)
    completed_at         = db.Column(db.DateTime, nullable=True)
    expected_count       = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    scanned_count        = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    missing_count        = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    unexpected_count     = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    damaged_count        = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    notes                = db.Column(db.Text, nullable=True)
    created_at           = db.Column(db.DateTime, default=utc_now)
    updated_at           = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "reference_code", name="uq_library_stocktakes_school_ref"),
        db.Index("ix_library_stocktakes_school_status", "school_id", "status"),
    )

    started_by   = db.relationship("User", foreign_keys=[started_by_user_id])
    completed_by = db.relationship("User", foreign_keys=[completed_by_user_id])
    scans        = db.relationship("LibraryStocktakeScan", backref="stocktake", lazy="dynamic")


class LibraryStocktakeScan(db.Model):
    """Individual copy scan recorded during a physical stocktake session."""
    __tablename__ = "library_stocktake_scans"

    id                 = db.Column(db.Integer, primary_key=True)
    school_id          = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    stocktake_id       = db.Column(db.Integer, db.ForeignKey("library_stocktakes.id"), nullable=False, index=True)
    copy_id            = db.Column(db.Integer, db.ForeignKey("library_book_copies.id"), nullable=True, index=True)
    scanned_code       = db.Column(db.String(120), nullable=False)
    scan_result        = db.Column(db.String(30), nullable=False)  # found / damaged / unexpected_scope / unknown_barcode
    observed_condition = db.Column(db.String(30), nullable=True)
    notes              = db.Column(db.Text, nullable=True)
    scanned_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    scanned_at         = db.Column(db.DateTime, default=utc_now)

    __table_args__ = (
        db.UniqueConstraint("stocktake_id", "copy_id", name="uq_library_stocktake_scans_session_copy"),
        db.Index("ix_library_stocktake_scans_session_copy", "stocktake_id", "copy_id"),
    )

    copy       = db.relationship("LibraryBookCopy", foreign_keys=[copy_id])
    scanned_by = db.relationship("User", foreign_keys=[scanned_by_user_id])


class LibraryLoan(db.Model):
    """Physical book circulation / loan record (immutable borrowing history)."""
    __tablename__ = "library_loans"

    id                  = db.Column(db.Integer, primary_key=True)
    school_id           = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    copy_id             = db.Column(db.Integer, db.ForeignKey("library_book_copies.id"), nullable=False, index=True)
    book_id             = db.Column(db.Integer, db.ForeignKey("library_books.id"), nullable=False, index=True)
    student_id          = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=False, index=True)
    issued_by_user_id   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    returned_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    issue_date          = db.Column(db.Date, nullable=False, default=date.today)
    due_date            = db.Column(db.Date, nullable=False)
    return_date         = db.Column(db.Date, nullable=True)
    status              = db.Column(db.String(30), nullable=False, default="issued", server_default="issued", index=True)  # issued / returned / lost
    issue_condition     = db.Column(db.String(30), nullable=True)
    return_condition    = db.Column(db.String(30), nullable=True)  # good / damaged / lost
    issue_remarks       = db.Column(db.Text, nullable=True)
    return_remarks      = db.Column(db.Text, nullable=True)
    created_at          = db.Column(db.DateTime, default=utc_now)
    updated_at          = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.Index(
            "uq_library_loans_active_copy",
            "school_id",
            "copy_id",
            unique=True,
            postgresql_where=db.text("status = 'issued'"),
            sqlite_where=db.text("status = 'issued'"),
        ),
        db.Index("ix_library_loans_school_status_due", "school_id", "status", "due_date"),
        db.Index("ix_library_loans_school_student", "school_id", "student_id"),
    )

    copy        = db.relationship("LibraryBookCopy", foreign_keys=[copy_id])
    book        = db.relationship("LibraryBook", foreign_keys=[book_id])
    student     = db.relationship("Student", foreign_keys=[student_id])
    issued_by   = db.relationship("User", foreign_keys=[issued_by_user_id])
    returned_by = db.relationship("User", foreign_keys=[returned_by_user_id])


# ══════════════════════════════════════════════════════════════════
#  PHASE 0014 — BOARDING ACCOMMODATION MANAGEMENT
# ══════════════════════════════════════════════════════════════════

class BoardingHouse(db.Model):
    """School-scoped boarding house / hostel."""
    __tablename__ = "boarding_houses"

    id                 = db.Column(db.Integer, primary_key=True)
    school_id          = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    name               = db.Column(db.String(100), nullable=False)
    code               = db.Column(db.String(30), nullable=False)
    gender_policy      = db.Column(db.String(20), nullable=False, default="mixed", server_default="mixed")  # boys / girls / mixed
    warden_name        = db.Column(db.String(120), nullable=True)
    description        = db.Column(db.Text, nullable=True)
    is_active          = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at         = db.Column(db.DateTime, default=utc_now)
    updated_at         = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "name", name="uq_boarding_houses_school_name"),
        db.UniqueConstraint("school_id", "code", name="uq_boarding_houses_school_code"),
        db.Index("ix_boarding_houses_school_active", "school_id", "is_active"),
    )

    school     = db.relationship("School", foreign_keys=[school_id])
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])
    rooms      = db.relationship("BoardingRoom", backref="house", lazy="dynamic")


class BoardingRoom(db.Model):
    """Dormitory room inside a boarding house."""
    __tablename__ = "boarding_rooms"

    id          = db.Column(db.Integer, primary_key=True)
    school_id   = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    house_id    = db.Column(db.Integer, db.ForeignKey("boarding_houses.id"), nullable=False, index=True)
    room_number = db.Column(db.String(40), nullable=False)
    floor       = db.Column(db.String(30), nullable=True)
    capacity    = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    status      = db.Column(db.String(20), nullable=False, default="active", server_default="active")  # active / maintenance / archived
    notes       = db.Column(db.Text, nullable=True)
    created_at  = db.Column(db.DateTime, default=utc_now)
    updated_at  = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "house_id", "room_number", name="uq_boarding_rooms_school_house_num"),
        db.CheckConstraint("capacity >= 1", name="ck_boarding_rooms_capacity_min"),
        db.Index("ix_boarding_rooms_school_status", "school_id", "status"),
    )

    beds = db.relationship("BoardingBed", backref="room", lazy="dynamic")


class BoardingBed(db.Model):
    """Individual bed inside a dormitory room. Occupancy is derived from active BoardingAllocation."""
    __tablename__ = "boarding_beds"

    id         = db.Column(db.Integer, primary_key=True)
    school_id  = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    house_id   = db.Column(db.Integer, db.ForeignKey("boarding_houses.id"), nullable=False, index=True)
    room_id    = db.Column(db.Integer, db.ForeignKey("boarding_rooms.id"), nullable=False, index=True)
    bed_code   = db.Column(db.String(40), nullable=False)
    status     = db.Column(db.String(20), nullable=False, default="available", server_default="available")  # available / maintenance / retired
    notes      = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "room_id", "bed_code", name="uq_boarding_beds_school_room_code"),
        db.Index("ix_boarding_beds_school_status", "school_id", "status"),
    )

    house = db.relationship("BoardingHouse", foreign_keys=[house_id])


class BoardingAllocation(db.Model):
    """Student boarding allocation and historical check-in/check-out/transfer trail."""
    __tablename__ = "boarding_allocations"

    id                          = db.Column(db.Integer, primary_key=True)
    school_id                   = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    student_id                  = db.Column(db.Integer, db.ForeignKey("students.id"), nullable=False, index=True)
    house_id                    = db.Column(db.Integer, db.ForeignKey("boarding_houses.id"), nullable=False, index=True)
    room_id                     = db.Column(db.Integer, db.ForeignKey("boarding_rooms.id"), nullable=False, index=True)
    bed_id                      = db.Column(db.Integer, db.ForeignKey("boarding_beds.id"), nullable=False, index=True)
    academic_year_id            = db.Column(db.Integer, db.ForeignKey("academic_years.id"), nullable=True)
    term_id                     = db.Column(db.Integer, db.ForeignKey("terms.id"), nullable=True)
    check_in_date               = db.Column(db.Date, nullable=False, default=date.today)
    check_out_date              = db.Column(db.Date, nullable=True)
    status                      = db.Column(db.String(20), nullable=False, default="active", server_default="active", index=True)  # active / checked_out / transferred / cancelled
    transfer_from_allocation_id = db.Column(db.Integer, db.ForeignKey("boarding_allocations.id"), nullable=True)
    allocated_by_user_id        = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    checked_out_by_user_id      = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    notes                       = db.Column(db.Text, nullable=True)
    created_at                  = db.Column(db.DateTime, default=utc_now)
    updated_at                  = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.Index(
            "uq_boarding_active_student",
            "school_id",
            "student_id",
            unique=True,
            postgresql_where=db.text("status = 'active'"),
            sqlite_where=db.text("status = 'active'"),
        ),
        db.Index(
            "uq_boarding_active_bed",
            "school_id",
            "bed_id",
            unique=True,
            postgresql_where=db.text("status = 'active'"),
            sqlite_where=db.text("status = 'active'"),
        ),
        db.Index("ix_boarding_allocations_school_status", "school_id", "status"),
    )

    student         = db.relationship("Student", foreign_keys=[student_id])
    house           = db.relationship("BoardingHouse", foreign_keys=[house_id])
    room            = db.relationship("BoardingRoom", foreign_keys=[room_id])
    bed             = db.relationship("BoardingBed", foreign_keys=[bed_id])
    academic_year   = db.relationship("AcademicYear", foreign_keys=[academic_year_id])
    term            = db.relationship("Term", foreign_keys=[term_id])
    allocated_by    = db.relationship("User", foreign_keys=[allocated_by_user_id])
    checked_out_by  = db.relationship("User", foreign_keys=[checked_out_by_user_id])
    transfer_from   = db.relationship("BoardingAllocation", remote_side=[id], foreign_keys=[transfer_from_allocation_id])


# ══════════════════════════════════════════════════════════════════
#  PHASE 0014 — FULL-TIME STAFF DIRECTORY & ROLL CALL
# ══════════════════════════════════════════════════════════════════

class StaffMember(db.Model):
    """Unified school employee directory (teaching, librarian, administration, accounts/finance, support)."""
    __tablename__ = "staff_members"

    id                 = db.Column(db.Integer, primary_key=True)
    school_id          = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    user_id            = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    teacher_id         = db.Column(db.Integer, db.ForeignKey("teachers.id"), nullable=True, index=True)
    staff_no           = db.Column(db.String(40), nullable=False)
    first_name         = db.Column(db.String(50), nullable=False)
    middle_name        = db.Column(db.String(50), nullable=True)
    last_name          = db.Column(db.String(50), nullable=False)
    email              = db.Column(db.String(150), nullable=True)
    phone              = db.Column(db.String(30), nullable=True)
    staff_category     = db.Column(db.String(30), nullable=False, default="support", server_default="support")  # teaching / librarian / administration / accounts_finance / support
    job_title          = db.Column(db.String(100), nullable=True)
    employment_type    = db.Column(db.String(20), nullable=False, default="part_time", server_default="part_time")  # full_time / part_time / temporary / casual
    employment_status  = db.Column(db.String(20), nullable=False, default="active", server_default="active")  # active / on_leave / resigned / terminated / retired
    roll_call_eligible = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    hire_date          = db.Column(db.Date, nullable=True)
    left_at            = db.Column(db.Date, nullable=True)
    is_active          = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at         = db.Column(db.DateTime, default=utc_now)
    updated_at         = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "staff_no", name="uq_staff_members_school_staff_no"),
        db.Index(
            "uq_staff_members_school_teacher",
            "school_id",
            "teacher_id",
            unique=True,
            postgresql_where=db.text("teacher_id IS NOT NULL"),
            sqlite_where=db.text("teacher_id IS NOT NULL"),
        ),
        db.Index(
            "uq_staff_members_school_user",
            "school_id",
            "user_id",
            unique=True,
            postgresql_where=db.text("user_id IS NOT NULL"),
            sqlite_where=db.text("user_id IS NOT NULL"),
        ),
        db.Index("ix_staff_members_school_eligibility", "school_id", "employment_type", "employment_status", "roll_call_eligible"),
    )

    school     = db.relationship("School", foreign_keys=[school_id])
    user       = db.relationship("User", foreign_keys=[user_id])
    teacher    = db.relationship("Teacher", foreign_keys=[teacher_id])
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])

    @property
    def full_name(self):
        parts = [self.first_name, self.middle_name, self.last_name]
        return " ".join(p.strip() for p in parts if p and p.strip())


class StaffRollCallSession(db.Model):
    """Authoritative daily staff roll-call session per school and date."""
    __tablename__ = "staff_roll_call_sessions"

    id                = db.Column(db.Integer, primary_key=True)
    school_id         = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    attendance_date   = db.Column(db.Date, nullable=False, index=True)
    marked_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    eligible_count    = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    present_count     = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    absent_count      = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    late_count        = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    excused_count     = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    sick_count        = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    unmarked_count    = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    notes             = db.Column(db.Text, nullable=True)
    created_at        = db.Column(db.DateTime, default=utc_now)
    updated_at        = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "attendance_date", name="uq_staff_roll_call_school_date"),
    )

    marked_by = db.relationship("User", foreign_keys=[marked_by_user_id])
    records   = db.relationship("StaffAttendanceRecord", backref="session", lazy="dynamic")


class StaffAttendanceRecord(db.Model):
    """Individual daily attendance mark for an eligible full-time staff member."""
    __tablename__ = "staff_attendance_records"

    id                 = db.Column(db.Integer, primary_key=True)
    school_id          = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    session_id         = db.Column(db.Integer, db.ForeignKey("staff_roll_call_sessions.id"), nullable=False, index=True)
    staff_member_id    = db.Column(db.Integer, db.ForeignKey("staff_members.id"), nullable=False, index=True)
    attendance_date    = db.Column(db.Date, nullable=False, index=True)
    status             = db.Column(db.String(20), nullable=False)  # Present / Absent / Late / Excused / Sick
    arrival_time       = db.Column(db.String(10), nullable=True)   # HH:MM
    remarks            = db.Column(db.String(255), nullable=True)
    marked_by_user_id  = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at         = db.Column(db.DateTime, default=utc_now)
    updated_at         = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        db.UniqueConstraint("school_id", "staff_member_id", "attendance_date", name="uq_staff_attendance_school_member_date"),
        db.Index("ix_staff_attendance_school_date", "school_id", "attendance_date"),
    )

    staff_member = db.relationship("StaffMember", foreign_keys=[staff_member_id])
    marked_by    = db.relationship("User", foreign_keys=[marked_by_user_id])
    updated_by   = db.relationship("User", foreign_keys=[updated_by_user_id])


class StaffAttendanceAuditLog(db.Model):
    """Immutable audit trail for every correction to an existing staff attendance record."""
    __tablename__ = "staff_attendance_audit_logs"

    id                    = db.Column(db.Integer, primary_key=True)
    school_id             = db.Column(db.Integer, db.ForeignKey("schools.id"), nullable=False, index=True)
    attendance_record_id  = db.Column(db.Integer, db.ForeignKey("staff_attendance_records.id"), nullable=False, index=True)
    staff_member_id       = db.Column(db.Integer, db.ForeignKey("staff_members.id"), nullable=False, index=True)
    attendance_date       = db.Column(db.Date, nullable=False, index=True)
    previous_status       = db.Column(db.String(20), nullable=False)
    new_status            = db.Column(db.String(20), nullable=False)
    previous_arrival_time = db.Column(db.String(10), nullable=True)
    new_arrival_time      = db.Column(db.String(10), nullable=True)
    previous_remarks      = db.Column(db.String(255), nullable=True)
    new_remarks           = db.Column(db.String(255), nullable=True)
    reason                = db.Column(db.String(255), nullable=False)
    changed_by_user_id    = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    changed_at            = db.Column(db.DateTime, default=utc_now, index=True)

    attendance_record = db.relationship("StaffAttendanceRecord", foreign_keys=[attendance_record_id])
    staff_member      = db.relationship("StaffMember", foreign_keys=[staff_member_id])
    changed_by        = db.relationship("User", foreign_keys=[changed_by_user_id])
