"""
tests/test_vercel_spa_routing_remediation.py

Regression tests for the Vercel multi-service routing configuration in vercel.json:
  1. React SPA browser routes (/, /login, /register, /portal, /change-password,
     /admin/dashboard, /admin/receipt/1, /teacher/dashboard, /student/dashboard,
     /parent/dashboard, /superadmin, /superadmin/schools, /billing/plans,
     /billing/expired, /billing/status/ref1, /billing/sandbox/ref1) MUST route to
     the Vite `frontend` service so direct navigation and page refreshes never fall
     back to legacy Flask/Jinja templates when frontend/dist is excluded by .vercelignore.
  2. Genuine Flask backend routes (/api/*, /health, /offline, /sw.js, /manifest.json,
     /static/*, /billing/webhook, /billing/webhook/lipila, /billing/checkout/*,
     /billing/fee-checkout/*, /billing/reconcile/*, /billing/cancel, /billing/success,
     /admin/download/*, /student/report-card/*, /superadmin/recover, /superadmin/api/*,
     /s/*, /verify/*, /resend-verification, /logout) MUST route to the Flask `app` service.
  3. Frontend service rewrite excludes /assets/* so missing hashed assets return 404
     rather than index.html.
  4. Built frontend/dist/index.html preserves Inter font, React root, and references
     existing hashed JS/CSS assets in frontend/dist/assets/.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent


def _load_vercel_json() -> dict:
    return json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))


def _resolve_vercel_service(path: str, rewrites: list[dict]) -> str | None:
    """Evaluate Vercel top-level rewrites in declared order (first match wins)."""
    for rule in rewrites:
        pattern = "^" + rule["source"] + "$"
        if re.match(pattern, path):
            dest = rule["destination"]
            if isinstance(dest, dict):
                return dest.get("service")
            return str(dest)
    return None


@pytest.mark.parametrize(
    "spa_path",
    [
        "/",
        "/pricing",
        "/login",
        "/register",
        "/portal",
        "/change-password",
        "/admin/dashboard",
        "/admin/sms",
        "/admin/library",
        "/admin/receipt/42",
        "/teacher/dashboard",
        "/student/dashboard",
        "/parent/dashboard",
        "/superadmin",
        "/superadmin/schools",
        "/billing/plans",
        "/billing/expired",
        "/billing/status/REF-12345",
        "/billing/sandbox/REF-12345",
    ],
)
def test_01_spa_browser_routes_resolve_to_frontend_service(spa_path):
    cfg = _load_vercel_json()
    svc = _resolve_vercel_service(spa_path, cfg["rewrites"])
    assert svc == "frontend", f"Expected SPA path {spa_path!r} -> 'frontend', got {svc!r}"


@pytest.mark.parametrize(
    "backend_path",
    [
        "/api/auth/login",
        "/api/admin/overview",
        "/api/admin/sms/settings",
        "/api/library/loans",
        "/api/cron/daily-sms-tasks",
        "/api/cron/subscription-expiry-warnings",
        "/health",
        "/offline",
        "/sw.js",
        "/manifest.json",
        "/static/icons/icon-192.png",
        "/billing/webhook",
        "/billing/webhook/lipila",
        "/billing/checkout/starter/monthly",
        "/billing/fee-checkout/1/2",
        "/billing/reconcile/REF-12345",
        "/billing/cancel",
        "/billing/success",
        "/admin/download/report.pdf",
        "/student/report-card/10/2",
        "/superadmin/recover",
        "/superadmin/api/stats",
        "/s/destiny",
        "/verify/tok-abc123",
        "/resend-verification",
        "/logout",
    ],
)
def test_02_backend_endpoints_resolve_to_flask_app_service(backend_path):
    cfg = _load_vercel_json()
    svc = _resolve_vercel_service(backend_path, cfg["rewrites"])
    assert svc == "app", f"Expected backend path {backend_path!r} -> 'app', got {svc!r}"


def test_03_frontend_service_preserves_404_for_missing_assets():
    cfg = _load_vercel_json()
    fe = cfg["services"]["frontend"]
    fe_rewrites = fe.get("rewrites") or []
    assert len(fe_rewrites) == 1
    src = fe_rewrites[0]["source"]
    assert fe_rewrites[0]["destination"] == "/index.html"
    # Direct SPA routes rewrite to /index.html; missing /assets/* must NOT match
    assert re.match("^" + src + "$", "/login") is not None
    assert re.match("^" + src + "$", "/admin/dashboard") is not None
    assert re.match("^" + src + "$", "/assets/missing-chunk.js") is None


def test_04_built_frontend_preserves_inter_font_theme_and_valid_assets():
    index_html = (ROOT / "frontend" / "dist" / "index.html").read_text(encoding="utf-8")
    assert '<div id="root"></div>' in index_html
    assert "family=Inter" in index_html
    assert "Playfair+Display" not in index_html

    js_match = re.search(r'src="/assets/(index-[^"]+\.js)"', index_html)
    css_match = re.search(r'href="/assets/(index-[^"]+\.css)"', index_html)
    assert js_match is not None, "Missing hashed Vite JS entry in frontend/dist/index.html"
    assert css_match is not None, "Missing hashed Vite CSS entry in frontend/dist/index.html"

    js_file = ROOT / "frontend" / "dist" / "assets" / js_match.group(1)
    css_file = ROOT / "frontend" / "dist" / "assets" / css_match.group(1)
    assert js_file.is_file(), f"Missing built JS bundle: {js_file}"
    assert css_file.is_file(), f"Missing built CSS bundle: {css_file}"

    css_text = css_file.read_text(encoding="utf-8")
    assert "#002583" in css_text
    assert "#FFB800" in css_text
    assert "#E5E8EF" in css_text
