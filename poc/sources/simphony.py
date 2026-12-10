"""Oracle MICROS Simphony adapter.

Simphony exposes end-of-day data through the Simphony Business Intelligence
(BI) API: POST {host}/bi/v1/{orgShortName}/<endpoint> with {"locRef", "busDt"}.

POC STATUS
- `MockSimphonyBI` returns payloads modelled on the BI API daily-totals
  endpoints so the whole pipeline can run without a live tenant.
- `SimphonyBIClient` is the real HTTP client. The endpoint names and response
  fields used here MUST be verified against the customer's Simphony version and
  the Oracle BI API reference during scoping (see README "Open questions").
- `parse_bi_payloads` turns the payloads into a DailySummary. It is the only
  place that knows about Simphony field names.
"""
from __future__ import annotations

import hashlib
import json
import random
import urllib.request
from decimal import Decimal

from ..model import DailySummary, Line, money

ENDPOINTS = {
    "operations": "getOperationsDailyTotals",
    "major_groups": "getMajorGroupDailyTotals",       # verify name in scoping
    "tenders": "getTenderMediaDailyTotals",
    "discounts": "getDiscountDailyTotals",
    "service_charges": "getServiceChargeDailyTotals",
    "taxes": "getTaxDailyTotals",
}


class SimphonyBIClient:
    """Live client. Auth is an OIDC bearer token issued for a BI API account
    created by the customer in Simphony EMC (token acquisition is out of POC
    scope; pass a token in)."""

    def __init__(self, host: str, org: str, token: str, timeout: int = 30):
        self.base = f"{host.rstrip('/')}/bi/v1/{org}"
        self.token = token
        self.timeout = timeout

    def _post(self, endpoint: str, body: dict) -> dict:
        req = urllib.request.Request(
            f"{self.base}/{endpoint}",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.load(resp)

    def fetch_day(self, loc_ref: str, bus_dt: str) -> dict:
        body = {"locRef": loc_ref, "busDt": bus_dt}
        return {k: self._post(ep, body) for k, ep in ENDPOINTS.items()}


class MockSimphonyBI:
    """Deterministic fake tenant: same location + date always gives the same
    numbers, so runs are repeatable and idempotency can be demonstrated."""

    LOCATIONS = {
        "1001": {"name": "Tanjong Pagar", "rvcs": [(1, "Restaurant"), (2, "Bar")]},
        "1002": {"name": "Holland Village", "rvcs": [(1, "Restaurant"), (2, "Bar"), (3, "Terrace")]},
    }
    MAJOR_GROUPS = [(1, "Food"), (2, "Soft Drinks"), (3, "Alcohol")]
    TENDERS = [(10, "Cash"), (20, "Visa/Mastercard"), (30, "Amex"), (40, "Gift Card"), (50, "NETS"), (60, "PayNow")]

    def fetch_day(self, loc_ref: str, bus_dt: str) -> dict:
        if loc_ref not in self.LOCATIONS:
            raise KeyError(f"unknown locRef {loc_ref}")
        seed = int(hashlib.sha256(f"{loc_ref}|{bus_dt}".encode()).hexdigest()[:12], 16)
        rnd = random.Random(seed)
        loc = self.LOCATIONS[loc_ref]
        ops, mgs, tms, dscs, svcs, taxes = [], [], [], [], [], []
        for rvc_num, rvc_name in loc["rvcs"]:
            is_bar = rvc_name == "Bar"
            weights = (0.15, 0.15, 0.70) if is_bar else (0.65, 0.12, 0.23)
            base = rnd.uniform(1800, 4200) if not is_bar else rnd.uniform(900, 2600)
            groups = [{"mjrGrpNum": n, "name": nm, "slsTtl": float(money(base * w * rnd.uniform(0.85, 1.15)))}
                      for (n, nm), w in zip(self.MAJOR_GROUPS, weights)]
            sales = sum(Decimal(str(g["slsTtl"])) for g in groups)
            disc = money(sales * Decimal(str(rnd.uniform(0.01, 0.05))))
            # Singapore "++" pricing: 10% service charge, then 9% GST on food + service.
            # Amounts here are GST-inclusive; GST collected is the 9/109 fraction.
            svc = money((sales - disc) * Decimal("0.10"))
            tips = Decimal("0") if is_bar else money(rnd.uniform(0, 40))
            vat = money((sales - disc + svc) * 9 / 109)
            total = sales - disc + svc + tips
            share = lambda lo, hi: money(total * Decimal(str(rnd.uniform(lo, hi))))
            cash, amex, gift = share(0.03, 0.08), share(0.04, 0.10), share(0.0, 0.02)
            nets, paynow = share(0.10, 0.20), share(0.08, 0.16)
            card = total - cash - amex - gift - nets - paynow
            checks = rnd.randint(60, 220)
            ops.append({"rvcNum": rvc_num, "rvcName": rvc_name, "chkCnt": checks,
                        "gstCnt": int(checks * rnd.uniform(1.4, 2.6)),
                        "overShortTtl": float(money(rnd.choice([0, 0, 0, -1, 1]) * rnd.uniform(0, 8)))})
            mgs.append({"rvcNum": rvc_num, "majorGroups": groups})
            tms.append({"rvcNum": rvc_num, "tenderMedias": [
                {"tmedNum": n, "name": nm, "ttl": float(a), "cnt": rnd.randint(5, 120)}
                for (n, nm), a in zip(self.TENDERS, (cash, card, amex, gift, nets, paynow)) if a]})
            dscs.append({"rvcNum": rvc_num, "discounts": [
                {"dscNum": 1, "name": "Staff / Comp", "ttl": float(disc)}]})
            svc_rows = [{"svcChgNum": 1, "name": "Service Charge 10%", "ttl": float(svc), "isTip": False}]
            if tips:
                svc_rows.append({"svcChgNum": 2, "name": "Charged Tips", "ttl": float(tips), "isTip": True})
            svcs.append({"rvcNum": rvc_num, "serviceCharges": svc_rows})
            taxes.append({"rvcNum": rvc_num, "taxes": [{"taxNum": 1, "name": "GST 9%", "taxCollTtl": float(vat)}]})
        wrap = lambda rows: {"locRef": loc_ref, "busDt": bus_dt, "curr": "SGD", "revenueCenters": rows}
        return {"operations": wrap(ops), "major_groups": wrap(mgs), "tenders": wrap(tms),
                "discounts": wrap(dscs), "service_charges": wrap(svcs), "taxes": wrap(taxes),
                "_location_name": loc["name"]}


def _agg(payload: dict, list_key: str, num_key: str, prefix: str, amt_key: str = "ttl", where=None):
    """Sum rows across revenue centres, keyed by POS object number."""
    out: dict[str, Line] = {}
    for rvc in payload.get("revenueCenters", []):
        for row in rvc.get(list_key, []):
            if where and not where(row):
                continue
            key = f"{prefix}:{row[num_key]}"
            amt = money(row[amt_key])
            if key in out:
                out[key].amount += amt
            else:
                out[key] = Line(key, row["name"], amt)
    return [l for l in out.values() if l.amount]


def parse_bi_payloads(p: dict, location_name: str | None = None) -> DailySummary:
    ops = p["operations"]
    s = DailySummary(
        source="simphony",
        location_ref=str(ops["locRef"]),
        location_name=location_name or p.get("_location_name") or str(ops["locRef"]),
        business_date=ops["busDt"],
        currency=ops.get("curr", "SGD"),
    )
    s.sales = _agg(p["major_groups"], "majorGroups", "mjrGrpNum", "MG", "slsTtl")
    s.discounts = _agg(p["discounts"], "discounts", "dscNum", "DSC")
    s.service_charges = _agg(p["service_charges"], "serviceCharges", "svcChgNum", "SVC",
                             where=lambda r: not r.get("isTip"))
    s.tips = _agg(p["service_charges"], "serviceCharges", "svcChgNum", "SVC",
                  where=lambda r: r.get("isTip"))
    s.tenders = _agg(p["tenders"], "tenderMedias", "tmedNum", "TMED")
    s.tax_collected = sum((money(t["taxCollTtl"]) for r in p["taxes"]["revenueCenters"]
                           for t in r["taxes"]), Decimal("0"))
    for r in ops["revenueCenters"]:
        s.check_count += r.get("chkCnt", 0)
        s.guest_count += r.get("gstCnt", 0)
        s.cash_over_short += money(r.get("overShortTtl", 0))
    return s
