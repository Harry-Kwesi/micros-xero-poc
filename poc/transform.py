"""DailySummary -> balanced Xero manual journal.

Sign convention (Xero ManualJournal): positive LineAmount = debit,
negative = credit. Lines are tax-inclusive ("Inclusive"), so Xero splits GST
out of the sales lines itself and the GST lands on the GST return (F5).

  Dr  Tender clearing accounts (cash adjusted for over/short)
  Dr  Discounts & comps
  Cr  Sales by category
  Cr  Service charge income
  Cr  Tips payable
  Dr/Cr Cash over/short, rounding
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .model import DailySummary, money


class MappingError(Exception):
    pass


@dataclass
class JournalLine:
    account: str
    amount: Decimal
    description: str
    tax_type: str = "NONE"
    source_key: str = ""


@dataclass
class JournalResult:
    summary: DailySummary
    lines: list[JournalLine] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    payload: dict | None = None

    @property
    def ok(self):
        return not self.errors

    @property
    def idempotency_key(self):
        s = self.summary
        return f"pos-{s.source}-{s.location_ref}-{s.business_date}"

    @property
    def debits(self):
        return sum((l.amount for l in self.lines if l.amount > 0), Decimal("0"))

    @property
    def credits(self):
        return -sum((l.amount for l in self.lines if l.amount < 0), Decimal("0"))


def _lookup(section: dict, key: str):
    return section.get(key) or section.get("*")


def build_journal(s: DailySummary, cfg: dict) -> JournalResult:
    r = JournalResult(s)
    post = cfg["posting"]
    loc_key = f"{s.source}:{s.location_ref}"
    # Exact id first; then by outlet name, for POS systems whose ids differ per install.
    loc = cfg["locations"].get(loc_key) or cfg["locations"].get(f"{s.source}:{s.location_name}")
    if not loc:
        r.errors.append(f"Location {loc_key} ({s.location_name}) is not mapped to a Xero tracking option")

    def add(section_name, line, sign, default_tax="NONE"):
        m = _lookup(cfg[section_name], line.key)
        if not m:
            r.errors.append(f"Unmapped {section_name[:-1].replace('_', ' ')} '{line.name}' ({line.key}) "
                            f"= {line.amount} - add it to config/mapping.json")
            return
        r.lines.append(JournalLine(m["account"], sign * line.amount, f"{m['label']} ({line.name})",
                                   m.get("tax_type", default_tax), line.key))

    for l in s.sales:
        add("sales", l, -1)
    for l in s.discounts:
        add("discounts", l, +1)
    for l in s.service_charges:
        add("service_charges", l, -1)
    for l in s.tips:
        add("tips", l, -1)

    os_cfg = cfg["cash_over_short"]
    for l in s.tenders:
        m = _lookup(cfg["tenders"], l.key)
        if not m:
            r.errors.append(f"Unmapped tender '{l.name}' ({l.key}) = {l.amount} - add it to config/mapping.json")
            continue
        amt = l.amount
        if l.key in os_cfg["cash_tender"] and s.cash_over_short:
            amt += s.cash_over_short   # bank the cash actually counted
        r.lines.append(JournalLine(m["account"], amt, f"{m['label']} ({l.name})", "NONE", l.key))
    for l in s.refunds:   # Dr sales returns (GST reversed), Cr the tender the money went back on
        m, t = _lookup(cfg.get("refunds", {}), l.key), _lookup(cfg["tenders"], l.key)
        if not (m and t):
            r.errors.append(f"Unmapped refund '{l.name}' ({l.key}) = {l.amount} - add it to config/mapping.json")
            continue
        r.lines.append(JournalLine(m["account"], l.amount, f"{m['label']} ({l.name})", m.get("tax_type", "NONE"), "REFUND"))
        r.lines.append(JournalLine(t["account"], -l.amount, f"{t['label']} refunded ({l.name})", "NONE", l.key))
    if s.cash_over_short:
        r.lines.append(JournalLine(os_cfg["account"], -s.cash_over_short, os_cfg["label"], "NONE", "OVER_SHORT"))

    # Balance check: tenders received vs what was sold
    diff = money(sum((l.amount for l in r.lines), Decimal("0")))
    tol = Decimal(post["rounding_tolerance"])
    if diff and not r.errors:
        if abs(diff) <= tol:
            r.lines.append(JournalLine(post["rounding_account"], -diff, "POS rounding", "NONE", "ROUNDING"))
            r.warnings.append(f"Payments and sales differ by {diff}; posted to rounding account {post['rounding_account']}")
        else:
            r.errors.append(f"Payments ({s.total_tenders}) don't match sales ({s.expected_tenders}); "
                            f"difference {diff} is above the {tol} tolerance")

    # GST sanity check: what Xero will extract from the taxable lines vs what the POS says it collected
    tax = cfg["tax"]
    rate = Decimal(tax["rate"])
    taxable = sum((-l.amount for l in r.lines if l.tax_type != "NONE"), Decimal("0"))
    implied = money(taxable * rate / (1 + rate))
    if s.tax_collected and abs(implied - s.tax_collected) > Decimal("0.10"):
        r.warnings.append(f"{tax['name']} check: POS reports {s.tax_collected}, Xero will calculate ~{implied}")

    if r.ok:
        r.payload = to_xero_payload(r, cfg, loc)
    return r


def to_xero_payload(r: JournalResult, cfg: dict, loc: dict) -> dict:
    post, s = cfg["posting"], r.summary
    tracking = [{"Name": post["tracking_category"], "Option": loc["tracking_option"]}]
    return {"ManualJournals": [{
        "Narration": post["narration"].format(location=s.location_name, date=s.business_date),
        "Date": s.business_date,
        "Status": post["status"],
        "LineAmountTypes": post["line_amount_types"],
        "ShowOnCashBasisReports": True,
        "JournalLines": [{
            "LineAmount": float(l.amount),
            "AccountCode": l.account,
            "TaxType": l.tax_type,
            "Description": l.description,
            "Tracking": tracking,
        } for l in r.lines],
    }]}
