# SchoolStacks Staging Environment & Isolation Guide (WP-8C-3)

This document defines the environment selection, database isolation, schema synchronization, scheduler, superadmin bootstrap, SMS safety, and private Blob storage rules implemented for SchoolStacks staging environments.

> **Security rule:** Never commit real credentials, API keys, webhook secrets, Blob tokens, or live database URLs into the repository. Supply all secrets through local `.env` (gitignored) or deployment environment variables (e.g., Vercel Project Settings -> Environment Variables).

---

## 1. Environment Selection & Precedence (`APP_ENV` / `FLASK_ENV`)

Supported environment values (`VALID_APP_ENVS`):

- `development`
- `staging`
- `production`

Resolution rules in `config.resolve_app_env()`:

1. **Invalid values fail safely:** Any unrecognized `APP_ENV` or `FLASK_ENV` raises `EnvironmentConfigurationError` immediately.
2. **Contradictory declarations fail safely:**
   - `APP_ENV` conflicting with `FLASK_ENV` (e.g., `APP_ENV=staging` + `FLASK_ENV=production`) raises `EnvironmentConfigurationError`.
   - Production platform signals (`VERCEL_ENV=production` or non-empty `K_SERVICE`) combined with `APP_ENV` or `FLASK_ENV` set to `development` or `staging` raise `EnvironmentConfigurationError`.
   - Programmatic overrides in `create_app()` that contradict `APP_ENV`, `IS_PRODUCTION`, and `IS_STAGING` (including `APP_ENV=development` with `IS_PRODUCTION=True` or `IS_STAGING=True`, or `IS_PRODUCTION=True` with `IS_STAGING=True`) raise `EnvironmentConfigurationError`.
3. **Production compatibility:** Deployments setting `FLASK_ENV=production`, `VERCEL_ENV=production`, or `K_SERVICE` continue to resolve to `production` without requiring `APP_ENV`.
4. **Vercel preview deployments:** `VERCEL_ENV=preview` resolves to `development` unless `APP_ENV=staging` is explicitly set.
5. **Default:** If no environment variable or production platform signal is set, the application defaults to `development`.

---

## 2. Database Isolation (`STAGING_DATABASE_URL`)

| `APP_ENV` | Database Variable Used | Fallback Allowed? | `DATABASE_URL_SOURCE` |
|---|---|---|---|
| `staging` | `STAGING_DATABASE_URL` | **Never** (fails safely if missing) | `STAGING_DATABASE_URL` |
| `production` | `DATABASE_URL` | No fallback to staging | `DATABASE_URL` |
| `development` | `DATABASE_URL` (or local SQLite) | Local SQLite if unset | `DATABASE_URL` or `SQLITE_DEFAULT` |

- **Why staging never falls back to `DATABASE_URL`:** Local machines and shared CI/hosting environments often have `DATABASE_URL` set for development or production. Refusing fallback guarantees that a missing `STAGING_DATABASE_URL` fails fast with a non-secret `EnvironmentConfigurationError` rather than connecting a staging process to Production.
- PostgreSQL URL schemes (`postgres://`, `postgresql://`, `postgresql+psycopg2://`) are normalized to `postgresql+psycopg://`.
- Error messages never include raw database URLs or credentials.

---

## 3. Automatic Schema Synchronization Policy

Controlled by `should_run_auto_schema_sync()` in `app.py`:

| Environment | Default | Control Variable | Notes |
|---|---|---|---|
| `production` | **Always disabled** | None (cannot be overridden) | Always apply schema changes via Alembic (`flask db upgrade`). Neither `AUTO_SCHEMA_SYNC=1` nor `STAGING_ALLOW_AUTO_SCHEMA_SYNC=1` can enable auto-sync in production. |
| `staging` | **Disabled (`False`)** | `STAGING_ALLOW_AUTO_SCHEMA_SYNC=1` | Requires **both** `APP_ENV=staging` and `DATABASE_URL_SOURCE == "STAGING_DATABASE_URL"`. `AUTO_SCHEMA_SYNC` cannot enable staging schema sync. |
| `development` | **Enabled (`True`)** | `AUTO_SCHEMA_SYNC=0` / `1` | Preserves existing local development startup; set `AUTO_SCHEMA_SYNC=0` to disable automatic sync in development. |
| Isolated SQLite tests (`TESTING=True` + `sqlite:`) | **Enabled (`True`)** | Built-in test isolation | Ensures ephemeral in-memory/temp SQLite test databases initialize cleanly. |

---

## 4. Superadmin Bootstrap & Fresh Staging Migrations

- `_create_superadmin(app)` inspects table readiness via SQLAlchemy (`inspect(db.engine).has_table("users")`) **before** querying `User`.
- On a fresh, unmigrated staging database, `flask db upgrade` loads the application safely without querying a nonexistent `users` table and without calling `db.create_all()`.
- Genuine database connectivity or authentication errors during table inspection are **not** swallowed.
- Once Alembic migrations have created the `users` table, normal idempotent superadmin bootstrap runs if `SUPERADMIN_PASSWORD` is configured (and never creates default-password accounts outside `TESTING=True`).

---

## 5. Background Scheduler Defaults (`ENABLE_SCHEDULER`)

- `TESTING=True`: **Always disabled.**
- `staging`: **Disabled by default** (`ENABLE_SCHEDULER` defaults to `False`). Set `ENABLE_SCHEDULER=true` only when explicitly testing scheduled jobs in staging.
- `development` / `production`: Enabled by default unless `ENABLE_SCHEDULER=false` is explicitly set.

---

## 6. Safe SMS Defaults

Always keep SMS sending disabled and in dry-run mode in local and staging environments unless live provider testing is explicitly authorized:

```dotenv
SMS_PROVIDER=spindle
SMS_ENABLED=false
SMS_DRY_RUN=true
SPINDLE_SMS_API_KEY=replace_with_spindle_sms_api_key
SPINDLE_SMS_BASE_URL=https://sms.spindlesoftware.com/api
SPINDLE_SMS_SENDER_ID=Spindle
```

---

## 7. Private Object Storage Isolation (Vercel Blob)

- Staging **must** be configured with a **separate private Vercel Blob store** (`BLOB_READ_WRITE_TOKEN`, `BLOB_STORE_ID`).
- **Never** reuse the Production Blob token or store identifier in staging or local development, so report-card signature/stamp uploads and deletions in staging can never touch Production assets.

---

## 8. Minimal Staging Placeholder Template

Supply these through your staging environment secret manager (never commit real values):

```dotenv
APP_ENV=staging
STAGING_DATABASE_URL=postgresql://STAGING_USER:STAGING_PASSWORD@ep-staging-branch.region.aws.neon.tech/neondb?sslmode=require
STAGING_ALLOW_AUTO_SCHEMA_SYNC=0
ENABLE_SCHEDULER=false
SECRET_KEY=replace_with_staging_random_secret_key
BLOB_READ_WRITE_TOKEN=replace_with_staging_private_blob_token
BLOB_STORE_ID=replace_with_staging_private_blob_store_id
SMS_PROVIDER=spindle
SMS_ENABLED=false
SMS_DRY_RUN=true
SPINDLE_SMS_API_KEY=replace_with_spindle_sms_api_key
SPINDLE_SMS_BASE_URL=https://sms.spindlesoftware.com/api
```
