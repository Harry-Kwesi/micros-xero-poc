"""Atlas adapter.

The message only says "Atlas" - the exact product, version and what it can
export are unknown, so the POC reads a generic end-of-day CSV export. Once the
real system is confirmed this file is replaced by an API or file-drop reader;
nothing downstream changes because it still returns a DailySummary.

CSV columns: business_date,location_ref,location_name,type,code,name,amount
type is one of SALE, DISCOUNT, SERVICE, TIP, TENDER, TAX, OVER_SHORT, CHECKS, GUESTS
"""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from ..model import DailySummary, Line, money

BUCKETS = {"SALE": "sales", "DISCOUNT": "discounts", "SERVICE": "service_charges",
           "TIP": "tips", "TENDER": "tenders"}


def read_atlas_csv(path: str | Path, currency: str = "SGD") -> list[DailySummary]:
    with open(path, newline="") as fh:
        return read_atlas_rows(csv.DictReader(fh), currency, str(path))


def read_atlas_text(text: str, currency: str = "SGD") -> list[DailySummary]:
    return read_atlas_rows(csv.DictReader(io.StringIO(text)), currency, "upload")


def read_atlas_rows(rows, currency: str = "SGD", path: str = "") -> list[DailySummary]:
    days: dict[tuple, DailySummary] = {}
    acc: dict[tuple, dict[str, dict[str, Line]]] = defaultdict(lambda: defaultdict(dict))
    if True:
        for row in rows:
            k = (row["location_ref"], row["business_date"])
            s = days.setdefault(k, DailySummary("atlas", row["location_ref"], row["location_name"],
                                                row["business_date"], currency))
            t, amt = row["type"].strip().upper(), money(row["amount"])
            if t in BUCKETS:
                key = f"{t[:3]}:{row['code']}"
                bucket = acc[k][BUCKETS[t]]
                if key in bucket:
                    bucket[key].amount += amt
                else:
                    bucket[key] = Line(key, row["name"], amt)
            elif t == "TAX":
                s.tax_collected += amt
            elif t == "OVER_SHORT":
                s.cash_over_short += amt
            elif t == "CHECKS":
                s.check_count += int(Decimal(row["amount"]))
            elif t == "GUESTS":
                s.guest_count += int(Decimal(row["amount"]))
            else:
                raise ValueError(f"unknown row type {t!r} in {path}")
    for k, s in days.items():
        for bucket, lines in acc[k].items():
            setattr(s, bucket, list(lines.values()))
    return list(days.values())
