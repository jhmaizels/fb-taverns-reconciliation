"""
FB Taverns drinks reconciliation — Phase 1 prototype.

Two subcommands:
  build-master  Read per-tenant pricing Excel files into an effective-dated master CSV.
  reconcile     Compare an LWC weekly sales Excel against the master CSV and report mismatches.

See README.md in this folder.
"""

from __future__ import annotations

import argparse
import csv
import glob
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import pandas as pd

MASTER_COLUMNS = [
    "site_id",
    "product_code",
    "product_desc",
    "tenant_price",
    "fb_price",
    "retro_pct",
    "valid_from",
    "valid_to",
    "status",
    "reason",
    "source",
]

SITES_COLUMNS = ["site_id", "name", "status", "notes"]

REPORT_COLUMNS = [
    "type",
    "severity",
    "site_id",
    "site_name",
    "product_code",
    "product_desc",
    "invoice_no",
    "invoice_date",
    "qty",
    "expected_tenant_price",
    "actual_tenant_price",
    "expected_fb_price",
    "actual_fb_price",
    "delta_per_unit",
    "delta_total",
    "rule_valid_from",
    "rule_valid_to",
    "notes",
]


# ---------- shared helpers ----------

def _to_str_code(value) -> str:
    """Normalise a product or site code to a clean string (no trailing .0)."""
    if pd.isna(value):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _parse_site_from_name(name) -> tuple[str, str]:
    """Tenant-pricing 'Name' column is typically '809    HUMBER TAVERN'."""
    if pd.isna(name):
        return "", ""
    s = str(name).strip()
    m = re.match(r"^(\d+)\s+(.*)$", s)
    if m:
        return m.group(1), m.group(2).strip()
    return "", s


def _parse_date(value, default: date | None = None) -> date | None:
    if value is None or value == "":
        return default
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s:
        return default
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%y", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    try:
        return pd.to_datetime(s).date()
    except Exception:
        return default


# ---------- master loading & writing ----------

@dataclass
class Rule:
    site_id: str
    product_code: str
    product_desc: str = ""
    tenant_price: float | None = None
    fb_price: float | None = None
    retro_pct: float = 0.0
    valid_from: date | None = None
    valid_to: date | None = None
    status: str = "tenanted"
    reason: str = ""
    source: str = ""

    def to_row(self) -> dict:
        return {
            "site_id": self.site_id,
            "product_code": self.product_code,
            "product_desc": self.product_desc,
            "tenant_price": "" if self.tenant_price is None else f"{self.tenant_price:.4f}",
            "fb_price": "" if self.fb_price is None else f"{self.fb_price:.4f}",
            # retro_pct kept at high precision so retro_per_keg = retro_pct * fb_price
            # round-trips exactly to the source-of-truth pennies in the cost file
            "retro_pct": f"{self.retro_pct:.10f}",
            "valid_from": self.valid_from.isoformat() if self.valid_from else "",
            "valid_to": self.valid_to.isoformat() if self.valid_to else "",
            "status": self.status,
            "reason": self.reason,
            "source": self.source,
        }


def load_master(path: str | Path) -> list[Rule]:
    p = Path(path)
    if not p.exists():
        return []
    rules: list[Rule] = []
    with p.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rules.append(
                Rule(
                    site_id=str(row.get("site_id", "")).strip(),
                    product_code=str(row.get("product_code", "")).strip(),
                    product_desc=row.get("product_desc", "") or "",
                    tenant_price=float(row["tenant_price"]) if row.get("tenant_price") else None,
                    fb_price=float(row["fb_price"]) if row.get("fb_price") else None,
                    retro_pct=float(row["retro_pct"]) if row.get("retro_pct") else 0.0,
                    valid_from=_parse_date(row.get("valid_from")),
                    valid_to=_parse_date(row.get("valid_to")),
                    status=row.get("status") or "tenanted",
                    reason=row.get("reason") or "",
                    source=row.get("source") or "",
                )
            )
    return rules


def write_master(path: str | Path, rules: list[Rule]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    rules_sorted = sorted(
        rules,
        key=lambda r: (r.site_id, r.product_code, r.valid_from or date.min),
    )
    with p.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=MASTER_COLUMNS)
        writer.writeheader()
        for r in rules_sorted:
            writer.writerow(r.to_row())


def load_sites(path: str | Path) -> dict[str, dict]:
    p = Path(path)
    if not p.exists():
        return {}
    sites: dict[str, dict] = {}
    with p.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            sid = str(row.get("site_id", "")).strip()
            if sid:
                sites[sid] = {
                    "name": row.get("name") or "",
                    "status": (row.get("status") or "tenanted").strip().lower(),
                    "notes": row.get("notes") or "",
                }
    return sites


# ---------- build-master subcommand ----------

def _pick_new_price_column(columns: list[str]) -> str | None:
    """Per-tenant Excels label the new price column inconsistently."""
    preferred = ["Final New Price", "New Price 1st April", "New Price"]
    for name in preferred:
        if name in columns:
            return name
    for c in columns:
        if str(c).strip().lower().startswith("new price"):
            return c
    return None


def parse_tenant_pricing_folder(folder: str) -> tuple[list[Rule], dict[str, str], list[tuple[str, str]]]:
    """Returns (rules with tenant_price set, sites seen, skipped (filename, reason))."""
    files = sorted(glob.glob(str(Path(folder) / "*.xlsx")))
    rules: list[Rule] = []
    seen_sites: dict[str, str] = {}
    skipped: list[tuple[str, str]] = []

    for fp in files:
        try:
            df = pd.read_excel(fp, sheet_name=0)
        except Exception as exc:
            skipped.append((os.path.basename(fp), f"read failed: {exc}"))
            continue

        df = df.rename(columns={c: str(c).strip() for c in df.columns})
        if not {"Name", "Product Code", "Description"}.issubset(df.columns):
            skipped.append((os.path.basename(fp), f"missing core columns; got {list(df.columns)}"))
            continue

        price_col = _pick_new_price_column(list(df.columns))
        fallback_col = "Current Price" if "Current Price" in df.columns else None
        if price_col is None and fallback_col is None:
            skipped.append((os.path.basename(fp), f"no price column found; got {list(df.columns)}"))
            continue

        for _, row in df.iterrows():
            site_id, site_name = _parse_site_from_name(row.get("Name"))
            if not site_id:
                continue
            product_code = _to_str_code(row.get("Product Code"))
            if not product_code:
                continue

            price = row.get(price_col) if price_col else None
            if price is None or pd.isna(price):
                price = row.get(fallback_col) if fallback_col else None
            if price is None or pd.isna(price):
                continue

            seen_sites.setdefault(site_id, site_name)
            rules.append(
                Rule(
                    site_id=site_id,
                    product_code=product_code,
                    product_desc=str(row.get("Description") or "").strip(),
                    tenant_price=float(price),
                    source=os.path.basename(fp),
                )
            )

    return rules, seen_sites, skipped


def parse_fb_cost_file(path: str) -> tuple[list[Rule], dict[str, str], dict[str, dict]]:
    """
    Wide-form FB cost file. Returns:
      - rules: list[Rule] for every (site, product) cell that has a tenant price
      - sites: {site_id: name}
      - products: {product_code: {"name", "fb_price", "retro_per_keg"}} — every
        product row, even if no per-site tenant prices exist (so retro-only
        products are still captured for retro reconciliation)
    Cols 0-4 = code, name, list_price, retro_per_keg, net_price; cols 5+ = per-site tenant prices.
    """
    df = pd.read_excel(path, sheet_name=0, header=None)
    site_header = df.iloc[1]
    site_cols: dict[int, tuple[str, str]] = {}
    for c in range(5, df.shape[1]):
        h = site_header.iloc[c]
        if pd.isna(h):
            continue
        text = str(h).strip()
        # Site_id is a standalone 3-digit number anywhere in the header
        # (handles "Bell 804", "825 Eden Arms (FW1615)", etc.).
        # Excludes things like "FW1615" because there's no word boundary before "1".
        matches = re.findall(r"\b(\d{3})\b", text)
        if not matches:
            continue
        sid = matches[0]
        name = re.sub(rf"\b{sid}\b", "", text).strip()
        # Strip any leftover supplier account in parens like "(FW1615)"
        name = re.sub(r"\s*\([A-Z]{1,3}\d{3,}\)\s*", "", name).strip()
        site_cols[c] = (sid, name)

    seen_sites = {sid: name for sid, name in site_cols.values()}
    rules: list[Rule] = []
    products: dict[str, dict] = {}

    for r in range(2, df.shape[0]):
        product_code = _to_str_code(df.iat[r, 0])
        product_name = str(df.iat[r, 1] or "").strip() if not pd.isna(df.iat[r, 1]) else ""
        if not product_code or not product_name:
            continue

        price_raw = df.iat[r, 2]
        retro_raw = df.iat[r, 3]
        # NB: fb_price is the LIST price (col 2), not Net price (col 4 = post-retro).
        # LWC's weekly MASTER column is the list price; retro is a separate monthly rebate.
        try:
            fb_price = float(price_raw) if not pd.isna(price_raw) else None
        except (TypeError, ValueError):
            fb_price = None
        try:
            retro_per_unit = float(retro_raw) if not pd.isna(retro_raw) else 0.0
        except (TypeError, ValueError):
            retro_per_unit = 0.0

        retro_pct = 0.0
        if fb_price and retro_per_unit:
            retro_pct = retro_per_unit / fb_price

        products[product_code] = {
            "name": product_name,
            "fb_price": fb_price,
            "retro_per_keg": retro_per_unit,
        }

        for col, (sid, _) in site_cols.items():
            cell = df.iat[r, col]
            if pd.isna(cell):
                continue
            try:
                tenant_price = float(cell)
            except (TypeError, ValueError):
                continue
            rules.append(
                Rule(
                    site_id=sid,
                    product_code=product_code,
                    product_desc=product_name,
                    tenant_price=tenant_price,
                    fb_price=fb_price,
                    retro_pct=retro_pct,
                    source=os.path.basename(path),
                )
            )
    return rules, seen_sites, products


def build_master(
    out_csv: str,
    valid_from: date,
    fb_cost_file: str | None = None,
    tenant_folder: str | None = None,
    sites_csv: str | None = None,
) -> None:
    if not fb_cost_file and not tenant_folder:
        sys.exit("Provide at least one of --fb-cost or --tenant-folder")

    by_key: dict[tuple[str, str], Rule] = {}
    seen_sites: dict[str, str] = {}
    skipped: list[tuple[str, str]] = []
    fb_count = tenant_count = 0

    fb_products: dict[str, dict] = {}
    if fb_cost_file:
        if not Path(fb_cost_file).exists():
            sys.exit(f"FB cost file not found: {fb_cost_file}")
        fb_rules, fb_sites, fb_products = parse_fb_cost_file(fb_cost_file)
        fb_count = len(fb_rules)
        for sid, name in fb_sites.items():
            seen_sites.setdefault(sid, name)
        for r in fb_rules:
            by_key[(r.site_id, r.product_code)] = r

    if tenant_folder:
        if not Path(tenant_folder).exists():
            sys.exit(f"Tenant folder not found: {tenant_folder}")
        tenant_rules, tenant_sites, skipped = parse_tenant_pricing_folder(tenant_folder)
        tenant_count = len(tenant_rules)
        for sid, name in tenant_sites.items():
            seen_sites.setdefault(sid, name)
        for r in tenant_rules:
            existing = by_key.get((r.site_id, r.product_code))
            if existing is not None:
                existing.tenant_price = r.tenant_price
                if not existing.product_desc and r.product_desc:
                    existing.product_desc = r.product_desc
                existing.source = f"{existing.source} + {r.source}" if existing.source else r.source
            else:
                by_key[(r.site_id, r.product_code)] = r

    new_rules = list(by_key.values())
    for r in new_rules:
        r.valid_from = valid_from

    existing = load_master(out_csv)
    keys_in_new = set(by_key.keys())
    closed = 0
    for rule in existing:
        if (rule.site_id, rule.product_code) in keys_in_new and rule.valid_to is None:
            rule.valid_to = valid_from
            closed += 1

    combined = existing + new_rules
    write_master(out_csv, combined)

    print(f"Wrote {len(combined)} total rules to {out_csv}")
    print(f"  From FB cost file        : {fb_count}")
    print(f"  From per-tenant pricing  : {tenant_count}")
    print(f"  Net new rules this run   : {len(new_rules)}")
    print(f"  Prior open rules closed at {valid_from}: {closed}")
    if skipped:
        print("  Skipped tenant files:")
        for name, why in skipped:
            print(f"    - {name}: {why}")

    if sites_csv:
        sites_p = Path(sites_csv)
        existing_sites = load_sites(sites_p)
        added = 0
        for sid, name in seen_sites.items():
            if sid not in existing_sites:
                existing_sites[sid] = {"name": name, "status": "tenanted", "notes": ""}
                added += 1
        sites_p.parent.mkdir(parents=True, exist_ok=True)
        with sites_p.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=SITES_COLUMNS)
            writer.writeheader()
            for sid in sorted(existing_sites.keys()):
                row = existing_sites[sid]
                writer.writerow({"site_id": sid, **row})
        print(f"  Sites file: {len(existing_sites)} entries ({added} new) -> {sites_csv}")


# ---------- LWC sales parser ----------

LWC_COLUMN_MAP = {
    "DEPOT": "depot",
    "ACCOUNT NO": "account_no",
    "SITE ID": "site_id",
    "ACCOUNT": "account_name",
    "OUTLET": "account_name",  # newer LWC files (Apr 2026+) renamed ACCOUNT → OUTLET
    "DEL POINT": "del_point",
    "DEL NAME": "del_name",
    "PRODUCT CODE": "product_code",
    "PRODUCT DESC": "product_desc",
    "INVOICE NO": "invoice_no",
    "DATE": "invoice_date",
    "QTY": "qty",
    "B'BRLS": "barrels",
    "SALES": "sales_total",
    "UNIT": "unit_price",
    "MASTER": "master_price",
    "DIFF. MASTER": "diff_master",
    "DIFF. + VAT": "diff_plus_vat",
}

# Sales-report account number → cost-file account number bridge.
# Only populate entries where LWC has reassigned the same site to a new
# account on the sales report but the master still has the old account.
# Once the master is updated, remove the entry. Empty dict is the normal state.
# Our reconciliation joins by site_id (col SITE ID), not account, so this
# bridge is mainly future-proofing / used only in diagnostics.
ACCOUNT_BRIDGE: dict[str, str] = {}

# LWC accounts that are FB Taverns' OWN, not a tenant's. Stock booked on one
# of these is bought by FB (opening stock after a refurb, a support keg) and
# billed at LWC's MASTER (cost) price. LWC gives such a line no SITE ID (0);
# the pub it went to is in the DEL NAME column (LWC, Robin Price, 16 Nov
# 2026: "All products ordered under this account FF1031 are shown in Column I
# (Del Name)"). FF1031 = FB TAVERNS FH LIMITED.
FB_OWN_ACCOUNTS: frozenset[str] = frozenset({"FF1031"})

# TENANT accounts LWC opened without a SITE ID, and the pub each one is. LWC
# moved both tenants to a new account in early December 2026 and left SITE ID
# at 0, so nothing on them was price-checked (weeks of 7 and 14 Dec 2026).
# DEL NAME alone does not settle FT1086: it says "TINKERSPUB LTD", the tenant
# of the Colliery Inn (808) as well; the OUTLET column says T/A WHEATSHEAF, and
# the Wheatsheaf at Chilton (839) is another tenant on its own account.
# Only used while a line has no SITE ID: LWC's own SITE ID always wins.
SITELESS_ACCOUNT_SITES: dict[str, str] = {
    "FR0788": "802",  # Samsons Conversion Ltd, Rose & Crown (was FR0754)
    "FT1086": "814",  # Tinkerspub Ltd, Wheatsheaf Houghton (was FW0808)
}


@dataclass
class InvoiceLine:
    site_id: str
    site_name: str
    product_code: str
    product_desc: str
    invoice_no: str
    invoice_date: date | None
    qty: float
    unit_price: float
    master_price: float
    diff_master: float
    account_no: str = ""  # LWC customer account number (ACCOUNT NO column), if present
    # LWC DEL POINT / DEL NAME: the delivery address on the account. On FB's
    # own account (FB_OWN_ACCOUNTS) DEL NAME is the only thing naming the pub.
    del_point: str = ""
    del_name: str = ""
    # 1-based row of this line in the source sheet (the Excel row number).
    # parse_lwc_sales always sets it; it is the stable per-file disambiguator
    # in Mismatches.mismatch_key (airtable_io.write_mismatches). None when a
    # line is built by hand (tests) — the writer then falls back to the line's
    # occurrence within its (site, product, invoice, type) group.
    row_no: int | None = None
    # How the pub was found when LWC sent no SITE ID (attribute_siteless_lines):
    # "account" or "del_name". "" = site_id is LWC's own, or there is none.
    site_from: str = ""


class LwcParseError(ValueError):
    """The uploaded LWC workbook can't be parsed (wrong sheet or columns).

    Must stay a normal exception, never sys.exit(): parse_lwc_sales also runs
    inside the web app's /upload route, where SystemExit escapes the route's
    `except Exception` handler and kills the whole uvicorn worker (Render
    "Exited with status 1", incident 2026-08-31)."""


def _map_header(col) -> str:
    clean = re.sub(r"\s+", " ", str(col).replace("\n", " ")).strip().upper()
    return LWC_COLUMN_MAP.get(clean, clean.lower())


def _normalise_lwc_columns(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(columns={c: _map_header(c) for c in df.columns})


_REQUIRED_LINE_COLS = {"site_id", "product_code", "invoice_date", "qty", "unit_price", "master_price"}


def _find_line_sheet(xl: pd.ExcelFile) -> str:
    for cand in ("FB_Taverns_Del_Date", "Del_Date"):
        if cand in xl.sheet_names:
            return cand
    for s in xl.sheet_names:
        if "Date" in s and "Pivot" not in s:
            return s
    # LWC re-saves sometimes land the data on an arbitrarily named tab (e.g.
    # "scratch120151", 2026-08-31) with the columns intact — fall back to
    # recognising the line sheet by its header row.
    for s in xl.sheet_names:
        try:
            header = pd.read_excel(xl, sheet_name=s, nrows=0)
        except Exception:
            continue
        if _REQUIRED_LINE_COLS <= {_map_header(c) for c in header.columns}:
            return s
    raise LwcParseError(
        f"No line-level sheet found in workbook. Sheets present: {xl.sheet_names}. "
        "Expected an 'FB_Taverns_Del_Date'-style sheet, or any sheet with the standard "
        "columns (SITE ID, PRODUCT CODE, DATE, QTY, UNIT, MASTER). Older 'Diff. From "
        "Master' format is not yet supported in Phase 1."
    )


def parse_lwc_sales(path: str) -> list[InvoiceLine]:
    with pd.ExcelFile(path) as xl:
        sheet = _find_line_sheet(xl)
        df = pd.read_excel(xl, sheet_name=sheet)
    df = _normalise_lwc_columns(df)

    missing = _REQUIRED_LINE_COLS - set(df.columns)
    if missing:
        raise LwcParseError(
            f"LWC file missing required columns: {missing}. Got: {list(df.columns)}"
        )

    lines: list[InvoiceLine] = []
    for idx, row in df.iterrows():
        if pd.isna(row.get("site_id")) or pd.isna(row.get("product_code")):
            continue
        try:
            qty = float(row.get("qty") or 0)
            unit = float(row.get("unit_price") or 0)
            master = float(row.get("master_price") or 0)
        except (TypeError, ValueError):
            continue
        diff = float(row.get("diff_master") or 0) if not pd.isna(row.get("diff_master")) else 0.0
        lines.append(
            InvoiceLine(
                site_id=_to_str_code(row.get("site_id")),
                site_name=str(row.get("account_name") or "").strip(),
                product_code=_to_str_code(row.get("product_code")),
                product_desc=str(row.get("product_desc") or "").strip(),
                invoice_no=_to_str_code(row.get("invoice_no")),
                invoice_date=_parse_date(row.get("invoice_date")),
                qty=qty,
                unit_price=unit,
                master_price=master,
                diff_master=diff,
                account_no=_to_str_code(row.get("account_no")) if not pd.isna(row.get("account_no")) else "",
                del_point=_to_str_code(row.get("del_point")) if not pd.isna(row.get("del_point")) else "",
                del_name=str(row.get("del_name")).strip() if not pd.isna(row.get("del_name")) else "",
                # Default RangeIndex: idx is the 0-based data row; the header
                # sits on Excel row 1, so the line is on row idx + 2.
                row_no=int(idx) + 2,
            )
        )
    return lines


# ---------- reconciliation ----------

@dataclass
class Mismatch:
    type: str
    severity: str
    line: InvoiceLine
    rule: Rule | None = None
    expected_tenant_price: float | None = None
    actual_tenant_price: float | None = None
    expected_fb_price: float | None = None
    actual_fb_price: float | None = None
    delta_per_unit: float = 0.0
    delta_total: float = 0.0
    notes: str = ""

    def to_row(self) -> dict:
        return {
            "type": self.type,
            "severity": self.severity,
            "site_id": self.line.site_id,
            "site_name": self.line.site_name,
            "product_code": self.line.product_code,
            "product_desc": self.line.product_desc,
            "invoice_no": self.line.invoice_no,
            "invoice_date": self.line.invoice_date.isoformat() if self.line.invoice_date else "",
            "qty": self.line.qty,
            "expected_tenant_price": "" if self.expected_tenant_price is None else f"{self.expected_tenant_price:.4f}",
            "actual_tenant_price": "" if self.actual_tenant_price is None else f"{self.actual_tenant_price:.4f}",
            "expected_fb_price": "" if self.expected_fb_price is None else f"{self.expected_fb_price:.4f}",
            "actual_fb_price": "" if self.actual_fb_price is None else f"{self.actual_fb_price:.4f}",
            "delta_per_unit": f"{self.delta_per_unit:.4f}",
            "delta_total": f"{self.delta_total:.4f}",
            "rule_valid_from": self.rule.valid_from.isoformat() if self.rule and self.rule.valid_from else "",
            "rule_valid_to": self.rule.valid_to.isoformat() if self.rule and self.rule.valid_to else "",
            "notes": self.notes,
        }


def _severity(delta_total: float) -> str:
    a = abs(delta_total)
    if a < 0.05:
        return "low"
    if a < 0.50:
        return "medium"
    return "high"


# ---------- rule precedence: which rule bills on a date ----------
#
# Among the rules of ONE (site, product) whose half-open window contains a
# date, an in-window `supported` rule wins over the standing rule (tenanted or
# managed) whatever their valid_from dates; within a tier the newest valid_from
# wins. A support is a deliberate BOUNDED override layered over the standing
# rule: /add-support leaves the standing rule open so the standard price
# resumes after the window, while every cost change (grid Price / Retro cells,
# product settings, set_product_retro, /upload-master, the annual increase)
# re-dates the standing rule to today. Plain newest-valid_from-first therefore
# let any FB list / retro edit silently cancel an active support — the master
# expected the standard price while LWC kept invoicing the agreed support
# price, raising false wrong_tenant_price findings for the rest of the window.
#
# Managed ranks WITH tenanted: managed is the standing zero-margin assertion at
# a managed site, not an override, and the cost paths never re-date it. A
# support at a managed site (unusual) wins for its window, as it did before.
#
# Every winner selection — the reconciler, the /master grid and list view, the
# editor previews and the export — goes through these helpers so they cannot
# disagree about which price bills.
#
# The reconciler evaluates every invoice line on its RUN date (reconcile_lines
# ``as_of``, default today), NOT the line's invoice date (operator direction
# 2026-09-14): the master is corrected, the same weekly file is re-uploaded,
# and the findings must reflect the corrected master — so a from-today price
# change clears last week's findings on the re-run. The dated windows still
# record history (the /master "effective on" view, the export); they no longer
# decide what a past-dated delivery is checked against.

def names_no_site(site_id: str) -> bool:
    """True when a line's SITE ID names no pub at all — blank, or a zero in
    any spelling ("0", "00", "0.0").

    LWC's export carries these on lines booked without an account. They are
    NOT a site missing from the master: there is no pub to add, so filing them
    with `unknown_site` invites someone to create site 0. Only consulted for a
    line that already failed the master lookup, so a real site that somehow
    used one of these codes and HAS rules is priced normally and never reaches
    this test.
    """
    s = (site_id or "").strip()
    if not s:
        return True
    try:
        return float(s) == 0.0
    except ValueError:
        return False


def is_fb_account_stock(line: "InvoiceLine") -> bool:
    """True when a line is stock FB Taverns bought on its OWN LWC account for
    a pub: no SITE ID, an account in FB_OWN_ACCOUNTS, and a DEL NAME naming
    where it went. Such a line is not "siteless" in the sense of
    `line_without_site` — LWC's file already says which pub it was for, so
    asking LWC is pointless (it was, every week, until 16 Nov 2026). It
    carries no tenant price; FB pays LWC's MASTER (cost) price for it."""
    return (
        names_no_site(line.site_id)
        and (line.account_no or "").strip().upper() in FB_OWN_ACCOUNTS
        and bool((line.del_name or "").strip())
    )


# Words that say nothing about WHICH pub a name means.
_NAME_NOISE = {"THE", "T", "A", "TA", "LTD", "LIMITED", "NEW", "PUB", "PUBS", "CO", "AND", "OF"}


def name_tokens(name: str) -> frozenset[str]:
    words = re.findall(r"[A-Z0-9]+", (name or "").upper().replace("'", ""))
    return frozenset(w for w in words if w not in _NAME_NOISE and not w.isdigit())


def attribute_siteless_lines(lines: list[InvoiceLine], sites: dict[str, dict]) -> int:
    """Put the pub on TENANT lines LWC sent with no SITE ID, in place, so they
    are priced like any other line. Returns how many were attributed.

    In order: the account (SITELESS_ACCOUNT_SITES, else the one site whose
    stored account_no it is), then DEL NAME (column I, where LWC says the pub
    is; Robin Price, 16 Dec 2026) when every word of it is in exactly ONE
    site's name. Anything less certain is left alone and stays
    `line_without_site`: a wrong pub would be priced against the wrong prices.
    Stock on FB's own account is left alone too (is_fb_account_stock)."""
    by_account: dict[str, set[str]] = {}
    for sid, info in sites.items():
        acct = ((info or {}).get("account_no") or "").strip().upper()
        if acct and not names_no_site(sid):
            by_account.setdefault(acct, set()).add(sid)
    site_tokens = {
        sid: name_tokens((info or {}).get("name") or "")
        for sid, info in sites.items() if not names_no_site(sid)
    }
    n = 0
    for line in lines:
        acct = (line.account_no or "").strip().upper()
        if not names_no_site(line.site_id) or acct in FB_OWN_ACCOUNTS:
            continue
        sid, how = SITELESS_ACCOUNT_SITES.get(acct, ""), "account"
        if sid not in sites:
            hits = by_account.get(acct, set())
            sid = next(iter(hits)) if len(hits) == 1 else ""
        if not sid:
            want, how = name_tokens(line.del_name), "del_name"
            named = [s for s, have in site_tokens.items() if want and want <= have]
            sid = named[0] if len(named) == 1 else ""
        if not sid:
            continue
        line.site_id, line.site_from = sid, how
        line.site_name = (sites[sid] or {}).get("name") or line.site_name
        n += 1
    return n


def is_support_rule(r: Rule) -> bool:
    return (r.status or "tenanted") == "supported"


def rule_precedence(r: Rule) -> tuple:
    """Sort key: higher wins. Sort with reverse=True for winner-first order."""
    return (1 if is_support_rule(r) else 0, r.valid_from or date.min)


def rule_contains(r: Rule, on_date: date) -> bool:
    """Half-open window membership, missing bounds open."""
    return (r.valid_from or date.min) <= on_date < (r.valid_to or date.max)


def winning_rule(candidates: list[Rule], on_date: date) -> Rule | None:
    """The rule that bills on ``on_date`` among the rules of ONE (site, product)."""
    best: Rule | None = None
    for r in candidates:
        if rule_contains(r, on_date) and (best is None or rule_precedence(r) > rule_precedence(best)):
            best = r
    return best


def select_winners(rules, on_date: date) -> dict[tuple[str, str], Rule]:
    """Winner per (site_id, product_code) on ``on_date`` across a whole master."""
    winners: dict[tuple[str, str], Rule] = {}
    for r in rules:
        if not rule_contains(r, on_date):
            continue
        k = (r.site_id, r.product_code)
        cur = winners.get(k)
        if cur is None or rule_precedence(r) > rule_precedence(cur):
            winners[k] = r
    return winners


def active_supports(rules, product_code: str | None = None, on_or_after: date | None = None) -> list[Rule]:
    """Supported rules whose window has not ended by ``on_or_after`` (default
    today) — the overrides that keep winning at their site, and whose COST side
    (FB list price / retro_pct) must follow a product cost change so that
    wrong_fb_price checks stay right inside the window."""
    d = on_or_after or date.today()
    return [
        r for r in rules
        if is_support_rule(r)
        and (product_code is None or r.product_code == product_code)
        and (r.valid_to is None or r.valid_to > d)
    ]


def support_cost_patch(
    r: Rule, *, fb_price: float | None, retro_pct: float, note: str, source: str,
    product_code: str | None = None, product_desc: str | None = None,
) -> Rule:
    """The same-key in-place rewrite of a support's COST side. Tenant price,
    window and status are untouched, so pushed through upsert_pricing_rules it
    PATCHes the support under its own rule_key — never a re-date, which would
    collide with the today-dated tenanted successor's key. ``note`` is
    prepended to the reason so the support's own justification survives the
    PATCH (Airtable overwrites any field sent)."""
    old_reason = (r.reason or "").strip()
    return Rule(
        site_id=r.site_id,
        product_code=product_code or r.product_code,
        product_desc=product_desc or r.product_desc,
        tenant_price=r.tenant_price,
        fb_price=fb_price,
        retro_pct=retro_pct,
        valid_from=r.valid_from,
        valid_to=r.valid_to,
        status="supported",
        reason=f"{note}; {old_reason}" if old_reason else note,
        source=source,
    )


def successor_bases(
    rules, effective: date, product_code: str | None = None,
) -> dict[tuple[str, str], tuple[Rule, list[Rule]]]:
    """Per (site, product): the ONE open standing rule a cost-change successor
    is built from on ``effective``, plus the other open standing rows for that
    key ("stragglers") that the successor's close pass will end.

    Candidates are open (valid_to None) `tenanted` rules whose valid_from is
    on/before ``effective`` — exactly the population every cost path re-dates
    (grid Price / Retro cells, product settings, set_product_retro, the annual
    increase). The basis is the winner among them on ``effective`` (newest
    valid_from), i.e. the figure the grid shows for that site today. One
    successor per key, never one per row: a legacy `site|product|open` row
    beside a dated one, or an original left open by a half-landed prior
    upsert beside its successor, would otherwise yield two successors sharing
    one rule_key — duplicate rows in Airtable and in the patched snapshot.
    Supports, managed rules, ended and future-dated rules are not candidates.
    """
    per_key: dict[tuple[str, str], list[Rule]] = {}
    for r in rules:
        if r.valid_to is not None or (r.status or "tenanted") != "tenanted":
            continue
        if product_code is not None and r.product_code != product_code:
            continue
        if r.valid_from is not None and r.valid_from > effective:
            continue
        per_key.setdefault((r.site_id, r.product_code), []).append(r)
    out: dict[tuple[str, str], tuple[Rule, list[Rule]]] = {}
    for k, lst in per_key.items():
        basis = winning_rule(lst, effective) or lst[0]
        out[k] = (basis, [r for r in lst if r is not basis])
    return out


def cost_successor(
    basis: Rule, *, effective: date, fb_price: float | None, retro_pct: float,
    reason: str, source: str, product_code: str | None = None, product_desc: str | None = None,
) -> Rule:
    """The ``effective``-dated tenanted successor a cost change writes for one
    site, built from ``basis`` (its successor_bases row): tenant price kept,
    the new cost figures applied. When the basis ALREADY starts on
    ``effective`` the successor shares its rule_key and the upsert PATCHes it
    in place — so ``reason`` is prepended to the basis's own (Airtable
    overwrites any field sent) and the earlier same-day edit's note survives.
    """
    old_reason = (basis.reason or "").strip()
    if basis.valid_from == effective and old_reason:
        reason = f"{reason}; {old_reason}"
    return Rule(
        site_id=basis.site_id,
        product_code=product_code or basis.product_code,
        product_desc=product_desc or basis.product_desc,
        tenant_price=basis.tenant_price,
        fb_price=fb_price,
        retro_pct=retro_pct,
        valid_from=effective,
        valid_to=None,
        status="tenanted",
        reason=reason,
        source=source,
    )


def _index_rules(rules: list[Rule]) -> dict[tuple[str, str], list[Rule]]:
    idx: dict[tuple[str, str], list[Rule]] = {}
    for r in rules:
        idx.setdefault((r.site_id, r.product_code), []).append(r)
    # Winner-first order (rule_precedence): an in-window support beats the
    # standing rule whatever the dates; otherwise newest valid_from first.
    for k in idx:
        idx[k].sort(key=rule_precedence, reverse=True)
    return idx


def _lookup_rule(
    idx: dict[tuple[str, str], list[Rule]],
    site_id: str,
    product_code: str,
    on_date: date | None,
) -> Rule | None:
    candidates = idx.get((site_id, product_code), [])
    if not candidates:
        return None
    if on_date is None:
        # No date to place in a window: fall back to the newest rule.
        return max(candidates, key=lambda x: x.valid_from or date.min)
    for r in candidates:
        if rule_contains(r, on_date):
            return r
    return None


def reconcile_lines(
    lines: list[InvoiceLine],
    rules: list[Rule],
    sites: dict[str, dict],
    tolerance: float = 0.01,
    fb_tolerance: float | None = None,
    as_of: date | None = None,
) -> list[Mismatch]:
    """
    tolerance     — per-unit £ tolerance for tenant_price comparisons (default 1p).
    fb_tolerance  — per-unit £ tolerance for fb_price comparisons. Defaults to 5p
                    because LWC's MASTER column is rounded to 2dp while our list
                    price can be a formula result with sub-penny artefacts.
    as_of         — the date the master is read on. EVERY line is checked against
                    the rule in force on this date (default today — the price the
                    /master grid shows), never against the rule in force on the
                    line's own invoice date. So correcting the master and
                    re-uploading the same weekly file verifies the correction.
    """
    if fb_tolerance is None:
        fb_tolerance = 0.05
    if as_of is None:
        as_of = date.today()
    idx = _index_rules(rules)
    # Only count CURRENTLY-active rules (valid_to is None) when deciding what's
    # "on the master" — historical rules that have been superseded shouldn't
    # make a product look present when it was dropped from a newer master.
    sites_with_rules = {r.site_id for r in rules if r.valid_to is None}
    products_in_master = {r.product_code for r in rules if r.valid_to is None}
    mismatches: list[Mismatch] = []

    for line in lines:
        site_info = sites.get(line.site_id)
        site_status = (site_info or {}).get("status") if site_info else None

        # arithmetic sanity check on LWC's own DIFF.MASTER number
        expected_diff = (line.unit_price - line.master_price) * line.qty
        if abs(expected_diff - line.diff_master) > 0.02:
            mismatches.append(
                Mismatch(
                    type="lwc_arithmetic_error",
                    severity=_severity(expected_diff - line.diff_master),
                    line=line,
                    expected_tenant_price=expected_diff,
                    actual_tenant_price=line.diff_master,
                    delta_per_unit=(expected_diff - line.diff_master) / line.qty if line.qty else 0,
                    delta_total=expected_diff - line.diff_master,
                    notes="LWC's DIFF. MASTER does not equal (UNIT - MASTER) * QTY",
                )
            )

        rule = _lookup_rule(idx, line.site_id, line.product_code, as_of)

        if not rule:
            if site_status == "managed":
                if abs(line.unit_price - line.master_price) > tolerance:
                    mismatches.append(
                        Mismatch(
                            type="site_should_be_managed",
                            severity=_severity((line.unit_price - line.master_price) * line.qty),
                            line=line,
                            expected_tenant_price=line.master_price,
                            actual_tenant_price=line.unit_price,
                            delta_per_unit=line.unit_price - line.master_price,
                            delta_total=(line.unit_price - line.master_price) * line.qty,
                            notes=f"Site {line.site_id} flagged managed but charged with margin",
                        )
                    )
                continue
            if line.site_id not in sites_with_rules:
                # A line naming no pub is a different problem from a pub that
                # is missing from the master, and has a different remedy: the
                # line needs attributing at source, not a new site record.
                if is_fb_account_stock(line):
                    # Stock FB bought for a pub on its own account: listed on
                    # the summary as "Stock FB paid for", by pub. The only
                    # thing to check is that FB was billed at cost.
                    if abs(line.unit_price - line.master_price) > fb_tolerance:
                        d = line.unit_price - line.master_price
                        mismatches.append(
                            Mismatch(
                                type="fb_account_not_at_cost",
                                severity=_severity(d * line.qty),
                                line=line,
                                expected_fb_price=line.master_price,
                                actual_fb_price=line.unit_price,
                                delta_per_unit=d,
                                delta_total=d * line.qty,
                                notes=(
                                    f"Stock on FB's own account {line.account_no} for "
                                    f"{line.del_name} billed at £{line.unit_price:.2f}, "
                                    f"not LWC's cost (MASTER) £{line.master_price:.2f}"
                                ),
                            )
                        )
                    continue
                if names_no_site(line.site_id):
                    mismatches.append(
                        Mismatch(
                            type="line_without_site",
                            severity="medium",
                            line=line,
                            notes=(
                                f"Invoice line carries no site ID "
                                f"({line.site_id!r}), so it belongs to no pub and "
                                "was priced against nothing — attribute it in the "
                                "source file; do NOT add a site for it."
                            ),
                        )
                    )
                    continue
                mismatches.append(
                    Mismatch(
                        type="unknown_site",
                        severity="medium",
                        line=line,
                        notes=f"No rules for site {line.site_id} ({line.site_name})",
                    )
                )
                continue
            # Split former no_rule_for_line into two actionable buckets:
            #   product not on master  → master needs a new product row added
            #   tenant price missing   → master has the product, but the cell
            #                             for this site is blank (needs filling)
            if line.product_code not in products_in_master:
                mismatches.append(
                    Mismatch(
                        type="product_not_on_master",
                        severity="medium",
                        line=line,
                        notes=(
                            f"Product {line.product_code} ({line.product_desc}) "
                            "not present in any master rule — add it (or treat as guest)."
                        ),
                    )
                )
            else:
                mismatches.append(
                    Mismatch(
                        type="tenant_price_missing",
                        severity="medium",
                        line=line,
                        notes=(
                            f"Site {line.site_id} ({line.site_name}) has no tenant "
                            f"price set for {line.product_code} — populate the cell."
                        ),
                    )
                )
            continue

        if rule.status == "managed":
            if abs(line.unit_price - line.master_price) > tolerance:
                mismatches.append(
                    Mismatch(
                        type="site_should_be_managed",
                        severity=_severity((line.unit_price - line.master_price) * line.qty),
                        line=line,
                        rule=rule,
                        expected_tenant_price=line.master_price,
                        actual_tenant_price=line.unit_price,
                        delta_per_unit=line.unit_price - line.master_price,
                        delta_total=(line.unit_price - line.master_price) * line.qty,
                        notes=f"Rule says managed (no margin) but charged with margin",
                    )
                )
            continue

        # A rule can be in force and still carry no tenant price (the cell is
        # blank). There is then nothing to compare the charged price against —
        # and without this branch the line would pass in SILENCE, the only
        # uncomparable case that raises no finding: a missing rule, a product
        # off the master and a rule whose window has not opened all report.
        # Same type and same remedy as the no-rule case (populate the cell), so
        # it lands in the section and the accept flow that already exist.
        if rule.tenant_price is None:
            mismatches.append(
                Mismatch(
                    type="tenant_price_missing",
                    severity="medium",
                    line=line,
                    rule=rule,
                    notes=(
                        f"Site {line.site_id} ({line.site_name}) has a master rule "
                        f"for {line.product_code} but no tenant price on it — "
                        "populate the cell."
                    ),
                )
            )

        if rule.tenant_price is not None:
            delta_unit = line.unit_price - rule.tenant_price
            if abs(delta_unit) > tolerance:
                support_note = ""
                if rule.status == "supported":
                    end = rule.valid_to.isoformat() if rule.valid_to else "ongoing"
                    support_note = (
                        f"Support period in effect (ends {end}). "
                        f"Reason: {rule.reason or '(no reason recorded)'}. "
                        f"Expected price reflects the support discount; "
                        f"if LWC charged the standard price, they need to apply the support."
                    )
                mismatches.append(
                    Mismatch(
                        type="wrong_tenant_price",
                        severity=_severity(delta_unit * line.qty),
                        line=line,
                        rule=rule,
                        expected_tenant_price=rule.tenant_price,
                        actual_tenant_price=line.unit_price,
                        delta_per_unit=delta_unit,
                        delta_total=delta_unit * line.qty,
                        notes=support_note,
                    )
                )

        if rule.fb_price is not None:
            delta_unit = line.master_price - rule.fb_price
            if abs(delta_unit) > fb_tolerance:
                mismatches.append(
                    Mismatch(
                        type="wrong_fb_price",
                        severity=_severity(delta_unit * line.qty),
                        line=line,
                        rule=rule,
                        expected_fb_price=rule.fb_price,
                        actual_fb_price=line.master_price,
                        delta_per_unit=delta_unit,
                        delta_total=delta_unit * line.qty,
                    )
                )

    return mismatches


def write_report(path: str, mismatches: list[Mismatch]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=REPORT_COLUMNS)
        writer.writeheader()
        for m in mismatches:
            writer.writerow(m.to_row())


def print_summary(lines: list[InvoiceLine], mismatches: list[Mismatch]) -> None:
    print(f"\n=== Reconciliation summary ===")
    print(f"Lines processed : {len(lines)}")
    print(f"Mismatches      : {len(mismatches)}")
    if not mismatches:
        print("All clean.")
        return

    by_type: dict[str, list[Mismatch]] = {}
    for m in mismatches:
        by_type.setdefault(m.type, []).append(m)
    print("\nBy type:")
    for t, items in sorted(by_type.items(), key=lambda kv: -len(kv[1])):
        total = sum(m.delta_total for m in items)
        print(f"  {t:30s}  count={len(items):4d}  total_delta=£{total:+,.2f}")

    by_site: dict[str, float] = {}
    for m in mismatches:
        if m.type in ("wrong_tenant_price", "wrong_fb_price", "site_should_be_managed"):
            by_site[m.line.site_id] = by_site.get(m.line.site_id, 0) + abs(m.delta_total)
    if by_site:
        print("\nTop sites by abs £ exposure:")
        for sid, val in sorted(by_site.items(), key=lambda kv: -kv[1])[:10]:
            print(f"  site {sid}  £{val:,.2f}")


# ---------- CLI ----------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    bp = sub.add_parser(
        "build-master",
        help="Load FB cost file and/or per-tenant pricing Excels into master CSV",
    )
    bp.add_argument(
        "--fb-cost",
        default=None,
        help="Path to wide-form FB cost price file (.xlsx). Provides fb_price, retro, and per-site tenant prices.",
    )
    bp.add_argument(
        "--tenant-folder",
        default=None,
        help="Folder of per-tenant pricing .xlsx files. Overrides tenant_price for matching (site, product).",
    )
    bp.add_argument("--out", default="master_pricing.csv", help="Output master CSV path")
    bp.add_argument(
        "--valid-from",
        default=date.today().isoformat(),
        help="Effective date for the new prices (YYYY-MM-DD). Defaults to today.",
    )
    bp.add_argument(
        "--sites-out",
        default="sites.csv",
        help="Sites CSV to create/update with site_ids encountered.",
    )
    bp.add_argument(
        "--to-airtable",
        action="store_true",
        help="Also push the new rules to Airtable PricingRules, closing prior open rules at --valid-from.",
    )

    rp = sub.add_parser("reconcile", help="Reconcile an LWC weekly sales Excel")
    rp.add_argument("sales_file", help="LWC weekly sales .xlsx")
    rp.add_argument("--master", default="master_pricing.csv", help="Master pricing CSV (ignored if --use-airtable)")
    rp.add_argument("--sites", default="sites.csv", help="Sites CSV (ignored if --use-airtable)")
    rp.add_argument("--out", default=None, help="Mismatch report CSV (default: outputs/<sales-stem>__mismatches.csv)")
    rp.add_argument("--tolerance", type=float, default=0.01, help="Per-unit £ tenant-price tolerance")
    rp.add_argument("--fb-tolerance", type=float, default=0.05, help="Per-unit £ FB-price tolerance (rounding-noise threshold)")
    rp.add_argument(
        "--use-airtable",
        action="store_true",
        help="Load rules/sites from Airtable and push mismatches + file record back to Airtable.",
    )

    args = p.parse_args(argv)

    if args.cmd == "build-master":
        vf = _parse_date(args.valid_from)
        if vf is None:
            sys.exit(f"Could not parse --valid-from: {args.valid_from}")
            return 2
        build_master(
            out_csv=args.out,
            valid_from=vf,
            fb_cost_file=args.fb_cost,
            tenant_folder=args.tenant_folder,
            sites_csv=args.sites_out,
        )
        if args.to_airtable:
            from airtable_io import upsert_pricing_rules, upsert_products_with_retros
            new_rules = [r for r in load_master(args.out) if r.valid_from == vf]
            print(f"\nPushing {len(new_rules)} new rules to Airtable…")
            created, updated, closed = upsert_pricing_rules(new_rules, close_keys_at_date=vf)
            print(f"  Airtable: created={created} updated={updated} closed_prior={closed}")
            if args.fb_cost:
                # Push every product (including retro-only ones) with its retro_per_keg
                # so the retro reconciliation can find them all.
                _, _, fb_products = parse_fb_cost_file(args.fb_cost)
                pcreated, pupdated = upsert_products_with_retros(fb_products)
                print(f"  Products with retros: created={pcreated} updated={pupdated}")
        return 0

    if args.cmd == "reconcile":
        if args.use_airtable:
            from airtable_io import (
                load_rules_from_airtable,
                load_sites_from_airtable,
                upsert_file_record,
                write_mismatches,
            )
            print("Loading master from Airtable…")
            rules = load_rules_from_airtable()
            sites = load_sites_from_airtable()
        else:
            rules = load_master(args.master)
            if not rules:
                sys.exit(f"No rules loaded from {args.master}. Run build-master first.")
            sites = load_sites(args.sites) if args.sites else {}

        lines = parse_lwc_sales(args.sales_file)
        if not rules:
            sys.exit("No pricing rules loaded — refusing to reconcile.")
        attribute_siteless_lines(lines, sites)
        mismatches = reconcile_lines(lines, rules, sites, tolerance=args.tolerance, fb_tolerance=args.fb_tolerance)

        out_path = args.out
        if out_path is None:
            stem = Path(args.sales_file).stem
            out_path = str(Path("outputs") / f"{stem}__mismatches.csv")
        write_report(out_path, mismatches)
        print_summary(lines, mismatches)
        print(f"\nReport written to: {out_path}")

        if args.use_airtable:
            print("\nPushing to Airtable…")
            file_id = upsert_file_record(args.sales_file, supplier="LWC", line_count=len(lines))
            n = write_mismatches(mismatches, file_id)
            print(f"  Files row: {file_id}")
            print(f"  Mismatches inserted: {n}")
        return 0

    return 1


if __name__ == "__main__":
    try:
        _rc = main()
    except Exception as _e:
        # Airtable failures now raise AirtableError (instead of the old sys.exit).
        # Surface a concise one-line message + non-zero exit for the CLI rather
        # than a full traceback. Imported lazily — airtable_io is only loaded in
        # --use-airtable / --to-airtable modes.
        if isinstance(_e, LwcParseError):
            raise SystemExit(str(_e))
        from airtable_io import AirtableError
        if isinstance(_e, AirtableError):
            raise SystemExit(f"Airtable error: {_e}")
        raise
    raise SystemExit(_rc)
