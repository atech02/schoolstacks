"""
app.py — SaaS application factory
"""
import os
import logging
from flask import Flask, jsonify, redirect, render_template, send_from_directory, request, url_for
from flask_login import current_user
from werkzeug.security import generate_password_hash
from config import Config, EnvironmentConfigurationError, VALID_APP_ENVS
from extensions import db, migrate, login_manager, csrf, limiter, mail
from models import User, School
from tenant import init_tenant
from migrations_helper import ensure_schema_columns

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def create_app(config_class=Config):
    app = Flask(__name__)
    if isinstance(config_class, dict):
        app.config.from_object(Config)
        app.config.update(config_class)
    else:
        app.config.from_object(config_class)

    # ── Extensions ────────────────────────────────────────────────
    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)
    mail.init_app(app)

    login_manager.login_view = "auth.login"
    login_manager.login_message_category = "warning"

    @login_manager.unauthorized_handler
    def handle_unauthorized():
        if request.path.startswith("/api/") or request.path.startswith("/superadmin/api/"):
            return jsonify({
                "error": "Authentication required. Please sign in again.",
                "code": "AUTH_REQUIRED",
            }), 401
        return redirect(url_for("auth.login", next=request.url))

    @login_manager.user_loader
    def load_user(user_id):
        try:
            return db.session.get(User, int(user_id))
        except (TypeError, ValueError):
            return None

    # ── Multi-tenant middleware ────────────────────────────────────
    init_tenant(app)

    # ── Security & Cache headers for private/payment responses ────
    @app.after_request
    def set_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        origin = request.headers.get("Origin", "")
        if origin in ("http://localhost:5173", "http://127.0.0.1:5173"):
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-CSRFToken"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        if (
            current_user.is_authenticated
            or request.path.startswith("/api")
            or request.path.startswith("/billing")
            or request.path.startswith("/admin")
            or request.path.startswith("/teacher")
            or request.path.startswith("/student")
            or request.path.startswith("/parent")
            or request.path.startswith("/superadmin")
        ):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        return response

    # ── Blueprints ────────────────────────────────────────────────
    from blueprints.onboarding import onboarding
    from blueprints.billing    import billing
    from blueprints.superadmin import superadmin
    from blueprints.auth       import auth
    from blueprints.admin      import admin
    from blueprints.teacher    import teacher
    from blueprints.student    import student
    from blueprints.parent     import parent
    from blueprints.api        import api
    from blueprints.library    import library
    from blueprints.boarding   import boarding
    from blueprints.staff_roll_call import staff_roll_call

    app.register_blueprint(onboarding)
    app.register_blueprint(billing)
    app.register_blueprint(superadmin)
    app.register_blueprint(auth)
    app.register_blueprint(admin)
    app.register_blueprint(teacher)
    app.register_blueprint(student)
    app.register_blueprint(parent)
    app.register_blueprint(api)
    app.register_blueprint(library)
    app.register_blueprint(boarding)
    app.register_blueprint(staff_roll_call)

    # ── React SPA static assets, root images & client-side route handler ──
    react_dist_dir = os.path.join(app.root_path, "frontend", "dist")
    root_images_dir = os.path.join(app.root_path, "images")

    @app.route("/assets/<path:filename>")
    def react_assets(filename):
        return send_from_directory(os.path.join(react_dist_dir, "assets"), filename)

    @app.route("/images/<path:filename>")
    def project_images(filename):
        return send_from_directory(root_images_dir, filename)

    @app.before_request
    def serve_react_spa():
        if app.config.get("TESTING"):
            return None
        if request.method != "GET":
            return None
        index_html = os.path.join(react_dist_dir, "index.html")
        if not os.path.isfile(index_html):
            return None

        path = request.path
        passthrough_prefixes = (
            "/api/",
            "/static/",
            "/assets/",
            "/images/",
            "/health",
            "/manifest.json",
            "/sw.js",
            "/offline",
            "/s/",
            "/verify/",
            "/admin/download/",
            "/student/report-card/",
            "/billing/webhook/",
        )
        if any(path.startswith(p) for p in passthrough_prefixes):
            return None

        resp = send_from_directory(react_dist_dir, "index.html")
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return resp

    # ── Global API Error Handlers ─────────────────────────────────
    from werkzeug.exceptions import HTTPException

    @app.errorhandler(HTTPException)
    def handle_http_exception(e):
        if request.path.startswith("/api/") or request.is_json or "application/json" in request.headers.get("Accept", ""):
            response = jsonify({
                "success": False,
                "error": e.description or e.name,
                "message": e.description or e.name,
                "code": f"HTTP_{e.code}",
            })
            response.status_code = e.code
            return response
        return e

    @app.errorhandler(Exception)
    def handle_generic_exception(e):
        logger.exception("Unhandled server exception at %s: %s", request.path, str(e))
        try:
            db.session.rollback()
        except Exception:
            pass

        if request.path.startswith("/api/") or request.is_json or "application/json" in request.headers.get("Accept", ""):
            response = jsonify({
                "success": False,
                "error": "Internal server error",
                "message": "A server error occurred while processing your request. Please try again or contact support if the problem persists.",
                "code": "INTERNAL_SERVER_ERROR",
            })
            response.status_code = 500
            return response
        raise e

    # ── Health check & PWA root routes ────────────────────────────
    @app.route("/health")
    def health():
        return jsonify({
            "status": "healthy",
            "service": "edumanage-saas",
            "lipila_env": app.config.get("LIPILA_ENV", "sandbox"),
            "simulator_enabled": bool(app.config.get("LIPILA_SIMULATOR_ENABLED", False)),
        }), 200

    @app.route("/manifest.json")
    def manifest():
        return send_from_directory(
            os.path.join(app.root_path, "static"),
            "manifest.json",
            mimetype="application/manifest+json",
        )

    @app.route("/sw.js")
    def service_worker():
        resp = send_from_directory(
            os.path.join(app.root_path, "static"),
            "sw.js",
            mimetype="application/javascript",
        )
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Service-Worker-Allowed"] = "/"
        return resp

    @app.route("/offline")
    def offline():
        return render_template("offline.html")

    # ── Upload directories ─────────────────────────────────────────
    for folder in [
        app.config["UPLOAD_FOLDER"],
        app.config["ASSIGNMENT_UPLOAD"],
        app.config["ANNOUNCEMENT_UPLOAD"],
    ]:
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            pass

    # ── DB init, non-destructive column migrations + superadmin ───
    # Safety guards (WP-8C-3):
    # - Production NEVER runs db.create_all() or ensure_schema_columns() automatically.
    # - Staging disables automatic schema sync by default; requires explicit
    #   STAGING_ALLOW_AUTO_SCHEMA_SYNC=1 AND verified STAGING_DATABASE_URL source.
    # - Conflicting environment flags fail safely before touching any database.
    run_schema_sync = should_run_auto_schema_sync(app)

    with app.app_context():
        if run_schema_sync:
            db.create_all()
            ensure_schema_columns(db)
        else:
            logger.info(
                "Automatic schema sync skipped on startup (app_env=%s, is_production=%s, is_staging=%s).",
                app.config.get("APP_ENV"),
                bool(app.config.get("IS_PRODUCTION")),
                bool(app.config.get("IS_STAGING")),
            )
        _create_superadmin(app)

    # ── Scheduler (disabled in TESTING and by default in staging) ─
    if should_start_scheduler(app):
        _start_scheduler(app)
    else:
        logger.info(
            "Background scheduler not started (app_env=%s, testing=%s, enable_scheduler=%s).",
            app.config.get("APP_ENV"),
            bool(app.config.get("TESTING")),
            bool(app.config.get("ENABLE_SCHEDULER")),
        )

    return app


def _validate_app_environment_consistency(app) -> tuple[str, bool, bool]:
    """Verify APP_ENV, IS_PRODUCTION, and IS_STAGING do not contradict each other."""
    app_env = str(app.config.get("APP_ENV") or app.config.get("ENV") or "development").strip().lower()
    if app_env not in VALID_APP_ENVS:
        raise EnvironmentConfigurationError(f"Invalid APP_ENV '{app_env}'.")
    is_prod = bool(app.config.get("IS_PRODUCTION"))
    is_staging = bool(app.config.get("IS_STAGING"))

    if is_prod and is_staging:
        raise EnvironmentConfigurationError("Conflicting config: IS_PRODUCTION and IS_STAGING cannot both be True.")
    if app_env == "development" and is_prod:
        raise EnvironmentConfigurationError("Conflicting config: APP_ENV='development' cannot have IS_PRODUCTION=True.")
    if app_env == "development" and is_staging:
        raise EnvironmentConfigurationError("Conflicting config: APP_ENV='development' cannot have IS_STAGING=True.")
    if app_env == "staging" and is_prod:
        raise EnvironmentConfigurationError("Conflicting config: APP_ENV='staging' cannot have IS_PRODUCTION=True.")
    if app_env == "production" and is_staging:
        raise EnvironmentConfigurationError("Conflicting config: APP_ENV='production' cannot have IS_STAGING=True.")

    return app_env, (is_prod or app_env == "production"), (is_staging or app_env == "staging")


def should_run_auto_schema_sync(app) -> bool:
    """
    Determine whether startup may run db.create_all() and ensure_schema_columns().
    - Production: NEVER automatic (returns False, except isolated SQLite unit tests).
    - Staging: disabled by default; requires explicit STAGING_ALLOW_AUTO_SCHEMA_SYNC=True
      AND DATABASE_URL_SOURCE == 'STAGING_DATABASE_URL'. AUTO_SCHEMA_SYNC cannot enable staging sync.
    - Development: controlled by AUTO_SCHEMA_SYNC (defaults to True when unset).
    """
    app_env, is_prod, is_staging = _validate_app_environment_consistency(app)
    db_uri = str(app.config.get("SQLALCHEMY_DATABASE_URI") or "")

    # Isolated local SQLite unit tests always initialize their ephemeral in-memory/temp schema
    if app.config.get("TESTING") and db_uri.startswith("sqlite:"):
        return True

    if is_prod:
        return False

    if is_staging:
        allow_staging_sync = bool(app.config.get("STAGING_ALLOW_AUTO_SCHEMA_SYNC"))
        db_source = str(app.config.get("DATABASE_URL_SOURCE") or "")
        if not allow_staging_sync:
            return False
        if app_env != "staging" or db_source != "STAGING_DATABASE_URL":
            raise EnvironmentConfigurationError(
                "Refusing staging schema sync: environment must be unambiguously 'staging' "
                "with STAGING_DATABASE_URL selected."
            )
        return True

    auto_sync = app.config.get("AUTO_SCHEMA_SYNC")
    return True if auto_sync is None else bool(auto_sync)


def should_start_scheduler(app) -> bool:
    """
    Determine whether the background scheduler may start on app initialization.
    - Disabled when TESTING=True.
    - Disabled by default in staging unless explicitly opted in via ENABLE_SCHEDULER=true.
    """
    _, _, is_staging = _validate_app_environment_consistency(app)
    if app.config.get("TESTING"):
        return False
    enable_flag = app.config.get("ENABLE_SCHEDULER")
    if enable_flag is None:
        return not is_staging
    return bool(enable_flag)


logger = logging.getLogger(__name__)


def _create_superadmin(app):
    """
    Secure bootstrap for the initial Platform Super Administrator account.
    - Idempotent: Does not overwrite or recreate if a superadmin account already exists.
    - Secure: Reads initial email and password strictly from server-side environment variables.
    - Email is normalized to lowercase and trimmed.
    - Password is never stored in plain text; hashed using werkzeug generate_password_hash.
    - Initial superadmin is flagged with must_change_password=True to require a password update on first login.
    - In production, if SUPERADMIN_PASSWORD (or legacy ADMIN_PASSWORD) is missing, account creation
      is skipped with explicit setup instructions rather than creating an insecure default account.
    """
    from sqlalchemy import inspect as sa_inspect

    # Guard against pre-migration startup (e.g., `flask db upgrade` on an empty staging DB):
    # inspect table readiness first without catching/swallowing genuine connectivity errors.
    inspector = sa_inspect(db.engine)
    if not inspector.has_table(User.__tablename__):
        logger.info(
            "Skipping initial superadmin bootstrap: table '%s' does not exist yet (awaiting migrations).",
            User.__tablename__,
        )
        return

    sa_email = (
        os.environ.get("SUPERADMIN_EMAIL")
        or app.config.get("SUPERADMIN_EMAIL")
        or "superadmin@edumanage.zm"
    ).strip().lower()

    existing_sa = User.query.filter_by(role="superadmin").first()
    if existing_sa:
        if not existing_sa.email and sa_email:
            existing_sa.email = sa_email
            db.session.commit()
        return

    sa_password = os.environ.get("SUPERADMIN_PASSWORD") or os.environ.get("ADMIN_PASSWORD")

    if not sa_password:
        if app.config.get("TESTING"):
            sa_password = "SuperAdmin123!"
        else:
            logger.warning(
                "[SETUP REQUIRED] SUPERADMIN_PASSWORD environment variable is not configured. "
                "Initial Super Administrator bootstrap was safely skipped. "
                "To bootstrap the superadmin account, configure SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD in your Vercel or server environment."
            )
            return

    sa = User(
        school_id=None,
        username="superadmin",
        email=sa_email,
        password_hash=generate_password_hash(sa_password),
        role="superadmin",
        is_verified=True,
        must_change_password=True,
    )
    db.session.add(sa)
    db.session.commit()
    logger.info("[SECURITY] Initial Super Administrator account '%s' created with must_change_password requirement.", sa_email)


def _start_scheduler(app):
    try:
        from apscheduler.schedulers.background import BackgroundScheduler

        def run_fee_reminders():
            with app.app_context():
                from utils import check_fee_reminders
                check_fee_reminders()

        scheduler = BackgroundScheduler()
        scheduler.add_job(run_fee_reminders, "interval", weeks=1)
        scheduler.start()
    except ImportError:
        pass
    except Exception:
        pass


if __name__ == "__main__":
    application = create_app()
    port = int(os.environ.get("PORT", 5000))
    application.run(host="0.0.0.0", port=port, debug=application.config.get("DEBUG", False))
