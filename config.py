"""
config.py — Application configuration using environment variables and safe development defaults.
"""
import os
from dotenv import load_dotenv

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))


VALID_APP_ENVS = ("development", "staging", "production")


class EnvironmentConfigurationError(RuntimeError):
    """Raised when environment selection or database isolation configuration is invalid or ambiguous."""


def _parse_bool_env(raw: str | None, default: bool) -> bool:
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("true", "1", "yes", "on")


def resolve_app_env(env: dict | None = None) -> str:
    """
    Deterministically resolve the application environment (`development`, `staging`, `production`).

    Rules (WP-8C-3):
    - Explicit `APP_ENV` must be one of `development`, `staging`, `production`.
    - Contradictory combinations of `APP_ENV`, `FLASK_ENV`, and production platform signals
      (`VERCEL_ENV=production`, `K_SERVICE`) raise `EnvironmentConfigurationError` rather than guessing.
    - Production deployments relying on `FLASK_ENV=production`, `VERCEL_ENV=production`, or `K_SERVICE`
      continue to resolve to `production` without requiring `APP_ENV`.
    """
    source = os.environ if env is None else env

    raw_app_env = (source.get("APP_ENV") or "").strip().lower()
    raw_flask_env = (source.get("FLASK_ENV") or "").strip().lower()
    raw_vercel_env = (source.get("VERCEL_ENV") or "").strip().lower()
    has_k_service = bool((source.get("K_SERVICE") or "").strip())
    platform_prod = (raw_vercel_env == "production") or has_k_service

    if raw_app_env and raw_app_env not in VALID_APP_ENVS:
        raise EnvironmentConfigurationError(
            f"Invalid APP_ENV '{raw_app_env}'. Allowed values: {', '.join(VALID_APP_ENVS)}."
        )

    if raw_flask_env and raw_flask_env not in VALID_APP_ENVS:
        raise EnvironmentConfigurationError(
            f"Invalid FLASK_ENV '{raw_flask_env}'. Allowed values: {', '.join(VALID_APP_ENVS)}."
        )

    if raw_app_env and raw_flask_env and raw_app_env != raw_flask_env:
        raise EnvironmentConfigurationError(
            f"Conflicting environment declarations: APP_ENV='{raw_app_env}' conflicts with FLASK_ENV='{raw_flask_env}'."
        )

    if platform_prod:
        if raw_app_env and raw_app_env != "production":
            raise EnvironmentConfigurationError(
                f"Conflicting environment declarations: APP_ENV='{raw_app_env}' cannot be combined with a production platform signal."
            )
        if raw_flask_env and raw_flask_env != "production":
            raise EnvironmentConfigurationError(
                f"Conflicting environment declarations: FLASK_ENV='{raw_flask_env}' cannot be combined with a production platform signal."
            )
        return "production"

    if raw_app_env:
        return raw_app_env
    if raw_flask_env:
        return raw_flask_env
    return "development"


def normalize_database_url(db_url: str) -> str:
    """Normalize PostgreSQL dialect schemes to postgresql+psycopg:// for SQLAlchemy 2.x."""
    if db_url.startswith("postgres://"):
        return db_url.replace("postgres://", "postgresql+psycopg://", 1)
    if db_url.startswith("postgresql+psycopg2://"):
        return db_url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
    if db_url.startswith("postgresql://") and not db_url.startswith("postgresql+"):
        return db_url.replace("postgresql://", "postgresql+psycopg://", 1)
    return db_url


def resolve_database_url(app_env: str, env: dict | None = None) -> tuple[str, str]:
    """
    Resolve `(sqlalchemy_uri, source_var_name)` for the resolved `app_env`.

    Safeguards (WP-8C-3):
    - `staging` strictly requires `STAGING_DATABASE_URL` and NEVER falls back to `DATABASE_URL`.
    - `production` preserves the existing `DATABASE_URL` contract.
    - `development` uses `DATABASE_URL` if set, otherwise local SQLite.
    - Never includes database URLs or credentials in error messages.
    """
    source = os.environ if env is None else env
    if app_env not in VALID_APP_ENVS:
        raise EnvironmentConfigurationError(f"Unsupported application environment '{app_env}'.")

    if app_env == "staging":
        staging_url = (source.get("STAGING_DATABASE_URL") or "").strip()
        if not staging_url:
            raise EnvironmentConfigurationError(
                "STAGING_DATABASE_URL is required when running in staging. "
                "Refusing to fall back to DATABASE_URL to protect Production."
            )
        return normalize_database_url(staging_url), "STAGING_DATABASE_URL"

    db_url = (source.get("DATABASE_URL") or "").strip()
    if not db_url:
        if source.get("VERCEL"):
            instance_dir = "/tmp"
        else:
            instance_dir = os.path.join(BASE_DIR, "instance")
            try:
                os.makedirs(instance_dir, exist_ok=True)
            except OSError:
                instance_dir = "/tmp"
        return f"sqlite:///{os.path.join(instance_dir, 'edumanage.db')}", "SQLITE_DEFAULT"

    return normalize_database_url(db_url), "DATABASE_URL"


def _get_database_url():
    uri, _ = resolve_database_url(resolve_app_env())
    return uri


class Config:
    # ── Core Flask & Security ──────────────────────────────────────
    APP_ENV = resolve_app_env()
    ENV = APP_ENV
    DEBUG = os.environ.get("FLASK_DEBUG", "0") == "1"
    TESTING = False
    IS_PRODUCTION = APP_ENV == "production"
    IS_STAGING = APP_ENV == "staging"

    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-edumanage-secret-key-change-in-prod")
    WTF_CSRF_ENABLED = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = IS_PRODUCTION

    # ── Database & Startup Isolation Safeguards (WP-8C-3) ──────────
    SQLALCHEMY_DATABASE_URI, DATABASE_URL_SOURCE = resolve_database_url(APP_ENV)
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 300,
    }
    if SQLALCHEMY_DATABASE_URI.startswith("postgresql"):
        SQLALCHEMY_ENGINE_OPTIONS["connect_args"] = {
            "connect_timeout": 15,
        }
    # Development defaults AUTO_SCHEMA_SYNC to True (preserving local workflow);
    # staging and production default to False (production is always blocked).
    AUTO_SCHEMA_SYNC = _parse_bool_env(
        os.environ.get("AUTO_SCHEMA_SYNC"), default=(APP_ENV == "development")
    )
    STAGING_ALLOW_AUTO_SCHEMA_SYNC = _parse_bool_env(
        os.environ.get("STAGING_ALLOW_AUTO_SCHEMA_SYNC"), default=False
    )
    # Scheduler is disabled by default in staging; explicit ENABLE_SCHEDULER overrides.
    ENABLE_SCHEDULER = _parse_bool_env(
        os.environ.get("ENABLE_SCHEDULER"), default=(not IS_STAGING)
    )

    # ── Multi-tenant & Domain ──────────────────────────────────────
    BASE_DOMAIN = os.environ.get("BASE_DOMAIN", "localhost")
    APP_PROTOCOL = os.environ.get("APP_PROTOCOL", "https" if IS_PRODUCTION else "http")
    SUPERADMIN_EMAIL = os.environ.get("SUPERADMIN_EMAIL", "superadmin@edumanage.zm")
    SUPERADMIN_RECOVERY_TOKEN = os.environ.get("SUPERADMIN_RECOVERY_TOKEN", "").strip()
    CRON_SECRET = os.environ.get("CRON_SECRET", "").strip()
    DEFAULT_SCHOOL_TIMEZONE = os.environ.get("DEFAULT_SCHOOL_TIMEZONE", "Africa/Lusaka").strip() or "Africa/Lusaka"

    # ── Spindle SMS Configuration (Safe Dry-Run Defaults) ──────────
    SMS_PROVIDER = os.environ.get("SMS_PROVIDER", "spindle").strip().lower() or "spindle"
    SMS_ENABLED = os.environ.get("SMS_ENABLED", "false").strip().lower() in ("true", "1", "yes")
    SMS_DRY_RUN = os.environ.get("SMS_DRY_RUN", "true").strip().lower() in ("true", "1", "yes")
    SPINDLE_SMS_API_KEY = os.environ.get("SPINDLE_SMS_API_KEY", "").strip()
    SPINDLE_SMS_BASE_URL = (
        os.environ.get("SPINDLE_SMS_BASE_URL", "https://sms.spindlesoftware.com/api").strip()
        or "https://sms.spindlesoftware.com/api"
    )
    SPINDLE_SMS_SENDER_ID = os.environ.get("SPINDLE_SMS_SENDER_ID", "PVT").strip() or "PVT"
    try:
        SPINDLE_SMS_ZMW_PER_CREDIT = max(
            0.0, float(os.environ.get("SPINDLE_SMS_ZMW_PER_CREDIT", "0.0") or "0.0")
        )
    except ValueError:
        SPINDLE_SMS_ZMW_PER_CREDIT = 0.0
    try:
        SPINDLE_SMS_DAILY_SCHOOL_CREDIT_LIMIT = max(
            0.0, float(os.environ.get("SPINDLE_SMS_DAILY_SCHOOL_CREDIT_LIMIT", "0") or "0")
        )
    except ValueError:
        SPINDLE_SMS_DAILY_SCHOOL_CREDIT_LIMIT = 0.0

    # ── Uploads & Persistent Private Object Storage (Vercel Blob) ──
    BLOB_READ_WRITE_TOKEN = os.environ.get("BLOB_READ_WRITE_TOKEN", "").strip()
    BLOB_STORE_ID = os.environ.get("BLOB_STORE_ID", "").strip()
    VERCEL_BLOB_API_URL = os.environ.get("VERCEL_BLOB_API_URL", "https://vercel.com/api/blob").strip()
    _upload_base = "/tmp/uploads" if os.environ.get("VERCEL") else os.path.join(BASE_DIR, "uploads")
    UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER", os.path.join(_upload_base, "materials"))
    ASSIGNMENT_UPLOAD = os.environ.get("ASSIGNMENT_UPLOAD", os.path.join(_upload_base, "assignments"))
    ANNOUNCEMENT_UPLOAD = os.environ.get("ANNOUNCEMENT_UPLOAD", os.path.join(_upload_base, "announcements"))
    CLASSROOM_NOTES_UPLOAD = os.environ.get("CLASSROOM_NOTES_UPLOAD", os.path.join(_upload_base, "classroom_notes"))
    SUBMISSION_UPLOAD = os.environ.get("SUBMISSION_UPLOAD", os.path.join(_upload_base, "submissions"))
    AVATAR_UPLOAD = os.environ.get("AVATAR_UPLOAD", os.path.join(_upload_base, "avatars"))
    REPORT_CARD_ASSETS_UPLOAD = os.environ.get(
        "REPORT_CARD_ASSETS_UPLOAD", os.path.join(_upload_base, "report_card_assets")
    )
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16 MB
    ALLOWED_EXTENSIONS = {"pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "txt", "png", "jpg", "jpeg", "webp"}
    SUBMISSION_ALLOWED_EXTENSIONS = {"pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "jpg", "jpeg", "png"}
    SUBMISSION_ALLOW_ZIP = os.environ.get("SUBMISSION_ALLOW_ZIP", "0") == "1"
    SUBMISSION_MAX_BYTES = int(os.environ.get("SUBMISSION_MAX_BYTES", str(15 * 1024 * 1024)))
    SUBMISSION_MAX_TOTAL_BYTES = int(os.environ.get("SUBMISSION_MAX_TOTAL_BYTES", str(25 * 1024 * 1024)))
    AVATAR_ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
    AVATAR_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
    REPORT_CARD_ASSET_MAX_BYTES = 2 * 1024 * 1024  # 2 MB

    # ── Mail ───────────────────────────────────────────────────────
    MAIL_SERVER = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
    MAIL_PORT = int(os.environ.get("MAIL_PORT", 587))
    MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "true").lower() == "true"
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
    MAIL_DEFAULT_SENDER = os.environ.get("MAIL_DEFAULT_SENDER", "noreply@edumanage.zm")

    # ── Rate Limiting ──────────────────────────────────────────────
    RATELIMIT_STORAGE_URI = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")

    # ── Lipila Payment Gateway Configuration (ZMW) ─────────────────
    LIPILA_ENV = os.environ.get("LIPILA_ENV", "sandbox").lower()
    LIPILA_SANDBOX_URL = os.environ.get("LIPILA_SANDBOX_URL", "https://api.lipila.dev/api/v1")
    LIPILA_LIVE_URL = os.environ.get("LIPILA_LIVE_URL", "https://api.lipila.io/api/v1")
    LIPILA_API_KEY = os.environ.get("LIPILA_API_KEY", "").strip()
    LIPILA_WEBHOOK_SECRET = os.environ.get("LIPILA_WEBHOOK_SECRET", "").strip()
    LIPILA_CALLBACK_URL = os.environ.get("LIPILA_CALLBACK_URL", "").strip()
    LIPILA_CURRENCY = os.environ.get("LIPILA_CURRENCY", "ZMW")

    # Sandbox simulator is ONLY allowed in non-production environments when no live API key is set
    LIPILA_SIMULATOR_ENABLED = (
        not IS_PRODUCTION
        and LIPILA_ENV != "production"
        and not bool(LIPILA_API_KEY)
    )

    # ── SaaS Plans & Pricing Catalogue (ZMW) ───────────────────────
    PLAN_LIMITS = {
        "free":       {"students": 50,    "teachers": 5},
        "starter":    {"students": 250,   "teachers": 25},
        "growth":     {"students": 1000,  "teachers": 100},
        "enterprise": {"students": 10000, "teachers": 1000},
    }

    # Authoritative monthly included SMS credit allowances per plan (Stage 8A)
    PLAN_SMS_ALLOWANCES = {
        "free":       100,
        "starter":    500,
        "growth":     2000,
        "enterprise": 5000,
    }

    PLAN_FEATURES = {
        "free": [
            "Up to 50 students & 5 teachers",
            "Attendance & Basic Results",
            "14-day trial of full platform",
        ],
        "starter": [
            "Up to 250 students & 25 teachers",
            "Lipila Mobile Money & Card Fee Collection",
            "PDF Report Cards & Receipts",
            "Parent & Student Portals",
        ],
        "growth": [
            "Up to 1,000 students & 100 teachers",
            "Everything in Starter",
            "School Performance Analytics",
            "Automated Fee Reminders & Announcements",
        ],
        "enterprise": [
            "Unlimited students & teachers (10,000+)",
            "Everything in Growth",
            "Dedicated Priority Support & Custom Branding",
            "Multi-campus & Custom SLA",
        ],
    }

    PLAN_PRICES = {
        "free": {
            "name": "Free Trial",
            "currency": "ZMW",
            "amount_monthly": 0.0,
            "amount_yearly": 0.0,
        },
        "starter": {
            "name": "Starter",
            "currency": "ZMW",
            "amount_monthly": 450.0,
            "amount_yearly": 4500.0,
        },
        "growth": {
            "name": "Growth",
            "currency": "ZMW",
            "amount_monthly": 950.0,
            "amount_yearly": 9500.0,
        },
        "enterprise": {
            "name": "Enterprise",
            "currency": "ZMW",
            "amount_monthly": 2200.0,
            "amount_yearly": 22000.0,
        },
    }

    # Alias kept for backward compatibility with existing templates/helpers
    STRIPE_PRICES = PLAN_PRICES
