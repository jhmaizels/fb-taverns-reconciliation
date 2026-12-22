# CLAUDE.md — fb-taverns-reconciliation

> Onboarding doc for a fresh Claude Code session. The original build session is
> lost; this file is the source of truth for how the system works. Function,
> table, and field names below are real — match them exactly.

## 1. Project overview

This is a **pricing reconciliation** system for **FB Taverns**, a pub/tavern
estate. Suppliers invoice tenants for draught products (kegs/barrels); the
estate maintains agreed **tenant prices**, **FB list prices**, and **retro
rebates** per (site, product). This tool checks that what suppliers actually
charged matches what was agreed, and flags every discrepancy as a typed
**Mismatch** for an operator to chase.

It reconciles three supplier/data flows:

- **LWC weekly sales** (England estate) — line-level delivery invoices vs the
  effective-dated pricing master. The primary flow.
- **LWC monthly retro** — per-keg retrospective rebate rates vs agreed retros.
- **Tennents Direct** (Scotland estate) — its own master + monthly draught
  pricing, joined by account + SKU.

Plus operator-facing **master-update** flows that mutate the pricing master,
and an LLM-assisted **tenant-support** override flow.

The point: catch wrong tenant prices, wrong FB/list prices, missing/unknown
items, managed-site margin leakage, retro under/overpayments, and LWC/Tennents
arithmetic errors — across a weekly/monthly operating cadence.

> Note: this repo is **separate** from `lp-bot` / `prediction_bot`. None of the
> lp-bot safety rules, Flask references, or EC2/Render-prod conventions from
> those projects apply here.

## 2. Stack & where it runs

- **Python 3.12** (Render pins `PYTHON_VERSION=3.12.7`).
- **Web framework: FastAPI + uvicorn** (NOT Flask). ASGI app object is
  `app` in `webapp.py`; started with `uvicorn webapp:app`.
- **Persistence: Airtable** (base `appyDA69D2YhdpsA4`) is the **system of
  record** — there is no SQL DB. Raw Airtable REST via `requests`.
- **Excel** I/O via pandas + openpyxl.
- **Anthropic SDK** (`anthropic`) for the NL tenant-support parser only.
- **Deploy: Render** web service named **`fb-taverns-reconcile`** (Blueprint in
  `render.yaml`, region frankfurt, plan starter). Deploys from the GitHub repo
  main branch.

Two run modes: (1) **local CLI** via `reconcile.py` (build-master / reconcile),
documented in `README.md`; (2) **cloud** via the Render web service.

## 3. Architecture & data flow

Thin layering. `webapp.py` is orchestration/UI only; all parsing, business
logic, and Airtable I/O live in imported modules.

Standard upload pipeline (every web upload route):

```
.xlsx upload → tempfile (Render has no persistent disk)
  → load master from Airtable
  → parse the xlsx
  → reconcile (in-memory)
  → write findings to Airtable
  → os.unlink tempfile (finally)
  → render HTML summary
```

Module map:

- `reconcile.py` — core LWC reconcile engine + the local CLI (`build-master`,
  `reconcile`).
- `airtable_io.py` — **the only** module that talks to Airtable. All reads and
  writes.
- `airtable_schema.json` — table-id map (generated, committed, never hand-edit).
- `webapp.py` — FastAPI app, routes, HTML.
- `retro.py` — LWC monthly retro flow.
- `tennents.py` — Tennents Direct reconciliation engine + HTML renderer
  (library, **no CLI**).
- `tennents_master.py` — parser + rate-resolution for the Tennents master
  workbook (`FB_Taverns_Tennents_Master.xlsx`), the primary Tennents price file.
- `support_parser.py` — NL → structured support rule via Claude tool-use.
- `price_history.py` — price history, undo and roll-back for both masters.
- `price_sheet.py` — read a pub's price sheet (PDF/Word/Excel/CSV) and plan
  the changes that make its LWC prices the sheet's (preview + sign-off).
- `summary.py` — builder/renderer for the main LWC weekly summary.
- `master_export.py` — read-only Airtable → wide-form FB cost Excel export.
- `setup_airtable.py` / `migrate_csv_to_airtable.py` — one-off bootstrap scripts.
- `setup_tennents_tables.py` / `load_tennents_master.py` — one-off bootstrap:
  create the Tennents master tables (four, incl. `TennentsSitePrices`; + Files
  volume fields), then load the workbook from the CLI.
- `tennents_price_export.py` — read-only builder for the team-facing per-site
  Tennents price file (master workbook / single site / zip), master-driven.
- `tennents_pricer.py` — fills Tennents' OWN "FB TAVERNS - PRICER" layout (the
  file their Pricing team loads; David Simpson, 9 Oct 2026) for a pub from the
  master: pub name J2, date L2, tenant off-invoice in column J of "BDM Copy".
  Tennents' WSP and total discount are left as sent; a total that differs from
  SKU_Master, an off-invoice above it, and a product the pub sells with no row
  on the pricer are listed on `/tennents/pricer` before the download
  (`/tennents/pricer/download`, one pub or `?format=zip`). The template lives
  unlocked in `pricer_template/`; the download is locked again with the
  password Tennents use (`TENNENTS_PRICER_PASSWORD` overrides, empty = unlocked).
  When Tennents send a new pricer (new WSP, new rows), replace the template file.
  The download stores each formula's RESULT beside the formula
  (`_with_cached_values`): openpyxl saves formulas with an empty result, so a
  pricer opened in Protected View, Outlook or on a phone showed net price per
  brl/keg/pint and retro blank (Nick Madigan, Corner House, 13 Nov 2026). Only
  plain cell arithmetic is worked out; a new template formula with a function
  in it is left for Excel to calculate.
- `site_prices.py` — the hub's bar plan feed (`GET /api/site-prices`, one
  pub's prices and margins, read-only) and the write-back of prices Jason
  approved on a hub bar plan (`POST /api/bar-plan-prices`, same bearer token
  `DEAL_PRODUCTS_TOKEN`). The hub sends the tenant's price per keg; LWC takes it
  as the cell price through `_apply_lwc_cell`, Tennent's turns it into the pub's
  off-invoice (WSP − keg price ÷ barrels per keg) through
  `plan_bar_plan_change` + `set_tennents_site_price`. Each line succeeds or is
  refused with its reason; nothing is retried. The approval itself is the hub's.
  `GET /api/tennents-pricer?account=` (same token, read-only, 18 Nov 2026)
  hands the hub one pub's pricer (`tennents_pricer.pricer_for_hub`: the locked
  file as base64, the off-invoice per code with the master's code beside the
  pricer's, and the products the file cannot carry) so that an approved
  Scottish bar plan is emailed to David Simpson with his pricer attached. The
  hub checks each approved line is on the file before it sends.
- `hub_notify.py` — at the end of `POST /upload` (LWC weekly) and
  `POST /upload-tennents` (monthly), POSTs the ids that took a delivery
  (qty/kegs > 0), the period, the file's sha256 and the price file's pubs to
  the hub's `POST /api/drinks/no-orders` (bearer `DEAL_PRODUCTS_TOKEN`, the
  token the hub already uses here; `HUB_ORIGIN` overrides
  https://portal.fbtaverns.com). The HUB decides which pubs should have
  ordered and emails the area managers, Jason and Lewis (James, 17 Nov 2026);
  it sends once per file hash, so a re-upload never re-sends. Best effort: the
  results page shows the hub's one-line answer and a failure never touches the
  findings.
- `seed_tennents_site_prices.py` — one-off: seed the per-site off-invoice
  `Site_Prices` layer into the master workbook from the team's price files.

**Join key is `site_id`** throughout LWC (the LWC `SITE ID` column), NOT account
number. `ACCOUNT_BRIDGE` exists but is empty/diagnostic and is NOT applied in
reconcile. Tennents joins by `(account, sku_code)` instead.

## 4. The Airtable data model

Tables (ids from `airtable_schema.json`):

| Table | id | Key fields |
|---|---|---|
| Sites | `tblVBCkWzNj1R0Zdz` | site_id, name, status, country, notes |
| Products | `tblwpqsGjeOi6Tl1y` | product_code, description, supplier, retro_eligible, retro_per_keg |
| Files | `tblQ5oUQfQgAI2k8s` | file_name, supplier, received_at, line_count, parse_status, raw_hash, stored_path, period_month, barrels_total, tlager_barrels |
| PricingRules | `tblBonamwCgnfmX5G` | rule_key, site, product, tenant_price, fb_price, retro_pct, valid_from, valid_to, status, reason, source |
| Mismatches | `tbl6zLeJSip11hXYa` | mismatch_key, type, severity, file, site, product, rule, invoice_no, invoice_date, qty, delta_per_unit, delta_total, expected/actual_tenant_price, expected/actual_fb_price, status, notes |
| TennentsSkuMaster | (airtable_schema.json) | sku_code, alt_code, brand, product, container, brl_per_unit, abv, wsp_per_brl, contract_base_per_brl, on_contract, supplier_type, hold_per_brl, correct_total_per_brl, source, notes, version, source_file |
| TennentsSiteMaster | (airtable_schema.json) | account, site_name, operating_model, discount_construct, notes, version, source_file |
| TennentsSiteSkuExceptions | (airtable_schema.json) | exception_key, site_name, account, sku_code (raw, may be compound "400751/400557"), product, loaded_total_per_brl, correct_total_per_brl, direction, impact_gbp, status, resolved, version, source_file |
| TennentsSitePrices | (airtable_schema.json) | price_key (`account\|sku_code`), account, site_name, sku_code (canonical), product, off_invoice_per_brl, notes, version, source_file — per-site tenant OFF-INVOICE £/brl (FB-internal split; drives the team price file). Optional/guarded until its migration runs. |
| TennentsAgreements | `tblxTZEY5H7WNfien` | **RETIRED 2026-07** (historical record only — the master workbook superseded the per-account Commercial Data agreements; nothing reads or writes this table) |

Key facts:

- **Link fields are arrays of record ids.** `PricingRules.site` / `.product`;
  `Mismatches.file` / `.site` / `.product` / `.rule`. Reads take `[0]`.
- **ALL findings (LWC, Tennents, retro) write to the single `Mismatches`
  table**, differentiated by the `type` singleSelect. There is no separate
  retro or Tennents findings table. Types: LWC (`wrong_tenant_price`,
  `wrong_fb_price`, `site_should_be_managed`, `unknown_site`,
  `line_without_site`, `product_not_on_master`, `tenant_price_missing`,
  `lwc_arithmetic_error`, `fb_account_not_at_cost`);
  Tennents (`tennents_wrong_discount`, `_exception_pending`,
  `_exception_resolved`, `_retro_arithmetic`, `_line_arithmetic`,
  `_managed_retro_split`, `_no_agreed_rate`, `_not_on_master`,
  `_new_customer`, `_wrong_split`, `_split_not_on_file`); retro (`retro_under_paid`, `_over_paid`,
  `_paid_not_on_master`). The pre-2026-07 Tennents types
  (`tennents_wrong_invoice`, `_wrong_fb_price`) are no longer produced but
  survive on historical rows.
- **PricingRules.rule_key** = `site|product|YYYY-MM-DD` (or `...|open` when no
  valid_from). This is the upsert/dedupe key.
- **Files dedupe by `raw_hash`** (sha256). Re-uploading the same file returns
  the existing record id (idempotent).
- `Mismatches.mismatch_key` uniqueness: LWC `fileid|NNNN|site|product|invoice|type`
  where **NNNN is the line's row in the source sheet** (`InvoiceLine.row_no`,
  set by `parse_lwc_sales`; hand-built lines fall back to the occurrence
  within the `(site, product, invoice, type)` group) — stable across re-runs
  of the same file. Before 2026-09-14 it was the finding's running index,
  which shifted whenever a master correction removed an earlier finding.
  Tennents `fileid|tennents|prefix|bits`; retro `fileid|retro|prefix|code`.
- **Every findings write is a per-file sync** (`_sync_file_findings`, shared
  by the three writers; scoped to the file's `fileid|` keys): a reproduced key
  keeps its row (operator `status`/`notes` untouched, figures refreshed, a
  `superseded` row reopened); an un-reproduced row is paired in line order
  with a new finding of the same identity (key minus NNNN) and re-keyed when
  there is one, else — if `open` — set `status=superseded` with a dated note
  (never deleted; acknowledged/resolved rows are left alone). An empty run
  supersedes everything still open for the file, so re-uploading a corrected
  file shows it reconciling clean. `status` options: open / acknowledged /
  resolved / superseded.
- All writes go through `_batch` (chunks of `BATCH_SIZE=10`, `typecast:True`,
  0.25s sleep between chunks). `typecast:True` auto-creates new singleSelect
  options on the fly.
- The schema `base_id` in JSON is informational; `AIRTABLE_BASE_ID` env is what
  `DATA_URL` actually uses.

## 5. The reconciliation flows

### 5a. LWC weekly sales — `POST /upload`
- Inputs: LWC weekly sales `.xlsx` (line-level). `parse_lwc_sales` →
  `InvoiceLine` list. Line sheet picked by `_find_line_sheet` (prefers
  `FB_Taverns_Del_Date` / `Del_Date`, else first sheet with `Date` and not
  `Pivot`). Older `Diff. From Master` format is **unsupported** (hard exit).
- Master: `load_rules_from_airtable()` + `load_sites_from_airtable()`.
- Match: `_index_rules` builds `{(site_id, product_code): [rules in
  precedence order]}`; `reconcile_lines` checks each line against the rule in
  force on the RUN date (`as_of`, default today) — NOT the invoice date — so a
  master correction is verified by re-uploading the same file (see §6).
- Output: `write_mismatches` → Mismatches (a per-file sync, called even when
  the run is clean so a corrected file's earlier open rows are superseded —
  §4); `summary.build_summary` + `render_summary_html`. Local CLI writes
  `outputs/<stem>__mismatches.csv`.

### 5b. LWC monthly retro — `POST /upload-retro`
- Inputs: monthly "Rate Per Keg" `.xlsx` → `retro.parse_lwc_retro` →
  `RetroLine`. Master: `load_agreed_retros()` (Products.retro_per_keg).
- Match: `build_retro_summary` groups by product_code, compares each line's
  `rate_per_keg` vs `agreed_retro`. Threshold `RETRO_THRESHOLD=0.005` (½p/keg,
  tighter than LWC weekly).
- Output: `write_retro_findings` → Mismatches (under/over/paid-not-on-master
  only; multi-rate and agreed-not-delivered are diagnostic, NOT persisted).

### 5c. Tennents Direct monthly — `POST /upload-tennents`
- Master: the **`FB_Taverns_Tennents_Master.xlsx` workbook is the primary
  Tennents price file** (operator direction 2026-07-14). `load_tennents_master()`
  → `TennentsMaster` (SKU rates + sites + exceptions from the master tables,
  plus the optional per-site off-invoice `Site_Prices` layer). The workbook's
  own README sheet §4 is the reconciliation spec.
- Inputs: monthly Draught Pricing Report ("Data" sheet) →
  `tennents.parse_monthly` → `MonthlyReport` (Kegs>0 lines checkable;
  Kegs≤0 kept for volume only; raises on zero lines). Report discounts are
  NEGATIVE — normalised to positive file-wide.
- Match: `tennents.reconcile` checks **per line** (no mean-averaging):
  expected total discount from SKU_Master unless a Site_SKU_Exceptions row
  overrides (see §6), ±£0.50/brl; retro-due exactness; line arithmetic;
  managed/bespoke constructs. Join is account + raw SKU code (alt codes
  resolve via the SKU index).
- **Split check (2026-10):** once a line's TOTAL is right, the tenant's
  off-invoice (Off + AOD £/brl) is compared with our `TennentsSitePrices`
  figure for that (site, SKU), ±£0.50/brl (`tennents_master.expected_off_invoice`):
  bespoke flat-retro sites expect total − flat; managed sites are skipped (their
  own check). A difference is `tennents_wrong_split` (section 6b; positive Δ =
  tenant got more off, FB retro short, £ = Δ × barrels); off-invoice given where
  the file has NO row is `tennents_split_not_on_file` (low). A wrong total is
  never also flagged as a split. Before this only the total was checked, so a
  tenant could be given FB's retro on the invoice and nothing would show.
- Output: `write_tennents_findings` → Mismatches; Files row gets
  `period_month`/`barrels_total`/`tlager_barrels` for the /tennents
  barrelage-vs-2,700 panel and the annual-retro claim-window alarm.

### 5d. Tenant-support override — `POST /add-support` (WRITE-TO-MASTER)
- Inputs: operator free text. `support_parser.parse_support_request` calls
  Claude (model `claude-opus-4-7`, forced tool `create_support_rule`, requires
  `ANTHROPIC_API_KEY`) → `{site_id, product_code, new_tenant_price, valid_from,
  valid_to, reason}`. `validate_support_fields` checks against master.
- Builds one `Rule(status='supported', tenant_price=new)`; `fb_price` from
  the site's OWN standing rule on the start date (else any open rule of the
  product), `retro_pct` = `Products.retro_per_keg` / that list (the
  product-level retro model; it was a hard-coded 0 before 2026-09-03) and
  `product_desc` copied, so wrong_fb_price and the margin display are right
  inside the support window. Persisted with `close_keys_at_date=None` so the
  standard rule resumes after `valid_to`; the patched snapshot is published
  so the grid shows the support at once.
- The support outranks the standing rule for its whole window (§6
  precedence), including any later-dated tenanted successor a cost change
  creates; those cost changes update the support's fb/retro in place.

### 5e. Master updates (WRITE-TO-MASTER)
- **`POST /upload-master`** (LWC): `parse_fb_cost_file` → rules stamped
  `valid_from=vf`; `upsert_pricing_rules(rules, close_keys_at_date=vf)` (closes
  prior open rules for reappearing keys) + `upsert_products_with_retros`.
- **`POST /upload-tennents-master`**: `tennents_master.parse_master_workbook`
  → `replace_tennents_master` **WIPES the Tennents master tables** (four:
  SkuMaster / SiteMaster / SiteSkuExceptions, plus the per-site off-invoice
  `TennentsSitePrices` — only when the schema has it AND the uploaded workbook
  carried a `Site_Prices` sheet; a workbook without that sheet PRESERVES the
  stored off-invoice layer) then recreates them from the workbook. The workbook
  is the editing surface (its README §5): edit → bump version → re-upload.
  Exceptions can also be retired by ticking `resolved` in Airtable (no re-upload
  needed).
- **`GET /tennents/export-prices`** (+ `/tennents/prices` index): read-only —
  generates the team-facing per-site price file live from the master (master
  workbook = a tab per site; `?site=` = one site; `?format=zip` = all as a zip).
  Rates/WSP from `SKU_Master`; per-site off-invoice from `TennentsSitePrices`
  (`tennents_price_export.py`). Managed sites = all off-invoice; bespoke split
  is not modelled (total only). NOT a master write.
  **`?copy=tenant`** (one pub, or `&format=zip` for all tenanted pubs) is the
  TENANT copy, safe to send to a tenant or a prospective one (Nick Madigan,
  Nov 2026): "Your prices" (deal products: WSP, the tenant's off-invoice, net
  £/keg and £/pint) then "Other products available" (every other product with a
  WSP, at list price, discount "By agreement"). Plain values, no formulas, no
  total discount, retro, FB cost, substitution band, notes or account number —
  `test_tennents_price_export.py` checks each. Never add one of those to it.
- **`POST /tennents/accept-sku`** (admin, JSON): the Tennents findings page's
  Add-to-master buttons (LWC parity). `airtable_io.accept_tennents_sku` modes:
  `link` — a new report code for an EXISTING SKU (the usual "unknown product":
  Tennents re-code containers) → appended to that SKU's `alt_code`; `new` —
  create a SKU_Master row whose agreed rate = the discount charged (must be
  > 0; no WSP invented); `set_rate` — fill a RATE-TBC SKU. Estate-wide (SKU_Master
  is per-SKU; one code per action — compound `/` codes are refused; leading-zero
  drift `090425`/`90425` is treated as one code; buttons are gated on an
  unambiguous charged figure; `set_rate` never overwrites an agreed rate).
  Rows are stamped `source='findings:<actor> <file>'` and
  **`replace_tennents_master` PRESERVES them across a workbook re-upload**
  (re-creates rows absent from the workbook; unions alt codes; keeps a findings
  rate when the workbook row has none) — the deliberate exception to wipe-and-
  replace. The page also drafts an **email to Tennents** client-side (short
  discounts to correct + credit, pending corrections, rates to confirm); accepted
  SKUs drop out of it live.
- **`GET /tennents/bar-plan`** → `POST /tennents/bar-plan/preview` →
  `POST /tennents/bar-plan/apply` (admin, cross-origin checked): a **bar plan
  change** — one pub, one product, the tenant's off-invoice £/brl (0 = not
  sold here; the price file lists a product only when off > £0). Validated by
  `tennents_master.plan_bar_plan_change` (refuses unknown site/product, managed
  sites, RATE TBC, negative or above the agreed total; warns when a flat-retro
  site's retro would move); the preview shows off-invoice / retro / net keg
  before and after; `airtable_io.set_tennents_site_price` updates the
  `TennentsSitePrices` row in place or creates it, old → new in `notes`,
  `source_file='bar plan:<actor> <date>'`. The agreed TOTAL is never changed
  here (that is SKU_Master's — the workbook or findings). **`replace_tennents_
  master` PRESERVES bar plan rows** like findings rows: the page's figure WINS
  over the workbook's (the workbook copy is usually older), a row the workbook
  lacks is re-created, and a workbook that carries the SAME figure absorbs it
  (the row becomes a plain workbook row). The upload page lists every row kept
  over the workbook, with the workbook's figure. The result page links the
  pub's single-site price file (the file David Simpson needs on a bar plan
  change, per Nick Madigan 22 Sep 2026).
- **`POST /tennents/bar-plan/add-site`** (admin, cross-origin checked): "Pub
  not in the list?" on the bar plan page adds ONE pub to `TennentsSiteMaster`
  (name, Tennents account number, tenanted or managed; construct "Standard
  split" / "ALL OFF-INVOICE"), validated by `tennents_master.plan_add_site`
  (refuses a non-numeric account, one already on the master, and a name
  another account carries) and written by `airtable_io.add_tennents_site`,
  stamped `source_file='bar plan:<actor> <date>'`. `replace_tennents_master`
  re-creates such a pub when the uploaded workbook lacks its account (and
  lists it on the upload page); a workbook row for the account wins. Mallroad
  House (account 17599415) was never on the workbook (9 Oct 2026).
- **The Tennents price grid — `GET /tennents/master` (2026-10-09, `tennents_grid.py`):**
  the LWC master's shape for the Scottish estate: SKUs down, tenanted pubs
  across (managed pubs shown greyed "all off" only with `?managed=1`), each
  cell the tenant's off-invoice £/brl from `TennentsSitePrices` (blank = £0 /
  no row = not on the price file); the toggle shows FB's retro (total − off)
  with the net keg price (WSP − off, × `keg_brl_factor`). Left columns: WSP
  and the estate-wide Total (`correct_total_per_brl`, "RATE TBC" when blank).
  `?edit=1` (admin) is the LWC grid's cell machinery: a cell POSTs
  `/tennents/cell/apply` (account, sku_code, off_invoice; blank = 0; the SAME
  `plan_bar_plan_change` + `set_tennents_site_price` as the bar plan form,
  `ajax=1` → JSON); a row's WSP/Total POST `/tennents/product-cell/apply`
  (`plan_sku_rate_change` → `set_tennents_sku_rate`: a total below any pub's
  off-invoice is REFUSED naming the pubs, a blank total keeps the current one
  so a WSP can go on alone, base = total − hold); "+ Add product" is
  `/tennents/product/new` (`plan_add_sku` → `add_tennents_sku`; blank total =
  RATE TBC, and a TBC row's cells are disabled until it is set); "+ Add pub"
  is `/tennents/pub/new` (the bar plan add-site form). SKU rows written from
  the grid are stamped `source = 'price grid:<actor> <date>'`
  (`GRID_SOURCE_PREFIX`, listed with the findings prefix in
  `IN_APP_SOURCE_PREFIXES`) and `replace_tennents_master` treats them like
  bar plan rows: a grid-set total or WSP WINS over an older workbook figure
  (reported in `report["sku_rates"]`, listed on the upload page), the same
  figure absorbs, a product the workbook lacks is re-created. The old
  read-only tables are `?view=tables`; `/tennents/bar-plan` (one change with
  a before/after preview) still works and the home page offers both. Every
  write patches the cached master (see §10) so the next page shows it.
- **`GET /tennents/july-restore`** → `POST /tennents/july-restore/apply` (admin,
  cross-origin checked, 2026-10-19): the 45 July 2026 off-invoice deals the
  `Site_Prices` seed stored as £0 (its keg-contradiction rule; listed in
  `tennents_july_restore.JULY_ZEROED_DEALS`), so they dropped off the pubs'
  price files (Nick Madigan: Corner House, Real McCoy, Hazel Arms). The page
  judges each against today's master; one press writes the rows still at £0
  through `set_tennents_site_price` (bar-plan stamped). A figure set since July
  is left alone. Once pressed the page shows "Nothing left to restore".
- **Price history, undo and roll-back — `GET /master/history` and
  `GET /tennents/history` (2026-10-20, `price_history.py`):** "History & undo" on
  both grids. NO history table: the trail is read off the rows. LWC: a rule
  created at a different tenant price from the rule closed where it starts
  (cost-only successors skipped), each `corrected by <email> <date>: was £X`
  stamp `apply_master_change` writes on a same-day fix, and a rule ended with
  no rule starting at its `valid_to` (removed); supports are left out.
  Tennent's: the `Bar plan change …: off-invoice £a → £b/brl` lines in
  `TennentsSitePrices.notes` and `Price grid …: total £a → £b/brl, WSP …` in
  `TennentsSkuMaster.notes` (figures loaded by a workbook upload are not
  history). Undo (admin) is offered on a cell's NEWEST change only while the
  cell still shows that figure; the POST re-derives the events and refuses
  (409, nothing written) when the cell has moved. Roll-back takes a date (and
  optionally one pub), previews every cell changed on or after it with the
  figure it had at the start of that day, and applies on confirm (more than
  8 cells run in a background thread). Both write through the grid's own
  paths — `_lwc_cell_change` (the cell editor's op choice, shared) and
  `plan_bar_plan_change`/`plan_sku_rate_change` → `set_tennents_*` — so an
  undo is itself a recorded change. A product figure that was RATE TBC/blank
  cannot be put back to blank, and a cell showing a support is not touched.
- **Price sheet for one pub — `GET /master/sheet` → `POST /master/sheet/preview`
  → `POST /master/sheet/apply` (admin, cross-origin checked, 2026-10-21,
  `price_sheet.py`):** upload a pub's price sheet (a side letter's schedule —
  the Earl Grey letter of 20 Oct 2026 was the sample — or a price list) as PDF
  (`pypdf`), Word .docx, Excel .xlsx or CSV. Layouts vary, so the reader does
  not rely on columns: in text it pairs each product CODE (any code on the
  master's product list, or any 8-digit number) with the first £ amount after
  it before the next code; in a spreadsheet it takes the "price" column, else
  the row's last number. Matching is by code only; the preview shows the
  sheet's wording beside the master's and flags a code whose names share no
  word. The pub is chosen on the form or found as the pub NAME appearing first
  in the sheet (never a "site NNN" reference — a side letter cites the pub it
  matches; that pub's current prices are shown alongside instead). **The sheet
  REPLACES the pub's prices** (James: "any new pricing should erase the old
  pricing"): products on it are added/changed, products the pub has a price for
  that are NOT on it are removed. Not done (listed): a code not on the
  master's product list, two prices for one code, a price outside £0–5,000, a
  running support (change it in the grid), a managed pub (whole sheet
  refused). Sign-off re-plans from the master as it stands, then writes each
  change through `_apply_lwc_cell` (the grid cell path, background thread when
  more than 8), so every change is on the price history under the signer's
  name and can be undone. The sheet's lines ride the preview form, so
  changing the pub or signing off never needs the file again. Nothing is
  written by the preview.
- **Add an LWC product at FB's cost — `GET/POST /master/product/new` (admin,
  cross-origin checked, 24 Nov 2026):** a product LWC sells that NO pub prices
  yet had no PricingRule, so the hub's bar plan could not offer it (Jason's
  Heineken 11G 13550005 £137, Heineken 0.0 20L 13550056 £59, Old Mout Berries
  30L 19030124 £90, from Robin Price). `master_changes.plan_add_lwc_product`
  checks it (LWC's numeric code, not already on Products, description, FB's
  LIST price £0–5,000, retro below it); `airtable_io.add_lwc_product` writes
  the Products row (description, supplier LWC, retro_per_keg) and FB's list
  price to its own table **`LwcProductCosts`** (product_code, list_price,
  added_by, added_at, note), created on first use through the Metadata API
  like Config, and read guarded (`load_lwc_product_costs`: missing/unreadable
  = {}). The snapshot puts it on `products[code]["list_price"]`;
  `site_prices.build_lwc_site_payload` offers such a product under
  `other_products` at every pub with FB's cost and no tenant price, and
  `_lwc_cell_change` takes it as the new rule's `fb_price` when no rule
  carries one. No tenant price is set here: the area manager prices each pub
  on a hub bar plan and Jason approves. Once any pub prices it, its rules are
  the cost source. `test_lwc_new_product.py`. Grid edit mode: "+ New product
  at FB's cost".
- **`GET /export-master`**: `master_export.build_master_xlsx_bytes()` →
  download (read-only).

## 6. Business rules that matter

**Rule/price selection (`_lookup_rule`):** key on `(site_id, product_code)`,
then pick the rule whose date range contains the **run date** (`as_of`,
default today — see next paragraph), **half-open**: `valid_from <= date <
valid_to` (defaults: `valid_from`→date.min, `valid_to`→date.max). Among
containing rules the precedence is **status-aware**
(`reconcile.rule_precedence`, since 2026-09-02): an in-window `supported`
rule wins over the standing rule (`tenanted` or `managed`) whatever their
`valid_from` dates; within a tier the **newest valid_from** wins. `managed`
ranks with `tenanted` (it is the standing rule at a managed site, not an
override; the cost paths never re-date it). Rationale: every cost change
re-dates the standing rule to today, so plain newest-first let any FB
list/retro edit silently cancel an active support (the master expected the
standard price while LWC kept invoicing the agreed support price → false
`wrong_tenant_price`). The same selection (`reconcile.select_winners` /
`winning_rule`) drives the `/master` grid and list view, the editor previews
and `/export-master`, so they cannot disagree. A rule is not in force on its
own `valid_to` date.

**The invoice date does NOT pick the rule (since 2026-09-14, operator
direction):** `reconcile_lines(..., as_of=None)` checks EVERY line against
the rule in force on the run date (today — the price the `/master` grid
shows), whatever the line's `invoice_date`. The operating loop is: findings
show a stale master → correct it (grid cell, findings-page accept,
`/upload-master`) → re-upload the same weekly file → it reconciles against
the corrected master. Consequences: a from-today price change clears last
week's findings on the re-run (no backdating needed); a support that has
ENDED no longer covers deliveries made during its window; a future-dated
rule is ignored until it starts. Pass an explicit `as_of` to reproduce the
dated view. The dated windows still record history and drive the grid's
"effective on" view and the export.

**Supports through cost changes:** a support keeps its agreed tenant price
and its window. Every cost path (grid Price/Retro cells, product settings,
`set_product_retro`, `/upload-master`, the annual increase) rewrites an
ACTIVE support's `fb_price`/`retro_pct` **in place under its own `rule_key`**
(`reconcile.support_cost_patch`, pushed through the same upsert as the
tenanted successors) so `wrong_fb_price` stays right inside the window —
never re-dated, since `site|product|today` is the successor's key. A
`supported` row in an upsert batch **never triggers the close pass**. A grid
or findings-page tenant-price edit at a supported site edits the support
itself (fix-in-place, window kept); the editor's price-change preview warns
when a support keeps winning. The export shades supported cells and lists
them on its Info sheet so a re-upload never bakes a support in.

**One cost successor per (site, product):** every cost path builds its
today-dated tenanted successor from `reconcile.successor_bases` — the
winning OPEN tenanted rule per key on the effective date (the figure the
grid shows) — never one per row. Straggling duplicate open rows (a legacy
`site|product|open` row beside a dated one, or an original left open by a
half-landed prior upsert) are ended by the successor's close pass instead of
each spawning a successor with the same `rule_key`; the annual increase
re-saves an already-at-date successor unchanged (`n_heal`) purely to finish
that close, never compounding it.

**Tolerances (LWC):**
- tenant_price: `tolerance` default **0.01** (1p/unit).
- fb_price: `fb_tolerance` default **0.05** (5p/unit, looser — LWC MASTER column
  is 2dp-rounded while list price may be sub-penny).
- LWC arithmetic check: fixed **0.02**.
- Comparisons are on absolute per-unit delta; `delta_total = delta_per_unit * qty`.

**Per-line checks, in order:**
1. `lwc_arithmetic_error` if `abs((unit-master)*qty - diff_master) > 0.02`.
2. Rule lookup. If **no rule**: managed site → `site_should_be_managed` (when
   `abs(unit-master)>tolerance`); else no active rules for site → either
   `line_without_site` (medium) when the SITE ID names no pub at all —
   blank or a zero in any spelling, `names_no_site` — or `unknown_site`
   (medium) for a real site number that is simply not on the master. The
   split matters because the remedies differ: a siteless line is attributed
   at source, and filing it as a missing site invites someone to create
   site 0. **Exception (16 Nov 2026): stock on FB's OWN account**
   (`reconcile.FB_OWN_ACCOUNTS`, today FF1031 = FB TAVERNS FH LIMITED) also
   has SITE ID 0, but LWC names the pub in the DEL NAME column (Robin Price,
   LWC). `is_fb_account_stock` catches these lines before `line_without_site`:
   they are not findings and are not asked of LWC; the summary lists them as
   "Stock FB paid for" by pub (`summary.FbStockRow`, matched to our site by
   name with `match_del_name`, unique match only). FB is billed LWC's MASTER
   (cost) for them, so the one check is unit = master within `fb_tolerance`,
   else `fb_account_not_at_cost`. A new FB account goes in `FB_OWN_ACCOUNTS`.
   **Tenant accounts with no SITE ID (22 Dec 2026):** before `reconcile_lines`,
   `attribute_siteless_lines` puts the pub on a tenant line LWC sent with SITE
   ID 0, so it is priced as normal: by account (`SITELESS_ACCOUNT_SITES`, else
   the one site with that stored `account_no`), then by DEL NAME (column I;
   Robin Price, 16 Dec 2026) only when all its words are in exactly one site's
   name. Otherwise it stays `line_without_site`. DEL NAME can be the tenant, not
   the pub ("TINKERSPUB LTD" runs both 808 and 814), so a new account like that
   goes in `SITELESS_ACCOUNT_SITES`. The page lists what was attributed and the
   draft email asks LWC to add the site ID.
   Else product not in active master → `product_not_on_master` (medium); else → `tenant_price_missing` (medium).
   If rule found and `status=='managed'` → `site_should_be_managed` (skips price
   checks).
3. If a rule is found but its **tenant_price is blank** → `tenant_price_missing`
   (medium). The rule is in force and there is still nothing to compare the
   charged price against; every other uncomparable case reports, so this one
   does too — a silent pass reads on the summary as "LWC charged correctly".
   Same bucket and same remedy as the no-rule case in step 2: fill the cell.
   A `managed` rule is exempt — it asserts a zero margin and carries no tenant
   price by design, and step 2 has already handled it.
4. `wrong_tenant_price` if tenant_price set and `abs(unit-tenant_price)>tolerance`
   (if `status=='supported'`, a support_note is attached).
5. `wrong_fb_price` if fb_price set and `abs(master-fb_price)>fb_tolerance`.
   Steps 4 and 5 are independent — both can fire on one line.

**`fb_price` = LIST price** (FB cost file col 2), NOT Net price (col 4,
post-retro). Net price is deliberately ignored. `retro_pct = retro_per_keg /
list_price`, stored to **10dp on purpose** (so `retro_per_keg = retro_pct *
fb_price` round-trips to source pennies) — do not round it.

**Site status:** `tenanted` (default), `managed`, `supported`. **Managed**
sites expected to have zero margin (unit should equal MASTER); margin →
`site_should_be_managed`, using `tolerance` not `fb_tolerance`. Managed handling
appears in **two** places: no-rule + sites.csv/Sites.status `managed`, and a
matched rule with `status=='managed'`.

**Severity (`_severity`, £ on delta_total):** `<0.05` low, `<0.50` medium, else
high. unknown_site / line_without_site / product_not_on_master /
tenant_price_missing are hardcoded `medium` (no £ basis).

**"On the master" membership** counts only currently-active rules (`valid_to is
None`), so superseded/dropped products don't look present.

**Suggested prices (LWC findings page, `summary._suggested_price`):** the price
we INSTRUCT LWC to set for products-not-on-master / tenant-price-missing rows.
Policy (editable Config record via `load_pricing_policy`; defaults in
`summary.py`): cask → FB cost + £35/keg, **halved to £17.50 for a 4.5G pin**
(size-detected — a "CASK" with no stated size stays full); other draught → 40%
GP pre-retro (cost ÷ 0.6). **White-labelled products override the policy with
FIXED prices** (`summary.WHITE_LABEL_PRICES`): 17910010 FB Cider £145,
15621274 FB Bitter £135, 19100003 FB Lager £135 — the fixed price applies even
with no cost basis; rolled out estate-wide by `rollout_whitelabel_prices.py`
(add-only, skips managed sites). Each row shows the suggested price's own
margin % and offers two admin accepts: **Add at charged** (accepts LWC's
price; row drops from the email draft) and **Add at this price** (writes the
amendable suggested price; the row STAYS in the email instructing LWC to set
it — keyed in JS `amended`, not `accepted`). Both POST `/accept-master-rule`.

**Retro logic:** per-LINE classification — `under` where `(agreed-rate) >
threshold`, `over` where `(rate-agreed) > threshold`; the same product can
appear in BOTH. under total_delta is negative, over positive. If `agreed<=0`
and `rate>0` → `paid_not_on_master`. multi_rate only triggers on >1 distinct
NON-ZERO rate.

**Tennents (per the master workbook's own README §4 — the spec):**
- **Expected total discount** for a line = SKU_Master `correct_total_per_brl`
  **unless** an open Site_SKU_Exceptions row overrides it, in which case the
  exception's **Loaded** value is expected-current until the exception is
  resolved. Exceptions key on **(account, RAW sku code)** — a mis-load on the
  30L code says nothing about the 50L; a row covering both containers lists
  both codes (`"400751/400557"`). SKU-rate lookup, by contrast, resolves alt
  codes (`09000X` → `090425`); `alt_code` may hold SEVERAL codes, `/`-joined
  (`400217/401187`) — `sku_codes()` indexes every one.
- **Exception line outcomes:** actual ≈ Loaded → `tennents_exception_pending`
  (known state persists; NOT re-flagged as a mismatch; `(correct − actual) ×
  barrels` accrues as "short vs correct"); actual ≈ Correct →
  `tennents_exception_resolved` (Tennents' fix landed — mark resolved in the
  workbook and re-upload); neither → `tennents_wrong_discount` vs the Loaded
  value.
- **Tolerance** `TENNENTS_DISCOUNT_TOLERANCE=0.50` £/brl, inclusive (Δ of
  exactly 0.50 passes). `delta_per_brl = expected − actual` on positive-
  normalised values; **positive Δ = tenant/FB got LESS discount (short)**.
- **Retro exactness:** `Retro Due` must equal `retro £/brl × barrels` EXACTLY —
  `RETRO_EXACT_TOLERANCE=0.005` (to the penny). Only checked when the report
  has the column.
- **Line arithmetic:** `off + retro + AOD == total` per line (0.005).
- **Managed sites** (Site_Master operating model): zero retro + full discount
  off-invoice is **CORRECT** — never flagged. A retro split at a managed site →
  `tennents_managed_retro_split` (cash-timing review, not a value error).
- **Bespoke constructs** (e.g. Gartocher, flat £200/brl retro): only the TOTAL
  is validated — true for every site, since the master only carries totals; the
  OID/retro split is never checked against the master.
- **No agreed rate** (SKU_Master row with blank CURRENT CORRECT) →
  `tennents_no_agreed_rate` when delivered without an exception.
- Master data-quality (`base + hold ≠ CURRENT CORRECT`, >0.05) and WSP variance
  (implied gross vs WSP, >£1/brl) are **HTML-only** — never persisted.
- Volumes: barrels sum over ALL lines (returns net off); T.Lager identified by
  brand (`_is_tlager`, apostrophe-insensitive) with the 090425 code fallback.

**Severity (Tennents/retro):** Tennents discount high `>=100` / medium `>=10`
/ low (£ on delta_total); retro-arithmetic high `>=50` / medium `>=5` / low;
exception_pending low; everything else medium. Retro under high `>=50` /
medium `>=5` / low; over and paid-not-on-master medium.

## 7. Web routes (all auth via HTTP Basic except where noted)

| Route | Auth | Purpose | Writes master? |
|---|---|---|---|
| `GET /healthz` | no | Render liveness `{status: ok}` | — |
| `GET /version` | no | RENDER_GIT_COMMIT / _BRANCH | — |
| `GET /` | yes | Estate picker (LWC=England, Tennents=Scotland) | — |
| `GET /lwc` | yes | LWC landing + 4 forms (master Effective-from default = today−14d) | — |
| `POST /upload` | yes | LWC weekly reconcile | findings only |
| `POST /upload-retro` | yes | LWC monthly retro reconcile | findings only |
| `GET /export-master` | yes | Download master as .xlsx (read-only) | — |
| `GET /master/history`, `GET /tennents/history` | yes | Price history (read off the rows) | — |
| `POST /master/history/undo`, `/rollback`, `/rollback/apply` (+ `/tennents/history/…`) | yes (admin) | Undo a change / roll back to a date (preview, then apply) | **YES** |
| `GET /master/sheet`, `POST /master/sheet/preview` | yes (admin) | A pub's price sheet: read it and show the changes | — |
| `POST /master/sheet/apply` | yes (admin) | Sign off a price sheet: the pub's prices become the sheet's | **YES** |
| `GET/POST /master/product/new` | yes (admin) | Add an LWC product at FB's cost (no pub price) | **YES** (Products + LwcProductCosts) |
| `POST /upload-master` | yes | **LWC master replace** | **YES** |
| `POST /add-support` | yes | **NL tenant-support rule** (LLM) | **YES** |
| `GET /tennents` | yes | Tennents landing (+ barrelage vs 2,700 + annual-retro claim alarm) | — |
| `GET /tennents/master` | yes | The Tennents price grid (`?edit=1` admin edits cells; `?view=tables` the read-only mirror) | — |
| `POST /tennents/cell/apply` | yes (admin) | One grid cell: a pub's off-invoice £/brl for a product (`ajax=1` JSON) | **YES** (TennentsSitePrices) |
| `POST /tennents/product-cell/apply` | yes (admin) | One product's WSP / total discount, estate-wide | **YES** (SKU_Master, grid-stamped) |
| `GET/POST /tennents/product/new` | yes (admin) | Add a product to SKU_Master | **YES** |
| `GET /tennents/pub/new` | yes (admin) | The add-a-pub form (posts to `/tennents/bar-plan/add-site`) | — |
| `POST /upload-tennents-master` | yes | **Tennents master workbook WIPE+replace** (admin) | **YES** |
| `POST /upload-tennents` | yes | Tennents monthly reconcile | findings only |
| `POST /tennents/accept-sku` | yes (admin) | Findings-page **Add to master** (JSON): `link` a new report code to an existing SKU (alt code), `new` at the charged rate, `set_rate` on a RATE-TBC SKU | **YES** (SKU_Master, findings-stamped) |

Auth: single shared credential, `WEB_USERNAME` (default `admin`) /
`WEB_PASSWORD`, constant-time compare. **If `WEB_PASSWORD` is unset the whole
app returns 503 (fail-closed).** Pages are hand-built f-strings (no template
engine).

## 8. Local dev & deploy

**Env vars (same names everywhere):**
- `AIRTABLE_TOKEN` (PAT `pat...`) — secret, sync:false in Render.
- `AIRTABLE_BASE_ID` (`appyDA69D2YhdpsA4`) — sync:false.
- `WEB_USERNAME` (default `admin`), `WEB_PASSWORD` (secret, sync:false).
- `ANTHROPIC_API_KEY` — only needed for `/add-support`.
- `PYTHON_VERSION=3.12.7`.

**Local CLI:**
```
python reconcile.py build-master ...        # FB cost xlsx + tenant folder → master_pricing.csv (+ sites.csv); --to-airtable optional
python reconcile.py reconcile sales.xlsx    # → outputs/<stem>__mismatches.csv; --use-airtable reads master from + writes findings to Airtable
```
Defaults: master `master_pricing.csv`, sites `sites.csv`. `--use-airtable`
ignores the CSV args. `parse_lwc_sales`/`_find_line_sheet` and missing master
call `sys.exit` (hard exit, not exception).

**Cloud deploy (`render.yaml`):** web service `fb-taverns-reconcile`, runtime
python, plan starter, region frankfurt. `buildCommand = pip install -r
requirements.txt`; `startCommand = uvicorn webapp:app --host 0.0.0.0 --port
$PORT`; `healthCheckPath = /healthz`. The three secrets are sync:false — **first
deploy is EXPECTED to fail until they are set in the Render dashboard.**

**One-time bootstrap:** `setup_airtable.py` (creates 5 tables via Metadata API,
writes `airtable_schema.json`) → `migrate_csv_to_airtable.py` (loads sites.csv +
master_pricing.csv). Both idempotent; use raw `requests`, BATCH_SIZE=10,
typecast, 0.25s sleeps.

## 9. CRITICAL / safety

- **Airtable base `appyDA69D2YhdpsA4` is the source of truth.** No SQL DB.
- **WRITE-TO-MASTER (riskier) flows that MUTATE the pricing master:**
  - `POST /upload-master` — closes + replaces LWC PricingRules.
  - `POST /add-support` — creates a PricingRule from an LLM parse.
  - `POST /upload-tennents-master` — **DELETES ALL** rows in the Tennents
    master tables (four incl. the per-site `TennentsSitePrices` off-invoice
    layer; that one is wiped only when the uploaded workbook carries a
    `Site_Prices` sheet, else preserved) then recreates them from the workbook.
  There is **no dry-run / confirmation step** beyond the form submit. Treat
  these as the high-blast-radius operations.
- **Findings-only (safer) flows** that write only to the Mismatches table:
  `POST /upload`, `POST /upload-retro`, `POST /upload-tennents`.
- The Excel cost file (uploaded/downloaded via the master buttons) is the
  operator's single source of truth for prices; the three `AIRTABLE_*.md` docs
  (Form/Interface/Automation) are **SUPERSEDED** — do not treat them as current.
- Never echo or commit `AIRTABLE_TOKEN` / `WEB_PASSWORD` / `ANTHROPIC_API_KEY`.
  Real secrets live only in Render env / `.env`.
- `airtable_schema.json` is generated and committed — **never hand-edit**.

## 10. Known issues & gotchas

**Performance (from a prior Step-1 diagnosis — not yet profiled; Airtable key is
Render-only):** the reconcile is **NOT** an N+1-per-row pattern — reads are
bulk-loaded, matching is in-memory, writes are batched. The real inefficiency is
**redundant full-table Airtable fetches per upload**: Sites fetched ~3×,
Products ~2×, PricingRules ~2×, because `load_rules` + `load_sites` +
`write_mismatches` link-resolution each re-fetch independently. There is **no
caching of master tables across uploads**, plus the **0.25s/chunk write
throttle** and Airtable's own paginated, rate-limited API as the floor. Render
has shown intermittent **health-check timeouts (5s)** consistent with a long
upload blocking the worker.

**The Tennents master is CACHED (2026-10-09), like the LWC master.** Until
then every Tennents page re-read the four master tables (the ~780-row
`TennentsSitePrices` sweep alone ~3.7s) and the bar plan page read them three
times over: ~10s a click, ~10s a save (Render logs 9 Oct). Now
`airtable_io._TtlCache` (fresh within `MASTER_CACHE_TTL`, stale served at once
with a background refresh, invalidate keeps the last value, `publish` installs
a patched copy and bumps the generation so a slow in-flight fetch cannot
resurrect the pre-write value) holds the master (`TENNENTS_CACHE`) and the
monthly volumes (`TENNENTS_VOLUMES_CACHE`); `_fetch_tennents_master` reads the
four tables in parallel and keeps each row's Airtable id, `source_file` and
`createdTime` on the dataclasses (`rec_id` etc. — the workbook parser leaves
them blank). Rules: `get_tennents_master_info` and `list_bar_plan_changes` are
DERIVED from the cached master (no Airtable call); `set_tennents_site_price`
PATCHes by `rec_id` (a filtered `{account}='…'` read when there is none),
then patches a COPY of the cached master (`_publish_site_price`, the LWC
`publish_patched_snapshot` idea) so the next page shows the change, and kicks
a background re-read; `add_tennents_site` is a filtered read + create +
publish; `accept_tennents_sku` invalidates; `replace_tennents_master` ends
with `load_tennents_master(force_refresh=True)`; `upsert_file_record`
invalidates the volumes cache. Any NEW Tennents write must either publish the
patched master or invalidate — a write the cache never hears of shows for up
to a minute as not having happened. Boot warms both caches (`webapp`
startup). `auth_supabase` caches a token's user and role for `AUTH_CACHE_TTL`
(60s, keyed on a sha256 of the token, successes only), which takes the two
Supabase round trips off every click. `test_tennents_cache.py` covers all of
it with the refresh thread stubbed.

**Other gotchas:**
- Errors in `_list_all` / `_batch` call **`sys.exit()`** (terminate process),
  not raise — but `replace_tennents_master`'s DELETE loop uses
  `raise_for_status()` instead (inconsistent).
- Airtable rate limit ~5 req/s. Writes/deletes throttled to ≤4 req/s; **reads
  are NOT throttled** (back-to-back paginated GETs) — large tables could brush
  the limit.
- `write_tennents_findings` **repurposes** the `expected_fb_price` /
  `actual_fb_price` columns to carry discount £/Brl values for the
  discount-shaped Tennents types (wrong_discount, exception_pending/resolved,
  no_agreed_rate) — not actual FB prices.
- `typecast:True` on every write auto-creates new singleSelect options — typos
  in a `type` value silently create a new option.
- Mismatch rows written before 2026-09-14 carry running-index keys. The first
  re-upload of such a file pairs each old row with the new finding of the same
  `(site, product, invoice, type)` in line order and re-keys it in place, so
  its status/notes survive; when one invoice has several lines of one product
  the pairing is by order, not by row, so an annotation can land on the
  sibling line's row. Old open rows the re-run no longer reproduces are
  superseded like any other; the findings-count on the results page is the
  number of NEW rows only (refreshes/supersedes are logged, not shown).
- `parse_fb_cost_file` is **positional**: header row index 1, data from row 2,
  cols 0–4 fixed (code/name/list/retro/net), sites from col 5; site_id is the
  first standalone 3-digit token `\b(\d{3})\b` per header cell (excludes e.g.
  `FW1615`). A site whose id isn't a standalone 3-digit token is missed.
- In `build_master`, tenant-folder prices **override** the FB cost tenant_price
  for matching keys but only mutate existing rules' tenant_price/desc/source;
  tenant-only rules get no fb_price/retro_pct.
- `valid_to` closing only closes rules whose key **reappears** in the new batch
  AND are currently open; products dropped from the new master are NOT closed
  (stay `valid_to=None`, remain "active" for membership).
- Tennents `reconcile` is **per line** (the old mean-averaging is gone), but
  findings are BUCKETED for display/persistence: discount mismatches by
  `(account, canonical sku, expected, actual)`, exception rows by
  `(account, exception's raw sku listing)`. Tennents account regex matches ANY
  parenthesised digits anywhere; SKU regex matches only the LAST parenthesised
  group at end-of-string — stray parens mis-extract.
- Tennents monthly reports carry discounts/Retro Due as **NEGATIVE** numbers;
  `parse_monthly` normalises sign file-wide (sum of totals < 0 → negate), so a
  future positive-convention export still parses. The master holds positives.
- The Tennents `version` string lives on every row of the three master tables
  (from the workbook's README sheet "7. Version" row); `get_tennents_master_info`
  reads it for the banner. The old TennentsAgreements table still exists but is
  dead code — do not resurrect `load_tennents_agreements`.
- LWC `ACCOUNT` column renamed `OUTLET` in Apr-2026+ files; both map to
  `account_name`. Older `Diff. From Master` workbook format unsupported.
- HTML: filenames in `/upload` and `/upload-retro` success pages are NOT
  `html.escape`d (latent reflected-HTML concern); error pages inject raw
  tracebacks in `<pre>` by design.
- `tennents.py` has **NO CLI** — no argparse/`__main__`; it's a library imported
  by `webapp.py`. Do not look for `python tennents.py`.
- `support_parser` hardcodes model `claude-opus-4-7`, ~$0.04/call, no caching
  (~10 calls/yr); missing `ANTHROPIC_API_KEY` raises KeyError (caught in webapp
  to tell the operator).
- `master_export` is read-only; sheet row 1 is intentionally blank, a second
  `Info` sheet carries as-of metadata, `freeze_panes='C3'`; net price =
  fb_price − retro_per_keg.
- README's pip install line (mentions `pyairtable`) is **out of sync** with
  `requirements.txt`; the code uses raw `requests`, not pyairtable.
- Airtable Free tier caps (~1,000 records/base, 100 automation runs/month) are
  exceeded within ~2 months of weekly files (per DEPLOY.md) — upgrade to Team.
- Three identically-named `render_summary_html` (tennents.py + summary.py) and
  three `_money`/`_money_neutral` copies exist — don't confuse imports.
- Unreachable `return 2` after `sys.exit` in the build-master valid_from guard.
- The findings PAGE is always computed fresh from the run; the Airtable
  Mismatches table is brought in line by the per-file sync (§4) — it is no
  longer append-only, but only `open` rows are ever superseded, so a finding
  the operator resolved and that the corrected master no longer produces
  stays `resolved` with its old figures.
