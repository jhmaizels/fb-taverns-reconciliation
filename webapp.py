"""
FastAPI service for the FB Taverns reconciliation system.

Endpoints:
  GET  /            -> upload form (HTTP Basic auth)
  POST /upload      -> process an uploaded LWC weekly sales .xlsx
  GET  /healthz     -> liveness check (no auth) for Render

Designed for Render deployment via render.yaml. Reads the Airtable master,
runs reconciliation, pushes mismatches + a Files row back to Airtable.
"""

from __future__ import annotations

import logging
import math
import os
import re
import tempfile
import time
from html import escape
from pathlib import Path

from datetime import date, timedelta
from urllib.parse import quote, urlencode

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

load_dotenv()

# Supabase auth core (per-user drinks roles, RLS-scoped; dual-mode legacy Basic
# fallback during cutover). See auth_supabase.py + the integration contract.
from auth_supabase import (  # noqa: E402
    DrinksPrincipal,
    EXTERNAL_BASE_PATH,
    FORBIDDEN_DETAIL,
    NO_ACCESS_DETAIL,
    PUBLIC_ORIGIN,
    ROLE_RANK,
    SUPABASE_ANON_KEY,
    SUPABASE_URL,
    TENANCY_ADMIN_URL,
    clear_session_cookies,
    ext_url,
    install_auth_handlers,
    require_drinks_role,
    role_at_least,
    set_session_cookies,
    validate_token,
)
from login_page import (  # noqa: E402
    render_callback_page,
    render_login_page,
    render_no_access_page,
)

from reconcile import (  # noqa: E402
    LwcParseError,
    attribute_siteless_lines,
    parse_lwc_sales,
    reconcile_lines,
    parse_fb_cost_file,
    build_master,
    load_master,
    _parse_date,
    _to_str_code,
    Rule,
    active_supports,
    cost_successor,
    is_support_rule,
    successor_bases,
    support_cost_patch,
    winning_rule,
)
# master_export (which imports openpyxl) is imported lazily inside /export-master
# so it stays off the cold-start / health-check readiness path.
from support_parser import parse_support_request, validate_support_fields  # noqa: E402
from deal_products import build_deal_products_payload, token_ok  # noqa: E402
from site_prices import (  # noqa: E402
    build_lwc_site_payload, build_site_index, build_tennents_site_payload, parse_bar_plan_prices,
    tennents_off_for_tenant_keg,
)
from airtable_io import (  # noqa: E402
    add_lwc_product,
    clear_rule_retro_pcts,
    set_product_retro_fields,
    create_site,
    delete_product,
    delete_site,
    end_all_product_rules,
    end_all_site_rules,
    update_product,
    load_master_snapshot,
    load_pricing_policy,
    save_pricing_policy,
    publish_patched_snapshot,
    refresh_master_cache_async,
    update_site_fields,
    update_site_accounts,
    load_rules_from_airtable,
    load_sites_from_airtable,
    upsert_file_record,
    write_mismatches,
    write_retro_findings,
    load_agreed_retros,
    get_active_master_info,
    upsert_pricing_rules,
    upsert_products_with_retros,
    load_tennents_master,
    replace_tennents_master,
    accept_tennents_sku,
    set_tennents_site_price,
    add_tennents_site,
    set_tennents_sku_rate,
    add_tennents_sku,
    list_bar_plan_changes,
    list_grid_changes,
    get_tennents_master_info,
    list_tennents_monthly_volumes,
    write_tennents_findings,
    BASE_ID,
)
from tennents import (  # noqa: E402
    ANNUAL_BARREL_COMMITMENT,
    TLAGER_ANNUAL_RETRO_PER_BRL,
    parse_monthly as parse_tennents_monthly,
    reconcile as reconcile_tennents,
    render_summary_html as render_tennents_summary_html,
)
from tennents_july_restore import RESTORE_NOTE, plan_july_restore  # noqa: E402
from tennents_master import (  # noqa: E402
    BAR_PLAN_SOURCE_PREFIX, keg_brl_factor, parse_master_workbook, plan_add_site, plan_add_sku,
    plan_bar_plan_change, plan_sku_rate_change,
)
import tennents_grid  # noqa: E402
import price_history  # noqa: E402
import price_sheet  # noqa: E402
from summary import build_summary, render_summary_html  # noqa: E402
import hub_notify  # noqa: E402
from retro import parse_lwc_retro, build_retro_summary, render_retro_summary_html  # noqa: E402
# Master editor (design docs/master-editor-design.md): master_changes is the
# single seam every edit flows through; master_pages holds the HTML bodies +
# form codec so the routes below stay thin.
import master_pages  # noqa: E402
from master_changes import (  # noqa: E402
    INCREASE_HARD_LIMIT_PCT,
    INCREASE_SANITY_BAND_PCT,
    MasterChange,
    apply_master_change,
    build_universal_increase,
    patch_snapshot_for_change,
    patch_snapshot_for_bulk_upsert,
    plan_add_lwc_product,
    preview_master_change,
    validate_master_change,
)
from starlette.concurrency import run_in_threadpool  # noqa: E402

app = FastAPI(title="FB Taverns Reconciliation")
app.mount(
    "/static",
    StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")),
    name="static",
)

# Register the auth core's redirect-as-exception handler. Without this, an
# unauthenticated GET raises _RedirectException -> unhandled 500 instead of a
# relative 303 to /login. Must be called once, right after app creation.
install_auth_handlers(app)

AIRTABLE_BASE_URL = f"https://airtable.com/{BASE_ID}"

# ---------- request + Airtable timing (INF-1) ----------
# The service had never been profiled. Log one line per request (method, path,
# status, ms) and rely on airtable_io's per-call _list_all/_batch lines (child
# logger "fbtaverns.airtable") to break the upload down by table. Own handler +
# propagate=False so logs land on stdout (Render captures it) without uvicorn
# double-logging. Only counts/timing/paths are logged — never field contents or
# the bearer token.
logger = logging.getLogger("fbtaverns")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


import threading

# Set once the boot master-cache warm-up SUCCEEDS. /healthz stays 503 until
# then (or a deadline) so Render's zero-downtime cutover waits for a WARM
# instance — otherwise the first /master hit on the new instance eats the ~30s
# inline rebuild and times out the hub proxy (the whole point of the warm-up).
_master_cache_ready = threading.Event()
# ...but never block a deploy forever on a persistent Airtable outage: after
# this many seconds /healthz reports ready regardless (accepting a possibly
# cold first hit over a stuck deploy).
_READINESS_DEADLINE_S = 60


@app.on_event("startup")
def _warm_master_cache() -> None:
    """Build the master snapshot in the background at boot so the FIRST page
    request after a deploy/restart doesn't do the ~30s inline Airtable rebuild
    (which times out the tenancy-hub proxy → bare 500). Post-boot expiries are
    handled by stale-while-revalidate in load_master_snapshot."""

    def _warm() -> None:
        try:
            load_master_snapshot()
            _master_cache_ready.set()
            logger.info("master-cache warm-up complete")
        except Exception:
            logger.warning("master-cache warm-up failed", exc_info=True)

    def _warm_tennents() -> None:
        # The Tennents master has its own cache (airtable_io.TENNENTS_CACHE);
        # warm it too so the first Tennents click after a deploy is not a
        # four-table sweep.
        try:
            load_tennents_master()
            list_tennents_monthly_volumes()
            logger.info("tennents-cache warm-up complete")
        except Exception:
            logger.warning("tennents-cache warm-up failed", exc_info=True)

    threading.Thread(target=_warm, daemon=True, name="master-cache-warmup").start()
    threading.Thread(target=_warm_tennents, daemon=True, name="tennents-cache-warmup").start()


@app.middleware("http")
async def _timing_middleware(request, call_next):
    # Direct-host bounce. The hub proxy STRIPS the /drinks prefix, so any request
    # that still carries EXTERNAL_BASE_PATH must have hit the OLD direct service
    # URL (a stale bookmark) — on which /drinks/<x> is a non-existent route (404).
    # Redirect it to the canonical proxied URL so it keeps working. Loop-safe:
    # proxied requests never carry the prefix, so this only fires on the direct host.
    if EXTERNAL_BASE_PATH and PUBLIC_ORIGIN:
        _p = request.url.path
        if _p == EXTERNAL_BASE_PATH or _p.startswith(EXTERNAL_BASE_PATH + "/"):
            _tgt = f"{PUBLIC_ORIGIN}{_p}"
            if request.url.query:
                _tgt = f"{_tgt}?{request.url.query}"
            return RedirectResponse(_tgt, status_code=307)

    start = time.perf_counter()
    response = await call_next(request)
    # Apply any session-cookie op the auth dependency staged on request.state.
    # Done HERE, on the real outgoing response, because routes that return their
    # own Response/HTMLResponse (e.g. /export-master, _error_page) drop cookies
    # set on the FastAPI-injected Response. scope["state"] is shared between the
    # dependency and this middleware (starlette 0.41.x), so the staged op is
    # visible after call_next regardless of how the route returned.
    rewrite = getattr(request.state, "drinks_cookie_rewrite", None)
    if rewrite:
        set_session_cookies(response, rewrite[0], rewrite[1])
    elif getattr(request.state, "drinks_clear_cookies", False):
        clear_session_cookies(response)
    # Never let an authed HTML page (pricing/tenant data, and dynamic grids that
    # change on every deploy) sit in a browser/proxy cache. Without this the app
    # sends NO Cache-Control, so a browser can serve a stale copy after a deploy —
    # "I don't see my change". Scoped to text/html so /export-master (xlsx) and
    # /version (json) keep their own semantics.
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-store"
    # Baseline security response headers (pre-launch assessment). The app is
    # served inside the hub via a same-origin rewrite (not an iframe), so
    # frame-ancestors 'none' is safe and blocks clickjacking; nosniff stops
    # content-type confusion; Referrer-Policy avoids leaking the (tokenless)
    # URLs. No broad CSP: the pages use small inline <script>/<style> the CSP
    # would have to allowlist — deferred to avoid breaking them at launch.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    elapsed_ms = (time.perf_counter() - start) * 1000
    response.headers["X-Process-Time-Ms"] = f"{elapsed_ms:.0f}"
    logger.info("%s %s -> %s in %.0fms", request.method, request.url.path, response.status_code, elapsed_ms)
    return response


# Uploads are all small supplier/cost .xlsx files (a few MB); an xlsx is a
# zip, so cap the bytes we buffer into openpyxl to refuse an accidental huge
# or zip-bomb file before it can OOM the shared /drinks process (this service
# has an OOM/restart history). Pre-launch assessment P2.
MAX_UPLOAD_BYTES = 15 * 1024 * 1024


class _UploadTooLarge(Exception):
    pass


def _read_upload_capped(file: "UploadFile", cap: int = MAX_UPLOAD_BYTES) -> bytes:
    """Read an UploadFile fully but refuse anything over `cap` bytes, reading
    in chunks so an oversize file is rejected without buffering all of it."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = file.file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > cap:
            raise _UploadTooLarge(
                f"file is over {cap // (1024 * 1024)} MB — a supplier/cost file is only a few MB"
            )
        chunks.append(chunk)
    return b"".join(chunks)


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception):
    # Log the full traceback (Render captures stderr) so 500s are diagnosable.
    # The response is always the plain 500 — never surface tracebacks in-page.
    import traceback as _tb
    tb = "".join(_tb.format_exception(type(exc), exc, exc.__traceback__))
    logger.error("unhandled error on %s %s:\n%s", request.method, request.url.path, tb)
    return PlainTextResponse("Internal Server Error", status_code=500)


# ---------- auth 403 rendering ----------
# require_drinks_role raises HTTPException(403, detail=NO_ACCESS_DETAIL) for a
# signed-in user with no drinks row, and HTTPException(403, detail=FORBIDDEN_DETAIL)
# for a role below the route minimum. Render friendly pages for those; everything
# else falls back to FastAPI's default HTTPException handling. Cookie rewrites that
# the dependency staged on a refreshed-but-unauthorised request are preserved by
# copying any Set-Cookie headers from exc.headers (the dependency does not set
# them on the exception, so this is a no-op today, but keeps the contract honest).
@app.exception_handler(StarletteHTTPException)
async def _auth_http_exception_handler(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 403 and exc.detail == NO_ACCESS_DETAIL:
        principal = getattr(request.state, "drinks", None)
        email = principal.email if principal else ""
        return HTMLResponse(render_no_access_page(email, TENANCY_ADMIN_URL), status_code=403)
    if exc.status_code == 403 and exc.detail == FORBIDDEN_DETAIL:
        # The dependency attaches the principal before the role check, so the
        # signed-in identity + sign-out render even on refusal.
        principal = getattr(request.state, "drinks", None)
        return HTMLResponse(
            f"""{render_head(principal.email if principal else "", principal.role if principal else "")}
<h1>Not allowed</h1>
<div class="result err">You don't have permission to perform this action. Ask an administrator to raise your drinks access level.</div>
<p><a href="{ext_url('/')}">Back</a></p>
{PAGE_FOOT}""",
            status_code=403,
        )
    # Default behaviour for all other HTTPExceptions (401, 404, etc.).
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                        headers=getattr(exc, "headers", None) or None)


HEAD_STYLE = """<!doctype html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Crect width='16' height='16' rx='3' fill='%23324556'/%3E%3Ctext x='8' y='12' font-size='10' text-anchor='middle' fill='white' font-family='sans-serif'%3EF%3C/text%3E%3C/svg%3E">
<title>FB Taverns — Drinks Reconciliation</title>
<style>
  body { font-family: -apple-system, system-ui, sans-serif; margin: 0; color: #222; }
  .container { max-width: 1080px; margin: 2em auto; padding: 0 1em; }
  .site-header { background: #324556; display: flex; align-items: center; justify-content: space-between; padding: 0.55em 1.5em; }
  .site-header .brand { display: flex; align-items: center; gap: 0.85em; }
  .site-header .brand img { height: 44px; display: block; }
  .site-user { display: flex; align-items: center; gap: 0.6em; }
  .site-user .who { color: rgba(255,255,255,0.85); font-size: 0.8em; }
  .site-user form { background: none; border: 0; padding: 0; margin: 0; max-width: none; }
  .site-user button.signout { background: rgba(255,255,255,0.12); color: #fff; border: 1px solid rgba(255,255,255,0.3); padding: 0.3em 0.8em; border-radius: 4px; font-size: 0.78em; cursor: pointer; }
  .site-user button.signout:hover { background: rgba(255,255,255,0.25); }
  .site-user a.admin { background: rgba(255,255,255,0.12); color: #fff; border: 1px solid rgba(255,255,255,0.3); padding: 0.3em 0.8em; border-radius: 4px; font-size: 0.78em; text-decoration: none; }
  .site-user a.admin:hover { background: rgba(255,255,255,0.25); }
  h1 { margin-bottom: 0.2em; }
  h2 { margin-top: 2em; padding-bottom: 0.3em; border-bottom: 2px solid #2c5aa0; color: #2c5aa0; }
  .sub { color: #666; margin-bottom: 2em; }
  form { background: #f6f6f6; border: 1px solid #ddd; padding: 1.5em; border-radius: 6px; max-width: 540px; }
  label { display: block; margin-bottom: 0.4em; font-weight: 600; }
  select, input[type=file] { display: block; width: 100%; padding: 0.5em; margin-bottom: 1em; box-sizing: border-box; }
  button { background: #2c5aa0; color: white; border: 0; padding: 0.7em 1.5em; border-radius: 4px; font-size: 1em; cursor: pointer; }
  button:hover { background: #1d3f74; }
  .result { background: #f6f9ff; border: 1px solid #c7d8f0; padding: 1.2em; border-radius: 6px; margin-top: 1em; max-width: 540px; }
  .err { background: #fee; border: 1px solid #caa; padding: 1.2em; border-radius: 6px; }
  .summary-row { display: flex; justify-content: space-between; padding: 0.3em 0; border-bottom: 1px dotted #ccc; }
  a.button { display: inline-block; padding: 0.5em 1em; background: #2c5aa0; color: white; text-decoration: none; border-radius: 4px; margin-top: 1em; margin-right: 0.5em; }
  pre { background: #fafafa; border: 1px solid #ddd; padding: 1em; overflow-x: auto; font-size: 0.85em; }
  table { border-collapse: collapse; width: 100%; margin: 0.6em 0 1em; font-size: 0.9em; }
  th, td { padding: 0.4em 0.6em; text-align: left; border-bottom: 1px solid #eee; }
  th { background: #f4f4f4; font-weight: 600; }
  td.r, th.r { text-align: right; font-variant-numeric: tabular-nums; }
  tr.neg td:last-child strong { color: #b00020; }
  tr.pos td:last-child strong { color: #1f7a1f; }
  details.block { background: #fff; border: 1px solid #ddd; border-radius: 6px; padding: 0.6em 1em; margin-bottom: 0.8em; }
  details.block > summary { cursor: pointer; padding: 0.4em 0; font-size: 1em; }
  .pill { display: inline-block; background: #eef; color: #335; padding: 0.1em 0.6em; border-radius: 10px; font-size: 0.8em; margin-left: 0.6em; font-weight: 400; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 1em; max-width: 1080px; }
  .grid2 form h3 { margin-top: 0; color: #2c5aa0; }
  .card-link { display: block; padding: 1.5em; background: #f6f9ff; border: 1px solid #c7d8f0; border-radius: 8px; text-decoration: none; color: #222; transition: background 0.1s; }
  .card-link:hover { background: #eaf1fa; }
  .card-link h2 { color: #2c5aa0; border-bottom: none; padding-bottom: 0; }
  .card-tag { display: inline-block; background: #e0e8f0; color: #2c5aa0; padding: 0.1em 0.6em; border-radius: 10px; font-size: 0.5em; font-weight: 600; vertical-align: middle; margin-left: 0.5em; }
  .card-meta { background: #fff; padding: 0.7em 1em; border-radius: 4px; font-size: 0.9em; }
  .card-cta { color: #2c5aa0; font-weight: 600; }
  .estate-tag { display: inline-block; background: #e0e8f0; color: #2c5aa0; padding: 0.15em 0.7em; border-radius: 12px; font-size: 0.4em; font-weight: 600; vertical-align: middle; margin-left: 0.5em; }
  .grid2 form > h3 + h3, .grid2 form .second-h3 { margin-top: 1.5em; padding-top: 1em; border-top: 1px solid #ddd; }
  textarea { width: 100%; padding: 0.5em; box-sizing: border-box; font-family: inherit; font-size: 0.95em; min-height: 80px; }
  .support-tag { display: inline-block; background: #fff4cf; color: #8a6500; padding: 0.05em 0.5em; border-radius: 8px; font-size: 0.7em; font-weight: 700; margin-left: 0.5em; vertical-align: middle; }
  tr.support-note td { background: #fffbe7; color: #4a3f10; border-bottom: 1px solid #eee; padding-top: 0.2em; padding-bottom: 0.4em; font-size: 0.85em; }
  .master-banner { background: #fffbe7; border: 1px solid #e6d480; border-radius: 6px; padding: 0.7em 1em; margin: 0 0 1.5em; font-size: 0.92em; color: #4a3f10; }
  .master-banner .sep { color: #b09d50; margin: 0 0.4em; }
  .ok { color: #1f7a1f; }
  .warn { color: #8a6500; }
  .claim-alarm { background: #fdecea; border: 1px solid #d93025; border-radius: 6px; padding: 0.8em 1em; margin: 0 0 1em; color: #7a1410; font-weight: 600; }
  .claim-warn { background: #fff4cf; border: 1px solid #d9a520; border-radius: 6px; padding: 0.8em 1em; margin: 0 0 1em; color: #6a4d00; }
  tr.ended td { color: #999; }
  .help { font-size: 0.85em; color: #555; margin: -0.4em 0 1em; line-height: 1.4; }
  .help strong { color: #2c5aa0; }
  /* --- pricing-master pivot: products (rows) x sites (cols), Excel-style --- */
  .pivot-wide { width: 96vw; max-width: 96vw; position: relative; left: 50%; transform: translateX(-50%); }
  .pivot-toolbar { display: flex; align-items: center; gap: 0.7em; flex-wrap: wrap; margin: 0.6em 0; }
  .pivot-toolbar .grow { flex: 1 1 auto; }
  .pivot-toolbar form { background: none; border: 0; padding: 0; margin: 0; max-width: none; display: flex; gap: 0.5em; align-items: center; }
  .pivot-toolbar input[type=search] { width: 260px; padding: 0.45em 0.6em; margin: 0; box-sizing: border-box; }
  button.toggle { background: #33691e; }
  button.toggle:hover { background: #274f16; }
  .pivot-wrap { overflow: auto; max-height: 78vh; border: 1px solid #ddd; border-radius: 6px; margin: 0.4em 0 1em; }
  table.pivot { border-collapse: separate; border-spacing: 0; width: auto; min-width: 100%; font-size: 0.84em; margin: 0; }
  table.pivot th, table.pivot td { border-bottom: 1px solid #ececec; border-right: 1px solid #ececec; padding: 0.35em 0.6em; background: #fff; vertical-align: top; }
  table.pivot thead th { position: sticky; top: 0; z-index: 3; background: #eef2f7; text-align: right; vertical-align: bottom; font-weight: 600; }
  table.pivot thead th.site { max-width: 120px; white-space: normal; line-height: 1.15; }
  table.pivot thead th.site .sid { display: block; font-weight: 400; color: #789; font-size: 0.82em; }
  table.pivot thead th.site .acct { display: block; font-weight: 400; color: #9aa7b4; font-size: 0.74em; letter-spacing: 0.02em; }
  table.pivot .sticky-col { position: sticky; z-index: 2; background: #fff; text-align: left; white-space: normal; }
  table.pivot .sticky-col.c1 { left: 0; width: 72px; min-width: 72px; max-width: 72px; box-sizing: border-box; overflow-wrap: anywhere; }
  table.pivot .sticky-col.c2 { left: 72px; min-width: 180px; max-width: 240px; box-shadow: 1px 0 0 #ddd; }
  table.pivot thead th.sticky-col { z-index: 5; background: #eef2f7; }
  table.pivot td.pcode, table.pivot .pcode { color: #567; font-size: 0.9em; font-variant-numeric: tabular-nums; }
  table.pivot td.num, table.pivot th.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
  table.pivot td.pinfo { color: #444; background: #fbfcfe; }
  table.pivot tbody tr:hover td { background: #f2f7ff; }
  table.pivot tbody tr:hover td.sticky-col { background: #f2f7ff; }
  table.pivot .cell-margin { display: none; }
  table.pivot.show-margin .cell-price { display: none; }
  table.pivot.show-margin .cell-margin { display: block; }
  .cell-margin .pct { display: block; font-size: 0.82em; color: #777; font-weight: 400; }
  .cell-neg { color: #b00020; }
  .cell-warn { color: #8a6500; }
  .cell-pos { color: #1f7a1f; }
  .pivot-empty { color: #cbd2da; }
  table.pivot tr.section td { background: #e8edf3; font-weight: 600; color: #2c5aa0; font-size: 0.95em; padding: 0.25em 0.6em; }
  /* in-grid editing: each cell is a one-field form (Enter submits) */
  table.pivot form.cellf { background: none; border: 0; padding: 0; margin: 0; max-width: none; }
  table.pivot input.cell-input { width: 84px; text-align: right; font-variant-numeric: tabular-nums; padding: 0.25em 0.4em; margin: 0; border: 1px solid #c9d6e4; border-radius: 3px; font-size: 1em; box-sizing: border-box; display: inline-block; }
  table.pivot input.cell-input:focus { border-color: #2c5aa0; outline: 2px solid #dcebff; background: #fbfdff; }
  /* unsaved (typed but not yet committed), error, and just-saved cell states */
  table.pivot input.cell-input.dirty { background: #fff8e1; border-color: #f6c343; box-shadow: 0 0 0 2px #f6c34355; }
  table.pivot input.cell-input.err { border-color: #b00020; box-shadow: 0 0 0 2px #b0002055; }
  table.pivot input.cell-input.saved { background: #e8f5e9; border-color: #a5d6a7; transition: background 0.4s; }
  table.pivot td.edit-cell { padding: 0.2em 0.35em; }
  /* single-site view: stay inside the normal page column, table hugs content */
  .pivot-single .pivot-wrap { display: inline-block; max-width: 100%; }
  .pivot-single table.pivot { min-width: 0; }
  /* top scrollbar mirroring the bottom one (JS-synced; hidden when no overflow) */
  .pivot-topscroll { overflow-x: auto; overflow-y: hidden; margin: 0.4em 0 0; }
  .pivot-topscroll > div { height: 1px; }
  /* edit mode: site headers open the rename form */
  table.pivot a.site-head { color: inherit; text-decoration: none; border-bottom: 1px dashed #9ab0c8; }
  table.pivot a.site-head:hover { color: #2c5aa0; border-bottom-color: #2c5aa0; }
</style>
</head><body>
"""


def render_head(user_email: str = "", drinks_role: str = "") -> str:
    """Full page head + navy site header + opening <main>.

    Replaces the old PAGE_HEAD constant. The header is deliberately minimal:
    the FB logo (always returns to the HUB portal — "/" when proxied under
    EXTERNAL_BASE_PATH, the app root when standalone) plus, on the right,
    the signed-in email (escaped) and a relative sign-out form
    (POST /auth/signout), with an Admin button between them for drinks
    admins, as on the hub's own headers.
    Called with empty strings for error / pre-auth pages — the header still
    renders, just without identity.
    """
    # Admin button (James, 2026-10-21): the same slot as the hub's own headers,
    # between the user and Sign out, for drinks admins. Proxied, the hub's
    # /admin is on the same origin; standalone, TENANCY_ADMIN_URL.
    admin_link = ""
    if role_at_least(drinks_role, "admin"):
        admin_href = "/admin" if EXTERNAL_BASE_PATH else TENANCY_ADMIN_URL
        admin_link = f'<a class="admin" href="{escape(admin_href)}">Admin</a>'
    user_block = ""
    if user_email or drinks_role:
        who = f'<span class="who">{escape(user_email)}</span>' if user_email else ""
        user_block = (
            '<div class="site-user">'
            f'{who}'
            f'{admin_link}'
            f'<form method="post" action="{ext_url("/auth/signout")}">'
            '<button type="submit" class="signout">Sign out</button>'
            '</form>'
            '</div>'
        )
    # Proxied: the logo goes to the hub portal at the PUBLIC root. Standalone:
    # ext_url("/") is the app's own root (identity with no base path).
    brand_href = "/" if EXTERNAL_BASE_PATH else ext_url("/")
    return f"""{HEAD_STYLE}<header class="site-header">
  <a class="brand" href="{brand_href}"><img src="{ext_url('/static/fb-taverns-logo.png')}" alt="FB Taverns"></a>
  {user_block}
</header>
<main class="container">
"""

PAGE_FOOT = "</main></body></html>"


_PROCESS_START = time.time()


@app.get("/healthz")
def healthz():
    """Readiness check for Render's zero-downtime cutover: 200 only once the
    master cache is warm (or the deadline has passed), so traffic isn't routed
    to an instance that would eat the ~30s inline rebuild on its first hit.
    Liveness is implied — the process answering at all means it's up."""
    warm = _master_cache_ready.is_set()
    if warm or (time.time() - _PROCESS_START) > _READINESS_DEADLINE_S:
        return {"status": "ok", "warm": warm}
    return JSONResponse({"status": "warming"}, status_code=503)


@app.get("/version")
def version():
    """Running git commit (Render injects RENDER_GIT_COMMIT) + process vitals.

    up_s resets to ~0 whenever the process restarts — the tell for a crash/OOM
    kill (a burst of proxy-level 500s followed by up_s ~0 = the process died
    mid-request). rss_mb is the peak resident memory (ru_maxrss, KB on Linux)."""
    rss_mb = None
    try:
        import resource
        rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        pass
    return {
        "commit": os.environ.get("RENDER_GIT_COMMIT", "unknown"),
        "branch": os.environ.get("RENDER_GIT_BRANCH", "unknown"),
        "up_s": round(time.time() - _PROCESS_START, 1),
        "rss_mb": rss_mb,
    }


# ---------------------------------------------------------------------------
# Auth endpoints — all OPEN (no auth dependency). The login/callback pages run
# supabase-js client-side (PKCE) and POST the resulting tokens to /auth/session,
# which validates them and sets HttpOnly cookies. Sign-out clears the cookies
# and relative-redirects to /login. SUPABASE_URL + anon key are injected
# server-side into the login/callback HTML (anon key is public by design).
# ---------------------------------------------------------------------------
@app.get("/login", response_class=HTMLResponse)
def login_page():
    """Self-contained login page (M365 + email/password + sign-up toggle)."""
    return HTMLResponse(render_login_page(supabase_url=SUPABASE_URL, anon_key=SUPABASE_ANON_KEY))


@app.get("/auth/callback", response_class=HTMLResponse)
def auth_callback():
    """OAuth/PKCE callback landing page. supabase-js completes the exchange
    client-side, then POSTs tokens to /auth/session and relative-redirects."""
    return HTMLResponse(render_callback_page(supabase_url=SUPABASE_URL, anon_key=SUPABASE_ANON_KEY))


def _is_cross_origin(request: Request) -> bool:
    """True iff the request carries an Origin header that differs from BOTH our
    own derived origin AND the configured PUBLIC_ORIGIN. Used to block login-CSRF
    (forged token POST to /auth/session) and forced-signout from another site. A
    same-origin fetch/form (or a non-browser client with no Origin header)
    returns False. Trusts Render's X-Forwarded-*.

    Under the tenancy-master proxy the browser Origin is the PUBLIC host
    (https://tenancy-master.onrender.com), NOT this drinks service host, so the
    request's own derived origin won't match. PUBLIC_ORIGIN (env) is accepted as
    an additional allowed origin so legitimate proxied logins aren't wrongly
    blocked. Genuinely foreign origins are still rejected."""
    origin = request.headers.get("origin")
    if not origin:
        return False
    origin = origin.rstrip("/")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    own_origin = f"{proto}://{host}".rstrip("/")
    if origin == own_origin:
        return False
    if PUBLIC_ORIGIN and origin == PUBLIC_ORIGIN:
        return False
    return True


@app.post("/auth/session")
async def auth_session(request: Request):
    """Receive {access_token, refresh_token, next} from the callback page,
    validate the access token, set HttpOnly cookies. Never logs token values."""
    # Login-CSRF guard: a cross-site page must not be able to mint a session
    # cookie in this user's browser by POSTing attacker-supplied tokens.
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    access_token = (body.get("access_token") or "").strip() if isinstance(body, dict) else ""
    refresh_token = (body.get("refresh_token") or "").strip() if isinstance(body, dict) else ""
    if not access_token or not refresh_token:
        raise HTTPException(status_code=400, detail="Missing tokens")

    # Confirm the token is real before trusting it (do not set cookies on junk).
    if validate_token(access_token) is None:
        raise HTTPException(status_code=401, detail="Invalid token")

    nxt = body.get("next") if isinstance(body, dict) else None
    safe_next = nxt if isinstance(nxt, str) and nxt.startswith("/") else "/"

    resp = JSONResponse({"ok": True, "next": safe_next})
    set_session_cookies(resp, access_token, refresh_token)
    return resp


@app.post("/auth/signout")
def auth_signout(request: Request):
    """Clear the drinks session cookies, then end the WHOLE session.

    Proxied (EXTERNAL_BASE_PATH set): after clearing our cookies, 307-redirect
    to the HUB's /auth/signout — 307 preserves the POST method so the hub's
    signout handler actually runs, kills the hub Supabase session, and then
    redirects to its login. Standalone: keep the original behaviour — 303 to
    our own /login."""
    # Same-origin guard so a cross-site page can't force-sign-out the user.
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    if EXTERNAL_BASE_PATH:
        resp = RedirectResponse(url="/auth/signout", status_code=307)
    else:
        resp = RedirectResponse(url=ext_url("/login"), status_code=303)
    clear_session_cookies(resp)
    return resp


def _master_banner_html(info: dict | None = None) -> str:
    # A cosmetic banner must NEVER take the page down: wrap the whole thing.
    # The narrow try below only caught get_active_master_info() *raising* — if it
    # returned None / a non-dict, the info.get(...) calls threw and 500'd every
    # page that shows the banner (e.g. /lwc), while the estate picker (which
    # doesn't render it) was fine.
    try:
        if info is None:
            info = get_active_master_info()
        if not isinstance(info, dict):
            return ""
        return _render_master_banner(info)
    except Exception:
        return ""


def _render_master_banner(info: dict) -> str:
    sources = info.get("sources") or []
    # sources[0] is an uploaded FILENAME (Rule.source) — attacker-influenceable,
    # so escape it. The <em>/<span> literals below are trusted markup we build.
    src_text = escape(sources[0]) if sources else "<em>none uploaded yet</em>"
    if len(sources) > 1:
        src_text += f' <span class="pill">+{len(sources)-1} other source(s)</span>'
    vf = escape(str(info.get("latest_valid_from") or "—"))
    uploaded_at = str(info.get("latest_uploaded_at") or "")
    # Render upload date as just YYYY-MM-DD HH:MM
    if uploaded_at:
        uploaded_at = escape(uploaded_at.replace("T", " ")[:16])
    rules = info.get("active_rule_count", 0)
    retros = info.get("products_with_retro", 0)
    upload_chip = (
        f' <span class="sep">·</span> uploaded <strong>{uploaded_at}</strong>'
        if uploaded_at else ""
    )
    return (
        '<div class="master-banner">'
        f'<strong>Current master:</strong> {src_text}'
        f'{upload_chip}'
        f' <span class="sep">·</span> effective from <strong>{vf}</strong>'
        f' <span class="sep">·</span> {rules} active rules'
        f' <span class="sep">·</span> {retros} products with retros'
        '</div>'
    )


@app.get("/", response_class=HTMLResponse)
def index(principal: DrinksPrincipal = Depends(require_drinks_role("viewer"))):
    """Two-card index — pick a supplier estate."""
    try:
        lwc_info = get_active_master_info()
    except Exception:
        lwc_info = {}
    try:
        ten_info = get_tennents_master_info()
    except Exception:
        ten_info = {}

    lwc_master = (lwc_info.get("sources") or ["—"])[0]
    lwc_rules = lwc_info.get("active_rule_count", 0)
    ten_master = ten_info.get("source_file") or "—"
    ten_skus = ten_info.get("sku_count", 0)
    ten_sites = ten_info.get("site_count", 0)
    ten_exceptions = ten_info.get("open_exception_count", 0)

    # Proxied under the hub: "/" is the Team Hub portal (same origin), the
    # same target as the header logo. Standalone (no base path) there is no
    # hub to return to, so no link.
    hub_link = (
        '<p class="sub" style="margin-top:0"><a href="/">← Back to Team Hub</a></p>'
        if EXTERNAL_BASE_PATH else ""
    )
    return f"""{render_head(principal.email, principal.role)}
{hub_link}<h1>FB Taverns Reconciliation</h1>
<p class="sub">Pick the supplier estate to reconcile against. Each has its own master and reconciliation flow.</p>
<div class="grid2">
  <a href="{ext_url('/lwc')}" class="card-link">
    <h2 style="margin-top:0">LWC <span class="card-tag">England</span></h2>
    <p>Weekly sales report + monthly retro statement. Per-site, per-product tenant pricing with FB cost and retro.</p>
    <p class="card-meta">
      <strong>Master:</strong> <code>{escape(lwc_master)}</code><br>
      <strong>{lwc_rules}</strong> active pricing rules
    </p>
    <p><span class="card-cta">Open LWC reconciliation →</span></p>
  </a>
  <a href="{ext_url('/tennents')}" class="card-link">
    <h2 style="margin-top:0">Tennents Direct <span class="card-tag">Scotland</span></h2>
    <p>Monthly draught pricing report reconciled against the Tennents master workbook — estate-wide SKU rates, site constructs and per-(site, SKU) exceptions.</p>
    <p class="card-meta">
      <strong>Master:</strong> <code>{escape(ten_master)}</code><br>
      <strong>{ten_skus}</strong> SKUs · <strong>{ten_sites}</strong> sites · <strong>{ten_exceptions}</strong> open exceptions
    </p>
    <p><span class="card-cta">Open Tennents reconciliation →</span></p>
  </a>
</div>
{PAGE_FOOT}"""


@app.get("/lwc", response_class=HTMLResponse)
def lwc_home(principal: DrinksPrincipal = Depends(require_drinks_role("viewer"))):
    # The ONLINE price file is the master (operator direction 2026-07-03):
    # the Excel-upload path is retired from this page — /upload-master stays
    # routable for a bulk re-import emergency, but day-to-day everything is
    # edited in the grid and reconciliations check against it directly.
    policy_link = (
        f' <a class="button" href="{ext_url("/master/policy")}" style="margin-top:0;background:#666">Suggested-price policy</a>'
        if role_at_least(principal.role, "admin") else ""
    )
    sheet_link = (
        f' <a class="button" href="{ext_url("/master/sheet")}" style="margin-top:0">Upload a price sheet for a pub</a>'
        if role_at_least(principal.role, "admin") else ""
    )
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/')}">← Back to estate picker</a></p>
<h1>LWC Reconciliation <span class="estate-tag">England</span></h1>

<h2 style="margin-top:1em">Pricing master</h2>
<div class="result" style="max-width: none">
  <p style="margin-top:0">The <strong>online price file</strong> is the master. Open it to browse prices and
  margins, and (admins) edit directly in the grid — prices, products, sites, the annual increase. Every change
  takes effect from the day it's made, with history kept underneath, and reconciliations check supplier files
  against it.</p>
  <p style="margin-bottom:0"><a class="button" href="{ext_url('/master')}" style="margin-top:0">Open price file</a>{sheet_link}{policy_link}</p>
</div>

<div class="grid2" style="margin-top:1em">
  <form action="{ext_url('/export-master')}" method="get">
    <h3>Download to Excel</h3>
    <p class="sub">A fresh <code>master.xlsx</code> generated from the price file <em>as it stands right now</em> —
    every grid edit included, in the familiar cost-file layout.</p>
    <button type="submit">Download master.xlsx</button>
  </form>
  <form action="{ext_url('/add-support')}" method="post">
    <h3>Tenant support</h3>
    <p class="sub">A temporary support price for one site &amp; product. Reconciliations during the support window flag the mismatch but tag it with the support context, so you can see why LWC is charging the standard price.</p>
    <label for="support-text">Describe the support in plain English</label>
    <textarea name="text" id="support-text" required
      placeholder="e.g. Bell 804, reducing price of Moretti 22g to £200 for six weeks starting from today"></textarea>
    <p class="help">Include site, product, new price, when it starts, and how long it runs.<br>
    &bull; <em>"Castle Gate 820, Coors 11G to £150 from 1 May for 8 weeks"</em><br>
    &bull; <em>"Bay Horse 816, Madri 50L at £180 from today until end of June"</em><br>
    &bull; <em>"Lady Jane 805, Carling 22G dropped to £155 from 15 May for one month"</em></p>
    <button type="submit">Add support</button>
  </form>
</div>

<h2>Reconcile a supplier file</h2>
<div class="grid2">
  <form action="{ext_url('/upload')}" method="post" enctype="multipart/form-data">
    <h3>Weekly sales</h3>
    <p class="sub">LWC weekly sales report — checks tenant and FB pricing line by line.</p>
    <label for="ws-file">Weekly sales (.xlsx)</label>
    <input type="file" name="file" id="ws-file" accept=".xlsx" required>
    <input type="hidden" name="supplier" value="LWC">
    <button type="submit">Upload &amp; reconcile</button>
  </form>
  <form action="{ext_url('/upload-retro')}" method="post" enctype="multipart/form-data">
    <h3>Monthly retro</h3>
    <p class="sub">LWC Rate Per Keg — checks the per-keg retro paid against the agreed rate.</p>
    <label for="retro-file">Monthly retro (.xlsx)</label>
    <input type="file" name="file" id="retro-file" accept=".xlsx" required>
    <input type="hidden" name="supplier" value="LWC">
    <button type="submit">Upload &amp; reconcile</button>
  </form>
</div>
{PAGE_FOOT}"""


@app.post("/upload", response_class=HTMLResponse)
def upload(
    file: UploadFile = File(...),
    supplier: str = Form("LWC"),
    principal: DrinksPrincipal = Depends(require_drinks_role("editor")),
):
    original_name = file.filename or "uploaded.xlsx"
    if not original_name.lower().endswith(".xlsx"):
        return _error_page(f"File must be .xlsx (got {original_name!r})")

    suffix = Path(original_name).suffix or ".xlsx"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(_read_upload_capped(file))
            tmp_path = tmp.name

        # One coherent master read (Sites/Products/PricingRules fetched once),
        # reused for reconcile, the mismatch link-resolution, and the banner —
        # instead of re-fetching each table ~3x across this request.
        snap = load_master_snapshot()
        rules = snap.rules
        if not rules:
            return _error_page("No pricing rules found in Airtable. Run build-master first.")
        sites = snap.sites
        active_site_ids = {r.site_id for r in rules if r.valid_to is None}

        lines = parse_lwc_sales(tmp_path)
        attribute_siteless_lines(lines, sites)
        mismatches = reconcile_lines(lines, rules, sites)

        file_rec_id = upsert_file_record(
            tmp_path,
            supplier=supplier,
            line_count=len(lines),
            file_name_override=original_name,
        )
        mismatch_count = write_mismatches(
            mismatches, file_rec_id,
            site_ids=snap.site_ids, product_ids=snap.product_ids, rule_ids=snap.rule_ids,
        )
        lwc_hash = hub_notify.file_sha256(tmp_path)

        # Best-effort: capture each pub's LWC account number (the ACCOUNT NO
        # column) onto its Sites record so the master grid + export can show it.
        # Fully isolated from reconciliation — a failure here must never affect
        # the findings; only changed accounts are written.
        try:
            # A pub read from DEL NAME is not stored: that would turn one name
            # match into a permanent account link.
            accounts = {ln.site_id: ln.account_no for ln in lines
                        if ln.site_id and ln.account_no and ln.site_from != "del_name"}
            if accounts:
                # Reuse the snapshot already loaded this request (its sites carry
                # account_no + the site_ids rec-id map) so the capture adds no
                # extra Sites reads on the response path.
                n_acct = update_site_accounts(accounts, site_ids=snap.site_ids, sites=snap.sites)
                if n_acct:
                    logger.info("captured %d site account numbers from %s", n_acct, original_name)
        except Exception:
            logger.exception("site account capture failed (non-fatal)")
    except LwcParseError as e:
        # Operator-actionable: the workbook itself is the problem (wrong sheet
        # name or missing columns), so show the specific message.
        logger.warning("LWC file rejected: %s", e)
        return _error_page(str(e))
    except Exception:
        logger.exception("request failed")
        return _error_page("Something went wrong processing this request — the details have been logged. Try again, and if it recurs contact the administrator.")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    summary = build_summary(original_name, lines, mismatches, sites, active_site_ids=active_site_ids)
    # The pubs with no delivery go to the hub, which emails the area managers
    # (hub_notify.py). After the findings are written; never fails the page.
    hub_notice = hub_notify.send_to_hub(hub_notify.lwc_payload(
        original_name, lwc_hash, lines,
        {sid: (sites.get(sid) or {}).get("name", "") for sid in active_site_ids},
    ))
    try:
        policy = load_pricing_policy()
    except Exception:
        policy = None  # render falls back to defaults
    summary_html = render_summary_html(
        summary,
        accept_url=ext_url("/accept-master-rule"),
        can_accept=role_at_least(principal.role, "admin"),
        policy=policy,
        policy_url=ext_url("/master/policy"),
    )

    return f"""{render_head(principal.email, principal.role)}
<h1>Reconciliation complete</h1>
<p class="sub">{original_name} &middot; <code>{file_rec_id}</code> in Airtable &middot; {mismatch_count} new mismatch rows (a re-upload refreshes or supersedes the earlier rows)</p>
{_master_banner_html(snap.banner_info)}
{hub_notify.notice_html(hub_notice)}
<p>
  <a class="button" href="{AIRTABLE_BASE_URL}" target="_blank">Open Airtable</a>
  <a class="button" href="{ext_url('/lwc')}" style="background:#666">Upload another</a>
</p>
{summary_html}
{PAGE_FOOT}"""


async def _accept_price_change_from_today(
    principal: DrinksPrincipal,
    site_id: str,
    product_code: str,
    tenant_price: float,
) -> JSONResponse:
    """Accept a charged price from a tenant-mismatch line as a FROM-TODAY price
    change over the existing live rule. Backs the mismatch section's button;
    returns JSON for the in-page fetch. Mirrors /master/cell/apply's op routing
    (price_change, or fix_in_place when the live rule already starts today) so
    the same key never collides, and flows through the same master_changes seam.
    Never backdates the master's history; the reconciler checks every line
    against the CURRENT rule (reconcile_lines as_of=today), so re-uploading the
    same weekly file then reconciles against the accepted price."""
    try:
        snap = await run_in_threadpool(load_master_snapshot)
    except Exception:
        logger.exception("accept-overwrite failed before write")
        return JSONResponse(
            {"ok": False, "error": "Something went wrong preparing the change."},
            status_code=500,
        )
    if site_id not in snap.sites or product_code not in snap.product_ids:
        return JSONResponse(
            {"ok": False, "needs_editor": True,
             "error": f"{site_id}/{product_code} is not on the master — add it via the editor."},
            status_code=404,
        )
    winner = master_pages.pivot_winner_for(snap, site_id, product_code)
    if winner is None or winner.tenant_price is None:
        return JSONResponse(
            {"ok": False, "needs_editor": True,
             "error": "No live price to change for this product — add it via the master editor."},
            status_code=409,
        )
    if abs(tenant_price - winner.tenant_price) <= 0.01:
        return JSONResponse(
            {"ok": True, "created": 0, "updated": 0, "already": True,
             "message": f"{site_id}/{product_code} is already set to £{tenant_price:.2f}."}
        )

    today = date.today()
    was = winner.tenant_price
    common = dict(
        site_id=site_id, product_code=product_code, tenant_price=tenant_price,
        status=winner.status or "tenanted", valid_from=today,
        reason=f"accepted charged price from reconciliation (was £{was:.2f})",
        source_note="findings",
    )
    if winner.valid_from == today:
        # The live rule already starts today -> correct it in place (same
        # rule_key) rather than close+reopen on the same date. fb/retro None keep
        # the stored values.
        change = MasterChange(op="fix_in_place", fb_price=None, retro_pct=None, **common)
    elif is_support_rule(winner):
        # The live price is an in-window SUPPORT — it keeps winning at its site
        # for its whole window (reconcile.rule_precedence), so the charged price
        # is accepted INTO the support, in place under its own key: window and
        # standing rule untouched, the standard price still resumes after.
        change = MasterChange(
            op="fix_in_place", fb_price=None, retro_pct=None,
            **{**common, "valid_from": winner.valid_from},
        )
    else:
        change = MasterChange(
            op="price_change", fb_price=winner.fb_price,
            retro_pct=winner.retro_pct or None, **common,
        )

    preview = preview_master_change(change, snap)
    if preview.errors:
        return JSONResponse({"ok": False, "error": "; ".join(preview.errors)}, status_code=400)
    try:
        result = await run_in_threadpool(apply_master_change, change, principal.email)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except Exception:
        logger.exception("accept-overwrite apply failed")
        from airtable_io import invalidate_master_cache  # noqa: E402
        invalidate_master_cache()
        refresh_master_cache_async()
        return JSONResponse(
            {"ok": False,
             "error": "The change could not be saved — please try again "
                      "(and check Airtable in case it was set)."},
            status_code=502,
        )
    # ---- the write SUCCEEDED past this point; never report failure now (a
    # completed change must not surface as a 500). All best-effort. ----
    try:
        publish_patched_snapshot(patch_snapshot_for_change(snap, change, principal.email))
    except Exception:
        logger.exception("accept-overwrite: snapshot patch failed — background refresh will catch up")
    try:
        refresh_master_cache_async()
    except Exception:
        logger.exception("accept-overwrite: cache refresh kick failed")
    try:
        logger.info(
            "findings-overwrite %s/%s £%.2f -> £%.2f by %s",
            site_id, product_code, was, tenant_price, principal.email,
        )
    except Exception:
        pass
    if is_support_rule(winner):
        until = f" (support until {winner.valid_to.isoformat()})" if winner.valid_to else " (open-ended support)"
        message = f"{site_id}/{product_code} support price changed to £{tenant_price:.2f}{until} (was £{was:.2f})"
    else:
        message = f"{site_id}/{product_code} changed to £{tenant_price:.2f} from today (was £{was:.2f})"
    return JSONResponse({
        "ok": True, "created": result.created, "updated": result.updated,
        "message": message,
    })


@app.post("/accept-master-rule")
async def accept_master_rule(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Accept an invoiced price from the reconciliation findings page into the
    live master as a new PricingRule for (site, product). Backs the findings
    page 'Add to master' buttons; returns JSON for the in-page fetch. Flows
    through the same master_changes seam (validate -> apply -> refresh) as the
    master editor, expressed as an 'add_rule' that may auto-create the
    site/product for a product that was not on the master at all."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    site_id = (form.get("site_id") or "").strip()
    product_code = (form.get("product_code") or "").strip()
    product_desc = (form.get("product_desc") or "").strip()

    def _num(name: str):
        raw = (form.get(name) or "").strip()
        if not raw:
            return None
        try:
            v = float(raw)
        except ValueError:
            return "err"
        return v if math.isfinite(v) else "err"

    tenant_price = _num("tenant_price")
    fb_price = _num("fb_price")
    if tenant_price in (None, "err") or (isinstance(tenant_price, float) and tenant_price <= 0):
        return JSONResponse({"ok": False, "error": "A valid positive charged price is required."}, status_code=400)
    if fb_price == "err":
        fb_price = None

    # A tenant pricing MISMATCH line already has a live agreed price. Its button
    # sends overwrite=1: accept the charged price as a price change FROM TODAY
    # (operator choice 2026-07-13 — the master's history is never backdated;
    # since 2026-09-14 the reconciler checks lines against the CURRENT rule, so
    # a re-upload of the file reconciles against the accepted price). This is
    # the deliberate exception to the add_rule path below,
    # which refuses to overwrite a live price; here overwriting IS the intent, so
    # will_close is expected. The write still runs through the same
    # validate -> apply -> patch seam.
    if (form.get("overwrite") or "").strip():
        return await _accept_price_change_from_today(
            principal, site_id, product_code, tenant_price
        )

    vf = _parse_date((form.get("valid_from") or "").strip())
    if vf is None:
        return JSONResponse({"ok": False, "error": "Could not read the effective date."}, status_code=400)

    site_n = _to_str_code(site_id)
    code_n = _to_str_code(product_code)
    try:
        snap = await run_in_threadpool(load_master_snapshot)

        # Inherit the product-level retro when the product is already on the
        # master (the tenant_price_missing case) so the new rule's net price /
        # margin match the rest of the estate. For a product not on the master at
        # all, retro is unknown and stays 0 for a later master update / LWC confirm.
        retro_pct = None
        products = getattr(snap, "products", {}) or {}
        prod = products.get(product_code) or products.get(code_n)
        if prod and fb_price and fb_price > 0:
            retro_gbp = float(prod.get("retro_per_keg") or 0.0)
            if retro_gbp > 0:
                retro_pct = retro_gbp / fb_price

        change = MasterChange(
            op="add_rule",
            site_id=site_id,
            product_code=product_code,
            product_desc=product_desc or None,
            tenant_price=tenant_price,
            fb_price=fb_price if (fb_price and fb_price > 0) else None,
            retro_pct=retro_pct,
            status="tenanted",
            valid_from=vf,
            reason="accepted invoiced price from reconciliation findings",
            source_note="findings",
            create_missing_site=True,
            create_missing_product=True,
        )
        preview = preview_master_change(change, snap)

        if preview.errors:
            # A prior accept can leave the rule ALREADY created at this exact key
            # — e.g. the hub proxy timed out on a cold-cache rebuild and showed a
            # spurious error while the write actually landed. Make the retry
            # idempotent: same price -> report it's already set; a different
            # existing price -> send the operator to the master editor.
            existing = next(
                (r for r in snap.rules
                 if _to_str_code(r.site_id) == site_n
                 and _to_str_code(r.product_code) == code_n
                 and r.valid_from == vf),
                None,
            )
            if existing is not None:
                if existing.tenant_price is not None and abs(existing.tenant_price - tenant_price) <= 0.01:
                    return JSONResponse({
                        "ok": True, "created": 0, "updated": 0, "already": True,
                        "message": f"{site_id}/{product_code} is already set to £{tenant_price:.2f}.",
                    })
                other = (f"£{existing.tenant_price:.2f}" if existing.tenant_price is not None else "a different price")
                return JSONResponse({
                    "ok": False, "needs_editor": True,
                    "error": (
                        f"{other} already starts on {vf.isoformat()} for this product — open it in "
                        "the master editor to change it."
                    ),
                }, status_code=409)
            return JSONResponse({"ok": False, "error": "; ".join(preview.errors)}, status_code=400)

        # A one-click accept must only ADD a genuinely-missing price. If it would
        # CLOSE an existing open rule (e.g. an older invoice line predating a live
        # price), refuse and route to the master editor rather than silently
        # overwriting a live price.
        if preview.will_close:
            return JSONResponse({
                "ok": False,
                "needs_editor": True,
                "error": (
                    "This site already has a live price for this product that accepting would "
                    "replace. Open it in the master editor to change the price with a full preview."
                ),
            }, status_code=409)

        try:
            result = await run_in_threadpool(apply_master_change, change, principal.email)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        except Exception:
            logger.exception("accept apply failed")
            from airtable_io import invalidate_master_cache  # noqa: E402
            invalidate_master_cache()
            refresh_master_cache_async()
            return JSONResponse({
                "ok": False,
                "error": "The change could not be saved — please try again (and check Airtable in case it was set).",
            }, status_code=502)
    except Exception:
        logger.exception("accept-master-rule failed before write")
        return JSONResponse({
            "ok": False,
            "error": "Something went wrong preparing the change. If it recurs, check Airtable in case the price was set.",
        }, status_code=500)

    # ---- the write SUCCEEDED past this point; never report failure now. Keep the
    # cache warm (a completed accept must not leave it on None → a ~30s inline
    # rebuild that times out the hub proxy). All best-effort. ----
    try:
        publish_patched_snapshot(patch_snapshot_for_change(snap, change, principal.email))
    except Exception:
        logger.exception("accept: snapshot patch failed — background refresh will catch up")
    try:
        refresh_master_cache_async()
    except Exception:
        logger.exception("accept: cache refresh kick failed")
    try:
        logger.info(
            "findings-accept %s/%s -> £%.2f by %s (created=%d updated=%d)",
            site_id, product_code, tenant_price, principal.email, result.created, result.updated,
        )
    except Exception:
        pass
    return JSONResponse({
        "ok": True,
        "created": result.created,
        "updated": result.updated,
        "message": f"{site_id}/{product_code} set to £{tenant_price:.2f} from {vf.isoformat()}",
    })


def _policy_page_html(policy: dict | None, saved: bool = False, errors: list | None = None) -> str:
    p = policy or {}
    _c = p.get("cask_margin_gbp")
    cask = float(_c) if _c is not None else 35.0
    _g = p.get("draught_target_gp")
    gp = float(_g) if _g is not None else 0.40
    gp_pct = gp * 100 if gp < 1 else gp
    eff = p.get("effective_from") or "2026-04-01"
    review = p.get("next_review_date") or "2027-04-01"
    if errors:
        msg = "<div class='result err'><ul>" + "".join(f"<li>{escape(e)}</li>" for e in errors) + "</ul></div>"
    elif saved:
        msg = ("<div class='result' style='border-color:#9ecb9e;background:#eef7ea'>Saved. "
               "New suggested prices take effect immediately.</div>")
    else:
        msg = ""
    return f"""
<p class="sub" style="margin-top:0"><a href="{ext_url('/lwc')}">&larr; Back to LWC</a></p>
<h1>Suggested-price policy</h1>
<p class="sub">These drive the <strong>Suggested</strong> price on the reconciliation findings page
and the prices the LWC email instructs. Cask is a fixed &pound;/keg margin over FB cost; other draught
targets a gross-margin % of the selling price (pre-retro).</p>
{msg}
<form action="{ext_url('/master/policy/apply')}" method="post" style="max-width:540px">
  <label for="cask">Cask margin (&pound; per keg, over FB cost)</label>
  <input type="number" step="0.01" min="0" name="cask_margin_gbp" id="cask" value="{cask:.2f}" required>
  <label for="gp">Target draught margin (% gross margin, pre-retro)</label>
  <input type="number" step="0.1" min="0" max="99.9" name="draught_target_gp_pct" id="gp" value="{gp_pct:.1f}" required>
  <label for="eff">Effective from</label>
  <input type="date" name="effective_from" id="eff" value="{escape(str(eff))}" required>
  <label for="review">Next review date (annual RPI uplift)</label>
  <input type="date" name="next_review_date" id="review" value="{escape(str(review))}" required>
  <p class="help">On/after the review date, the findings page shows a reminder to increase these and
  <strong>inform LWC that the cask margin rises across the board</strong>. After the annual RPI uplift,
  bump the cask margin here and roll this date forward a year.</p>
  <button type="submit">Save policy</button>
</form>
"""


@app.get("/master/policy", response_class=HTMLResponse)
async def master_policy(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Admin box for the suggested-price policy (cask £/keg, target draught GP,
    effective + next-review dates). Reads with defaults, so it works before the
    Config table exists."""
    try:
        policy = await run_in_threadpool(load_pricing_policy)
    except Exception:
        logger.exception("policy load failed")
        policy = None
    body = _policy_page_html(policy, saved=(request.query_params.get("saved") == "1"))
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.post("/master/policy/apply")
async def master_policy_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()

    def _num(name: str):
        try:
            v = float((form.get(name) or "").strip())
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    cask = _num("cask_margin_gbp")
    gp_pct = _num("draught_target_gp_pct")
    eff_d = _parse_date((form.get("effective_from") or "").strip())
    review_d = _parse_date((form.get("next_review_date") or "").strip())

    errors: list[str] = []
    if cask is None or cask < 0:
        errors.append("Cask margin must be a non-negative number.")
    if gp_pct is None or not (0 <= gp_pct < 100):
        errors.append("Target draught margin must be a percentage between 0 and 100.")
    if eff_d is None:
        errors.append("Effective-from date is not a valid date.")
    if review_d is None:
        errors.append("Next-review date is not a valid date.")

    async def _rerender(errs: list[str], status: int) -> HTMLResponse:
        try:
            pol = await run_in_threadpool(load_pricing_policy)
        except Exception:
            pol = None
        return HTMLResponse(
            f"{render_head(principal.email, principal.role)}{_policy_page_html(pol, errors=errs)}{PAGE_FOOT}",
            status_code=status,
        )

    if errors:
        return await _rerender(errors, 400)

    # Store dates normalised to ISO (the form's <input type=date> already yields
    # ISO, but a direct/curl submit could send an ambiguous non-ISO string).
    values = {
        "cask_margin_gbp": cask,
        "draught_target_gp": gp_pct / 100.0,
        "effective_from": eff_d.isoformat(),
        "next_review_date": review_d.isoformat(),
    }
    try:
        await run_in_threadpool(save_pricing_policy, values, principal.email)
    except Exception:
        logger.exception("policy save failed")
        return await _rerender([
            "Could not save the policy — please try again.",
            "If this persists, the Airtable token may need schema (metadata) access to create the Config table.",
        ], 502)
    logger.info("pricing-policy updated by %s (cask=%.2f gp=%.3f)", principal.email, cask, gp_pct / 100.0)
    return RedirectResponse(ext_url("/master/policy") + "?saved=1", status_code=303)


@app.post("/upload-retro", response_class=HTMLResponse)
def upload_retro(
    file: UploadFile = File(...),
    supplier: str = Form("LWC"),
    principal: DrinksPrincipal = Depends(require_drinks_role("editor")),
):
    original_name = file.filename or "uploaded.xlsx"
    if not original_name.lower().endswith(".xlsx"):
        return _error_page(f"File must be .xlsx (got {original_name!r})")

    suffix = Path(original_name).suffix or ".xlsx"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(_read_upload_capped(file))
            tmp_path = tmp.name

        master = load_agreed_retros()
        if not any(v.get("agreed_retro", 0) > 0 for v in master.values()):
            return _error_page("No agreed retros found in Products. Run build-master with a cost file first.")

        lines = parse_lwc_retro(tmp_path)
        summary = build_retro_summary(original_name, lines, master)

        file_rec_id = upsert_file_record(
            tmp_path,
            supplier=supplier,
            line_count=len(lines),
            file_name_override=original_name,
        )
        n_findings = write_retro_findings(summary, file_rec_id)
    except Exception:
        logger.exception("request failed")
        return _error_page("Something went wrong processing this request — the details have been logged. Try again, and if it recurs contact the administrator.")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    summary_html = render_retro_summary_html(summary)
    return f"""{render_head(principal.email, principal.role)}
<h1>Retro reconciliation complete</h1>
<p class="sub">{original_name} &middot; <code>{file_rec_id}</code> in Airtable &middot; {n_findings} new findings rows (a re-upload refreshes or supersedes the earlier rows)</p>
{_master_banner_html()}
<p>
  <a class="button" href="{AIRTABLE_BASE_URL}" target="_blank">Open Airtable</a>
  <a class="button" href="{ext_url('/lwc')}" style="background:#666">Upload another</a>
</p>
{summary_html}
{PAGE_FOOT}"""


@app.get("/export-master")
def export_master(principal: DrinksPrincipal = Depends(require_drinks_role("viewer"))):
    """Download the current online master as a wide-form Excel. Built from
    the cached snapshot (sub-second) — the previous fresh-sweep build took
    ~30s+ and timed out the hub proxy as a bare Internal Server Error."""
    from master_export import build_master_xlsx_bytes_from_snapshot  # lazy: keeps openpyxl off the boot path
    try:
        snap = load_master_snapshot()
        data = build_master_xlsx_bytes_from_snapshot(snap)
    except Exception:
        logger.exception("request failed")
        return _error_page("Something went wrong processing this request — the details have been logged. Try again, and if it recurs contact the administrator.")
    filename = f"FB_Taverns_Cost_Price_File_{date.today().isoformat()}.xlsx"
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/deal-products")
def api_deal_products(request: Request):
    """JSON product/cost feed for the tenancy hub's Deal Generator (server-to-
    server: the hub calls with a shared bearer token, DEAL_PRODUCTS_TOKEN in
    both Render services — NOT a browser/session route, so it bypasses the
    Supabase principal). Read-only, served from the cached master snapshot."""
    expected = os.environ.get("DEAL_PRODUCTS_TOKEN", "")
    if not expected:
        return JSONResponse({"detail": "feed not configured"}, status_code=503)
    if not token_ok(request.headers.get("authorization"), expected):
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    try:
        snap = load_master_snapshot()
        return JSONResponse(build_deal_products_payload(snap))
    except Exception:
        logger.exception("deal-products feed failed")
        return JSONResponse({"detail": "snapshot unavailable"}, status_code=503)


@app.get("/api/site-prices")
def api_site_prices(request: Request, lwc_site: str = "", tennents_account: str = ""):
    """Per-pub price feed for the hub's bar plans (server-to-server, the same
    shared bearer token as /api/deal-products — read-only). No query: every pub
    on both price files, for the hub to link its sites. ?lwc_site=<LWC site
    number> or ?tennents_account=<account>: that pub's prices, margin per barrel
    included. 404 when the pub is not on the file."""
    expected = os.environ.get("DEAL_PRODUCTS_TOKEN", "")
    if not expected:
        return JSONResponse({"detail": "feed not configured"}, status_code=503)
    if not token_ok(request.headers.get("authorization"), expected):
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    try:
        if lwc_site.strip():
            payload = build_lwc_site_payload(load_master_snapshot(), lwc_site)
        elif tennents_account.strip():
            payload = build_tennents_site_payload(load_tennents_master(), tennents_account)
        else:
            payload = build_site_index(load_master_snapshot(), load_tennents_master())
    except Exception:
        logger.exception("site-prices feed failed")
        return JSONResponse({"detail": "price files unavailable"}, status_code=503)
    if payload is None:
        return JSONResponse({"detail": "pub not on the price file"}, status_code=404)
    return JSONResponse(payload)


def _apply_bar_plan_line(req: dict, line: dict, master) -> dict:
    """Put ONE approved bar plan price on the price file; never raises."""
    code, tk = line["code"], line["tenant_keg"]
    note = f"bar plan {req['note']}".strip() if req["note"] else "bar plan (hub)"
    out = {"code": code, "tenant_keg": tk}
    try:
        if req["supplier"] == "lwc":
            err = _apply_lwc_cell(req["site"], code, tk, req["actor"], note=note[:120])
            return {**out, "ok": not err, "message": err or "set"}
        sku = master.find_sku(code)
        if sku is None:
            return {**out, "ok": False, "message": "not on SKU_Master: add the product to the Tennent's master first"}
        off = tennents_off_for_tenant_keg(sku.wsp_per_brl, keg_brl_factor(sku), tk)
        change = plan_bar_plan_change(master, req["site"], code, f"{off:.2f}")
        r = set_tennents_site_price(master, change, req["actor"], note)
        return {**out, "ok": True, "off_invoice_per_brl": off,
                "tenant_keg_applied": change.net_keg(off),
                "message": "already" if r.get("action") == "already" else "set"}
    except ValueError as exc:
        return {**out, "ok": False, "message": str(exc)}
    except Exception:
        logger.exception("bar plan price %s %s %s failed", req["supplier"], req["site"], code)
        return {**out, "ok": False, "message": "failed writing to the price file"}


@app.post("/api/bar-plan-prices")
async def api_bar_plan_prices(request: Request):
    """Write the tenant prices on a bar plan Jason approved in the hub
    (server-to-server, the same shared bearer token as /api/site-prices). The
    approval is the hub's; this only puts the approved figures on the price
    file, one line at a time, each through the same planner and writer as the
    grid and the bar plan form, and says per line what happened."""
    expected = os.environ.get("DEAL_PRODUCTS_TOKEN", "")
    if not expected:
        return JSONResponse({"detail": "feed not configured"}, status_code=503)
    if not token_ok(request.headers.get("authorization"), expected):
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "body must be JSON"}, status_code=400)
    req, why = parse_bar_plan_prices(body)
    if req is None:
        return JSONResponse({"detail": why}, status_code=400)

    def run():
        master = load_tennents_master() if req["supplier"] == "tennents" else None
        return [_apply_bar_plan_line(req, line, master) for line in req["lines"]]

    try:
        results = await run_in_threadpool(run)
    except Exception:
        logger.exception("bar-plan-prices failed")
        return JSONResponse({"detail": "price files unavailable"}, status_code=503)
    logger.info("bar plan prices (%s %s) by %s: %d set, %d refused", req["supplier"], req["site"], req["actor"],
                sum(1 for r in results if r["ok"]), sum(1 for r in results if not r["ok"]))
    return JSONResponse({"supplier": req["supplier"], "site": req["site"], "lines": results})


@app.get("/api/tennents-pricer")
def api_tennents_pricer(request: Request, account: str = ""):
    """One pub's Tennents pricer for the hub to email David Simpson after a
    Scottish bar plan is approved (server-to-server, the same shared bearer
    token as /api/site-prices; read-only). JSON: the locked file as base64 plus
    the off-invoice each code carries and what the file cannot carry
    (tennents_pricer.pricer_for_hub). 404 when the pub is not on the master."""
    from tennents_price_export import find_site
    from tennents_pricer import pricer_for_hub
    expected = os.environ.get("DEAL_PRODUCTS_TOKEN", "")
    if not expected:
        return JSONResponse({"detail": "feed not configured"}, status_code=503)
    if not token_ok(request.headers.get("authorization"), expected):
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    if not account.strip():
        return JSONResponse({"detail": "account is required"}, status_code=400)
    try:
        master = load_tennents_master()
        target = find_site(master, account)
        if target is None:
            return JSONResponse({"detail": "pub not on the Tennents master"}, status_code=404)
        return JSONResponse(pricer_for_hub(master, target))
    except Exception:
        logger.exception("tennents pricer for hub failed")
        return JSONResponse({"detail": "pricer unavailable"}, status_code=503)


@app.post("/upload-master", response_class=HTMLResponse)
def upload_master(
    file: UploadFile = File(...),
    valid_from: str = Form(...),
    reason: str = Form(""),
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    original_name = file.filename or "uploaded.xlsx"
    if not original_name.lower().endswith(".xlsx"):
        return _error_page(f"File must be .xlsx (got {original_name!r})")

    vf = _parse_date(valid_from)
    if vf is None:
        return _error_page(f"Could not parse 'Effective from' date: {valid_from!r}")

    suffix = Path(original_name).suffix or ".xlsx"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(_read_upload_capped(file))
            tmp_path = tmp.name

        # Push directly to Airtable WITHOUT writing to local CSV — the deployed
        # service has no persistent disk, and Airtable is the source of truth.
        rules, sites, products = parse_fb_cost_file(tmp_path)
        for r in rules:
            r.valid_from = vf
            if reason:
                r.reason = reason
            r.source = original_name
        rule_count = len(rules)
        product_count = len(products)
        retros_with_value = sum(1 for p in products.values() if (p.get("retro_per_keg") or 0) > 0)

        # Snapshot BEFORE the write (normally cache-warm) so the grid can be
        # patched + re-published afterwards — a plain invalidate would leave
        # the operator's next /master click doing the ~30s inline sweep that
        # times out the hub proxy.
        try:
            snap_before = load_master_snapshot()
        except Exception:
            snap_before = None

        # Active supports (window not ended by the effective date) keep their
        # agreed tenant price and keep WINNING at their site
        # (reconcile.rule_precedence); only their cost side follows the file's
        # product-level list price / retro, rewritten in place under the
        # support's own rule_key. Supports on products absent from the file are
        # left alone. Without a snapshot (cold cache) they are skipped — the
        # next cost change or re-upload catches them up.
        support_patches = (
            _cost_file_support_patches(snap_before.rules, rules, vf, original_name)
            if snap_before is not None else []
        )
        if snap_before is None:
            logger.warning("upload-master: no snapshot — supports' cost side not refreshed")
        to_write = rules + support_patches
        lookups: dict = {}
        rules_created, rules_updated, rules_closed = upsert_pricing_rules(
            to_write, close_keys_at_date=vf, lookups_out=lookups
        )
        # Reuse the product map built above so we don't re-read the Products table.
        products_created, products_updated = upsert_products_with_retros(
            products, existing_by_code=lookups.get("product_ids")
        )
    except Exception:
        logger.exception("request failed")
        return _error_page("Something went wrong processing this request — the details have been logged. Try again, and if it recurs contact the administrator.")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    # Instant grid: mirror the whole-file upsert onto the cached snapshot and
    # re-publish, then reconcile from Airtable in the background.
    try:
        if snap_before is not None:
            from dataclasses import replace as _dc_replace
            patched = patch_snapshot_for_bulk_upsert(snap_before, to_write, vf)
            new_sites = dict(patched.sites)
            for sid, sname in (sites or {}).items():
                cur = new_sites.get(sid)
                if cur is None:
                    new_sites[sid] = {"name": sname or "", "status": "tenanted",
                                      "country": "england", "notes": "",
                                      "_rec_id": "pending-refresh"}
                elif sname and not cur.get("name"):
                    new_sites[sid] = {**cur, "name": sname}
            new_products = dict(getattr(patched, "products", {}) or {})
            for code, info in (products or {}).items():
                new_products[code] = {
                    "desc": info.get("name") or (new_products.get(code) or {}).get("desc") or "",
                    "retro_per_keg": float(info.get("retro_per_keg") or 0.0),
                }
            publish_patched_snapshot(
                _dc_replace(patched, sites=new_sites, products=new_products)
            )
    except Exception:
        logger.exception("snapshot patch failed — grid catches up on refresh")
    refresh_master_cache_async()

    return f"""{render_head(principal.email, principal.role)}
<h1>Master uploaded</h1>
<p class="sub">{escape(original_name)} &middot; effective from {vf.isoformat()}</p>
{_master_banner_html()}
<div class="result">
  <div class="summary-row"><span>Rules in file</span><strong>{rule_count}</strong></div>
  <div class="summary-row"><span>Rules created</span><strong>{rules_created}</strong></div>
  <div class="summary-row"><span>Rules updated</span><strong>{rules_updated}</strong></div>
  <div class="summary-row"><span>Prior rules closed at {vf.isoformat()}</span><strong>{rules_closed}</strong></div>
  {f'<div class="summary-row"><span>Supported prices kept (cost side updated)</span><strong>{len(support_patches)}</strong></div>' if support_patches else ""}
  <div class="summary-row"><span>Products created</span><strong>{products_created}</strong></div>
  <div class="summary-row"><span>Products updated</span><strong>{products_updated}</strong></div>
  <div class="summary-row"><span>Products with retros</span><strong>{retros_with_value}</strong></div>
  {f'<div class="summary-row"><span>Reason</span><span>{escape(reason)}</span></div>' if reason else ""}
</div>
<p style="margin-top:1.5em">
  <a class="button" href="{ext_url('/master')}">View price grid</a>
  <a class="button" href="{AIRTABLE_BASE_URL}" target="_blank" style="background:#666">Open Airtable</a>
  <a class="button" href="{ext_url('/')}" style="background:#666">Back to home</a>
</p>
{PAGE_FOOT}"""


@app.post("/add-support", response_class=HTMLResponse)
def add_support(
    text: str = Form(...),
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Parse a natural-language support request and create the rule in Airtable."""
    text = (text or "").strip()
    if not text:
        return _error_page("Support description is empty.")

    try:
        # Lookup tables Claude needs to resolve site + product references. Read
        # from the SWR-cached master snapshot (≤60s stale, refreshed on every
        # write) — NOT ~5 fresh full-table Airtable sweeps, which together with
        # the LLM call below pushed this one POST toward the 30s hub-proxy
        # timeout. Sites/products/rules don't change second-to-second, so a
        # cache-fresh view is right here.
        snap = load_master_snapshot()
        rules = snap.rules
        products = {
            code: {"description": (info or {}).get("desc") or ""}
            for code, info in (getattr(snap, "products", {}) or {}).items()
        }
        # Filter sites to those with active rules so the LLM doesn't pick a retired one
        active_sites = {r.site_id for r in rules if r.valid_to is None}
        sites = {sid: info for sid, info in snap.sites.items() if sid in active_sites}

        parsed = parse_support_request(text, sites, products)
        errors = validate_support_fields(parsed, sites, products)
        if errors:
            err_html = "".join(f"<li>{escape(e)}</li>" for e in errors)
            parsed_html = "".join(
                f"<div class='summary-row'><span>{escape(k)}</span><span>{escape(str(v))}</span></div>"
                for k, v in parsed.items()
            )
            return _error_page(
                f"<p>The description couldn't be parsed cleanly. Reword and try again, or fix in Airtable directly.</p>"
                f"<ul>{err_html}</ul>"
                f"<h3>What Claude returned:</h3><div class='result'>{parsed_html}</div>"
            )

        # Build a single Rule and push to Airtable. close_keys_at_date=None
        # because a support rule LAYERS ON TOP of the standard rule — the
        # standard rule must remain active so it resumes after valid_to.
        sid = parsed["site_id"]
        code = parsed["product_code"]
        vf = _parse_date(parsed["valid_from"])
        vt = _parse_date(parsed["valid_to"])
        new_price = float(parsed["new_tenant_price"])
        reason = (parsed.get("reason") or "").strip()

        # The support's COST side — what makes wrong_fb_price checks and the
        # margin display right inside the window. FB list price: the site's
        # OWN standing rule on the support's start date (the figure the grid
        # shows for that cell), else any open rule of the product (the list
        # price is product-level). retro_pct: the product-level retro
        # (Products.retro_per_keg) over that list, exactly as every cost path
        # sets it — no longer a hard-coded 0 — else the standing rule's own.
        standing = winning_rule(
            [r for r in rules
             if r.site_id == sid and r.product_code == code and not is_support_rule(r)],
            vf or date.today(),
        )
        existing_fb = (
            standing.fb_price if standing is not None and standing.fb_price is not None
            else next(
                (r.fb_price for r in rules
                 if r.product_code == code and r.valid_to is None and r.fb_price is not None),
                None,
            )
        )
        retro_gbp = float(
            ((getattr(snap, "products", {}) or {}).get(code) or {}).get("retro_per_keg") or 0.0
        )
        if existing_fb and retro_gbp:
            retro_pct = retro_gbp / existing_fb
        elif standing is not None:
            retro_pct = standing.retro_pct or 0.0
        else:
            retro_pct = 0.0
        existing_desc = next(
            (r.product_desc for r in rules if r.product_code == code and r.product_desc),
            "",
        )

        rule = Rule(
            site_id=sid,
            product_code=code,
            product_desc=existing_desc,
            tenant_price=new_price,
            fb_price=existing_fb,
            retro_pct=retro_pct,
            valid_from=vf,
            valid_to=vt,
            status="supported",
            reason=reason,
            source=f"support_form ({text[:80]})",
        )

        from airtable_io import upsert_pricing_rules  # noqa: E402
        created, updated, _closed = upsert_pricing_rules([rule], close_keys_at_date=None)
    except KeyError as e:
        return _error_page(
            f"<p>Server is missing a required setting: <code>{escape(str(e))}</code>.</p>"
            f"<p>Set <code>ANTHROPIC_API_KEY</code> in the Render environment to enable natural-language parsing.</p>"
        )
    except Exception:
        logger.exception("request failed")
        return _error_page("Something went wrong processing this request — the details have been logged. Try again, and if it recurs contact the administrator.")

    # Instant grid: the support is the winner at its cell from vf (a support
    # closes nothing, which patch_snapshot_for_bulk_upsert mirrors), so publish
    # the patched snapshot rather than leaving the next /master read on the
    # pre-support cache for up to a minute. Best-effort; the write is done.
    try:
        publish_patched_snapshot(
            patch_snapshot_for_bulk_upsert(snap, [rule], vf or date.today())
        )
    except Exception:
        logger.exception("add-support: snapshot patch failed — grid catches up on refresh")
    refresh_master_cache_async()

    site_name = (sites.get(sid) or {}).get("name", "")
    product_desc = products.get(code, {}).get("description", existing_desc)
    fb_disp = f"£{existing_fb:,.2f}" if existing_fb is not None else "—"
    retro_disp = f"£{retro_gbp:,.2f}" if retro_gbp else "—"

    return f"""{render_head(principal.email, principal.role)}
<h1>Support added</h1>
<p class="sub">Standard rule remains active — this support layers on top until it ends.</p>
{_master_banner_html()}
<div class="result">
  <div class="summary-row"><span>Site</span><strong>{escape(sid)} {escape(site_name)}</strong></div>
  <div class="summary-row"><span>Product</span><strong>{escape(code)} {escape(product_desc)}</strong></div>
  <div class="summary-row"><span>Support tenant price</span><strong>£{new_price:,.2f}</strong></div>
  <div class="summary-row"><span>FB list price (inherited)</span><strong>{fb_disp}</strong></div>
  <div class="summary-row"><span>Retro P/Keg (inherited)</span><strong>{retro_disp}</strong></div>
  <div class="summary-row"><span>Valid from</span><strong>{vf.isoformat() if vf else '?'}</strong></div>
  <div class="summary-row"><span>Valid to</span><strong>{vt.isoformat() if vt else '?'}</strong></div>
  <div class="summary-row"><span>Reason</span><span>{escape(reason)}</span></div>
  <div class="summary-row"><span>Original description</span><span><em>{escape(text)}</em></span></div>
  <div class="summary-row"><span>Airtable</span><span>created={created} updated={updated}</span></div>
</div>
<p style="margin-top:1.5em">
  <a class="button" href="{AIRTABLE_BASE_URL}" target="_blank">Open Airtable</a>
  <a class="button" href="{ext_url('/')}" style="background:#666">Back to home</a>
</p>
{PAGE_FOOT}"""


# ---------- Pricing-master editor (/master*) ----------
# Design: docs/master-editor-design.md §3.3-§3.5, §4. Grid = viewer; every
# mutation (and the preview) = admin, matching /upload-master and /add-support.
# All mutating POSTs carry the _is_cross_origin guard — master writes are
# exactly the blast radius CSRF matters for. Every mutation flows through
# preview_master_change (validates) -> apply_master_change (the ONLY apply
# path, stamps source="editor:<email>").

_GENERIC_ERR = (
    "Something went wrong processing this request — the details have been "
    "logged. Try again, and if it recurs contact the administrator."
)


def _support_cost_patches(
    rules, product_code: str, today: date, new_fb: float | None,
    retro_final: float, cur_retro: float, note: str, source: str,
    out_code: str | None = None, out_desc: str | None = None,
) -> list:
    """In-place COST-side rewrites for the product's active supports (window
    not ended by today): the FB list price (the new one, or the support's own
    when only the retro moved) and retro_pct = retro £ / list — tenant price,
    window and status untouched. A support keeps WINNING at its site for its
    whole window (reconcile.rule_precedence), so it must not be re-dated (its
    key would collide with today's tenanted successor) and must not be left on
    the old cost figures (wrong_fb_price would misfire inside the window).
    Pushed through the same upsert as the tenanted successors: a same-key
    PATCH, and a supported row never triggers the close pass."""
    out: list = []
    for s in active_supports(rules, product_code, today):
        fb = new_fb if new_fb is not None else s.fb_price
        retro_pct = (retro_final / fb) if (fb and retro_final) else 0.0
        out.append(support_cost_patch(
            s, fb_price=fb, retro_pct=retro_pct,
            note=f"{note} (was fb {s.fb_price}, retro £{cur_retro:g}); support price kept",
            source=source, product_code=out_code, product_desc=out_desc,
        ))
    return out


def _cost_file_support_patches(rules, file_rules: list, vf: date, source: str) -> list:
    """/upload-master's counterpart of _support_cost_patches: every active
    support (window not ended by ``vf``) on a product the cost file carries
    takes the file's product-level list price and retro_pct; supports on
    products not in the file are left alone."""
    file_fb: dict = {}
    file_retro_pct: dict = {}
    for r in file_rules:
        if r.product_code not in file_fb and r.fb_price is not None:
            file_fb[r.product_code] = r.fb_price
            file_retro_pct[r.product_code] = r.retro_pct or 0.0
    out: list = []
    for s in active_supports(rules, None, vf):
        fb = file_fb.get(s.product_code)
        if fb is None:
            continue
        out.append(support_cost_patch(
            s, fb_price=fb, retro_pct=file_retro_pct[s.product_code],
            note=f"cost file {source}: list/retro updated; support price kept",
            source=source,
        ))
    return out


def _master_not_found_page(principal: DrinksPrincipal, rule_key: str) -> HTMLResponse:
    """Polite 404 when a rule_key no longer resolves against the snapshot
    (e.g. edited or removed since the grid page was rendered)."""
    return HTMLResponse(
        f"""{render_head(principal.email, principal.role)}
<h1>Rule not found</h1>
<div class="result err">No pricing rule matches <code>{escape(rule_key)}</code>.
It may have been changed or removed since the list was loaded (the list is cached for up to a minute).</div>
<p><a href="{ext_url('/master')}">Back to master</a></p>
{PAGE_FOOT}""",
        status_code=404,
    )


@app.get("/master", response_class=HTMLResponse)
def master_grid(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("viewer")),
):
    """The master over the CACHED snapshot (never a fresh Airtable sweep — §3.4).
    Default view is the Excel-style pivot (products × sites); ?view=list is the
    detailed per-rule grid with history/filters/pagination."""
    try:
        params = dict(request.query_params)
        snap = load_master_snapshot()
        if params.get("view") == "list":
            # The upload-provenance banner stays on the detailed list only —
            # the grid is the source of truth now, so it's noise there.
            banner = _master_banner_html(snap.banner_info)
            body = master_pages.render_master_grid(
                snap, params, is_admin=principal.is_admin, banner_html=banner
            )
        else:
            body = master_pages.render_master_pivot(
                snap, params, is_admin=principal.is_admin
            )
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.get("/master/edit", response_class=HTMLResponse)
def master_edit(
    rule_key: str = "",
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Single-rule page: current values + the two edit forms (change-from-date
    vs fix-in-place — the semantic split is the main user-error surface)."""
    try:
        snap = load_master_snapshot()
        rule = master_pages.find_rule(snap, rule_key)
        if rule is None:
            return _master_not_found_page(principal, rule_key)
        body = master_pages.render_edit_page(snap, rule)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.get("/master/end", response_class=HTMLResponse)
def master_end(
    rule_key: str = "",
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    try:
        snap = load_master_snapshot()
        rule = master_pages.find_rule(snap, rule_key)
        if rule is None:
            return _master_not_found_page(principal, rule_key)
        body = master_pages.render_end_page(snap, rule)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.get("/master/add", response_class=HTMLResponse)
def master_add(
    site_id: str = "",
    product_code: str = "",
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """site_id/product_code (optional GET params) prefill the selects — the
    pivot's edit mode links blank cells here."""
    try:
        snap = load_master_snapshot()
        body = master_pages.render_add_page(snap, site_id=site_id, product_code=product_code)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.get("/master/cell", response_class=HTMLResponse)
def master_cell(
    site_id: str = "",
    product_code: str = "",
    fsite: str = "",
    fq: str = "",
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """The Excel-like single-cell editor the pivot's edit mode links to:
    amend / remove / add ONE price. fsite/fq return the operator to the same
    filtered grid view after saving."""
    try:
        snap = load_master_snapshot()
        if site_id not in snap.sites or product_code not in snap.product_ids:
            return _master_not_found_page(principal, f"{site_id}|{product_code}")
        body = master_pages.render_cell_page(snap, site_id, product_code, fsite=fsite, fq=fq)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.get("/master/site", response_class=HTMLResponse)
def master_site(
    site_id: str = "",
    fsite: str = "",
    fq: str = "",
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Set/correct a site's display name (linked from the grid's edit-mode
    site headers — auto-created sites have no name)."""
    try:
        snap = load_master_snapshot()
        if site_id not in snap.sites:
            return _master_not_found_page(principal, site_id)
        body = master_pages.render_site_name_page(snap, site_id, fsite=fsite, fq=fq)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.post("/master/site/apply")
async def master_site_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Site settings ops: rename (default) · end_all (end every current price —
    'site leaves the estate') · delete (record removal, only with NO history)."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    site_id = (form.get("site_id") or "").strip()
    fsite = (form.get("fsite") or "").strip()
    fq = (form.get("fq") or "").strip()
    name = (form.get("name") or "").strip()
    account_no = (form.get("account_no") or "").strip()
    do = (form.get("do") or "rename").strip()

    try:
        snap = await run_in_threadpool(load_master_snapshot)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    if site_id not in snap.sites:
        return _master_not_found_page(principal, site_id)

    def _rerender(errors: list[str]) -> HTMLResponse:
        body = master_pages.render_site_name_page(
            snap, site_id, fsite=fsite, fq=fq, errors=errors
        )
        return HTMLResponse(
            f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}",
            status_code=400,
        )

    from dataclasses import replace as _dc_replace
    today = date.today()

    if do == "end_all":
        try:
            n = await run_in_threadpool(
                end_all_site_rules, site_id, today,
                "site removed from master",
                f"site-remove:{principal.email}",
            )
        except ValueError as exc:
            return _rerender([str(exc)])
        except Exception:
            logger.exception("site end_all failed")
            return _error_page(_GENERIC_ERR)
        logger.info("site %s removed from master by %s (%d rules ended)", site_id, principal.email, n)
        # patch: close this site's open rules in the cached snapshot
        try:
            rules = [
                _dc_replace(
                    r,
                    valid_to=(
                        today if (r.valid_from is None or r.valid_from < today)
                        else r.valid_from + timedelta(days=1)
                    ),
                )
                if (r.site_id == site_id and r.valid_to is None) else r
                for r in snap.rules
            ]
            publish_patched_snapshot(_dc_replace(snap, rules=rules))
        except Exception:
            logger.exception("snapshot patch failed — grid catches up on refresh")
        refresh_master_cache_async()
        return RedirectResponse(
            ext_url("/master") + "?" + urlencode([("edit", "1"), ("saved", "1")]),
            status_code=303,
        )

    if do == "delete":
        try:
            await run_in_threadpool(delete_site, site_id)
        except ValueError as exc:
            return _rerender([str(exc)])
        except Exception:
            logger.exception("site delete failed")
            return _error_page(_GENERIC_ERR)
        logger.info("site %s deleted by %s", site_id, principal.email)
        try:
            sites = {k: v for k, v in snap.sites.items() if k != site_id}
            site_ids = {k: v for k, v in snap.site_ids.items() if k != site_id}
            publish_patched_snapshot(_dc_replace(snap, sites=sites, site_ids=site_ids))
        except Exception:
            logger.exception("snapshot patch failed — grid catches up on refresh")
        refresh_master_cache_async()
        return RedirectResponse(
            ext_url("/master") + "?" + urlencode([("edit", "1"), ("saved", "1")]),
            status_code=303,
        )

    # default: save name (+ account number). Name stays required; the account
    # number is optional (blank clears it).
    if not name:
        return _rerender(["the site name must not be empty"])
    # A blank account field means "leave the stored account unchanged" (pass
    # None -> update_site_fields skips it), NOT "clear it". This removes the
    # lost-update where saving a name would blank an account that a concurrent
    # upload had just auto-captured. To change an account, type the new value.
    try:
        await run_in_threadpool(
            update_site_fields, site_id, {"name": name, "account_no": account_no or None}
        )
    except ValueError as exc:
        return _rerender([str(exc)])
    except Exception:
        logger.exception("site save failed")
        return _error_page(_GENERIC_ERR)

    # Same instant-grid pattern as the cell editor: patch the cached snapshot
    # (new name + account number in the sites dict) and re-publish, then
    # reconcile async. Blank keeps the previously-stored account, mirroring the
    # write above.
    try:
        sites = dict(snap.sites)
        kept_acct = account_no or (sites.get(site_id, {}) or {}).get("account_no", "")
        sites[site_id] = {**sites[site_id], "name": name, "account_no": kept_acct}
        publish_patched_snapshot(_dc_replace(snap, sites=sites))
    except Exception:
        logger.exception("snapshot patch failed — grid catches up on refresh")
    refresh_master_cache_async()

    back = [("edit", "1"), ("saved", "1")]
    if fsite:
        back.append(("site", fsite))
    if fq:
        back.append(("q", fq))
    return RedirectResponse(
        ext_url("/master") + "?" + urlencode(back), status_code=303
    )


@app.get("/master/site/new", response_class=HTMLResponse)
def master_site_new(
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    body = master_pages.render_site_new_page()
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.post("/master/site/create")
async def master_site_create(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    site_id = (form.get("site_id") or "").strip()
    name = (form.get("name") or "").strip()

    def _rerender(errors: list[str]) -> HTMLResponse:
        body = master_pages.render_site_new_page(errors=errors, site_id=site_id, name=name)
        return HTMLResponse(
            f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}",
            status_code=400,
        )

    if not site_id or not name:
        return _rerender(["both the site id and the name are required"])
    try:
        rec_id = await run_in_threadpool(create_site, site_id, name)
    except ValueError as exc:
        return _rerender([str(exc)])
    except Exception:
        logger.exception("site create failed")
        return _error_page(_GENERIC_ERR)
    logger.info("site %s (%s) created by %s", site_id, name, principal.email)

    # patch the cached snapshot so the new site is selectable immediately,
    # then land on its (empty) column in edit mode ready for prices.
    try:
        from dataclasses import replace as _dc_replace
        snap = await run_in_threadpool(load_master_snapshot)
        if site_id not in snap.sites:
            sites = dict(snap.sites)
            sites[site_id] = {
                "name": name, "status": "tenanted", "country": "england",
                "notes": "", "_rec_id": rec_id,
            }
            site_ids = {**snap.site_ids, site_id: rec_id}
            publish_patched_snapshot(_dc_replace(snap, sites=sites, site_ids=site_ids))
    except Exception:
        logger.exception("snapshot patch failed — grid catches up on refresh")
    refresh_master_cache_async()
    return RedirectResponse(
        ext_url("/master") + "?" + urlencode(
            [("edit", "1"), ("site", site_id), ("saved", "1")]
        ),
        status_code=303,
    )


@app.get("/master/product", response_class=HTMLResponse)
def master_product(
    product_code: str = "",
    fsite: str = "",
    fq: str = "",
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Product settings (linked from the grid's edit-mode code/name cells):
    edit code + name, end its prices everywhere, or delete an unused record."""
    try:
        snap = load_master_snapshot()
        if product_code not in snap.product_ids:
            return _master_not_found_page(principal, product_code)
        body = master_pages.render_product_page(snap, product_code, fsite=fsite, fq=fq)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.post("/master/product/apply")
async def master_product_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Product settings ops: save (code/name rename — a code change also
    rewrites the stored rule_keys) · end_all (delist the line estate-wide) ·
    delete (record removal, only with NO history)."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    product_code = (form.get("product_code") or "").strip()
    fsite = (form.get("fsite") or "").strip()
    fq = (form.get("fq") or "").strip()
    do = (form.get("do") or "save").strip()
    new_code = (form.get("new_code") or "").strip()
    new_desc = (form.get("new_desc") or "").strip()

    try:
        snap = await run_in_threadpool(load_master_snapshot)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    if product_code not in snap.product_ids:
        return _master_not_found_page(principal, product_code)

    def _rerender(errors: list[str]) -> HTMLResponse:
        body = master_pages.render_product_page(
            snap, product_code, fsite=fsite, fq=fq, errors=errors
        )
        return HTMLResponse(
            f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}",
            status_code=400,
        )

    from dataclasses import replace as _dc_replace
    today = date.today()

    def _back() -> RedirectResponse:
        back = [("edit", "1"), ("saved", "1")]
        if fsite:
            back.append(("site", fsite))
        if fq:
            back.append(("q", fq))
        return RedirectResponse(
            ext_url("/master") + "?" + urlencode(back), status_code=303
        )

    if do == "end_all":
        try:
            n = await run_in_threadpool(
                end_all_product_rules, product_code, today,
                "product removed from master",
                f"product-remove:{principal.email}",
            )
        except ValueError as exc:
            return _rerender([str(exc)])
        except Exception:
            logger.exception("product end_all failed")
            return _error_page(_GENERIC_ERR)
        logger.info("product %s removed from master by %s (%d rules ended)",
                    product_code, principal.email, n)
        try:
            rules = [
                _dc_replace(
                    r,
                    valid_to=(
                        today if (r.valid_from is None or r.valid_from < today)
                        else r.valid_from + timedelta(days=1)
                    ),
                )
                if (r.product_code == product_code and r.valid_to is None) else r
                for r in snap.rules
            ]
            publish_patched_snapshot(_dc_replace(snap, rules=rules))
        except Exception:
            logger.exception("snapshot patch failed — grid catches up on refresh")
        refresh_master_cache_async()
        return _back()

    if do == "delete":
        try:
            await run_in_threadpool(delete_product, product_code)
        except ValueError as exc:
            return _rerender([str(exc)])
        except Exception:
            logger.exception("product delete failed")
            return _error_page(_GENERIC_ERR)
        logger.info("product %s deleted by %s", product_code, principal.email)
        try:
            products = {k: v for k, v in (getattr(snap, "products", {}) or {}).items()
                        if k != product_code}
            product_ids = {k: v for k, v in snap.product_ids.items() if k != product_code}
            publish_patched_snapshot(
                _dc_replace(snap, products=products, product_ids=product_ids)
            )
        except Exception:
            logger.exception("snapshot patch failed — grid catches up on refresh")
        refresh_master_cache_async()
        return _back()

    # default: save (code / name / product-level FB list price / retro)
    if not new_code or not new_desc:
        return _rerender(["both the product code and the name are required"])

    def _opt_float(name: str) -> float | None:
        s = (form.get(name) or "").strip()
        if not s:
            return None
        try:
            return float(s)
        except (TypeError, ValueError):
            return None

    new_fb = _opt_float("new_fb")
    new_retro = _opt_float("new_retro")
    open_rules = [
        r for r in snap.rules
        if r.product_code == product_code and r.valid_to is None
    ]
    # One basis row per site — today's winning open tenanted rule
    # (reconcile.successor_bases): the figures the grid shows, and the row each
    # successor is built from. Straggling duplicate open rows (a legacy
    # `site|product|open` row beside a dated one, or an original left open by
    # a half-landed prior save) are ended by the successor's close pass, never
    # re-dated into a second row sharing the successor's rule_key.
    bases = successor_bases(open_rules, today, product_code)
    current = [b for b, _stragglers in bases.values()]
    cur_fbs = {round(r.fb_price, 4) for r in current if r.fb_price is not None}
    cur_fb = next(iter(cur_fbs)) if len(cur_fbs) == 1 else None
    cur_retro = (
        (getattr(snap, "products", {}) or {}).get(product_code) or {}
    ).get("retro_per_keg") or 0.0

    fb_changed = new_fb is not None and (
        cur_fb is None or abs(new_fb - cur_fb) > 0.005 or len(cur_fbs) > 1
    )
    # Retro: blank means "keep"; 0 means "no retro".
    retro_final = new_retro if new_retro is not None else cur_retro
    retro_changed = new_retro is not None and abs(new_retro - cur_retro) > 0.005
    if new_fb is not None and new_fb <= 0:
        return _rerender(["the FB list price must be positive"])
    if new_retro is not None and new_retro < 0:
        return _rerender(["the retro must not be negative"])
    fb_for_net = new_fb if new_fb is not None else cur_fb
    if fb_for_net is not None and retro_final >= fb_for_net > 0:
        return _rerender([
            f"retro £{retro_final:.2f}/keg is at or above the FB list price "
            f"£{fb_for_net:.2f} — the net price would be zero or negative"
        ])

    try:
        rewritten = await run_in_threadpool(
            update_product, product_code, new_code, new_desc,
            retro_final if retro_changed else None,
        )
    except ValueError as exc:
        return _rerender([str(exc)])
    except Exception:
        logger.exception("product update failed")
        return _error_page(_GENERIC_ERR)
    logger.info("product %s -> %s (%s) by %s; %d rule keys rewritten",
                product_code, new_code, new_desc, principal.email, rewritten)

    # FB list / retro change: re-date every current tenanted price for this
    # product from today with the new figures — tenant prices unchanged, so
    # only the cost side (and therefore margins) moves. History kept.
    successors: list = []
    if fb_changed or retro_changed:
        for r, _stragglers in bases.values():
            fb = new_fb if new_fb is not None else r.fb_price
            retro_pct = (retro_final / fb) if (fb and retro_final) else 0.0
            successors.append(cost_successor(
                r, effective=today, fb_price=fb, retro_pct=retro_pct,
                product_code=new_code, product_desc=new_desc,
                reason=f"product edit: list/retro updated (was fb {r.fb_price}, retro £{cur_retro:g})",
                source=f"product-edit:{principal.email}",
            ))
        # Active supports keep their agreed price and their window; only their
        # cost side follows (in place, under their own key).
        successors.extend(_support_cost_patches(
            snap.rules, product_code, today, new_fb, retro_final, cur_retro,
            "product edit: list/retro updated", f"product-edit:{principal.email}",
            out_code=new_code, out_desc=new_desc,
        ))
        if successors:
            try:
                await run_in_threadpool(upsert_pricing_rules, successors, today)
            except Exception:
                logger.exception("product fb/retro rules rewrite failed")
                return _error_page(_GENERIC_ERR)
        if retro_changed and retro_final == 0 and successors:
            # Retro REMOVAL: the upsert never sends a zero retro_pct, so rows
            # updated in place (a same-day successor, a support's cost-side
            # rewrite) would keep the old percentage — clear it explicitly on
            # exactly the keys just written (the grid route does the same).
            try:
                await run_in_threadpool(
                    clear_rule_retro_pcts,
                    [(s.site_id, s.product_code) for s in successors if not is_support_rule(s)],
                    today,
                    rule_keys=[master_pages.rule_key_of(s) for s in successors if is_support_rule(s)],
                )
            except Exception:
                logger.exception("product retro_pct clear failed")
                return _error_page(_GENERIC_ERR)

    try:
        products = dict(getattr(snap, "products", {}) or {})
        info = products.pop(product_code, {}) or {}
        products[new_code] = {**info, "desc": new_desc, "retro_per_keg": retro_final}
        product_ids = dict(snap.product_ids)
        product_ids[new_code] = product_ids.pop(product_code, "pending-refresh")
        rules = [
            _dc_replace(r, product_code=new_code, product_desc=new_desc)
            if r.product_code == product_code else r
            for r in snap.rules
        ]
        rule_ids = {}
        for k, v in snap.rule_ids.items():
            parts = k.split("|")
            if len(parts) == 3 and parts[1] == product_code:
                parts[1] = new_code
                rule_ids["|".join(parts)] = v
            else:
                rule_ids[k] = v
        patched = _dc_replace(
            snap, products=products, product_ids=product_ids,
            rules=rules, rule_ids=rule_ids,
        )
        if successors:
            patched = patch_snapshot_for_bulk_upsert(patched, successors, today)
        publish_patched_snapshot(patched)
    except Exception:
        logger.exception("snapshot patch failed — grid catches up on refresh")
    refresh_master_cache_async()
    return _back()


@app.post("/master/product-cell/apply")
async def master_product_cell_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """The pivot's in-grid Price / Retro P/Keg cells (edit mode). Applies ONE
    product-level figure — the FB list price (fb_price) or the retro £/keg
    (retro_gbp) — estate-wide from today, with the SAME semantics as the
    product-settings save branch above: every current tenanted price is
    re-dated from today with the new cost figures, tenant prices untouched; a
    retro change also updates Products.retro_per_keg. ajax=1 opts into the
    per-cell JSON the grid's save driver reads (mirrors /master/cell/apply);
    the native no-JS submit 303s back to the grid, re-rendering the product
    settings page on validation errors."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    product_code = (form.get("product_code") or "").strip()
    fsite = (form.get("fsite") or "").strip()
    fq = (form.get("fq") or "").strip()
    wants_json = (form.get("ajax") or "").strip() == "1"

    try:
        snap = await run_in_threadpool(load_master_snapshot)
    except Exception:
        logger.exception("request failed")
        if wants_json:
            return JSONResponse({"ok": False, "errors": [_GENERIC_ERR]}, status_code=500)
        return _error_page(_GENERIC_ERR)
    if product_code not in snap.product_ids:
        if wants_json:
            return JSONResponse(
                {"ok": False, "errors": [f"{product_code} is not on the master."]},
                status_code=404,
            )
        return _master_not_found_page(principal, product_code)

    def _rerender(errors: list[str], status_code: int = 400):
        if wants_json:
            return JSONResponse({"ok": False, "errors": errors}, status_code=status_code)
        body = master_pages.render_product_page(
            snap, product_code, fsite=fsite, fq=fq, errors=errors
        )
        return HTMLResponse(
            f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}",
            status_code=status_code,
        )

    def _back(saved: bool):
        if wants_json:
            return JSONResponse({"ok": True, "saved": saved})
        back = [("edit", "1")]
        if fsite:
            back.append(("site", fsite))
        if fq:
            back.append(("q", fq))
        qs = ([("saved", "1")] if saved else []) + back
        return RedirectResponse(
            ext_url("/master") + "?" + urlencode(qs), status_code=303
        )

    # The grid's row form posts ONE OR BOTH fields (Enter in either cell
    # submits the Price+Retro pair, which is validated TOGETHER — that is
    # what lets a lowered list and lowered retro commit without deadlocking
    # on the stale counterpart). Presence — not emptiness — decides which
    # figures are being set: a blank FB price is a keep (the grid restores
    # the cell client-side); a blank retro is £0.
    new_fb: float | None = None
    new_retro: float | None = None
    if "fb_price" in form:
        raw = (form.get("fb_price") or "").strip()
        if raw:
            try:
                new_fb = float(raw)
            except (TypeError, ValueError):
                new_fb = None
            # isfinite: float() happily accepts 'nan'/'inf'/'1e400' — an
            # Infinity would fan out estate-wide and die opaquely at Airtable.
            if new_fb is None or not math.isfinite(new_fb):
                return _rerender(["enter the FB list price in £, e.g. 130.00"])
    if "retro_gbp" in form:
        raw = (form.get("retro_gbp") or "").strip()
        if raw:
            try:
                new_retro = float(raw)
            except (TypeError, ValueError):
                new_retro = None
            if new_retro is None or not math.isfinite(new_retro):
                return _rerender(["enter the retro in £ per keg, e.g. 13.00"])
        else:
            new_retro = 0.0

    # Same current-state + change detection as the product-settings save branch.
    today = date.today()
    open_rules = [
        r for r in snap.rules
        if r.product_code == product_code and r.valid_to is None
    ]
    # While a future-dated change is scheduled (e.g. an annual increase not yet
    # effective), the grid shows today's BILLING figure but the standing open
    # rules already carry the scheduled one — a grid edit would silently no-op
    # or reflow the wrong population. Refuse with a pointer instead.
    if any(r.valid_from is not None and r.valid_from > today for r in open_rules):
        return _rerender([
            "a future-dated price change is already scheduled for this product "
            "— edit its rules from the detailed list view instead, or wait "
            "until the scheduled change takes effect"
        ])
    # One basis row per site — today's winning open tenanted rule
    # (reconcile.successor_bases): the figures the pivot shows (so a re-save of
    # the shown figure is a true no-op even when a straggler carries an old
    # list), and the row each successor is built from. Straggling duplicate
    # open rows are ended by the successor's close pass, never re-dated into a
    # second row sharing the successor's rule_key.
    bases = successor_bases(open_rules, today, product_code)
    current = [b for b, _stragglers in bases.values()]
    cur_fbs = {round(r.fb_price, 4) for r in current if r.fb_price is not None}
    cur_fb = next(iter(cur_fbs)) if len(cur_fbs) == 1 else None
    cur_retro = (
        (getattr(snap, "products", {}) or {}).get(product_code) or {}
    ).get("retro_per_keg") or 0.0

    fb_changed = new_fb is not None and (
        cur_fb is None or abs(new_fb - cur_fb) > 0.005 or len(cur_fbs) > 1
    )
    retro_final = new_retro if new_retro is not None else cur_retro
    retro_changed = new_retro is not None and abs(new_retro - cur_retro) > 0.005
    if new_fb is not None and new_fb <= 0:
        return _rerender(["the FB list price must be positive"])
    if new_retro is not None and new_retro < 0:
        return _rerender(["the retro must not be negative"])
    fb_for_net = new_fb if new_fb is not None else cur_fb
    if fb_for_net is None and cur_fbs:
        # FB list varies across sites (cur_fb is None): check the retro
        # against the LOWEST current list price — a retro at or above it
        # would drive that site's net to zero or below.
        fb_for_net = min(cur_fbs)
    if fb_for_net is not None and retro_final >= fb_for_net > 0:
        return _rerender([
            f"retro £{retro_final:.2f}/keg is at or above the FB list price "
            f"£{fb_for_net:.2f} — the net price would be zero or negative"
        ])
    if new_retro is not None and not retro_changed:
        # Self-healing after a partial failure (Products updated, rule reflow
        # failed): if any current tenanted rule's implied retro (retro_pct ×
        # list) disagrees with the figure being saved, treat the save as a
        # change so the reflow — and, for removals, the explicit retro_pct
        # clear below — runs again instead of no-opping.
        for r in current:
            if not r.fb_price:
                continue
            if abs((r.retro_pct or 0.0) * r.fb_price - retro_final) > 0.005:
                retro_changed = True
                break
    if not fb_changed and not retro_changed:
        return _back(saved=False)

    info = (getattr(snap, "products", {}) or {}).get(product_code) or {}
    desc = (info.get("desc") or "").strip()
    if not desc:
        desc = next((r.product_desc for r in open_rules if r.product_desc),
                    product_code)

    # FB list / retro change: re-date every current tenanted price for this
    # product from today with the new figures — tenant prices unchanged, so
    # only the cost side (and therefore margins) moves. History kept.
    successors: list = []
    for r, _stragglers in bases.values():
        fb = new_fb if new_fb is not None else r.fb_price
        retro_pct = (retro_final / fb) if (fb and retro_final) else 0.0
        successors.append(cost_successor(
            r, effective=today, fb_price=fb, retro_pct=retro_pct,
            product_desc=r.product_desc or desc,
            reason=f"grid: list/retro updated (was fb {r.fb_price}, retro £{cur_retro:g})",
            source=f"product-cell:{principal.email}",
        ))
    if fb_changed and not successors:
        return _rerender([
            "this product has no current tenanted prices for the FB list price "
            "to ride on — add a site price first, or use the product settings page"
        ])
    n_dedupe = sum(1 for _b, stragglers in bases.values() if stragglers)
    if n_dedupe:
        logger.info(
            "product-cell %s: %d site(s) carried duplicate open rules — collapsed to "
            "today's winner; the duplicates close with this save", product_code, n_dedupe,
        )
    # Active supports keep their agreed price and their window — and keep
    # winning there — while their cost side follows, in place under their own
    # key (a re-date would collide with today's tenanted successor).
    support_patches = _support_cost_patches(
        snap.rules, product_code, today, new_fb, retro_final, cur_retro,
        "grid: list/retro updated", f"product-cell:{principal.email}",
    )
    to_write = successors + support_patches

    if retro_changed:
        # Retro-only figure: PATCH just Products.retro_per_keg/retro_eligible —
        # never the description (a blank one used to get the code written in).
        try:
            await run_in_threadpool(set_product_retro_fields, product_code, retro_final)
        except ValueError as exc:
            return _rerender([str(exc)])
        except Exception:
            logger.exception("product cell retro update failed")
            if wants_json:
                return JSONResponse({"ok": False, "errors": [_GENERIC_ERR]}, status_code=500)
            return _error_page(_GENERIC_ERR)
    created = updated = closed = 0
    if to_write:
        try:
            created, updated, closed = await run_in_threadpool(
                upsert_pricing_rules, to_write, today
            )
        except Exception:
            logger.exception("product cell fb/retro rules rewrite failed")
            if wants_json:
                return JSONResponse({"ok": False, "errors": [_GENERIC_ERR]}, status_code=500)
            return _error_page(_GENERIC_ERR)
    if retro_changed and retro_final == 0 and to_write:
        # Retro REMOVAL: the generic upsert never sends a zero retro_pct (a
        # same-key PATCH must not clear retros it wasn't told about), so a
        # rule updated in place — e.g. a second edit the same day, or a
        # support's cost-side rewrite — would silently keep the old
        # percentage. Clear it explicitly on exactly the keys just written.
        try:
            await run_in_threadpool(
                clear_rule_retro_pcts,
                [(s.site_id, s.product_code) for s in successors], today,
                rule_keys=[master_pages.rule_key_of(p) for p in support_patches],
            )
        except Exception:
            logger.exception("product cell retro_pct clear failed")
            if wants_json:
                return JSONResponse({"ok": False, "errors": [_GENERIC_ERR]}, status_code=500)
            return _error_page(_GENERIC_ERR)

    logger.info(
        "product-cell %s by %s: fb %s -> %s, retro £%g -> £%g; %d created, %d updated, "
        "%d closed (%d support cost patch(es))",
        product_code, principal.email, cur_fb, new_fb if new_fb is not None else cur_fb,
        cur_retro, retro_final, created, updated, closed, len(support_patches),
    )

    from dataclasses import replace as _dc_replace
    try:
        products = dict(getattr(snap, "products", {}) or {})
        pinfo = dict(products.get(product_code) or {})
        pinfo["desc"] = pinfo.get("desc") or desc
        pinfo["retro_per_keg"] = retro_final
        products[product_code] = pinfo
        patched = _dc_replace(snap, products=products)
        if to_write:
            patched = patch_snapshot_for_bulk_upsert(patched, to_write, today)
        publish_patched_snapshot(patched)
    except Exception:
        logger.exception("snapshot patch failed — grid catches up on refresh")
    refresh_master_cache_async()
    return _back(saved=True)


@app.get("/master/increase", response_class=HTMLResponse)
def master_increase(
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    body = master_pages.render_increase_page()
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


def _parse_increase_form(form) -> tuple[float | None, date | None, list[str]]:
    errors: list[str] = []
    pct = None
    try:
        pct = float((form.get("pct") or "").strip())
    except (TypeError, ValueError):
        errors.append("enter the increase as a percentage, e.g. 3.5")
    vf = _parse_date((form.get("valid_from") or "").strip())
    if vf is None:
        errors.append("enter the effective date")
    if pct is not None:
        if pct == 0:
            errors.append("a 0% increase changes nothing")
        elif abs(pct) > INCREASE_HARD_LIMIT_PCT:
            errors.append(
                f"{pct:+g}% is outside the ±{INCREASE_HARD_LIMIT_PCT:.0f}% hard limit — "
                "check the figure (3.5 means +3.5%)"
            )
    return pct, vf, errors


@app.post("/master/increase/preview", response_class=HTMLResponse)
async def master_increase_preview(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Pure preview — WRITES NOTHING. Shows counts + examples, then the
    confirm button carries pct+date to /master/increase/apply."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    pct, vf, errors = _parse_increase_form(form)
    if errors:
        body = master_pages.render_increase_page(
            errors=errors, pct=str(form.get("pct") or ""), vf=str(form.get("valid_from") or "")
        )
        return HTMLResponse(
            f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}",
            status_code=400,
        )
    try:
        snap = await run_in_threadpool(load_master_snapshot)
        _rules, stats = build_universal_increase(snap, pct, vf, principal.email)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    warnings = []
    lo, hi = INCREASE_SANITY_BAND_PCT
    if not (lo <= pct <= hi):
        warnings.append(
            f"{pct:+g}% is outside the usual {lo:+.0f}%…{hi:+.0f}% band — double-check before confirming"
        )
    if stats["n_rules"] == 0:
        warnings.append("no current prices match — nothing would change")
    body = master_pages.render_increase_preview_page(pct, vf, stats, warnings)
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


@app.post("/master/increase/apply", response_class=HTMLResponse)
async def master_increase_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Apply the universal increase: recompute server-side from a fresh
    snapshot (never trust echoed figures beyond pct+date), bulk-upsert with
    the close-at-date pass, patch + republish the cached snapshot."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    pct, vf, errors = _parse_increase_form(form)
    if errors or form.get("confirm") != "1":
        return _error_page(master_pages.errors_html(errors or ["missing confirmation"]))
    try:
        snap = await run_in_threadpool(load_master_snapshot)
        new_rules, stats = build_universal_increase(snap, pct, vf, principal.email)
        # Idempotence guard FIRST: refuse if the affected prices are not the ones
        # the operator previewed — catches a DOUBLE SUBMIT of Apply (the first
        # run already moved every price, so a second would compound the increase)
        # and any concurrent edit between preview and apply. Checked before the
        # empty-set check so a double submit gets the clear "already applied"
        # message (a re-run's new_rules is empty because the successors are now
        # dated on the effective date and skipped).
        if (form.get("state") or "") != stats["checksum"]:
            return _error_page(
                "<p>The master's prices have changed since this preview — most "
                "likely the increase was <strong>already applied</strong> (a double "
                "submit), or someone edited a price in between.</p>"
                "<p><strong>Nothing was written.</strong> Check the grid, and re-run "
                "the preview if an increase is still needed.</p>"
            )
        if not new_rules:
            return _error_page("<p>No current prices match — nothing to apply.</p>")
        created, updated, closed = await run_in_threadpool(
            upsert_pricing_rules, new_rules, vf
        )
    except Exception:
        logger.exception("universal increase apply failed")
        return _error_page(_GENERIC_ERR)
    logger.info(
        "universal increase %+g%% by %s: %d created, %d updated, %d closed",
        pct, principal.email, created, updated, closed,
    )
    try:
        publish_patched_snapshot(patch_snapshot_for_bulk_upsert(snap, new_rules, vf))
    except Exception:
        logger.exception("snapshot patch failed — grid catches up on refresh")
    refresh_master_cache_async()
    grid = ext_url("/master")
    return f"""{render_head(principal.email, principal.role)}
<h1>Increase applied</h1>
<div class="result" style="max-width:640px">
  <div class="summary-row"><span>Increase</span><span><strong>{pct:+g}%</strong> effective {vf.isoformat()}</span></div>
  <div class="summary-row"><span>Successor prices created</span><span>{created}</span></div>
  <div class="summary-row"><span>Updated in place (same-day successors; supports' FB list)</span><span>{updated}</span></div>
  <div class="summary-row"><span>Prior prices closed</span><span>{closed}</span></div>
  <div class="summary-row"><span>Retro</span><span>fixed £/keg — unchanged</span></div>
</div>
<p style="margin-top:1.5em">
  <a class="button" href="{grid}">Back to price grid</a>
  <a class="button" href="{grid}?view=list" style="background:#666">Detailed list</a>
</p>
{PAGE_FOOT}"""


@app.post("/master/cell/apply")
async def master_cell_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Apply ONE cell edit (save/remove/add a price) and bounce straight back
    to the grid — the Excel-like flow. The client sends ONLY the new price and
    the cell identity; everything else (fb/retro/status, which op applies) is
    derived server-side from the current winner. After a successful write the
    cached snapshot is PATCHED and re-published so the grid shows the change
    instantly — a plain invalidate would leave the next page read doing the
    ~30s inline sweep that times out the hub proxy."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    site_id = (form.get("site_id") or "").strip()
    product_code = (form.get("product_code") or "").strip()
    fsite = (form.get("fsite") or "").strip()
    fq = (form.get("fq") or "").strip()
    do = (form.get("do") or "save").strip()
    tp_raw = (form.get("tenant_price") or "").strip()
    # Opt-in JSON mode (ajax=1): the in-grid "Save changes" driver POSTs each
    # dirty cell here and reads per-cell ok/errors as JSON, so it can commit a
    # whole batch without N full-page reloads. STRICTLY opt-in — the native
    # Enter/303 path (no ajax field) is byte-for-byte unchanged and remains the
    # no-JS fallback. Only the return points below branch on this; the
    # derive/validate/apply/close-guard/patch/publish logic is untouched.
    wants_json = (form.get("ajax") or "").strip() == "1"

    try:
        snap = await run_in_threadpool(load_master_snapshot)
    except Exception:
        logger.exception("request failed")
        if wants_json:
            return JSONResponse({"ok": False, "errors": [_GENERIC_ERR]}, status_code=500)
        return _error_page(_GENERIC_ERR)
    if site_id not in snap.sites or product_code not in snap.product_ids:
        if wants_json:
            return JSONResponse(
                {"ok": False, "errors": [f"{site_id}/{product_code} is not on the master."]},
                status_code=404,
            )
        return _master_not_found_page(principal, f"{site_id}|{product_code}")

    def _rerender(errors: list[str], status_code: int = 400):
        if wants_json:
            return JSONResponse({"ok": False, "errors": errors}, status_code=status_code)
        body = master_pages.render_cell_page(
            snap, site_id, product_code, fsite=fsite, fq=fq,
            errors=errors, tenant_val=tp_raw,
        )
        return HTMLResponse(
            f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}",
            status_code=status_code,
        )

    winner = master_pages.pivot_winner_for(snap, site_id, product_code)
    today = date.today()

    back = [("edit", "1")]
    if fsite:
        back.append(("site", fsite))
    if fq:
        back.append(("q", fq))

    def _back_to_grid(saved: bool):
        if wants_json:
            return JSONResponse({"ok": True, "saved": saved, "price": tp_raw})
        qs = ([("saved", "1")] if saved else []) + back
        return RedirectResponse(
            ext_url("/master") + "?" + urlencode(qs), status_code=303
        )

    # Excel semantics from the in-grid cells: an emptied cell means "remove
    # this price"; an empty cell that never had a price is a no-op.
    if do != "delete" and not tp_raw:
        if winner is None:
            return _back_to_grid(saved=False)
        do = "delete"

    if do == "delete":
        tp = None
    else:
        try:
            tp = float(tp_raw)
        except (TypeError, ValueError):
            return _rerender(["enter the price in £, e.g. 182.50"])
    try:
        change = _lwc_cell_change(snap, site_id, product_code, tp, today)
    except ValueError as exc:
        return _rerender([str(exc)])
    if change is None:
        return _back_to_grid(saved=False)

    errors, _warnings = validate_master_change(change, snap)
    if errors:
        return _rerender(errors)
    try:
        await run_in_threadpool(apply_master_change, change, principal.email)
    except ValueError as exc:
        # Apply-time refusal (state moved / duplicate submit) — nothing written.
        return _rerender([f"refused at apply time: {exc}"], status_code=409)
    except Exception:
        logger.exception("grid cell apply failed")
        if wants_json:
            return JSONResponse({"ok": False, "errors": [_GENERIC_ERR]}, status_code=500)
        return _error_page(_GENERIC_ERR)

    # Instant-grid flow: publish a patched snapshot, then reconcile from
    # Airtable in the background.
    try:
        publish_patched_snapshot(
            patch_snapshot_for_change(snap, change, principal.email)
        )
    except Exception:
        logger.exception("snapshot patch failed — grid catches up on refresh")
    refresh_master_cache_async()
    return _back_to_grid(saved=True)


def _lwc_cell_change(snap, site_id: str, product_code: str, tp: float | None,
                     today: date, note: str = "grid") -> MasterChange | None:
    """The change that makes the LWC grid cell (site, product) show ``tp``
    (None = remove the price), derived from the rule it shows now — the grid
    cell editor's rule, shared by the price history's undo and roll-back.
    None when the cell already shows that. Raises ValueError with the reason
    when it can't be done."""
    winner = master_pages.pivot_winner_for(snap, site_id, product_code)
    if tp is None:
        if winner is None:
            raise ValueError("there is no current price to remove")
        # Delist from today. A rule that STARTED today ends tomorrow instead
        # (valid_to must be after valid_from) — it bills today only.
        vt = today
        if winner.valid_from is not None and winner.valid_from >= today:
            vt = winner.valid_from + timedelta(days=1)
        return MasterChange(
            op="end_rule", site_id=site_id, product_code=product_code,
            valid_from=winner.valid_from, valid_to=vt,
            reason=f"{note}: price removed (was {_fmt_price(winner.tenant_price)})",
            source_note=note,
        )
    # Excel-like: re-entering the same price is a no-op, not an error.
    if (
        winner is not None and winner.tenant_price is not None
        and abs(tp - winner.tenant_price) < 0.005
    ):
        return None
    if winner is None:
        # New price at this site: inherit the product-level FB list price
        # (when consistent across sites) and retro so margins stay honest.
        # With no consistent product-level FB price, a price put back after a
        # removal takes the FB price and retro of the rule that was removed.
        fbs = {
            round(r.fb_price, 4) for r in snap.rules
            if r.product_code == product_code and r.valid_to is None
            and r.fb_price is not None
        }
        fb = fbs.pop() if len(fbs) == 1 else None
        if fb is None and not fbs:
            # No pub prices it yet: FB's price from "Add a product".
            fb = ((getattr(snap, "products", {}) or {}).get(product_code) or {}).get("list_price")
        retro_per_keg = (
            (getattr(snap, "products", {}) or {}).get(product_code) or {}
        ).get("retro_per_keg") or 0.0
        retro_pct = (retro_per_keg / fb) if (fb and retro_per_keg) else None
        ended = [
            r for r in snap.rules
            if r.site_id == site_id and r.product_code == product_code
            and r.valid_to is not None and r.valid_to <= today
            and not is_support_rule(r) and r.fb_price is not None
        ]
        if fb is None and ended:
            last = max(ended, key=lambda r: r.valid_to)
            fb, retro_pct = last.fb_price, (last.retro_pct or None)
        return MasterChange(
            op="add_rule", site_id=site_id, product_code=product_code,
            tenant_price=tp, fb_price=fb, retro_pct=retro_pct,
            status="tenanted", valid_from=today,
            reason=f"{note}: price added", source_note=note,
        )
    if winner.valid_from == today:
        # Second edit the same day: same rule_key -> in-place fix. fb/retro
        # None keep the stored values (the write path skips them).
        return MasterChange(
            op="fix_in_place", site_id=site_id, product_code=product_code,
            tenant_price=tp, fb_price=None, retro_pct=None,
            status=winner.status or "tenanted", valid_from=today,
            reason=f"{note}: price corrected (was {_fmt_price(winner.tenant_price)})",
            source_note=note,
        )
    if is_support_rule(winner):
        # The cell shows the SUPPORT price (an in-window support wins at
        # its site — reconcile.rule_precedence), so typing a new price
        # changes the support itself, in place under its own key: its
        # window and the standing rule are untouched, and the standard
        # price still resumes when the support ends.
        return MasterChange(
            op="fix_in_place", site_id=site_id, product_code=product_code,
            tenant_price=tp, fb_price=None, retro_pct=None,
            status="supported", valid_from=winner.valid_from,
            reason=f"{note}: support price corrected (was {_fmt_price(winner.tenant_price)})",
            source_note=note,
        )
    return MasterChange(
        op="price_change", site_id=site_id, product_code=product_code,
        tenant_price=tp, fb_price=winner.fb_price,
        retro_pct=winner.retro_pct or None,
        status=winner.status or "tenanted", valid_from=today,
        reason=f"{note}: price change (was {_fmt_price(winner.tenant_price)})",
        source_note=note,
    )


def _fmt_price(v: float | None) -> str:
    return "—" if v is None else f"£{v:,.2f}"


@app.post("/master/preview", response_class=HTMLResponse)
async def master_preview(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """POST-echo confirm page: parse form -> MasterChange -> pure preview.
    WRITES NOTHING. Blocking errors render without a Confirm button (400)."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    change, parse_errors = master_pages.parse_master_change_form(form)
    if change is None or parse_errors:
        return _error_page(master_pages.errors_html(parse_errors or ["missing operation"]))
    try:
        # run_in_threadpool: a post-write cache miss rebuilds inline (~30s) and
        # must not block the event loop (the 66658ff proxy-timeout saga).
        snap = await run_in_threadpool(load_master_snapshot)
        preview = preview_master_change(change, snap)
        body = master_pages.render_preview_page(change, preview)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    return HTMLResponse(
        f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}",
        status_code=400 if preview.errors else 200,
    )


@app.post("/master/apply", response_class=HTMLResponse)
async def master_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Re-parse the confirm page's hidden inputs, RE-VALIDATE server-side
    (never trust the echoed form), then apply via apply_master_change with
    provenance stamped from the signed-in principal.

    Double-submit safety = idempotent-ish apply semantics (§3.5/§2.2): a
    re-confirmed price_change PATCHes the same key in place; a re-confirmed
    end_rule refuses inside end_pricing_rule ("already ended") and lands on
    the friendly refusal page below with nothing written.
    """
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    change, parse_errors = master_pages.parse_master_change_form(form)
    if change is None or parse_errors:
        return _error_page(master_pages.errors_html(parse_errors or ["missing operation"]))
    try:
        snap = await run_in_threadpool(load_master_snapshot)
        # preview_master_change runs validate_master_change internally; the
        # pre-write preview is also what the result page renders from (§3.4).
        preview = preview_master_change(change, snap)
    except Exception:
        logger.exception("request failed")
        return _error_page(_GENERIC_ERR)
    if preview.errors:
        return _error_page(master_pages.errors_html(preview.errors))
    try:
        result = await run_in_threadpool(
            apply_master_change, change, principal.email
        )
    except ValueError as exc:
        # Apply-time refusal from the primitives (state moved since the
        # preview, or a double submit) — nothing was written.
        return _error_page(
            "<p>The change was refused at apply time — the rule's state has "
            "changed since the preview (or this is a duplicate submission):</p>"
            f"<p><strong>{escape(str(exc))}</strong></p>"
            "<p>Nothing was written. Reload the rule and try again if it still needs changing.</p>"
        )
    except Exception:
        logger.exception("master apply failed")
        # A price_change/end closes BEFORE it creates, so a create-batch failure
        # can leave a close already committed. Invalidate + rebuild the cache so
        # the "check & repair" link reflects what actually landed (not a stale
        # pre-close snapshot for up to the TTL), mirroring the success path.
        from airtable_io import invalidate_master_cache  # noqa: E402
        invalidate_master_cache()
        refresh_master_cache_async()
        return _error_page(master_pages.render_apply_failure(change, preview))
    # Retro is product-level (operator decision 2026-07-04): a per-row retro
    # edit propagates UP — set Products.retro_per_keg (which the retro
    # reconciliation + export read) and reflow every site's net price — so the
    # grid and the reconciliation can never disagree. Only when the retro was
    # explicitly provided AND actually changes the product £/keg. Best-effort:
    # a reflow failure must not fail the (already-committed) rule edit.
    try:
        if change.op in ("price_change", "fix_in_place", "add_rule") and change.retro_pct is not None:
            fb = change.fb_price
            if fb is None:
                w = master_pages.pivot_winner_for(snap, change.site_id, change.product_code)
                fb = w.fb_price if w else None
            if fb:
                new_retro_gbp = round(change.retro_pct * fb, 2)
                cur = (getattr(snap, "products", {}) or {}).get(change.product_code) or {}
                if abs(new_retro_gbp - float(cur.get("retro_per_keg") or 0.0)) > 0.005:
                    from airtable_io import set_product_retro  # noqa: E402
                    await run_in_threadpool(
                        set_product_retro, change.product_code, new_retro_gbp,
                        date.today(), f"retro-propagate:{principal.email}",
                    )
    except Exception:
        logger.exception("retro propagation failed — product-level retro may be stale")

    # Publish a PATCHED snapshot so "Back to master" shows this change
    # IMMEDIATELY — e.g. a just-added product appears in the grid at once rather
    # than after the ~30s background refresh. Since the cache now RETAINS the
    # prior snapshot across a write (stale-while-revalidate), a plain
    # invalidate+refresh here would serve the pre-change grid for that whole
    # window (the "I added a product but it's not showing up" report). The other
    # editor routes already do this; /master/apply was the gap. Best-effort;
    # the background refresh below reconciles with authoritative Airtable state.
    try:
        publish_patched_snapshot(patch_snapshot_for_change(snap, change, principal.email))
    except Exception:
        logger.exception("master apply: snapshot patch failed — grid catches up on refresh")
    refresh_master_cache_async()
    body = master_pages.render_result_page(change, preview, result)
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


# ---------- Tennents Direct ----------

def _tennents_master_banner_html() -> str:
    try:
        info = get_tennents_master_info()
    except Exception:
        return ""
    if not info.get("sku_count"):
        return (
            '<div class="master-banner"><strong>Current master:</strong> '
            '<em>none loaded yet — upload FB_Taverns_Tennents_Master.xlsx below.</em></div>'
        )
    # source_file / version come from an uploaded workbook — escape them.
    src_text = escape(info.get("source_file") or "") or "<em>unknown file</em>"
    version = escape(info.get("version") or "")
    version_chip = (
        f' <span class="sep">·</span> <strong>{version[:60]}</strong>' if version else ""
    )
    uploaded_at = escape((str(info.get("latest_uploaded_at") or "")).replace("T", " ")[:16])
    upload_chip = (
        f' <span class="sep">·</span> loaded <strong>{uploaded_at}</strong>'
        if uploaded_at else ""
    )
    return (
        '<div class="master-banner">'
        f'<strong>Current master:</strong> {src_text}'
        f'{version_chip}'
        f'{upload_chip}'
        f' <span class="sep">·</span> {info.get("sku_count", 0)} SKUs'
        f' ({info.get("no_rate_count", 0)} rate TBC)'
        f' <span class="sep">·</span> {info.get("site_count", 0)} sites'
        f' <span class="sep">·</span> {info.get("open_exception_count", 0)} open exceptions'
        '</div>'
    )


def _add_months(d: date, months: int) -> date:
    """Same day-of-month `months` later (clamped to month end)."""
    y, m = divmod(d.month - 1 + months, 12)
    y += d.year
    m += 1
    for day in (d.day, 28):
        try:
            return date(y, m, day)
        except ValueError:
            continue
    return date(y, m, 28)


# Agreement anniversary: term start 19-Dec-2025 (Agreement_Terms). The
# year-end definition is still TBC with Tennents (asked 14-Jul-26) — the
# panel assumes the anniversary and says so.
_TENNENTS_TERM_START = date(2025, 12, 19)


def _agreement_year_window(today: date) -> tuple[date, date]:
    start_year = today.year if today >= date(today.year, 12, 19) else today.year - 1
    return date(start_year, 12, 19), date(start_year + 1, 12, 18)


def _tennents_volume_panel_html() -> str:
    """Barrelage vs the 2,700 brl/yr commitment + the ANNUAL retro claim
    window (workbook README §6 / Pending_Corrections ANN-001)."""
    try:
        vols = list_tennents_monthly_volumes()
    except Exception:
        logger.exception("tennents volumes unavailable")
        return ""

    today = date.today()
    win_start, win_end = _agreement_year_window(today)
    claim_deadline = _add_months(win_end, 3)

    # Claim-window alarm for the year that has just ENDED (if any).
    prev_year_end = win_start - timedelta(days=1)
    banner = ""
    if prev_year_end > _TENNENTS_TERM_START and today <= _add_months(prev_year_end, 3):
        banner = (
            f'<div class="claim-alarm">ANNUAL RETRO CLAIM WINDOW OPEN — year ended '
            f'{prev_year_end:%d %b %Y}. £{TLAGER_ANNUAL_RETRO_PER_BRL:.0f}/brl on T.Lager '
            f'+ 2% small pack. Claims LAPSE after {_add_months(prev_year_end, 3):%d %b %Y} '
            f'— submit with purchase data now.</div>'
        )
    elif (win_end - today).days <= 92:
        banner = (
            f'<div class="claim-warn">Agreement year ends {win_end:%d %b %Y} — prepare the '
            f'annual retro claim (£{TLAGER_ANNUAL_RETRO_PER_BRL:.0f}/brl T.Lager + 2% small pack; '
            f'3-month claim window, lapses {claim_deadline:%d %b %Y}).</div>'
        )

    def _in_window(period: str) -> bool:
        try:
            y, m = period.split("-")
            probe = date(int(y), int(m), 28)
        except (ValueError, AttributeError):
            return False
        return win_start <= probe <= win_end

    in_year = [v for v in vols if _in_window(v["period"])]
    total = sum(v["barrels"] for v in in_year)
    tlager = sum(v["tlager_barrels"] for v in in_year)
    months = len(in_year)

    rows = "".join(
        f"<tr><td>{escape(v['period'])}</td>"
        f"<td class='r'>{v['barrels']:,.2f}</td>"
        f"<td class='r'>{v['tlager_barrels']:,.2f}</td>"
        f"<td class='sub'>{escape(v['file_name'])}</td></tr>"
        for v in in_year
    ) or "<tr><td colspan='4'><em>No monthly reports uploaded for this agreement year yet.</em></td></tr>"

    if months:
        annualised = total / months * 12
        cls = "ok" if annualised >= ANNUAL_BARREL_COMMITMENT else "warn"
        pace = (
            f"<div class='summary-row'><span>Annualised run-rate ({months} month(s), unweighted)</span>"
            f"<strong class='{cls}'>{annualised:,.0f} brl/yr vs {ANNUAL_BARREL_COMMITMENT:,} commitment</strong></div>"
            f"<div class='summary-row'><span>T.Lager annual retro accruing (£{TLAGER_ANNUAL_RETRO_PER_BRL:.0f}/brl if commitment met)</span>"
            f"<strong>£{tlager * TLAGER_ANNUAL_RETRO_PER_BRL:,.2f}</strong></div>"
        )
    else:
        pace = ""

    return f"""{banner}
<h2>Volume vs commitment <span class="pill">agreement year {win_start:%d %b %Y} – {win_end:%d %b %Y}</span></h2>
<p class="sub">Minimum 2,700 draught barrels per agreement year (cliff-edge — the annual retros
(£10/brl T.Lager + 2% small pack) are only claimable if it's delivered, within 3 months of year end).
Year-end definition TBC with Tennents — anniversary assumed. Small-pack purchases aren't in the
draught report, so the 2% accrual isn't tracked here.</p>
<div class="result" style="max-width:none">
  <div class="summary-row"><span>Barrels this agreement year (reports uploaded)</span><strong>{total:,.2f}</strong></div>
  {pace}
</div>
<table style="max-width:720px"><thead><tr><th>Month</th><th class="r">Barrels</th><th class="r">T.Lager brl</th><th>Report</th></tr></thead>
<tbody>{rows}</tbody></table>"""


@app.get("/tennents", response_class=HTMLResponse)
def tennents_home(principal: DrinksPrincipal = Depends(require_drinks_role("viewer"))):
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/')}">← Back to estate picker</a></p>
<h1>Tennents Direct Reconciliation <span class="estate-tag">Scotland</span></h1>
<p class="sub">Upload the monthly draught pricing report to reconcile it against the master workbook
(README §4: expected discount from SKU_Master unless an exception overrides; ±£0.50/brl;
retro due exact; managed sites all off-invoice).</p>
{_tennents_master_banner_html()}

<h2>Reconcile a monthly file</h2>
<form action="{ext_url('/upload-tennents')}" method="post" enctype="multipart/form-data" style="max-width: 540px">
  <h3 style="margin-top:0; color: #2c5aa0">Monthly draught pricing report</h3>
  <p class="sub">e.g. <code>FB Taverns Draught Pricing Report - June26.xlsx</code>. The <code>Data</code> tab is the per-delivery line items.</p>
  <label for="ten-file">Monthly file (.xlsx)</label>
  <input type="file" name="file" id="ten-file" accept=".xlsx" required>
  <button type="submit">Upload &amp; reconcile</button>
</form>

<h2>Master price file</h2>
<div class="result" style="max-width: none">
  <p style="margin-top:0">The <strong>price grid</strong> is the editing surface, like the LWC pricing master:
  products down, pubs across, each cell the tenant's off-invoice £/brl, with the estate-wide total discount
  and WSP per product, and buttons to add a product or a pub. Changes reach the price files and the monthly
  reconciliation at once. The workbook (<strong>FB_Taverns_Tennents_Master.xlsx</strong>) still carries the
  exceptions and bespoke constructs; a re-upload keeps what was changed on the grid and lists it.</p>
  <p style="margin-bottom:0"><a class="button" href="{ext_url('/tennents/master')}" style="margin-top:0">Open the price grid</a>
  <a class="button" href="{ext_url('/tennents/master')}?view=tables" style="margin-top:0; background:#555">Workbook tables</a></p>
</div>

<h2>Team price file <span class="pill">per site</span></h2>
<div class="result" style="max-width: none">
  <p style="margin-top:0">Site price files generated live from the master — WSP &amp; agreed total discount from
  <code>SKU_Master</code>, per-site off-invoice from <code>Site_Prices</code>. Always in sync: change the master
  and these change with it. <code>RATE TBC</code> = no agreed Tennents rate yet.</p>
  <p style="margin-bottom:0">
    <a class="button" href="{ext_url('/tennents/export-prices')}" style="margin-top:0">Download master (all sites)</a>
    <a class="button" href="{ext_url('/tennents/export-prices?format=zip')}" style="margin-top:0">Download all as .zip</a>
    <a class="button" href="{ext_url('/tennents/prices')}" style="margin-top:0; background:#555">Individual site files &rarr;</a>
  </p>
</div>

<h2>Tennents pricer <span class="pill">for David Simpson</span></h2>
<div class="result" style="max-width: none">
  <p style="margin-top:0">Tennents' own <strong>FB TAVERNS - PRICER</strong>, the layout their Pricing team loads,
  filled in from the master with each pub's off-invoice. Send this to David after a bar plan change; it lists
  anything his file cannot carry before you download.</p>
  <p style="margin-bottom:0"><a class="button" href="{ext_url('/tennents/pricer')}" style="margin-top:0">Tennents pricer for a pub</a></p>
</div>

<h2>Bar plan change <span class="pill">one pub, one product</span></h2>
<div class="result" style="max-width: none">
  <p style="margin-top:0">When an area manager agrees a product's off-invoice with a tenant, type it into the pub's
  column on the <a href="{ext_url('/tennents/master')}?edit=1">price grid</a> — or use the one-at-a-time form with its
  before/after preview. The price file follows at once and the monthly reconciliation checks the pub's deliveries
  against it. Requires the admin role.</p>
  <p style="margin-bottom:0"><a class="button" href="{ext_url('/tennents/master')}?edit=1" style="margin-top:0">Edit the price grid</a>
  <a class="button" href="{ext_url('/tennents/bar-plan')}" style="margin-top:0; background:#555">One change with a preview</a></p>
  <p class="sub" style="margin-bottom:0">Off-invoice deals from the July 2026 price file that the master stored as £0:
  <a href="{ext_url('/tennents/july-restore')}">put them back</a>.</p>
</div>

<form action="{ext_url('/upload-tennents-master')}" method="post" enctype="multipart/form-data" style="max-width: 540px; margin-top: 1em">
  <h3 style="margin-top:0; color: #2c5aa0">Upload master workbook</h3>
  <p class="sub">Replaces the stored SKU rates, sites and exceptions. Requires the admin role.</p>
  <label for="ten-master-file">FB_Taverns_Tennents_Master.xlsx</label>
  <input type="file" name="file" id="ten-master-file" accept=".xlsx" required>
  <button type="submit">Replace master</button>
</form>

{_tennents_volume_panel_html()}

<p style="margin-top:2em"><a class="button" href="{AIRTABLE_BASE_URL}" target="_blank">Open Airtable base</a></p>
{PAGE_FOOT}"""


@app.get("/tennents/master", response_class=HTMLResponse)
def tennents_master_view(request: Request, principal: DrinksPrincipal = Depends(require_drinks_role("viewer"))):
    """The Tennents price grid (tennents_grid.py) — products down, pubs
    across, each cell the tenant's off-invoice £/brl; ?edit=1 (admin) edits
    cells in place like the LWC master. ?view=tables is the old read-only
    dump of the workbook mirror (SKU rates, sites, exceptions)."""
    try:
        master = load_tennents_master()
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    if not master.skus:
        return _error_page("No Tennents master loaded yet — upload FB_Taverns_Tennents_Master.xlsx first.")
    params = {k: v for k, v in request.query_params.items()}
    if params.get("view") == "tables":
        return _tennents_master_tables(principal, master)
    recent = list_grid_changes(master=master) if not params.get("edit") else []
    body = tennents_grid.render_tennents_grid(
        master, params, is_admin=principal.is_admin,
        banner_html=_tennents_master_banner_html(), recent=recent,
    )
    return f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}"


def _tennents_master_tables(principal, master) -> HTMLResponse:
    """Read-only browse of the stored master (the workbook mirror)."""

    def m(v, dash="—"):
        return f"£{v:,.2f}" if v is not None else dash

    sku_rows = "".join(
        f"<tr><td>{escape(s.sku_code)}{(' / ' + escape(s.alt_code)) if s.alt_code else ''}</td>"
        f"<td>{escape(s.product)}</td><td>{escape(s.container)}</td>"
        f"<td>{escape(s.supplier_type)}</td>"
        f"<td>{'Y' if s.on_contract else 'N'}</td>"
        f"<td class='r'>{m(s.wsp_per_brl)}</td>"
        f"<td class='r'>{m(s.contract_base_per_brl)}</td>"
        f"<td class='r'>{m(s.hold_per_brl)}</td>"
        f"<td class='r'><strong>{m(s.correct_total_per_brl, 'RATE TBC')}</strong></td>"
        f"<td class='sub'>{escape(s.notes)}</td></tr>"
        for s in master.skus
    )
    site_rows = "".join(
        f"<tr><td>{escape(st.account)}</td><td>{escape(st.site_name)}</td>"
        f"<td>{escape(st.operating_model)}</td>"
        f"<td>{escape(st.discount_construct)}</td>"
        f"<td class='sub'>{escape(st.notes)}</td></tr>"
        for st in master.sites
    )
    exc_rows = "".join(
        f"<tr{' class=ended' if ex.resolved else ''}>"
        f"<td>{escape(ex.site_name)}</td><td>{escape(ex.sku_code_raw)}</td>"
        f"<td>{escape(ex.product)}</td>"
        f"<td class='r'>{m(ex.loaded_total_per_brl)}</td>"
        f"<td class='r'>{m(ex.correct_total_per_brl, 'TBC')}</td>"
        f"<td>{escape(ex.direction)}</td>"
        f"<td class='r'>{m(ex.impact_gbp)}</td>"
        f"<td>{'RESOLVED' if ex.resolved else 'open'}</td>"
        f"<td class='sub'>{escape(ex.status)}</td></tr>"
        for ex in master.exceptions
    )

    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/master')}">← Back to the price grid</a></p>
<h1>Tennents master tables <span class="estate-tag">read-only</span></h1>
<p class="sub">The stored mirror of <strong>FB_Taverns_Tennents_Master.xlsx</strong> as tables. Off-invoice
figures, totals, WSPs and new products or pubs are edited on the <a href="{ext_url('/tennents/master')}">price grid</a>;
exceptions and bespoke constructs still come from the workbook (exceptions can also be retired by ticking
<code>resolved</code> in Airtable once Tennents confirm a fix).</p>
{_tennents_master_banner_html()}

<h2>SKU rates <span class="pill">{len(master.skus)}</span></h2>
<table><thead><tr><th>SKU / alt</th><th>Product</th><th>Container</th><th>C&amp;C/3rd</th><th>Contract?</th>
<th class="r">WSP £/brl</th><th class="r">Base £/brl</th><th class="r">Hold £/brl</th><th class="r">CURRENT CORRECT £/brl</th><th>Notes</th></tr></thead>
<tbody>{sku_rows}</tbody></table>

<h2>Sites <span class="pill">{len(master.sites)}</span></h2>
<table><thead><tr><th>Account</th><th>Site</th><th>Operating model</th><th>Discount construct</th><th>Notes</th></tr></thead>
<tbody>{site_rows}</tbody></table>

<h2>Site/SKU exceptions <span class="pill">{len(master.exceptions)}</span></h2>
<p class="sub">Open exceptions override the SKU rate: the <strong>Loaded</strong> value is expected-current
until Tennents' fix lands (README §4). Resolved rows are greyed.</p>
<table><thead><tr><th>Site</th><th>SKU</th><th>Product</th><th class="r">Loaded £/brl</th><th class="r">Correct £/brl</th>
<th>Direction</th><th class="r">£ impact</th><th>State</th><th>Status</th></tr></thead>
<tbody>{exc_rows}</tbody></table>
{PAGE_FOOT}"""


def _attachment_disposition(filename: str) -> str:
    """RFC 5987 Content-Disposition with an ASCII fallback + a UTF-8 filename*,
    so a site name carrying a smart apostrophe / en-dash (common from Excel)
    can't raise a latin-1 UnicodeEncodeError building the header → bare 500."""
    ascii_name = filename.encode("ascii", "ignore").decode("ascii").strip() or "download.xlsx"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


@app.get("/tennents/prices", response_class=HTMLResponse)
def tennents_prices_index(principal: DrinksPrincipal = Depends(require_drinks_role("viewer"))):
    """Index of per-site price-file downloads — one row per site, for saving
    an individual copy into each site's folder."""
    try:
        master = load_tennents_master()
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    if not master.skus:
        return _error_page("No Tennents master loaded yet — upload FB_Taverns_Tennents_Master.xlsx first.")
    from tennents_price_export import list_site_choices
    choices = list_site_choices(master)
    layer_warning = "" if master.site_prices else (
        '<div class="result" style="max-width:none; border-left:4px solid #b00020; background:#fdecea">'
        '<strong>Per-site off-invoice layer not loaded.</strong> These files currently show every site at '
        '<strong>full WSP</strong> (no off-invoice applied). Seed/upload the <code>Site_Prices</code> layer '
        'to apply tenant off-invoices.</div>'
    )
    rows = "".join(
        f"<tr><td>{escape(name)}</td><td>{escape(acct)}</td>"
        f'<td><a class="button" style="margin:0" '
        f'href="{ext_url("/tennents/export-prices?site=" + quote(acct))}">Download</a></td>'
        f'<td><a class="button" style="margin:0" '
        f'href="{ext_url("/tennents/export-prices?copy=tenant&site=" + quote(acct))}">Tenant copy</a></td></tr>'
        for acct, name in choices
    )
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents')}">← Back to Tennents</a></p>
<h1>Tennents site price files <span class="estate-tag">per site</span></h1>
<p class="sub">One price file per site, built live from the master. Download and drop into the site's
&ldquo;Price Lists and Bar Plans&rdquo; folder — or grab them all at once as a
<a href="{ext_url('/tennents/export-prices?format=zip')}">.zip</a>, or the
<a href="{ext_url('/tennents/export-prices')}">single master workbook</a> (a tab per site).</p>
<p class="sub"><strong>Sending to a tenant?</strong> Use <strong>Tenant copy</strong>. The price file
shows FB's total discount, retro and cost, so it is for the team only. The tenant copy shows the
pub's own prices (list price, the tenant's discount, price per keg and per pint) and then the rest of
the range at Tennents' list price with the discount marked "by agreement", so it also works for a
prospective tenant. All tenant copies as a <a href="{ext_url('/tennents/export-prices?copy=tenant&format=zip')}">.zip</a>.</p>
{_tennents_master_banner_html()}
{layer_warning}
<table><thead><tr><th>Site</th><th>Tennents account</th><th>Price file (team only)</th><th>For the tenant</th></tr></thead>
<tbody>{rows}</tbody></table>
{PAGE_FOOT}"""


@app.get("/tennents/pricer", response_class=HTMLResponse)
def tennents_pricer_page(
    site: str | None = None,
    principal: DrinksPrincipal = Depends(require_drinks_role("viewer")),
):
    """Tennents' own pricer for a pub (the layout David Simpson's Pricing team
    loads), filled from the master: what it will carry, what it cannot, then
    the download. tennents_pricer.py holds the rules."""
    from tennents_price_export import find_site, list_site_choices
    from tennents_pricer import check_pricer
    try:
        master = load_tennents_master()
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    if not master.skus:
        return _error_page("No Tennents master loaded yet — upload FB_Taverns_Tennents_Master.xlsx first.")
    target = find_site(master, site) if site else None
    if site and target is None:
        return _error_page(f"No Tennents site matches {escape(site)!r}.")
    if target is None:
        options = "".join(f'<option value="{escape(a)}">{escape(n)}</option>' for a, n in list_site_choices(master))
        return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents')}">← Back to Tennents</a></p>
<h1>Tennents pricer <span class="estate-tag">for David Simpson</span></h1>
<p class="sub">Tennents' own &ldquo;FB TAVERNS - PRICER&rdquo; layout, the one their Pricing team loads, filled in
from the price master: the pub's off-invoice per product. WSP and total discount stay as Tennents sent them.</p>
<form method="get" action="{ext_url('/tennents/pricer')}">
  <label>Pub <select name="site">{options}</select></label>
  <button type="submit">Check and download</button>
</form>
<p><a href="{ext_url('/tennents/pricer/download?format=zip')}">Every pub as a .zip</a></p>
{PAGE_FOOT}"""
    try:
        check = check_pricer(master, target)
    except Exception:
        logger.exception("tennents pricer check failed")
        return _error_page("Could not read the Tennents pricer template — the details have been logged.")

    def _gbp(v):
        return "" if v is None else f"£{v:,.2f}"

    warn = []
    if check.not_on_pricer:
        items = "".join(f"<li>{escape(s.product or s.brand)} ({escape(s.sku_code)}): off-invoice {_gbp(off)}/brl</li>"
                        for s, off in check.not_on_pricer)
        warn.append("<p><strong>Sold here but not on Tennents' pricer.</strong> Their file has no row for these, "
                    "so ask David to add them (and give him the figure) in the same email, or they stay at no "
                    f"discount:</p><ul>{items}</ul>")
    if check.total_differs:
        items = "".join(f"<li>{escape(ln.brand)}: Tennents {_gbp(ln.tennents_total)}/brl, our master "
                        f"{_gbp(ln.master_total)}/brl</li>" for ln in check.total_differs)
        warn.append("<p><strong>Total discount differs.</strong> The pricer keeps Tennents' figure, so the retro it "
                    f"shows is not the one we expect. Settle which is right before sending:</p><ul>{items}</ul>")
    if check.off_above_total:
        items = "".join(f"<li>{escape(ln.brand)}: off-invoice {_gbp(ln.off)} against Tennents' total "
                        f"{_gbp(ln.tennents_total)}</li>" for ln in check.off_above_total)
        warn.append(f"<p><strong>Off-invoice above the total discount</strong> (negative retro):</p><ul>{items}</ul>")
    warn_html = (f'<div class="result" style="max-width:none; border-left:4px solid #b26a00; background:#fff4e5">'
                 f'{"".join(warn)}</div>') if warn else ""
    rows = "".join(
        f"<tr><td>{escape(ln.code)}</td><td>{escape(ln.brand)}</td><td>{_gbp(ln.tennents_total)}</td>"
        f"<td>{_gbp(ln.off) or '—'}</td>"
        f"<td>{'' if ln.off is None or ln.tennents_total is None else _gbp(ln.tennents_total - ln.off)}</td>"
        f"<td>{'' if ln.sku else 'not in our master; left as sent'}</td></tr>"
        for ln in check.lines)
    acct = quote(target.account)
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/pricer')}">← Another pub</a></p>
<h1>Tennents pricer: {escape(target.site_name)} <span class="estate-tag">{escape(target.account)}</span></h1>
<p class="sub">{len(check.filled)} products carry an off-invoice; blank means not sold here. The file opens with
the password Tennents use, and the date on it is today's.</p>
{warn_html}
<p><a class="button" href="{ext_url('/tennents/pricer/download?site=' + acct)}">Download the pricer for {escape(target.site_name)}</a></p>
<table><thead><tr><th>Sku Code</th><th>Brand</th><th>Tennents total £/brl</th><th>Off-invoice £/brl</th>
<th>FB retro £/brl</th><th></th></tr></thead><tbody>{rows}</tbody></table>
{PAGE_FOOT}"""


@app.get("/tennents/pricer/download")
def tennents_pricer_download(
    site: str | None = None,
    format: str | None = None,
    principal: DrinksPrincipal = Depends(require_drinks_role("viewer")),
):
    """The filled pricer: one pub (?site=) or every pub as a .zip (?format=zip)."""
    from tennents_price_export import _sites_in_scope, find_site
    from tennents_pricer import build_pricer_bytes, build_pricer_zip_bytes, pricer_filename
    try:
        master = load_tennents_master()
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    if not master.skus:
        return _error_page("No Tennents master loaded yet — upload FB_Taverns_Tennents_Master.xlsx first.")
    today = date.today().isoformat()
    try:
        if format == "zip":
            return Response(
                content=build_pricer_zip_bytes(master, _sites_in_scope(master)),
                media_type="application/zip",
                headers={"Content-Disposition": f'attachment; filename="FB_TAVERNS_PRICERS_{today}.zip"'},
            )
        target = find_site(master, site or "")
        if target is None:
            return _error_page(f"No Tennents site matches {escape(site or '')!r}.")
        data, _ = build_pricer_bytes(master, target)
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": _attachment_disposition(pricer_filename(target))},
        )
    except Exception:
        logger.exception("tennents pricer build failed")
        return _error_page("Could not build the Tennents pricer — the details have been logged.")


@app.get("/tennents/export-prices")
def tennents_export_prices(
    site: str | None = None,
    format: str | None = None,
    copy: str | None = None,
    principal: DrinksPrincipal = Depends(require_drinks_role("viewer")),
):
    """Team-facing Tennents price file, built live from the master so it's
    always in sync. No query -> master workbook (a tab per site);
    ?site=<account|name> -> that site only; ?format=zip -> a .zip of every
    single-site file. Mirrors the LWC /export-master download pattern."""
    from tennents_price_export import (  # lazy: keep openpyxl off the boot path
        build_all_sites_zip_bytes,
        build_master_workbook_bytes,
        build_single_site_bytes,
        find_site,
    )
    try:
        master = load_tennents_master()
    except Exception:
        logger.exception("request failed")
        return _error_page("Something went wrong processing this request — the details have been logged.")
    if not master.skus:
        return _error_page("No Tennents master loaded yet — upload FB_Taverns_Tennents_Master.xlsx first.")

    today = date.today().isoformat()
    xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    # Resolve a single-site target before the build, so a bad ?site= gets its
    # own message rather than the generic build error.
    target = None
    if site and format != "zip":
        target = find_site(master, site)
        if target is None:
            return _error_page(f"No Tennents site matches {escape(site)!r}.")

    try:  # wrap the build like /export-master, so an openpyxl failure renders
          # the friendly page rather than a bare 500.
        if copy == "tenant":
            # ?copy=tenant -> the tenant-safe price list: no total discount,
            # retro, FB cost or substitution band (tennents_price_export).
            from tennents_price_export import build_tenant_site_bytes, build_tenant_zip_bytes, tenant_filename
            if format == "zip":
                return Response(
                    content=build_tenant_zip_bytes(master),
                    media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="FB_Taverns_Tennents_Tenant_Price_Lists_{today}.zip"'},
                )
            if target is None:
                return _error_page("Choose a site for the tenant copy.")
            return Response(
                content=build_tenant_site_bytes(master, target),
                media_type=xlsx,
                headers={"Content-Disposition": _attachment_disposition(tenant_filename(target, date.today()))},
            )
        if format == "zip":
            return Response(
                content=build_all_sites_zip_bytes(master),
                media_type="application/zip",
                headers={"Content-Disposition": f'attachment; filename="FB_Taverns_Tennents_Price_Files_{today}.zip"'},
            )
        if target is not None:
            safe = re.sub(r'[\x00-\x1f\x7f\\/:*?"<>|]', " ", target.site_name).strip() or "Site"
            fname = f"{safe} - Tennents Price File {today}.xlsx"
            return Response(
                content=build_single_site_bytes(master, target),
                media_type=xlsx,
                headers={"Content-Disposition": _attachment_disposition(fname)},
            )
        return Response(
            content=build_master_workbook_bytes(master),
            media_type=xlsx,
            headers={"Content-Disposition": f'attachment; filename="FB_Taverns_Tennents_Master_Price_File_{today}.xlsx"'},
        )
    except Exception:
        logger.exception("request failed")
        return _error_page("Something went wrong processing this request — the details have been logged.")


@app.post("/upload-tennents-master", response_class=HTMLResponse)
def upload_tennents_master(
    file: UploadFile = File(...),
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    original_name = file.filename or "uploaded.xlsx"
    if not original_name.lower().endswith(".xlsx"):
        return _error_page(f"File must be .xlsx (got {original_name!r})")

    suffix = Path(original_name).suffix or ".xlsx"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(_read_upload_capped(file))
            tmp_path = tmp.name
        try:
            master = parse_master_workbook(tmp_path, source_name=original_name)
        except ValueError as e:
            return _error_page(escape(str(e)))
        bar_plan_report: dict = {}
        deleted, created, preserved = replace_tennents_master(master, source=original_name, report=bar_plan_report)
    except Exception:
        logger.exception("request failed")
        return _error_page("Something went wrong processing this request — the details have been logged. Try again, and if it recurs contact the administrator.")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    kept = bar_plan_report.get("bar_plan") or []
    sites_kept = bar_plan_report.get("sites") or []
    findings_kept = max(preserved - len(kept) - len(sites_kept), 0)
    preserved_note = (
        f"<div class='result'><strong>{findings_kept} in-app change(s) preserved</strong> — SKUs, alt codes or "
        f"rates accepted from the findings page that this workbook didn't carry were kept rather than wiped. "
        f"Add them to the workbook when convenient (see <a href=\"{ext_url('/tennents/master')}\">Browse master</a>).</div>"
        if findings_kept else ""
    )
    if kept:
        items = "".join(
            f"<li>{escape(str(k.get('site_name', '')))}, {escape(str(k.get('product') or k.get('sku_code', '')))}: "
            f"£{k['off_invoice_per_brl']:,.2f}/brl off-invoice"
            + (f" (this workbook says £{k['workbook_off_invoice_per_brl']:,.2f})" if k.get("action") == "kept_over_workbook"
               else " (not in this workbook)")
            + "</li>" for k in kept
        )
        preserved_note += (
            f"<div class='result'><strong>{len(kept)} bar plan change(s) kept over this workbook</strong> — made on "
            f"<a href=\"{ext_url('/tennents/bar-plan')}\">Bar plan change</a> after the workbook was last edited. "
            f"Put the same figures on its <code>Site_Prices</code> sheet, or change them on that page if the workbook is right."
            f"<ul>{items}</ul></div>"
        )
    rates_kept = bar_plan_report.get("sku_rates") or []
    if rates_kept:
        def _rk(k) -> str:
            bits = []
            if k.get("correct_total_per_brl") is not None:
                bits.append(f"total £{k['correct_total_per_brl']:,.2f}/brl"
                            + (f" (this workbook says £{k['workbook_total']:,.2f})" if k.get("workbook_total") is not None
                               else " (no rate in this workbook)"))
            if k.get("wsp_per_brl") is not None:
                bits.append(f"WSP £{k['wsp_per_brl']:,.2f}/brl"
                            + (f" (this workbook says £{k['workbook_wsp']:,.2f})" if k.get("workbook_wsp") is not None
                               else " (no WSP in this workbook)"))
            return f"<li>{escape(str(k.get('product') or k.get('sku_code', '')))} ({escape(str(k.get('sku_code', '')))}): {'; '.join(bits)}</li>"
        preserved_note += (
            f"<div class='result'><strong>{len(rates_kept)} product rate(s) set on the price grid kept over this workbook</strong>"
            f" — put the same figures on its <code>SKU_Master</code> sheet, or change them on the grid if the workbook is right."
            f"<ul>{''.join(_rk(k) for k in rates_kept)}</ul></div>"
        )
    if sites_kept:
        items = "".join(
            f"<li>{escape(str(k.get('site_name', '')))} (account {escape(str(k.get('account', '')))})</li>"
            for k in sites_kept
        )
        preserved_note += (
            f"<div class='result'><strong>{len(sites_kept)} pub(s) added on the bar plan page kept</strong> — this "
            f"workbook's <code>Site_Master</code> sheet doesn't have them. Add a row for each when convenient."
            f"<ul>{items}</ul></div>"
        )
    no_rate = [s.sku_code for s in master.skus if s.correct_total_per_brl is None]
    open_exceptions = sum(1 for ex in master.exceptions if not ex.resolved)
    arith = master.arithmetic_errors()
    arith_warning = (
        f"<div class='result err'><strong>{len(arith)} SKU row(s) where base + hold ≠ CURRENT CORRECT:</strong> "
        + "; ".join(escape(f"{s.sku_code} ({s.implied_total:.2f} vs {s.correct_total_per_brl:.2f})") for s in arith)
        + "</div>"
        if arith else ""
    )
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents')}">← Back to Tennents</a></p>
<h1>Tennents master replaced</h1>
{preserved_note}
{_tennents_master_banner_html()}
{arith_warning}
<div class="result">
  <div class="summary-row"><span>File</span><code>{escape(original_name)}</code></div>
  <div class="summary-row"><span>Version</span><code>{escape(master.version or "—")}</code></div>
  <div class="summary-row"><span>Rows deleted</span><strong>{deleted}</strong></div>
  <div class="summary-row"><span>Rows created</span><strong>{created}</strong></div>
  <div class="summary-row"><span>SKUs</span><strong>{len(master.skus)}</strong> ({len(no_rate)} rate TBC)</div>
  <div class="summary-row"><span>Sites</span><strong>{len(master.sites)}</strong></div>
  <div class="summary-row"><span>Exceptions</span><strong>{len(master.exceptions)}</strong> ({open_exceptions} open)</div>
</div>
<p style="margin-top:1.5em">
  <a class="button" href="{ext_url('/tennents/master')}">Browse master</a>
  <a class="button" href="{AIRTABLE_BASE_URL}" target="_blank">Open Airtable</a>
  <a class="button" href="{ext_url('/tennents')}" style="background:#666">Back to Tennents</a>
</p>
{PAGE_FOOT}"""


def _signoff_name(principal) -> str:
    """Display name for the draft-email sign-off: a real name if the principal
    carries one, else "First Last" from a dotted mailbox (james.maizels@...);
    a bare mailbox (jhm@...) falls back to the TENNENTS_EMAIL_SIGNOFF env var,
    else "" so the operator types their own."""
    for attr in ("name", "full_name", "display_name"):
        v = getattr(principal, attr, None)
        if v and str(v).strip():
            return str(v).strip()
    local = (getattr(principal, "email", "") or "").split("@")[0].split("+")[0]   # drop a +tag
    if "." in local:
        return " ".join("-".join(p.capitalize() for p in part.split("-")) for part in local.split(".") if part)
    return (os.environ.get("TENNENTS_EMAIL_SIGNOFF") or "").strip()


@app.post("/tennents/accept-sku")
async def tennents_accept_sku(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """Accept a Tennents findings row into the live SKU master — backs the
    Tennents findings page's Add-to-master buttons (JSON for the in-page fetch).
    Modes: link (a new report code for an existing SKU → alt code), new (create
    at the charged rate), set_rate (fill a RATE-TBC SKU). Rows written from here
    are stamped 'findings:' so a workbook re-upload preserves them."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()

    def g(name: str) -> str:
        return (form.get(name) or "").strip()

    try:
        result = await run_in_threadpool(
            accept_tennents_sku, g("mode"), g("sku_code"), principal.email, g("source_file"),
            link_to=g("link_to") or None, sku_desc=g("sku_desc"),
            charged_total=g("charged_total") or None, container=g("container"),
        )
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception:
        logger.exception("tennents accept-sku failed")
        return JSONResponse(
            {"ok": False, "error": "Could not update the master — the details have been logged."},
            status_code=500,
        )
    return JSONResponse({"ok": True, **result})


# ---------- Tennents bar plan changes (one site, one product) ----------

def _gbp(v) -> str:
    return "—" if v is None else f"£{v:,.2f}"


def _bar_plan_form_html(master, account: str = "", sku_code: str = "", off: str = "", note: str = "") -> str:
    sites = sorted((s for s in master.sites if not s.is_managed and s.account and s.account.upper() != "TBC"),
                   key=lambda s: s.site_name.lower())
    skus = sorted((k for k in master.skus if k.correct_total_per_brl is not None),
                  key=lambda k: ((k.product or k.brand or "").lower(), k.sku_code))
    site_opts = "".join(
        f'<option value="{escape(s.account)}"{" selected" if s.account == account else ""}>'
        f"{escape(s.site_name)} ({escape(s.account)})</option>" for s in sites
    )
    sku_opts = "".join(
        f'<option value="{escape(k.sku_code)}"{" selected" if k.sku_code == sku_code else ""}>'
        f"{escape(k.product or k.brand)} — {escape(k.sku_code)} (total £{k.correct_total_per_brl:,.2f}/brl)</option>"
        for k in skus
    )
    return f"""<form action="{ext_url('/tennents/bar-plan/preview')}" method="post" style="max-width: 640px">
  <label for="bp-site">Pub</label>
  <select name="account" id="bp-site" required><option value="">Choose a pub…</option>{site_opts}</select>
  <label for="bp-sku">Product</label>
  <select name="sku_code" id="bp-sku" required><option value="">Choose a product…</option>{sku_opts}</select>
  <label for="bp-off">Off-invoice to the tenant, £ per barrel (0 = not sold here)</label>
  <input type="text" name="off_invoice" id="bp-off" value="{escape(off)}" required inputmode="decimal">
  <label for="bp-note">Note (who agreed it, e.g. "Nick's email 7 Oct")</label>
  <input type="text" name="note" id="bp-note" value="{escape(note)}" maxlength="300">
  <button type="submit">Preview the change</button>
</form>"""


def _add_site_form_html(account: str = "", site_name: str = "", managed: bool = False, note: str = "") -> str:
    return f"""<h2>Pub not in the list?</h2>
<p class="sub">A pub missing from the master's <code>Site_Master</code> can't take a bar plan change, has no price file, and
reads as a new customer on the monthly report. Add it here with its Tennents account number (the number in brackets after
the pub's name on the monthly Tennents report), then set its products above, one at a time.</p>
<form action="{ext_url('/tennents/bar-plan/add-site')}" method="post" style="max-width: 640px">
  <label for="as-name">Pub name</label>
  <input type="text" name="site_name" id="as-name" value="{escape(site_name)}" required maxlength="80">
  <label for="as-acct">Tennents account number</label>
  <input type="text" name="account" id="as-acct" value="{escape(account)}" required inputmode="numeric">
  <label><input type="checkbox" name="managed" value="1"{" checked" if managed else ""}> Managed pub (takes the whole
  discount off-invoice; it won't appear in the bar plan list)</label>
  <label for="as-note">Note (e.g. "Not on the workbook; account from Tennents report")</label>
  <input type="text" name="note" id="as-note" value="{escape(note)}" maxlength="300">
  <button type="submit">Add the pub</button>
</form>"""


@app.post("/tennents/bar-plan/add-site", response_class=HTMLResponse)
async def tennents_bar_plan_add_site(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    account = (form.get("account") or "").strip()
    site_name = (form.get("site_name") or "").strip()
    managed = bool(form.get("managed"))
    note = (form.get("note") or "").strip()
    try:
        master = await run_in_threadpool(load_tennents_master)
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    try:
        site = plan_add_site(master, account, site_name, managed=managed)
        await run_in_threadpool(add_tennents_site, master, site, principal.email, note)
    except ValueError as e:
        return HTMLResponse(f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/bar-plan')}">← Back</a></p>
<h1>Add a pub</h1>
<div class="result err">{escape(str(e))}</div>
{_add_site_form_html(account, site_name, managed, note)}
{PAGE_FOOT}""", status_code=400)
    except Exception:
        logger.exception("tennents add site failed")
        return _error_page("Could not add the pub — the details have been logged. Check whether it now appears on "
                           "the bar plan page before trying again.")
    nxt = ("It is managed, so it takes the whole discount off-invoice and has no split to set."
           if site.is_managed else
           "It is now in the pub list: set each product it sells (off-invoice £ per barrel). Until a product has a "
           "figure, it isn't on the pub's price file.")
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/master')}">← Price grid</a></p>
<h1>Added: {escape(site.site_name)}</h1>
<div class="result">{escape(site.site_name)} is on the master under Tennents account {escape(site.account)}
({escape(site.operating_model)}, {escape(site.discount_construct)}). {nxt}</div>
<p><a class="button" href="{ext_url('/tennents/master')}?edit=1&site={quote(site.account)}">Set its products on the grid</a>
<a class="button" href="{ext_url('/tennents/bar-plan')}" style="background:#555">Bar plan form</a></p>
<p class="sub">If you also keep the master workbook, add the same row to its <code>Site_Master</code> sheet: a re-upload
keeps this pub only while the workbook lacks it, and lists it on the upload page.</p>
{PAGE_FOOT}"""


def _grid_back(form: dict, saved: bool) -> str:
    qs = [("edit", "1")]
    if saved:
        qs.insert(0, ("saved", "1"))
    for k, name in (("fsite", "site"), ("fq", "q"), ("fmanaged", "managed")):
        if form.get(k):
            qs.append((name, form[k]))
    return ext_url("/tennents/master") + "?" + urlencode(qs)


@app.post("/tennents/cell/apply")
async def tennents_cell_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """ONE price-grid cell: the tenant's off-invoice £/brl for a product at a
    pub. The same validation and write as the bar plan form
    (plan_bar_plan_change → set_tennents_site_price); an empty cell means £0
    (off the price file). ajax=1 returns JSON for the grid's save driver;
    otherwise 303 back to the grid (the no-JS Enter path)."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    f = {k: (form.get(k) or "").strip() for k in ("account", "sku_code", "off_invoice", "note", "fsite", "fq", "fmanaged")}
    wants_json = (form.get("ajax") or "").strip() == "1"
    off = f["off_invoice"] or "0"

    def _fail(msg: str, status: int = 400):
        if wants_json:
            return JSONResponse({"ok": False, "errors": [msg]}, status_code=status)
        return _error_page(escape(msg))

    try:
        master = await run_in_threadpool(load_tennents_master)
    except Exception:
        logger.exception("request failed")
        return _fail("Could not load the Tennents master from Airtable.", 500)
    try:
        change = plan_bar_plan_change(master, f["account"], f["sku_code"], off)
        result = await run_in_threadpool(set_tennents_site_price, master, change, principal.email, f["note"])
    except ValueError as e:
        return _fail(str(e))
    except Exception:
        logger.exception("tennents cell apply failed")
        return _fail("Could not update the price master — the details have been logged. Reload the grid to "
                     "see whether the figure landed before trying again.", 500)
    saved = result["action"] != "already"
    if wants_json:
        return JSONResponse({"ok": True, "saved": saved, "off_invoice": change.new_off,
                            "retro": change.new_retro, "warnings": change.warnings})
    return RedirectResponse(_grid_back(f, saved), status_code=303)


@app.post("/tennents/product-cell/apply")
async def tennents_product_cell_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    """ONE product row's WSP / Total cells on the price grid: the agreed total
    discount (estate-wide) and the WSP, through plan_sku_rate_change →
    set_tennents_sku_rate. A blank total leaves a RATE-TBC row as it is."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    f = {k: (form.get(k) or "").strip() for k in ("sku_code", "total", "wsp", "note", "fsite", "fq", "fmanaged")}
    wants_json = (form.get("ajax") or "").strip() == "1"

    def _fail(msg: str, status: int = 400):
        if wants_json:
            return JSONResponse({"ok": False, "errors": [msg]}, status_code=status)
        return _error_page(escape(msg))

    try:
        master = await run_in_threadpool(load_tennents_master)
    except Exception:
        logger.exception("request failed")
        return _fail("Could not load the Tennents master from Airtable.", 500)
    try:
        change = plan_sku_rate_change(master, f["sku_code"], f["total"], f["wsp"])
        result = await run_in_threadpool(set_tennents_sku_rate, master, change, principal.email, f["note"])
    except ValueError as e:
        return _fail(str(e))
    except Exception:
        logger.exception("tennents product cell apply failed")
        return _fail("Could not update the price master — the details have been logged. Reload the grid to "
                     "see whether the figure landed before trying again.", 500)
    saved = result["action"] != "already"
    if wants_json:
        return JSONResponse({"ok": True, "saved": saved, "warnings": change.warnings})
    return RedirectResponse(_grid_back(f, saved), status_code=303)


def _product_form_html(code: str = "", product: str = "", container: str = "", total: str = "",
                       wsp: str = "", note: str = "") -> str:
    return f"""<form action="{ext_url('/tennents/product/new')}" method="post" style="max-width: 640px">
  <label for="np-code">Tennents product code (as the monthly report prints it)</label>
  <input type="text" name="sku_code" id="np-code" value="{escape(code)}" required maxlength="32">
  <label for="np-name">Product name (as it should appear on the price files)</label>
  <input type="text" name="product" id="np-name" value="{escape(product)}" required maxlength="80">
  <label for="np-cont">Container (e.g. 11G, 50L, 30L / 50L)</label>
  <input type="text" name="container" id="np-cont" value="{escape(container)}" maxlength="40">
  <label for="np-wsp">WSP, £ per barrel (leave blank if not known)</label>
  <input type="text" name="wsp" id="np-wsp" value="{escape(wsp)}" inputmode="decimal">
  <label for="np-total">Agreed total discount, £ per barrel (leave blank for RATE TBC — no pub can be given
  an off-invoice until it is set)</label>
  <input type="text" name="total" id="np-total" value="{escape(total)}" inputmode="decimal">
  <label for="np-note">Note (who agreed it, e.g. "Tennents email 7 Oct")</label>
  <input type="text" name="note" id="np-note" value="{escape(note)}" maxlength="300">
  <button type="submit">Add the product</button>
</form>"""


def _lwc_product_form_html(code: str = "", desc: str = "", price: str = "", retro: str = "", note: str = "") -> str:
    return f"""<form action="{ext_url('/master/product/new')}" method="post" style="max-width: 640px">
  <label for="lp-code">LWC product code</label>
  <input type="text" name="product_code" id="lp-code" value="{escape(code)}" required maxlength="10" inputmode="numeric">
  <label for="lp-desc">Description, as LWC names it, with the size (e.g. HEINEKEN 11G KEG)</label>
  <input type="text" name="description" id="lp-desc" value="{escape(desc)}" required maxlength="80">
  <label for="lp-price">FB's price a keg from LWC, £ before retro</label>
  <input type="text" name="list_price" id="lp-price" value="{escape(price)}" required inputmode="decimal">
  <label for="lp-retro">Retro a keg, £ (blank = none)</label>
  <input type="text" name="retro" id="lp-retro" value="{escape(retro)}" inputmode="decimal">
  <label for="lp-note">Note (where the price came from, e.g. "Robin Price email 24 Nov")</label>
  <input type="text" name="note" id="lp-note" value="{escape(note)}" maxlength="300">
  <button type="submit">Add the product</button>
</form>"""


def _lwc_product_page(principal, body: str) -> str:
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/master')}?edit=1">← Price grid</a></p>
<h1>Add a product at FB's cost</h1>
<p class="sub">A product LWC sells that no pub has a price for yet. It is added with FB's price a keg only, so
every pub's bar plan on the hub can offer it with FB's cost and margin. The tenant's price at each pub is set by
the area manager on a bar plan and approved by Jason, as usual. To give one pub a price straight away, use
<a href="{ext_url('/master/add')}">Add a rule</a> instead.</p>
{body}
{PAGE_FOOT}"""


@app.get("/master/product/new", response_class=HTMLResponse)
def lwc_product_new(principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    return _lwc_product_page(principal, _lwc_product_form_html())


@app.post("/master/product/new", response_class=HTMLResponse)
async def lwc_product_new_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    f = {k: (form.get(k) or "").strip() for k in ("product_code", "description", "list_price", "retro", "note")}
    again = _lwc_product_form_html(f["product_code"], f["description"], f["list_price"], f["retro"], f["note"])
    try:
        snap = await run_in_threadpool(load_master_snapshot)
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the LWC master from Airtable.")
    try:
        plan = plan_add_lwc_product(snap, f["product_code"], f["description"], f["list_price"], f["retro"], f["note"])
        await run_in_threadpool(add_lwc_product, plan, principal.email)
    except ValueError as e:
        return HTMLResponse(_lwc_product_page(principal, f'<div class="result err">{escape(str(e))}</div>{again}'),
                            status_code=400)
    except Exception:
        logger.exception("lwc add product failed")
        return _error_page("Could not add the product — the details have been logged. Check whether it is now on "
                           "the master before trying again.")
    logger.info("lwc product added by %s: %s %s at £%.2f (retro £%.2f)", principal.email, plan["product_code"],
                plan["description"], plan["list_price"], plan["retro_per_keg"])
    done = (f'<div class="result ok">Added {escape(plan["product_code"])} {escape(plan["description"])}: FB\'s price '
            f'£{plan["list_price"]:.2f} a keg, retro £{plan["retro_per_keg"]:.2f}, net £{plan["net_cost"]:.2f}. '
            f'It shows on every pub\'s bar plan on the hub within a minute or so.</div>')
    return HTMLResponse(_lwc_product_page(principal, done + _lwc_product_form_html()))


@app.get("/tennents/product/new", response_class=HTMLResponse)
def tennents_product_new(principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/master')}?edit=1">← Price grid</a></p>
<h1>Add a product</h1>
<p class="sub">A product new to the Tennents master: one row on <code>SKU_Master</code> with its code, name and
the estate-wide total discount. Then give each pub that sells it an off-invoice figure on the grid. (A product
the monthly report shows under a NEW CODE for an existing SKU is linked as an alt code from the findings page,
not added here.)</p>
{_product_form_html()}
{PAGE_FOOT}"""


@app.post("/tennents/product/new", response_class=HTMLResponse)
async def tennents_product_new_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    f = {k: (form.get(k) or "").strip() for k in ("sku_code", "product", "container", "total", "wsp", "note")}
    try:
        master = await run_in_threadpool(load_tennents_master)
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    try:
        sku = plan_add_sku(master, f["sku_code"], f["product"], f["container"], f["total"], f["wsp"])
        await run_in_threadpool(add_tennents_sku, master, sku, principal.email, f["note"])
    except ValueError as e:
        return HTMLResponse(f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/master')}?edit=1">← Price grid</a></p>
<h1>Add a product</h1>
<div class="result err">{escape(str(e))}</div>
{_product_form_html(f["sku_code"], f["product"], f["container"], f["total"], f["wsp"], f["note"])}
{PAGE_FOOT}""", status_code=400)
    except Exception:
        logger.exception("tennents add product failed")
        return _error_page("Could not add the product — the details have been logged. Check whether it now appears "
                           "on the grid before trying again.")
    return RedirectResponse(ext_url("/tennents/master") + "?" + urlencode([("saved", "1"), ("edit", "1"), ("q", sku.sku_code)]),
                            status_code=303)


@app.get("/tennents/pub/new", response_class=HTMLResponse)
def tennents_pub_new(principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/master')}?edit=1">← Price grid</a></p>
{_add_site_form_html()}
{PAGE_FOOT}"""


@app.get("/tennents/bar-plan", response_class=HTMLResponse)
def tennents_bar_plan(principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    """One pub, one product: set the tenant's off-invoice £/brl in Site_Prices.
    The agreed total stays on SKU_Master; the retro is what the off-invoice
    leaves. Replaces editing the workbook's Site_Prices sheet and re-uploading."""
    try:
        master = load_tennents_master()
        recent = list_bar_plan_changes()
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    if not master.skus:
        return _error_page("No Tennents master loaded yet — upload FB_Taverns_Tennents_Master.xlsx first.")
    rows = "".join(
        f"<tr><td>{escape(str(f.get('site_name', '')))}</td><td>{escape(str(f.get('product') or f.get('sku_code', '')))}</td>"
        f"<td>{_gbp(f.get('off_invoice_per_brl'))}</td>"
        f"<td>{escape(str(f.get('source_file', ''))[len(BAR_PLAN_SOURCE_PREFIX):])}</td>"
        f"<td class='sub'>{escape(str(f.get('notes', ''))[:240])}</td></tr>"
        for f in recent
    )
    recent_html = (
        "<h2>Changes made here</h2><p class='sub'>Kept over a workbook re-upload until the workbook carries the same figure.</p>"
        "<table><thead><tr><th>Pub</th><th>Product</th><th>Off-invoice £/brl</th><th>By, on</th><th>Note</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>" if recent else ""
    )
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents')}">← Back to Tennents</a></p>
<h1>Bar plan change <span class="estate-tag">one pub, one product</span></h1>
<p class="sub">Sets how much of a product's agreed total discount the tenant gets off the invoice at one pub.
FB's retro is the rest. The agreed total is the master's (<code>SKU_Master</code>) and is not changed here;
a product with no agreed total (RATE TBC) or not on the master has to be added to the workbook first.
Managed pubs take the whole discount off-invoice, so they are not listed. Set 0 to take a product off a pub's
price file.</p>
{_tennents_master_banner_html()}
{_bar_plan_form_html(master)}
{_add_site_form_html()}
{recent_html}
{PAGE_FOOT}"""


async def _bar_plan_form(request: Request):
    form = await request.form()
    return {k: (form.get(k) or "").strip() for k in ("account", "sku_code", "off_invoice", "note")}


def _bar_plan_change_table(change) -> str:
    def row(label, before, after):
        return f"<tr><td>{label}</td><td>{before}</td><td><strong>{after}</strong></td></tr>"
    return (
        "<table><thead><tr><th></th><th>Now</th><th>After</th></tr></thead><tbody>"
        + row("Off-invoice to the tenant, £/brl",
              "no figure on file (full WSP)" if change.current_off is None else _gbp(change.current_off),
              _gbp(change.new_off))
        + row("FB retro, £/brl",
              _gbp(change.total_per_brl) if change.current_off is None else _gbp(change.current_retro),
              _gbp(change.new_retro))
        + row("Tenant's net price per keg",
              _gbp(change.net_keg(change.current_off if change.current_off is not None else 0.0)),
              _gbp(change.net_keg(change.new_off)))
        + "</tbody></table>"
        + f"<p class='sub'>Agreed total discount £{change.total_per_brl:,.2f}/brl; "
          f"WSP {_gbp(change.wsp_per_brl)}/brl; {change.keg_brl:g} brl per keg.</p>"
    )


@app.post("/tennents/bar-plan/preview", response_class=HTMLResponse)
async def tennents_bar_plan_preview(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    f = await _bar_plan_form(request)
    try:
        master = await run_in_threadpool(load_tennents_master)
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    try:
        change = plan_bar_plan_change(master, f["account"], f["sku_code"], f["off_invoice"])
    except ValueError as e:
        return HTMLResponse(f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/bar-plan')}">← Back</a></p>
<h1>Bar plan change</h1>
<div class="result err">{escape(str(e))}</div>
{_bar_plan_form_html(master, f["account"], f["sku_code"], f["off_invoice"], f["note"])}
{PAGE_FOOT}""", status_code=400)
    warn = "".join(f"<div class='result err'>{escape(w)}</div>" for w in change.warnings)
    same = change.current_off is not None and abs(change.current_off - change.new_off) < 0.005
    action = (
        "<div class='result'>Our price file already has this figure — nothing to change.</div>" if same else
        f"""<form action="{ext_url('/tennents/bar-plan/apply')}" method="post">
  <input type="hidden" name="account" value="{escape(change.account)}">
  <input type="hidden" name="sku_code" value="{escape(change.sku_code)}">
  <input type="hidden" name="off_invoice" value="{change.new_off:.2f}">
  <input type="hidden" name="note" value="{escape(f['note'])}">
  <button type="submit">Save to the price master</button>
</form>"""
    )
    removing = ("<p>Off-invoice £0 takes this product off the pub's price file (the file lists a product as sold "
                "only when it has an off-invoice above £0).</p>" if change.removing else "")
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/bar-plan')}">← Back</a></p>
<h1>{escape(change.site_name)}: {escape(change.product)}</h1>
<p class="sub">Tennents account {escape(change.account)}, product {escape(change.sku_code)}.</p>
{warn}
{_bar_plan_change_table(change)}
{removing}
{action}
{PAGE_FOOT}"""


@app.post("/tennents/bar-plan/apply", response_class=HTMLResponse)
async def tennents_bar_plan_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    f = await _bar_plan_form(request)
    try:
        master = await run_in_threadpool(load_tennents_master)
        change = plan_bar_plan_change(master, f["account"], f["sku_code"], f["off_invoice"])
        result = await run_in_threadpool(set_tennents_site_price, master, change, principal.email, f["note"])
    except ValueError as e:
        return _error_page(escape(str(e)))
    except Exception:
        logger.exception("tennents bar plan apply failed")
        return _error_page("Could not update the price master — the details have been logged. Nothing may have "
                           "been saved; check the pub's figure on the bar plan page before trying again.")
    said = {"created": "added to", "updated": "changed in", "already": "already in"}[result["action"]]
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/bar-plan')}">← Another bar plan change</a></p>
<h1>Saved: {escape(change.site_name)}, {escape(change.product)}</h1>
<div class="result">Off-invoice £{change.new_off:,.2f}/brl {said} the price master; FB retro £{change.new_retro:,.2f}/brl.
From now on the monthly Tennents reconciliation checks this pub's deliveries of this product against that figure.</div>
{_bar_plan_change_table(change) if result["action"] != "already" else ""}
<p>
  <a class="button" href="{ext_url('/tennents/export-prices?site=' + quote(change.account))}">Download {escape(change.site_name)} price file</a>
  <a class="button" href="{ext_url('/tennents/export-prices?copy=tenant&site=' + quote(change.account))}">Tenant copy to send</a>
  <a class="button" href="{ext_url('/tennents/pricer?site=' + quote(change.account))}">Tennents pricer for {escape(change.site_name)}</a>
  <a class="button" href="{ext_url('/tennents/bar-plan')}" style="background:#666">Another change</a>
</p>
<p class="sub">If you also keep the master workbook, put the same figure on its <code>Site_Prices</code> sheet: a re-upload
keeps this change only while the workbook disagrees, and lists it on the upload page.</p>
{PAGE_FOOT}"""


_RESTORE_STATUS = {
    "restore": "To restore",
    "already": "Already on the master",
    "changed": "Changed since July — left alone",
    "refused": "Cannot restore",
}


def _july_restore_table(lines) -> str:
    rows = []
    for ln in lines:
        ch = ln.change
        cur = "no row" if ln.current_off is None else _gbp(ln.current_off)
        retro = _gbp(ch.new_retro) if ch is not None else ""
        net = _gbp(ch.net_keg(ch.new_off)) if ch is not None else ""
        why = escape(ln.reason) if ln.reason else ""
        if ch is not None and ch.warnings:
            why = escape("; ".join(ch.warnings))
        rows.append(
            f"<tr><td>{escape(ln.site_name)}</td><td>{escape(ln.product)}"
            f"<br><span class='sub'>{escape(ln.sku_code or ln.july_code)}</span></td>"
            f"<td>{_gbp(ln.july_off)}</td><td>{cur}</td><td>{retro}</td><td>{net}</td>"
            f"<td><strong>{_RESTORE_STATUS[ln.status]}</strong>"
            f"{'<br><span class=sub>' + why + '</span>' if why else ''}</td></tr>"
        )
    return ("<table><thead><tr><th>Pub</th><th>Product</th><th>July off-invoice £/brl</th><th>Master now</th>"
            "<th>FB retro after</th><th>Net keg after</th><th>Status</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>")


@app.get("/tennents/july-restore", response_class=HTMLResponse)
def tennents_july_restore(principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    """Preview the July 2026 off-invoice deals the Site_Prices seed stored as £0
    (tennents_july_restore.py) against today's master. Nothing is written here."""
    try:
        master = load_tennents_master()
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    if not master.skus:
        return _error_page("No Tennents master loaded yet — upload FB_Taverns_Tennents_Master.xlsx first.")
    lines = plan_july_restore(master)
    n = sum(1 for ln in lines if ln.status == "restore")
    button = (
        f"""<form action="{ext_url('/tennents/july-restore/apply')}" method="post">
  <button type="submit">Restore {n} deal{'s' if n != 1 else ''} to the price master</button>
</form>
<p class="sub">Each line is written exactly as a bar plan change would write it (stamped with your name and kept over a
workbook re-upload). Lines already on the master, or changed since July, are not touched.</p>""" if n else
        "<div class='result'>Nothing left to restore.</div>"
    )
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents')}">← Back to Tennents</a></p>
<h1>July 2026 off-invoice deals <span class="estate-tag">stored as £0</span></h1>
<p class="sub">When the per-site off-invoice figures were first loaded from the July 2026 price file, a figure went in only
if that sheet's own net keg price reflected it; these {len(lines)} lines did not, so they were stored as £0. A pub's
price file lists a product only when its off-invoice is above £0, so they dropped off (Corner House, Real McCoy, Hazel
Arms and others). Tennents' September report shows the deals still being given. Check the figures below, then press
the button once.</p>
{_tennents_master_banner_html()}
{button}
{_july_restore_table(lines)}
{PAGE_FOOT}"""


@app.post("/tennents/july-restore/apply", response_class=HTMLResponse)
async def tennents_july_restore_apply(
    request: Request,
    principal: DrinksPrincipal = Depends(require_drinks_role("admin")),
):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    try:
        master = await run_in_threadpool(load_tennents_master)
    except Exception:
        logger.exception("request failed")
        return _error_page("Could not load the Tennents master from Airtable.")
    lines = [ln for ln in plan_july_restore(master) if ln.status == "restore"]
    done, failed = [], []
    for ln in lines:
        try:
            r = await run_in_threadpool(set_tennents_site_price, master, ln.change, principal.email, RESTORE_NOTE)
            done.append((ln, r["action"]))
        except Exception as e:
            logger.exception("july restore failed for %s %s", ln.account, ln.sku_code)
            failed.append((ln, str(e) if isinstance(e, ValueError) else "write failed — logged"))
    pubs = sorted({(ln.account, ln.change.site_name) for ln, _ in done})
    links = "".join(
        f"<li>{escape(name)}: <a href=\"{ext_url('/tennents/export-prices?site=' + quote(acct))}\">price file</a> · "
        f"<a href=\"{ext_url('/tennents/pricer?site=' + quote(acct))}\">Tennents pricer</a></li>"
        for acct, name in pubs
    )
    fail_html = "".join(
        f"<div class='result err'>{escape(ln.site_name)}, {escape(ln.product)}: {escape(msg)}</div>"
        for ln, msg in failed
    )
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents/july-restore')}">← Back to the July deals</a></p>
<h1>Restored {len(done)} of {len(lines)} July deals</h1>
{fail_html}
<div class="result">Written to the price master. From now on the price files list these products and the monthly
reconciliation checks each pub's split against these figures.</div>
<h2>Price files for the pubs changed</h2>
<ul>{links}</ul>
{PAGE_FOOT}"""


@app.post("/upload-tennents", response_class=HTMLResponse)
def upload_tennents(
    file: UploadFile = File(...),
    principal: DrinksPrincipal = Depends(require_drinks_role("editor")),
):
    original_name = file.filename or "uploaded.xlsx"
    if not original_name.lower().endswith(".xlsx"):
        return _error_page(f"File must be .xlsx (got {original_name!r})")

    suffix = Path(original_name).suffix or ".xlsx"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(_read_upload_capped(file))
            tmp_path = tmp.name

        master = load_tennents_master()
        if not master.skus:
            return _error_page("No Tennents master loaded yet — upload FB_Taverns_Tennents_Master.xlsx first.")
        try:
            report = parse_tennents_monthly(tmp_path)
        except ValueError as e:
            return _error_page(escape(str(e)))
        summary = reconcile_tennents(original_name, master, report)
        extra = {
            "barrels_total": round(summary.barrels_total, 2),
            "tlager_barrels": round(summary.tlager_barrels, 2),
        }
        if report.period:
            extra["period_month"] = report.period
        file_rec_id = upsert_file_record(
            tmp_path,
            supplier="Tennents",
            line_count=summary.line_count,
            file_name_override=original_name,
            extra_fields=extra,
        )
        n_findings = write_tennents_findings(summary, file_rec_id)
        tennents_hash = hub_notify.file_sha256(tmp_path)
    except Exception:
        logger.exception("request failed")
        return _error_page("Something went wrong processing this request — the details have been logged. Try again, and if it recurs contact the administrator.")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    hub_notice = hub_notify.send_to_hub(hub_notify.tennents_payload(original_name, tennents_hash, report, master))
    summary_html = render_tennents_summary_html(
        summary,
        accept_url=ext_url("/tennents/accept-sku"),
        can_accept=role_at_least(principal.role, "admin"),
        source_file=original_name,
        master=master,
        actor_name=_signoff_name(principal),
    )
    return f"""{render_head(principal.email, principal.role)}
<p class="sub" style="margin-top:0"><a href="{ext_url('/tennents')}">← Back to Tennents</a></p>
<h1>Tennents reconciliation complete</h1>
<p class="sub">{escape(original_name)} &middot; <code>{file_rec_id}</code> in Airtable &middot; {n_findings} new findings rows (a re-upload refreshes or supersedes the earlier rows)</p>
{_tennents_master_banner_html()}
{hub_notify.notice_html(hub_notice)}
<p>
  <a class="button" href="{AIRTABLE_BASE_URL}" target="_blank">Open Airtable</a>
  <a class="button" href="{ext_url('/tennents')}" style="background:#666">Upload another</a>
</p>
{summary_html}
{PAGE_FOOT}"""


# ---------------------------------------------------------------------------
# Price history — undo and roll back (both masters; price_history.py)
# ---------------------------------------------------------------------------

_HISTORY_FLASH = {
    "undone": "Done: the price is back to what it was. The undo shows in this list as a new change within a minute.",
    "rolled": "Done: {n} price{s} put back. Each shows in this list as a new change within a minute.",
    "rolling": "Putting back {n} prices in the background. Reload this page in a minute or two to see them.",
    "sheet": "Signed off: {n} price change{s} from the price sheet made. Each is listed below and can be undone.",
    "sheeting": "Signed off: making {n} price changes from the price sheet in the background. Reload this page in a minute or two to see them.",
}

# Roll-backs larger than this run in a background thread: each LWC write is a
# second or two, and a long POST times out in the browser while it lands.
_ROLLBACK_INLINE_MAX = 8


def _history_flash(params) -> str:
    key = (params.get("done") or "").strip()
    msg = _HISTORY_FLASH.get(key, "")
    try:
        n = int(params.get("n") or 0)
    except ValueError:
        n = 0
    return msg.format(n=n, s="" if n == 1 else "s") if msg else ""


def _history_back(base: str, form, **extra) -> str:
    qs = [(k, (form.get(k) or "").strip()) for k in ("site", "q", "days")]
    qs = [(k, v) for k, v in qs if v] + [(k, str(v)) for k, v in extra.items()]
    return ext_url(base) + ("?" + urlencode(qs) if qs else "")


def _parse_to(raw: str) -> float | None:
    raw = (raw or "").strip()
    return None if raw == "" else round(float(raw), 2)


def _lwc_sites(snap) -> list[tuple[str, str]]:
    priced = {r.site_id for r in snap.rules}
    return [(sid, f"{sid} — {(snap.sites.get(sid) or {}).get('name', '')}")
            for sid in sorted(snap.sites) if sid in priced]


def _apply_lwc_cell(site_id: str, product_code: str, tp: float | None, actor: str,
                    note: str = "history") -> str:
    """Put ONE LWC cell to ``tp`` (None = remove) from a fresh read of the
    cached snapshot; returns "" on success or the reason it wasn't done."""
    snap = load_master_snapshot()
    try:
        change = _lwc_cell_change(snap, site_id, product_code, tp, date.today(), note=note)
    except ValueError as exc:
        return str(exc)
    if change is None:
        return ""
    errors, _w = validate_master_change(change, snap)
    if errors:
        return "; ".join(errors)
    try:
        apply_master_change(change, actor)
    except ValueError as exc:
        return f"refused at apply time: {exc}"
    try:
        publish_patched_snapshot(patch_snapshot_for_change(snap, change, actor))
    except Exception:
        logger.exception("snapshot patch failed — the grid catches up on refresh")
    refresh_master_cache_async()
    return ""


def _apply_tennents_cell(kind: str, site_id: str, product_code: str, tp: float | None,
                         actor: str) -> str:
    """Put ONE Tennent's figure back through the grid's planners and writers;
    returns "" on success or the reason it wasn't done."""
    master = load_tennents_master()
    try:
        if kind == price_history.TN_OFF:
            change = plan_bar_plan_change(master, site_id, product_code, "0" if tp is None else f"{tp:.2f}")
            set_tennents_site_price(master, change, actor, "Put back from the price history.")
        elif kind in (price_history.TN_TOTAL, price_history.TN_WSP):
            if tp is None:
                return "a product figure can't be set back to blank"
            total, wsp = (f"{tp:.2f}", "") if kind == price_history.TN_TOTAL else ("", f"{tp:.2f}")
            change = plan_sku_rate_change(master, product_code, total, wsp)
            set_tennents_sku_rate(master, change, actor, "Put back from the price history.")
        else:
            return f"unknown figure {kind!r}"
    except ValueError as exc:
        return str(exc)
    return ""


def _run_rollback(master_name: str, items, actor: str) -> tuple[int, list[str]]:
    done, failed = 0, []
    for it in items:
        if master_name == "lwc":
            err = _apply_lwc_cell(it.site_id, it.product_code, it.target, actor)
        else:
            err = _apply_tennents_cell(it.kind, it.site_id, it.product_code, it.target, actor)
        if err:
            failed.append(f"{it.site_name or it.site_id or 'all pubs'} {it.product_code}: {err}")
        else:
            done += 1
    logger.info("price history roll-back (%s) by %s: %d put back, %d refused%s", master_name, actor,
                done, len(failed), (" — " + " | ".join(failed)) if failed else "")
    return done, failed


def _history_events(master_name: str):
    if master_name == "lwc":
        snap = load_master_snapshot()
        return snap, price_history.lwc_events(snap), _lwc_sites(snap)
    master = load_tennents_master()
    sites = [(s.account, s.site_name or s.account)
             for s in tennents_grid.grid_sites(master, include_managed=True)]
    return master, price_history.tennents_events(master), sites


async def _history_page(request: Request, principal: DrinksPrincipal, master_name: str,
                        error: str = "", status_code: int = 200):
    params = dict(request.query_params)
    try:
        _m, events, sites = await run_in_threadpool(_history_events, master_name)
        body = price_history.render_history_page(
            master=master_name, events=events, sites=sites, params=params,
            is_admin=principal.is_admin, flash=_history_flash(params), error=error,
        )
    except Exception:
        logger.exception("price history page failed")
        return _error_page(_GENERIC_ERR)
    return HTMLResponse(f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}",
                        status_code=status_code)


async def _history_undo(request: Request, principal: DrinksPrincipal, master_name: str):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    base = "/master/history" if master_name == "lwc" else "/tennents/history"
    kind = (form.get("kind") or "").strip()
    site_id = (form.get("site_id") or "").strip()
    code = (form.get("product_code") or "").strip()
    try:
        target = _parse_to(form.get("to") or "")
        expect = _parse_to(form.get("expect") or "")
    except ValueError:
        return _error_page("That undo link is malformed — reload the history page and try again.")
    try:
        _m, events, _sites = await run_in_threadpool(_history_events, master_name)
    except Exception:
        logger.exception("price history undo: load failed")
        return _error_page(_GENERIC_ERR)
    cell = (kind, site_id, code)
    latest = next((e for e in events if e.cell == cell and e.latest), None)
    if (latest is None or not latest.undoable
            or not price_history._same(latest.after, expect)
            or not price_history._same(latest.before, target)):
        return await _history_page(
            request, principal, master_name, status_code=409,
            error="Not undone: that price has changed since the page was loaded. The list below is up to date.")
    if master_name == "lwc":
        err = await run_in_threadpool(_apply_lwc_cell, site_id, code, target, principal.email)
    else:
        err = await run_in_threadpool(_apply_tennents_cell, kind, site_id, code, target, principal.email)
    if err:
        return await _history_page(request, principal, master_name, status_code=400,
                                   error=f"Not undone: {err}")
    logger.info("price history undo (%s) by %s: %s %s %s -> %s", master_name, principal.email,
                kind, site_id, code, target)
    return RedirectResponse(_history_back(base, form, done="undone"), status_code=303)


def _rollback_inputs(form):
    since_raw = (form.get("since") or "").strip()
    try:
        since = date.fromisoformat(since_raw)
    except ValueError:
        return None, ""
    return since, (form.get("site") or "").strip()


async def _history_rollback_preview(request: Request, principal: DrinksPrincipal, master_name: str):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    since, site = _rollback_inputs(form)
    if since is None:
        return _error_page("Choose the date to roll back to.")
    try:
        _m, events, sites = await run_in_threadpool(_history_events, master_name)
    except Exception:
        logger.exception("price history roll-back preview failed")
        return _error_page(_GENERIC_ERR)
    items = price_history.plan_rollback(events, since, site)
    label = dict(sites).get(site, site)
    body = price_history.render_rollback_page(master=master_name, items=items, since=since,
                                              site=site, site_label=label)
    return HTMLResponse(f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}")


async def _history_rollback_apply(request: Request, principal: DrinksPrincipal, master_name: str):
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    base = "/master/history" if master_name == "lwc" else "/tennents/history"
    since, site = _rollback_inputs(form)
    if since is None:
        return _error_page("Choose the date to roll back to.")
    try:
        _m, events, _sites = await run_in_threadpool(_history_events, master_name)
    except Exception:
        logger.exception("price history roll-back failed")
        return _error_page(_GENERIC_ERR)
    items = [i for i in price_history.plan_rollback(events, since, site) if not i.blocked]
    back = {"site": site} if site else {}
    if len(items) > _ROLLBACK_INLINE_MAX:
        threading.Thread(target=_run_rollback, args=(master_name, items, principal.email),
                         daemon=True, name=f"rollback-{master_name}").start()
        qs = urlencode({**back, "done": "rolling", "n": len(items)})
        return RedirectResponse(ext_url(base) + "?" + qs, status_code=303)
    done, failed = await run_in_threadpool(_run_rollback, master_name, items, principal.email)
    if failed:
        return await _history_page(
            request, principal, master_name, status_code=400,
            error=f"{done} put back; not done: " + "; ".join(failed))
    qs = urlencode({**back, "done": "rolled", "n": done})
    return RedirectResponse(ext_url(base) + "?" + qs, status_code=303)


@app.get("/master/history", response_class=HTMLResponse)
async def master_history(request: Request,
                         principal: DrinksPrincipal = Depends(require_drinks_role("viewer"))):
    return await _history_page(request, principal, "lwc")


@app.post("/master/history/undo")
async def master_history_undo(request: Request,
                              principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    return await _history_undo(request, principal, "lwc")


@app.post("/master/history/rollback", response_class=HTMLResponse)
async def master_history_rollback(request: Request,
                                  principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    return await _history_rollback_preview(request, principal, "lwc")


@app.post("/master/history/rollback/apply")
async def master_history_rollback_apply(request: Request,
                                        principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    return await _history_rollback_apply(request, principal, "lwc")


@app.get("/tennents/history", response_class=HTMLResponse)
async def tennents_history(request: Request,
                           principal: DrinksPrincipal = Depends(require_drinks_role("viewer"))):
    return await _history_page(request, principal, "tennents")


@app.post("/tennents/history/undo")
async def tennents_history_undo(request: Request,
                                principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    return await _history_undo(request, principal, "tennents")


@app.post("/tennents/history/rollback", response_class=HTMLResponse)
async def tennents_history_rollback(request: Request,
                                    principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    return await _history_rollback_preview(request, principal, "tennents")


@app.post("/tennents/history/rollback/apply")
async def tennents_history_rollback_apply(request: Request,
                                          principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    return await _history_rollback_apply(request, principal, "tennents")


# ---------------------------------------------------------------------------
# Price sheet for one pub — upload, check, sign off (price_sheet.py)
# ---------------------------------------------------------------------------

def _sheet_page(principal: DrinksPrincipal, body: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(f"{render_head(principal.email, principal.role)}{body}{PAGE_FOOT}",
                        status_code=status_code)


def _sheet_plan(snap, site_id: str, lines, text: str = "", compare_site: str = ""):
    """The plan for ``site_id`` from a fresh read of the cached snapshot, plus
    the pub the sheet points at for comparison (when it names one by number)."""
    winners = {code: w for (sid, code), w in master_pages._pivot_winners(snap, date.today()).items()
               if sid == site_id}
    if not compare_site and text:
        refs = price_sheet.referenced_sites(text, snap.sites, exclude=site_id)
        compare_site = refs[0] if refs else ""
    compare = {}
    if compare_site:
        compare = {code: w.tenant_price
                   for (sid, code), w in master_pages._pivot_winners(snap, date.today()).items()
                   if sid == compare_site}
    descs = master_pages._product_descs(snap)
    products = {code: descs.get(code, "") for code in snap.product_ids}
    plan = price_sheet.plan_sheet(site_id=site_id, site=snap.sites.get(site_id) or {}, lines=lines,
                                  winners=winners, products=products, compare=compare)
    return plan, compare_site


@app.get("/master/sheet", response_class=HTMLResponse)
async def master_sheet(principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    try:
        snap = await run_in_threadpool(load_master_snapshot)
    except Exception:
        logger.exception("price sheet page failed")
        return _error_page(_GENERIC_ERR)
    return _sheet_page(principal, price_sheet.render_upload_page(snap.sites))


@app.post("/master/sheet/preview", response_class=HTMLResponse)
async def master_sheet_preview(request: Request,
                               principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    """Read the sheet (or the lines carried from the previous preview when the
    pub is changed) and show the plan. Writes nothing."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    try:
        snap = await run_in_threadpool(load_master_snapshot)
    except Exception:
        logger.exception("price sheet preview: load failed")
        return _error_page(_GENERIC_ERR)
    site_id = (form.get("site_id") or "").strip()
    upload = form.get("file")
    text, problems, how = "", [], ""
    if upload is not None and getattr(upload, "filename", ""):
        filename = upload.filename
        try:
            data = _read_upload_capped(upload)
            read = await run_in_threadpool(price_sheet.read_sheet, filename, data, set(snap.product_ids))
        except (_UploadTooLarge, ValueError) as exc:
            return _sheet_page(principal, price_sheet.render_upload_page(snap.sites, error=f"Not read: {exc}."),
                               status_code=400)
        except Exception:
            logger.exception("price sheet read failed")
            return _sheet_page(principal, price_sheet.render_upload_page(
                snap.sites, error="Not read: something went wrong reading that file."), status_code=400)
        lines, text, problems = read.lines, read.text, read.problems
        if not site_id:
            site_id, how = price_sheet.guess_site(text, snap.sites)
        elif site_id in snap.sites:
            how = "you chose it"
    else:
        filename = (form.get("filename") or "").strip() or "price sheet"
        lines = price_sheet.decode_lines(form.get("lines") or "")
        how = "you chose it" if site_id else ""
    if site_id and site_id not in snap.sites:
        site_id = ""
    plan, compare_site = (None, "")
    if site_id and lines:
        plan, compare_site = _sheet_plan(snap, site_id, lines, text)
    logger.info("price sheet preview by %s: %s, %d lines, pub %s", principal.email, filename, len(lines),
                site_id or "?")
    return _sheet_page(principal, price_sheet.render_preview_page(
        plan=plan, lines=lines, sites=snap.sites, filename=filename, how=how,
        compare_site=compare_site, problems=problems))


def _run_sheet(site_id: str, rows, actor: str, filename: str) -> tuple[int, list[str]]:
    done, failed = 0, []
    for r in rows:
        err = _apply_lwc_cell(site_id, r.code, r.new, actor, note=f"price sheet {filename}"[:60])
        if err:
            failed.append(f"{r.code}: {err}")
        else:
            done += 1
    logger.info("price sheet %s for %s signed off by %s: %d made, %d refused%s", filename, site_id, actor,
                done, len(failed), (" — " + " | ".join(failed)) if failed else "")
    return done, failed


@app.post("/master/sheet/apply")
async def master_sheet_apply(request: Request,
                             principal: DrinksPrincipal = Depends(require_drinks_role("admin"))):
    """Sign-off: re-plan from the master as it stands now (so a change made
    since the preview is not overwritten blindly) and make the changes through
    the grid's own cell path."""
    if _is_cross_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    form = await request.form()
    site_id = (form.get("site_id") or "").strip()
    filename = (form.get("filename") or "").strip() or "price sheet"
    lines = price_sheet.decode_lines(form.get("lines") or "")
    try:
        snap = await run_in_threadpool(load_master_snapshot)
    except Exception:
        logger.exception("price sheet apply: load failed")
        return _error_page(_GENERIC_ERR)
    if site_id not in snap.sites or not lines:
        return _error_page("That sign-off is missing its pub or its prices — upload the sheet again.")
    plan, _c = _sheet_plan(snap, site_id, lines)
    if plan.blocked:
        return _error_page(plan.blocked)
    rows = plan.to_write
    back = ext_url("/master/history") + "?"
    if len(rows) > _ROLLBACK_INLINE_MAX:
        threading.Thread(target=_run_sheet, args=(site_id, rows, principal.email, filename),
                         daemon=True, name="price-sheet").start()
        return RedirectResponse(back + urlencode({"site": site_id, "done": "sheeting", "n": len(rows)}),
                                status_code=303)
    done, failed = await run_in_threadpool(_run_sheet, site_id, rows, principal.email, filename)
    if failed:
        return await _history_page(request, principal, "lwc", status_code=400,
                                   error=f"{done} made; not done: " + "; ".join(failed))
    return RedirectResponse(back + urlencode({"site": site_id, "done": "sheet", "n": done}), status_code=303)


def _error_page(message: str) -> HTMLResponse:
    return HTMLResponse(
        f"""{render_head("", "")}
<h1>Error</h1>
<div class="result err">{message}</div>
<p><a href="{ext_url('/')}">Back</a></p>
{PAGE_FOOT}""",
        status_code=400,
    )
