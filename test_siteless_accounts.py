"""Tenant lines LWC sends with no SITE ID, priced against the right pub (22 Dec 2026).

LWC moved the Rose & Crown (802) and the Wheatsheaf, Houghton (814) to new
accounts in December 2026 and left SITE ID at 0, so two weeks of their lines
were not price-checked. Robin Price (LWC, 16 Dec 2026): the pub is in column I
(DEL NAME). Rows below are from the 14.12.26 - 20.12.26 sales report.

    python test_siteless_accounts.py
"""

import json
import re
import sys
from datetime import date

import hub_notify
from reconcile import InvoiceLine, Rule, attribute_siteless_lines, reconcile_lines
from summary import build_summary, render_summary_html

SITES = {
    "802": {"name": "T/A ROSE AND CROWN", "status": "tenanted", "account_no": "FR0754"},
    "808": {"name": "COLLIERY INN", "status": "tenanted", "account_no": ""},
    "814": {"name": "THE WHEATSHEAF HOUGHTON", "status": "tenanted", "account_no": "FW0808"},
    "834": {"name": "T/A THE RAILWAY CROSSINGS", "status": "tenanted", "account_no": "FR0758"},
    "835": {"name": "THE RAILWAY SPENNYMOOR", "status": "tenanted", "account_no": "FK1007"},
    "839": {"name": "T/A THE WHEATSHEAF CHILTON", "status": "tenanted", "account_no": "FL0804"},
}


def _line(acct, outlet, del_name, code="15530004", unit=140.99, inv="1", site="0", qty=1):
    return InvoiceLine(site_id=site, site_name=outlet, product_code=code, product_desc="KEG",
                       invoice_no=inv, invoice_date=date(2026, 12, 18), qty=qty, unit_price=unit,
                       master_price=100.0, diff_master=(unit - 100.0) * qty,
                       account_no=acct, del_name=del_name)


def _wheatsheaf(**kw):
    return _line("FT1086", "TINKERPUB LTD T/A WHEATSHEAF", "TINKERSPUB LTD", inv="3571255", **kw)


def _rose(**kw):
    return _line("FR0788", "SAMSONS CONVERSION LTD", "ROSE AND CROWN", inv="3562036", **kw)


def test_known_accounts():
    lines = [_wheatsheaf(), _rose()]
    assert attribute_siteless_lines(lines, SITES) == 2
    assert [(l.site_id, l.site_from) for l in lines] == [("814", "account"), ("802", "account")]


def test_stored_account_then_del_name():
    lines = [
        _line("FK1007", "", "KAYES ENTERTAINMENT LTD"),   # stored on site 835
        _line("FX0001", "NEW CO LTD", "ROSE AND CROWN"),  # one pub has this name
    ]
    attribute_siteless_lines(lines, SITES)
    assert [(l.site_id, l.site_from) for l in lines] == [("835", "account"), ("802", "del_name")]


def test_no_guessing():
    lines = [
        _line("FX0001", "", "THE WHEATSHEAF"),   # two of them
        _line("FX0002", "", "THE RAILWAY"),      # two of them
        _line("FX0003", "", "TINKERSPUB LTD"),   # a tenant, not a pub
        _line("FX0004", "", "ROSE AND CROWN HULL"),  # a word our pub does not have
        _line("FX0005", "", ""),
        _line("FF1031", "", "ROSE AND CROWN", unit=100.0),  # FB's own account: not the tenant's
    ]
    assert attribute_siteless_lines(lines, SITES) == 0
    assert {l.site_id for l in lines} == {"0"}
    ms = reconcile_lines(lines, [], SITES)
    assert [m.type for m in ms] == ["line_without_site"] * 5


def test_lwc_site_id_wins_and_unknown_site_is_not_invented():
    lines = [_wheatsheaf(site="808")]
    assert attribute_siteless_lines(lines, SITES) == 0 and lines[0].site_id == "808"
    lines = [_wheatsheaf()]
    assert attribute_siteless_lines(lines, {"802": SITES["802"]}) == 0
    assert lines[0].site_id == "0"


def test_priced_listed_and_in_the_email():
    rules = [Rule(site_id="814", product_code="15530004", product_desc="KEG", tenant_price=145.0,
                  fb_price=100.0, retro_pct=0.0, valid_from=None, valid_to=None, source="t")]
    lines = [_wheatsheaf(qty=2)]
    attribute_siteless_lines(lines, SITES)
    ms = reconcile_lines(lines, rules, SITES)
    assert [m.type for m in ms] == ["wrong_tenant_price"]
    assert round(ms[0].delta_total, 2) == -8.02

    s = build_summary("wk.xlsx", lines, ms, SITES, {"802", "814"})
    assert [m.site_id for m in s.missing_sites] == ["802"]  # 814 did buy
    assert s.lines_without_site == []
    assert [(a.account_no, a.site_id, a.line_count) for a in s.attributed_accounts] == [("FT1086", "814", 1)]
    html = render_summary_html(s)
    assert "Accounts with no site ID, pub found" in html
    cfg = json.loads(re.search(
        r'<script id="findings-config" type="application/json">(.*?)</script>', html, re.S).group(1))
    assert cfg["email"]["account_site_ids"] == [
        {"account": "FT1086", "site": "814", "site_name": "THE WHEATSHEAF HOUGHTON"}]
    assert cfg["email"]["siteless_lines"] == []
    assert hub_notify.lwc_payload("w", "h", lines, {})["ordered"] == ["814"]


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}: {e!r}")
    sys.exit(1 if failed else 0)
