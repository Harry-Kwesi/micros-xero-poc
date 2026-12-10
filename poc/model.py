"""Source-neutral daily summary. Every POS adapter produces one of these per
location per business date; the Xero side only ever sees this shape."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Line:
    key: str            # stable POS identifier, e.g. "MG:1" or "TMED:20"
    name: str           # human label from the POS
    amount: Decimal     # tax-inclusive (gross) amount, positive


@dataclass
class DailySummary:
    source: str                 # "simphony" | "atlas"
    location_ref: str
    location_name: str
    business_date: str          # YYYY-MM-DD
    currency: str
    sales: list[Line] = field(default_factory=list)            # by category, gross
    discounts: list[Line] = field(default_factory=list)        # gross, positive
    service_charges: list[Line] = field(default_factory=list)  # gross, positive
    tips: list[Line] = field(default_factory=list)             # owed to staff
    tenders: list[Line] = field(default_factory=list)          # payments taken
    refunds: list[Line] = field(default_factory=list)          # money given back, keyed by tender
    tax_collected: Decimal = Decimal("0")                      # as reported by POS
    cash_over_short: Decimal = Decimal("0")                    # + over, - short
    check_count: int = 0
    guest_count: int = 0

    @staticmethod
    def _sum(lines):
        return sum((l.amount for l in lines), Decimal("0"))

    @property
    def gross_sales(self):
        return self._sum(self.sales)

    @property
    def total_discounts(self):
        return self._sum(self.discounts)

    @property
    def total_service(self):
        return self._sum(self.service_charges)

    @property
    def total_tips(self):
        return self._sum(self.tips)

    @property
    def total_tenders(self):
        return self._sum(self.tenders)

    @property
    def expected_tenders(self):
        """What payments *should* add up to given what was sold."""
        return self.gross_sales - self.total_discounts + self.total_service + self.total_tips
