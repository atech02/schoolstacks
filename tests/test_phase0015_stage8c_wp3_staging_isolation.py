"""
Stage 8C / WP-8C-3 — Staging Environment Isolation Safeguards Tests.

Covers:
1. Explicit APP_ENV=staging selects STAGING_DATABASE_URL and normalizes PostgreSQL schemes.
2. APP_ENV=staging without STAGING_DATABASE_URL fails safely with EnvironmentConfigurationError (no secret leakage).
3. APP_ENV=staging with DATABASE_URL set and STAGING_DATABASE_URL unset NEVER falls back to DATABASE_URL.
4. Production (APP_ENV=production, FLASK_ENV=production, VERCEL_ENV=production, K_SERVICE) retains DATABASE_URL behavior.
5. Production never runs db.create_all() or ensure_schema_columns() automatically in create_app().
6. Staging disables db.create_all() and ensure_schema_columns() by default.
7. Staging allows schema sync ONLY with explicit STAGING_ALLOW_AUTO_SCHEMA_SYNC=True AND DATABASE_URL_SOURCE=='STAGING_DATABASE_URL'.
8. Conflicting environment declarations fail safely with EnvironmentConfigurationError.
9. Development retains expected local SQLite / dev behavior.
10. Staging disables background scheduler by default and honors explicit ENABLE_SCHEDULER=true.
11. Existing SMS_DRY_RUN=True and SMS_ENABLED=False defaults remain preserved.
12. EnvironmentConfigurationError messages never expose raw database URLs or credentials.
"""
import importlib
from unittest.mock import MagicMock

import pytest

import app as app_module
import config as config_module
from config import (
    EnvironmentConfigurationError,
    normalize_database_url,
    resolve_app_env,
    resolve_database_url,
)


_ENV_KEYS = (
    "APP_ENV",
    "FLASK_ENV",
    "VERCEL_ENV",
    "VERCEL",
    "K_SERVICE",
    "DATABASE_URL",
    "STAGING_DATABASE_URL",
    "AUTO_SCHEMA_SYNC",
    "STAGING_ALLOW_AUTO_SCHEMA_SYNC",
    "ENABLE_SCHEDULER",
    "SMS_ENABLED",
    "SMS_DRY_RUN",
)


def _reload_config_with_env(monkeypatch, env_vars: dict[str, str]):
    """Reload config.py in isolation without reading the local .env file."""
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, val in env_vars.items():
        monkeypatch.setenv(key, val)
    return importlib.reload(config_module)


def _restore_default_config(monkeypatch):
    """Restore config module to safe SQLite development state after reload tests."""
    _reload_config_with_env(
        monkeypatch,
        {"APP_ENV": "development", "DATABASE_URL": "sqlite:///:memory:"},
    )


# ──────────────────────────────────────────────────────────────────────
# 1–4. Environment selection & STAGING_DATABASE_URL isolation
# ──────────────────────────────────────────────────────────────────────


def test_staging_selects_staging_database_url_and_normalizes_scheme():
    env = {
        "APP_ENV": "staging",
        "STAGING_DATABASE_URL": "postgres://staging_user:staging_pass@staging-host.example/staging_db?sslmode=require",
        "DATABASE_URL": "postgresql://prod_user:prod_pass@prod-host.example/prod_db",
    }
    resolved_env = resolve_app_env(env)
    uri, source = resolve_database_url(resolved_env, env)

    assert resolved_env == "staging"
    assert source == "STAGING_DATABASE_URL"
    assert uri == "postgresql+psycopg://staging_user:staging_pass@staging-host.example/staging_db?sslmode=require"
    assert "prod-host.example" not in uri


def test_staging_missing_staging_database_url_fails_safely():
    env = {"APP_ENV": "staging"}
    assert resolve_app_env(env) == "staging"

    with pytest.raises(EnvironmentConfigurationError) as exc_info:
        resolve_database_url("staging", env)

    msg = str(exc_info.value)
    assert "STAGING_DATABASE_URL" in msg
    assert "DATABASE_URL" in msg


def test_staging_never_falls_back_to_database_url_and_never_leaks_credentials():
    secret_prod_url = "postgresql://prod_admin:ULTRA_SECRET_PROD_PW@prod-neon.example/schoolstacks"
    env = {
        "APP_ENV": "staging",
        "DATABASE_URL": secret_prod_url,
    }
    with pytest.raises(EnvironmentConfigurationError) as exc_info:
        resolve_database_url(resolve_app_env(env), env)

    msg = str(exc_info.value)
    assert "STAGING_DATABASE_URL" in msg
    assert "ULTRA_SECRET_PROD_PW" not in msg
    assert "prod-neon.example" not in msg
    assert secret_prod_url not in msg


def test_production_retains_database_url_contract_across_all_signals():
    prod_url = "postgresql://prod_user:pass@prod-host.example/prod_db"
    for env_signals in (
        {"APP_ENV": "production", "DATABASE_URL": prod_url},
        {"FLASK_ENV": "production", "DATABASE_URL": prod_url},
        {"VERCEL_ENV": "production", "DATABASE_URL": prod_url},
        {"K_SERVICE": "schoolstacks-web", "DATABASE_URL": prod_url},
    ):
        resolved_env = resolve_app_env(env_signals)
        uri, source = resolve_database_url(resolved_env, env_signals)
        assert resolved_env == "production"
        assert source == "DATABASE_URL"
        assert uri == "postgresql+psycopg://prod_user:pass@prod-host.example/prod_db"


def test_normalize_database_url_handles_postgres_variants_and_sqlite():
    assert normalize_database_url("postgres://u:p@h/d") == "postgresql+psycopg://u:p@h/d"
    assert normalize_database_url("postgresql://u:p@h/d") == "postgresql+psycopg://u:p@h/d"
    assert normalize_database_url("postgresql+psycopg2://u:p@h/d") == "postgresql+psycopg://u:p@h/d"
    assert normalize_database_url("postgresql+psycopg://u:p@h/d") == "postgresql+psycopg://u:p@h/d"
    assert normalize_database_url("sqlite:///:memory:") == "sqlite:///:memory:"


# ──────────────────────────────────────────────────────────────────────
# 8. Conflicting & invalid environment declarations fail safely
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "conflicting_env",
    [
        {"APP_ENV": "staging", "FLASK_ENV": "production"},
        {"APP_ENV": "development", "FLASK_ENV": "production"},
        {"APP_ENV": "production", "FLASK_ENV": "staging"},
        {"APP_ENV": "staging", "VERCEL_ENV": "production"},
        {"APP_ENV": "development", "VERCEL_ENV": "production"},
        {"APP_ENV": "staging", "K_SERVICE": "edumanage-prod"},
        {"APP_ENV": "development", "K_SERVICE": "edumanage-prod"},
        {"FLASK_ENV": "staging", "VERCEL_ENV": "production"},
        {"FLASK_ENV": "development", "K_SERVICE": "edumanage-prod"},
        {"APP_ENV": "qa"},
        {"FLASK_ENV": "unknown"},
    ],
)
def test_conflicting_or_invalid_environment_declarations_fail_safely(conflicting_env):
    with pytest.raises(EnvironmentConfigurationError):
        resolve_app_env(conflicting_env)


def test_vercel_preview_with_explicit_staging_is_allowed():
    env = {
        "APP_ENV": "staging",
        "VERCEL_ENV": "preview",
        "STAGING_DATABASE_URL": "sqlite:///:memory:",
    }
    assert resolve_app_env(env) == "staging"
    uri, source = resolve_database_url("staging", env)
    assert uri == "sqlite:///:memory:"
    assert source == "STAGING_DATABASE_URL"


def test_vercel_preview_without_app_env_defaults_to_development():
    env = {"VERCEL_ENV": "preview"}
    assert resolve_app_env(env) == "development"


# ──────────────────────────────────────────────────────────────────────
# Config reload tests (staging, production, development, SMS defaults)
# ──────────────────────────────────────────────────────────────────────


def test_config_reload_staging_sets_expected_flags_and_preserves_sms_defaults(monkeypatch):
    try:
        reloaded = _reload_config_with_env(
            monkeypatch,
            {
                "APP_ENV": "staging",
                "STAGING_DATABASE_URL": "sqlite:///:memory:",
            },
        )
        cfg = reloaded.Config
        assert cfg.APP_ENV == "staging"
        assert cfg.IS_STAGING is True
        assert cfg.IS_PRODUCTION is False
        assert cfg.DATABASE_URL_SOURCE == "STAGING_DATABASE_URL"
        assert cfg.SQLALCHEMY_DATABASE_URI == "sqlite:///:memory:"
        assert cfg.STAGING_ALLOW_AUTO_SCHEMA_SYNC is False
        assert cfg.ENABLE_SCHEDULER is False
        assert cfg.SMS_DRY_RUN is True
        assert cfg.SMS_ENABLED is False
    finally:
        _restore_default_config(monkeypatch)


def test_config_reload_staging_fails_when_staging_db_url_missing(monkeypatch):
    try:
        # importlib.reload rebinds EnvironmentConfigurationError before raising it,
        # so catch RuntimeError and verify class identity + safe message.
        with pytest.raises(RuntimeError) as exc_info:
            _reload_config_with_env(
                monkeypatch,
                {
                    "APP_ENV": "staging",
                    "DATABASE_URL": "postgresql://prod_user:secret@prod.example/db",
                },
            )
        assert exc_info.value.__class__.__name__ == "EnvironmentConfigurationError"
        assert "STAGING_DATABASE_URL" in str(exc_info.value)
        assert "secret" not in str(exc_info.value)
        assert "prod.example" not in str(exc_info.value)
    finally:
        _restore_default_config(monkeypatch)


def test_config_reload_development_defaults(monkeypatch):
    try:
        reloaded = _reload_config_with_env(monkeypatch, {})
        cfg = reloaded.Config
        assert cfg.APP_ENV == "development"
        assert cfg.IS_PRODUCTION is False
        assert cfg.IS_STAGING is False
        assert cfg.DATABASE_URL_SOURCE == "SQLITE_DEFAULT"
        assert cfg.SQLALCHEMY_DATABASE_URI.startswith("sqlite:///")
        assert cfg.ENABLE_SCHEDULER is True
        assert cfg.SMS_DRY_RUN is True
        assert cfg.SMS_ENABLED is False
    finally:
        _restore_default_config(monkeypatch)


# ──────────────────────────────────────────────────────────────────────
# 5–7, 9–10. create_app() DB init & scheduler isolation safeguards
# ──────────────────────────────────────────────────────────────────────


def _mock_startup_side_effects(monkeypatch):
    create_all_mock = MagicMock()
    ensure_cols_mock = MagicMock()
    superadmin_mock = MagicMock()
    scheduler_mock = MagicMock()

    monkeypatch.setattr(app_module.db, "create_all", create_all_mock)
    monkeypatch.setattr(app_module, "ensure_schema_columns", ensure_cols_mock)
    monkeypatch.setattr(app_module, "_create_superadmin", superadmin_mock)
    monkeypatch.setattr(app_module, "_start_scheduler", scheduler_mock)

    return create_all_mock, ensure_cols_mock, superadmin_mock, scheduler_mock


def test_production_never_runs_auto_schema_sync_in_create_app(monkeypatch):
    create_all_mock, ensure_cols_mock, _, _ = _mock_startup_side_effects(monkeypatch)

    app_module.create_app(
        {
            "APP_ENV": "production",
            "ENV": "production",
            "IS_PRODUCTION": True,
            "IS_STAGING": False,
            "TESTING": False,
            "AUTO_SCHEMA_SYNC": True,
            "STAGING_ALLOW_AUTO_SCHEMA_SYNC": True,
            "ENABLE_SCHEDULER": False,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "DATABASE_URL_SOURCE": "DATABASE_URL",
        }
    )

    create_all_mock.assert_not_called()
    ensure_cols_mock.assert_not_called()


def test_staging_disables_auto_schema_sync_and_scheduler_by_default(monkeypatch):
    create_all_mock, ensure_cols_mock, _, scheduler_mock = _mock_startup_side_effects(monkeypatch)

    app_module.create_app(
        {
            "APP_ENV": "staging",
            "ENV": "staging",
            "IS_PRODUCTION": False,
            "IS_STAGING": True,
            "TESTING": False,
            "STAGING_ALLOW_AUTO_SCHEMA_SYNC": False,
            "ENABLE_SCHEDULER": False,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
        }
    )

    create_all_mock.assert_not_called()
    ensure_cols_mock.assert_not_called()
    scheduler_mock.assert_not_called()


def test_staging_allows_schema_sync_only_with_explicit_opt_in_and_staging_db_source(monkeypatch):
    create_all_mock, ensure_cols_mock, _, scheduler_mock = _mock_startup_side_effects(monkeypatch)

    app_module.create_app(
        {
            "APP_ENV": "staging",
            "ENV": "staging",
            "IS_PRODUCTION": False,
            "IS_STAGING": True,
            "TESTING": False,
            "STAGING_ALLOW_AUTO_SCHEMA_SYNC": True,
            "ENABLE_SCHEDULER": False,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
        }
    )

    create_all_mock.assert_called_once()
    ensure_cols_mock.assert_called_once()
    scheduler_mock.assert_not_called()


def test_staging_refuses_schema_sync_if_database_source_is_not_staging_database_url(monkeypatch):
    create_all_mock, ensure_cols_mock, _, scheduler_mock = _mock_startup_side_effects(monkeypatch)

    with pytest.raises(EnvironmentConfigurationError):
        app_module.create_app(
            {
                "APP_ENV": "staging",
                "ENV": "staging",
                "IS_PRODUCTION": False,
                "IS_STAGING": True,
                "TESTING": False,
                "STAGING_ALLOW_AUTO_SCHEMA_SYNC": True,
                "ENABLE_SCHEDULER": False,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "DATABASE_URL_SOURCE": "DATABASE_URL",
            }
        )

    create_all_mock.assert_not_called()
    ensure_cols_mock.assert_not_called()
    scheduler_mock.assert_not_called()


def test_staging_honors_explicit_enable_scheduler_true(monkeypatch):
    _, _, _, scheduler_mock = _mock_startup_side_effects(monkeypatch)

    app_module.create_app(
        {
            "APP_ENV": "staging",
            "ENV": "staging",
            "IS_PRODUCTION": False,
            "IS_STAGING": True,
            "TESTING": False,
            "STAGING_ALLOW_AUTO_SCHEMA_SYNC": False,
            "ENABLE_SCHEDULER": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
        }
    )

    scheduler_mock.assert_called_once()


def test_development_retains_auto_schema_sync_and_scheduler_when_not_testing(monkeypatch):
    create_all_mock, ensure_cols_mock, _, scheduler_mock = _mock_startup_side_effects(monkeypatch)

    app_module.create_app(
        {
            "APP_ENV": "development",
            "ENV": "development",
            "IS_PRODUCTION": False,
            "IS_STAGING": False,
            "TESTING": False,
            "AUTO_SCHEMA_SYNC": True,
            "ENABLE_SCHEDULER": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "DATABASE_URL_SOURCE": "SQLITE_DEFAULT",
        }
    )

    create_all_mock.assert_called_once()
    ensure_cols_mock.assert_called_once()
    scheduler_mock.assert_called_once()


def test_create_app_rejects_contradictory_is_production_and_is_staging(monkeypatch):
    create_all_mock, ensure_cols_mock, _, scheduler_mock = _mock_startup_side_effects(monkeypatch)

    with pytest.raises(EnvironmentConfigurationError):
        app_module.create_app(
            {
                "APP_ENV": "staging",
                "IS_PRODUCTION": True,
                "IS_STAGING": True,
                "TESTING": False,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
            }
        )

    create_all_mock.assert_not_called()
    ensure_cols_mock.assert_not_called()
    scheduler_mock.assert_not_called()


# ──────────────────────────────────────────────────────────────────────
# WP8C3-A1: Unmocked empty staging DB migration-loading & superadmin tests
# ──────────────────────────────────────────────────────────────────────


def test_empty_staging_sqlite_db_loads_create_app_without_querying_or_creating_tables(
    tmp_path, monkeypatch
):
    """
    Critical WP8C3-A1 regression test: DO NOT mock _create_superadmin().
    Simulates `flask db upgrade` loading create_app() against a fresh empty staging DB.
    """
    from sqlalchemy import inspect as sa_inspect

    db_file = tmp_path / "empty_staging.db"
    db_uri = f"sqlite:///{db_file.as_posix()}"

    monkeypatch.delenv("SUPERADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    app = app_module.create_app(
        {
            "APP_ENV": "staging",
            "ENV": "staging",
            "IS_PRODUCTION": False,
            "IS_STAGING": True,
            "TESTING": False,
            "STAGING_ALLOW_AUTO_SCHEMA_SYNC": False,
            "ENABLE_SCHEDULER": False,
            "SQLALCHEMY_DATABASE_URI": db_uri,
            "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
        }
    )

    with app.app_context():
        tables = sa_inspect(app_module.db.engine).get_table_names()
        assert tables == []
        app_module.db.engine.dispose()


def test_superadmin_bootstrap_after_users_table_created_idempotent_and_preserves_existing(
    tmp_path, monkeypatch
):
    """
    After migrations establish the `users` table, normal bootstrap creates a single
    superadmin when credentials are configured, does not duplicate, and does not
    unnecessarily alter an existing superadmin with an email.
    """
    from models import User

    db_file = tmp_path / "migrated_staging.db"
    db_uri = f"sqlite:///{db_file.as_posix()}"

    monkeypatch.setenv("SUPERADMIN_EMAIL", "ops-admin@example.com")
    monkeypatch.setenv("SUPERADMIN_PASSWORD", "StrongStagingPass!2026")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    app = app_module.create_app(
        {
            "APP_ENV": "staging",
            "ENV": "staging",
            "IS_PRODUCTION": False,
            "IS_STAGING": True,
            "TESTING": False,
            "STAGING_ALLOW_AUTO_SCHEMA_SYNC": False,
            "ENABLE_SCHEDULER": False,
            "SQLALCHEMY_DATABASE_URI": db_uri,
            "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
        }
    )

    with app.app_context():
        # Simulate Alembic migration creating the users table
        User.__table__.create(bind=app_module.db.engine, checkfirst=True)
        assert User.query.count() == 0

        # First bootstrap creates the superadmin
        app_module._create_superadmin(app)
        admins = User.query.filter_by(role="superadmin").all()
        assert len(admins) == 1
        sa = admins[0]
        assert sa.school_id is None
        assert sa.email == "ops-admin@example.com"
        assert sa.must_change_password is True
        original_hash = sa.password_hash

        # Second bootstrap with different email/password must not duplicate or alter existing account
        monkeypatch.setenv("SUPERADMIN_EMAIL", "other-admin@example.com")
        monkeypatch.setenv("SUPERADMIN_PASSWORD", "DifferentPass!2026")
        app_module._create_superadmin(app)

        admins_after = User.query.filter_by(role="superadmin").all()
        assert len(admins_after) == 1
        assert admins_after[0].email == "ops-admin@example.com"
        assert admins_after[0].password_hash == original_hash
        app_module.db.engine.dispose()


def test_superadmin_missing_credentials_does_not_create_default_password_account(
    tmp_path, monkeypatch
):
    from models import User

    db_file = tmp_path / "no_creds_staging.db"
    db_uri = f"sqlite:///{db_file.as_posix()}"

    monkeypatch.delenv("SUPERADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    app = app_module.create_app(
        {
            "APP_ENV": "staging",
            "ENV": "staging",
            "IS_PRODUCTION": False,
            "IS_STAGING": True,
            "TESTING": False,
            "STAGING_ALLOW_AUTO_SCHEMA_SYNC": False,
            "ENABLE_SCHEDULER": False,
            "SQLALCHEMY_DATABASE_URI": db_uri,
            "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
        }
    )

    with app.app_context():
        User.__table__.create(bind=app_module.db.engine, checkfirst=True)
        app_module._create_superadmin(app)
        assert User.query.filter_by(role="superadmin").count() == 0
        app_module.db.engine.dispose()


def test_superadmin_bootstrap_does_not_swallow_genuine_database_connectivity_errors(
    tmp_path, monkeypatch
):
    from sqlalchemy.exc import OperationalError
    import sqlalchemy

    db_file = tmp_path / "conn_err_staging.db"
    db_uri = f"sqlite:///{db_file.as_posix()}"

    def _boom_inspect(_engine):
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(sqlalchemy, "inspect", _boom_inspect)

    with pytest.raises(OperationalError):
        app_module.create_app(
            {
                "APP_ENV": "staging",
                "ENV": "staging",
                "IS_PRODUCTION": False,
                "IS_STAGING": True,
                "TESTING": False,
                "STAGING_ALLOW_AUTO_SCHEMA_SYNC": False,
                "ENABLE_SCHEDULER": False,
                "SQLALCHEMY_DATABASE_URI": db_uri,
                "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
                "SQLALCHEMY_ENGINE_OPTIONS": {},
            }
        )


# ──────────────────────────────────────────────────────────────────────
# WP8C3-A3: Complete contradictory environment matrix in create_app()
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad_cfg",
    [
        {"APP_ENV": "development", "IS_PRODUCTION": True, "IS_STAGING": False},
        {"APP_ENV": "development", "IS_PRODUCTION": False, "IS_STAGING": True},
        {"APP_ENV": "staging", "IS_PRODUCTION": True, "IS_STAGING": False},
        {"APP_ENV": "production", "IS_PRODUCTION": False, "IS_STAGING": True},
        {"APP_ENV": "staging", "IS_PRODUCTION": True, "IS_STAGING": True},
        {"APP_ENV": "production", "IS_PRODUCTION": True, "IS_STAGING": True},
        {"APP_ENV": "development", "IS_PRODUCTION": True, "IS_STAGING": True},
    ],
)
def test_create_app_rejects_every_contradictory_environment_combination(bad_cfg, monkeypatch):
    create_all_mock, ensure_cols_mock, _, scheduler_mock = _mock_startup_side_effects(monkeypatch)
    cfg = {
        "TESTING": False,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
        **bad_cfg,
    }
    with pytest.raises(EnvironmentConfigurationError):
        app_module.create_app(cfg)

    create_all_mock.assert_not_called()
    ensure_cols_mock.assert_not_called()
    scheduler_mock.assert_not_called()


# ──────────────────────────────────────────────────────────────────────
# WP8C3-A4: AUTO_SCHEMA_SYNC policy across development, staging, prod
# ──────────────────────────────────────────────────────────────────────


def test_development_auto_schema_sync_respects_true_and_false(monkeypatch):
    create_all_mock, ensure_cols_mock, _, _ = _mock_startup_side_effects(monkeypatch)

    app_module.create_app(
        {
            "APP_ENV": "development",
            "ENV": "development",
            "IS_PRODUCTION": False,
            "IS_STAGING": False,
            "TESTING": False,
            "AUTO_SCHEMA_SYNC": False,
            "ENABLE_SCHEDULER": False,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "DATABASE_URL_SOURCE": "SQLITE_DEFAULT",
        }
    )
    create_all_mock.assert_not_called()
    ensure_cols_mock.assert_not_called()

    app_module.create_app(
        {
            "APP_ENV": "development",
            "ENV": "development",
            "IS_PRODUCTION": False,
            "IS_STAGING": False,
            "TESTING": False,
            "AUTO_SCHEMA_SYNC": True,
            "ENABLE_SCHEDULER": False,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "DATABASE_URL_SOURCE": "SQLITE_DEFAULT",
        }
    )
    create_all_mock.assert_called_once()
    ensure_cols_mock.assert_called_once()


def test_auto_schema_sync_cannot_independently_enable_staging_sync(monkeypatch):
    create_all_mock, ensure_cols_mock, _, _ = _mock_startup_side_effects(monkeypatch)

    app_module.create_app(
        {
            "APP_ENV": "staging",
            "ENV": "staging",
            "IS_PRODUCTION": False,
            "IS_STAGING": True,
            "TESTING": False,
            "AUTO_SCHEMA_SYNC": True,
            "STAGING_ALLOW_AUTO_SCHEMA_SYNC": False,
            "ENABLE_SCHEDULER": False,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "DATABASE_URL_SOURCE": "STAGING_DATABASE_URL",
        }
    )
    create_all_mock.assert_not_called()
    ensure_cols_mock.assert_not_called()


def test_config_reload_auto_schema_sync_defaults_by_environment(monkeypatch):
    try:
        dev_cfg = _reload_config_with_env(monkeypatch, {"APP_ENV": "development"}).Config
        assert dev_cfg.AUTO_SCHEMA_SYNC is True

        dev_off_cfg = _reload_config_with_env(
            monkeypatch, {"APP_ENV": "development", "AUTO_SCHEMA_SYNC": "0"}
        ).Config
        assert dev_off_cfg.AUTO_SCHEMA_SYNC is False

        staging_cfg = _reload_config_with_env(
            monkeypatch,
            {"APP_ENV": "staging", "STAGING_DATABASE_URL": "sqlite:///:memory:"},
        ).Config
        assert staging_cfg.AUTO_SCHEMA_SYNC is False
        assert staging_cfg.STAGING_ALLOW_AUTO_SCHEMA_SYNC is False
    finally:
        _restore_default_config(monkeypatch)


# ──────────────────────────────────────────────────────────────────────
# WP8C3-A2: .env.example safe SMS defaults & tracked staging docs
# ──────────────────────────────────────────────────────────────────────


def test_env_example_and_tracked_staging_docs_have_safe_defaults_and_no_live_tokens():
    import os
    import re

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_example_path = os.path.join(repo_root, ".env.example")
    staging_doc_path = os.path.join(repo_root, "docs", "STAGING_ENVIRONMENT.md")

    assert os.path.isfile(env_example_path)
    assert os.path.isfile(staging_doc_path)

    with open(env_example_path, "r", encoding="utf-8") as f:
        env_text = f.read()

    kv = {}
    for line in env_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        assert k not in kv, f"Duplicate key in .env.example: {k}"
        kv[k] = v

    assert kv.get("SMS_ENABLED", "").lower() == "false"
    assert kv.get("SMS_DRY_RUN", "").lower() == "true"
    assert kv.get("SPINDLE_SMS_BASE_URL") == "https://sms.spindlesoftware.com/api"
    assert not re.fullmatch(r"[0-9a-fA-F]{32,}", kv.get("SPINDLE_SMS_API_KEY", ""))

    with open(staging_doc_path, "r", encoding="utf-8") as f:
        doc_text = f.read()

    for required_term in (
        "APP_ENV",
        "STAGING_DATABASE_URL",
        "STAGING_ALLOW_AUTO_SCHEMA_SYNC",
        "AUTO_SCHEMA_SYNC",
        "ENABLE_SCHEDULER",
        "SMS_ENABLED=false",
        "SMS_DRY_RUN=true",
        "BLOB_READ_WRITE_TOKEN",
    ):
        assert required_term in doc_text
