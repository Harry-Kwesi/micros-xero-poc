"""OrderRestro adapter (stand-in POS for the proof of concept).

Reads OrderRestro's read-only end-of-day feed, added for this POC:
  GET {base}/api/v1/accounting-feed/locations
  GET {base}/api/v1/accounting-feed/daily-totals?branchId=...&date=YYYY-MM-DD
authenticated with a personal API key (Authorization: Bearer ordr_staff_...).

This plays the role the Simphony BI API plays in production: the connector
pulls each outlet's day, maps it, and posts it to Xero. Only this file knows
OrderRestro field names.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

from ..model import DailySummary, Line, money


class OrderRestroClient:
    def __init__(self, base_url: str | None = None, api_key: str | None = None, timeout: int = 30):
        self.base = (base_url or os.getenv("ORDERRESTRO_URL", "http://localhost:4000")).rstrip("/")
        self.key = api_key or os.getenv("ORDERRESTRO_API_KEY")
        if not self.key:
            raise RuntimeError("Set ORDERRESTRO_API_KEY (Settings > API Keys > Personal API keys in OrderRestro)")
        self.timeout = timeout

    def _get(self, path: str, **params) -> object:
        url = f"{self.base}/api/v1/accounting-feed/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.key}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.load(resp)

    def locations(self) -> list[dict]:
        return self._get("locations")

    def daily_totals(self, branch_id: str, date: str) -> dict:
        return self._get("daily-totals", branchId=branch_id, date=date)


def parse_daily_totals(j: dict) -> DailySummary:
    s = DailySummary(
        source="orderrestro",
        location_ref=j["branch"]["id"],
        location_name=j["branch"]["name"],
        business_date=j["businessDate"],
        currency=j["currency"],
    )
    # Category ids differ between installs, so map by category name.
    s.sales = [Line(f"CAT:{x['name']}", x["name"], money(x["amount"])) for x in j["sales"]]
    s.discounts = [Line(f"DIS:{x['code']}", x["name"], money(x["amount"])) for x in j["discounts"]]
    for key, name, field in (("SVC:SERVICE", "Service charge", "serviceCharge"),
                             ("SVC:DELIVERY", "Delivery fees", "deliveryFees")):
        if money(j[field]):
            s.service_charges.append(Line(key, name, money(j[field])))
    if money(j["tips"]):
        s.tips = [Line("TIP:ALL", "Tips", money(j["tips"]))]
    s.tenders = [Line(f"PAY:{x['code']}", x["name"], money(x["amount"])) for x in j["payments"]]
    s.refunds = [Line(f"PAY:{x['code']}", x["name"], money(x["amount"])) for x in j.get("refunds", [])]
    s.tax_collected = money(j["taxCollected"])
    s.cash_over_short = money(j["cashVariance"] or 0)
    s.check_count = j["bills"]
    s.guest_count = j["guests"]
    return s
