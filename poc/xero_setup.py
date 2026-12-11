"""Check (and optionally prepare) a Xero organisation for this connector.

    python3 -m poc.xero_setup            # report only, changes nothing
    python3 -m poc.xero_setup --create   # also add missing accounts and tracking options

Reads XERO_CLIENT_ID / XERO_CLIENT_SECRET like the connector does. It checks:
- which organisation the credentials reach;
- that a sales tax rate matching the mapping's rate (9% GST) exists;
- that every account code in the mapping exists, and is a sensible type;
- that the "Location" tracking category has an option for every outlet.

--create adds missing accounts and tracking options. It never changes or
deletes anything that already exists. Meant for a Xero demo company; on a real
organisation, agree the chart of accounts with the accountant first.
"""
from __future__ import annotations

import argparse
import re
import sys

from .server import load_cfg
from .xero import XeroClient

# Section of mapping.json -> Xero account type for accounts the tool creates.
SECTION_TYPES = {
    "sales": "REVENUE", "discounts": "REVENUE", "service_charges": "REVENUE", "refunds": "REVENUE",
    "tenders": "CURRENT", "tips": "CURRLIAB", "cash_over_short": "EXPENSE",
}
# Types that make sense for each section when the code already exists.
OK_TYPES = {
    "REVENUE": {"REVENUE", "SALES", "OTHERINCOME", "DIRECTCOSTS"},
    "CURRENT": {"CURRENT", "CURRLIAB", "BANK", "LIABILITY"},
    "CURRLIAB": {"CURRLIAB", "LIABILITY", "CURRENT"},
    "EXPENSE": {"EXPENSE", "OVERHEADS", "DIRECTCOSTS", "OTHERINCOME", "REVENUE", "CURRLIAB"},
}
# Words too generic to tell two accounts apart.
GENERIC = {"payable", "clearing", "income", "account", "accounts", "liability", "expense", "revenue", "other"}


def same_purpose(existing: str, wanted: str) -> bool:
    """Does the account already in Xero look like the one the mapping means?

    'Sales' fits 'Sales - Food' and 'Rounding' fits 'POS Rounding', but
    'Employee Tax Payable' does not fit 'Tips Payable to Staff'.
    """
    words = lambda n: {w for w in re.findall(r"[a-z]+", n.lower()) if len(w) > 3 and w not in GENERIC}
    return bool(words(existing) & words(wanted))


def wanted_accounts(cfg: dict) -> dict[str, tuple[str, str]]:
    """account code -> (name, type) for every code the mapping can post to."""
    out: dict[str, tuple[str, str]] = {}

    def add(code, name, typ):
        if code and str(code) not in out:
            low = (name or "").lower()
            if "liability" in low or "payable" in low:
                typ = "CURRLIAB"
            out[str(code)] = (name or f"POS {code}", typ)

    for section, typ in SECTION_TYPES.items():
        block = cfg.get(section) or {}
        if "account" in block:                      # single-entry sections (cash_over_short)
            add(block["account"], block.get("label"), typ)
            continue
        for entry in block.values():
            if isinstance(entry, dict) and "account" in entry:
                add(entry["account"], entry.get("label"), typ)
    post = cfg.get("posting", {})
    add(post.get("rounding_account"), "POS Rounding", "EXPENSE")
    add("096", "GrabFood Clearing", "CURRENT")   # what the dashboard suggests when mapping GrabFood
    return out


def outlet_names(cfg: dict) -> list[str]:
    return sorted({loc["tracking_option"] for loc in cfg.get("locations", {}).values()
                   if isinstance(loc, dict) and loc.get("tracking_option")})


def main(argv=None, xero: XeroClient | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--create", action="store_true", help="add missing accounts and tracking options")
    args = p.parse_args(argv)

    xero = xero or XeroClient()
    if not (xero.client_id and xero.client_secret):
        print("XERO_CLIENT_ID / XERO_CLIENT_SECRET are not set (see /etc/micros-xero-poc.env).")
        return 2
    cfg, problems = load_cfg(), 0

    org = xero.request("GET", "Organisation")["Organisations"][0]
    print(f"Connected to: {org.get('Name')}  ({org.get('CountryCode')}, {org.get('BaseCurrency')})")
    if org.get("BaseCurrency") != "SGD":
        print("  note: not an SGD organisation; amounts post as plain numbers in its own currency.")

    rate = float(cfg.get("tax", {}).get("rate", 0.09)) * 100
    try:
        print(f"Sales tax {rate:g}%: TaxType {xero.sales_tax_type(rate)}")
    except RuntimeError as e:
        problems += 1
        print(f"Sales tax {rate:g}%: MISSING. {e}")

    accounts = {a["Code"]: a for a in xero.request("GET", "Accounts")["Accounts"] if a.get("Code")}
    print("\nAccounts the mapping posts to:")
    for code, (name, typ) in sorted(wanted_accounts(cfg).items()):
        have = accounts.get(code)
        if have:
            type_ok = have.get("Type") in OK_TYPES.get(typ, {typ}) and have.get("Status") == "ACTIVE"
            name_ok = same_purpose(have.get("Name", ""), name)
            ok = type_ok and name_ok
            if not ok:
                problems += 1
            why = "" if ok else (f"; the mapping uses it for '{name}'" + ("" if name_ok else
                  ", which looks like a different account: give the mapping a free code"))
            print(f"  {'ok ' if ok else 'CHECK'} {code:<6} exists as '{have.get('Name')}'"
                  f" ({have.get('Type')}, {have.get('Status')}){why}")
        elif args.create:
            body = {"Code": code, "Name": name, "Type": typ}
            if typ in ("CURRENT", "CURRLIAB"):
                body["TaxType"] = "NONE"
            try:
                xero.request("PUT", "Accounts", body)
                print(f"  new {code:<6} created '{name}' ({typ})")
            except RuntimeError as e:
                problems += 1
                print(f"  FAIL {code:<6} could not create '{name}': {e}")
        else:
            problems += 1
            print(f"  MISSING {code:<6} '{name}' ({typ})")

    cat_name = cfg.get("posting", {}).get("tracking_category", "Location")
    cats = xero.request("GET", "TrackingCategories")["TrackingCategories"]
    cat = next((c for c in cats if c.get("Name") == cat_name), None)
    print(f"\nTracking category '{cat_name}':")
    if not cat and args.create:
        try:
            cat = xero.request("PUT", "TrackingCategories", {"Name": cat_name})["TrackingCategories"][0]
            cat.setdefault("Options", [])
            print("  created")
        except RuntimeError as e:
            problems += 1
            print(f"  could not create it ({e}).\n  Xero allows two active tracking categories; either archive"
                  " one in Xero, or set XERO_NO_TRACKING=1 to post without tracking.")
    if cat:
        have = {o.get("Name") for o in cat.get("Options", [])}
        for name in outlet_names(cfg):
            if name in have:
                print(f"  ok  {name}")
            elif args.create:
                xero.request("PUT", f"TrackingCategories/{cat['TrackingCategoryID']}/Options", {"Name": name})
                print(f"  new {name}")
            else:
                problems += 1
                print(f"  MISSING option {name}")
    elif not args.create:
        problems += 1
        print("  MISSING (run with --create, or set XERO_NO_TRACKING=1)")

    print("\nAll set: posting should work." if not problems else
          f"\n{problems} thing(s) to fix" + ("" if args.create else "; --create adds missing accounts and tracking."))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
