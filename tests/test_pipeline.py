import json
import unittest
from decimal import Decimal
from pathlib import Path

from poc.model import DailySummary, Line
from poc.sources.atlas import read_atlas_csv
from poc.sources.simphony import MockSimphonyBI, parse_bi_payloads
from poc.transform import build_journal

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config/mapping.json").read_text())
D = Decimal


def total(r):
    return sum((l.amount for l in r.lines), D("0"))


class TestSimphony(unittest.TestCase):
    def test_mock_is_deterministic(self):
        m = MockSimphonyBI()
        self.assertEqual(m.fetch_day("1001", "2026-12-01"), m.fetch_day("1001", "2026-12-01"))

    def test_every_day_balances(self):
        m = MockSimphonyBI()
        for loc in ("1001", "1002"):
            for day in range(1, 29):
                s = parse_bi_payloads(m.fetch_day(loc, f"2026-11-{day:02d}"))
                self.assertEqual(s.total_tenders, s.expected_tenders)
                r = build_journal(s, CFG)
                self.assertTrue(r.ok, r.errors)
                self.assertEqual(total(r), 0)
                self.assertEqual(r.debits, r.credits)

    def test_sums_across_revenue_centres(self):
        p = MockSimphonyBI().fetch_day("1002", "2026-12-01")
        s = parse_bi_payloads(p)
        raw = sum(D(str(g["slsTtl"])) for rvc in p["major_groups"]["revenueCenters"] for g in rvc["majorGroups"])
        self.assertEqual(s.gross_sales, raw)
        self.assertEqual(len(s.sales), 3)   # one line per major group, not per RVC


class TestTransform(unittest.TestCase):
    def summary(self, tenders, over_short="0"):
        s = DailySummary("simphony", "1001", "Tanjong Pagar", "2026-12-01", "SGD")
        s.sales = [Line("MG:1", "Food", D("100.00"))]
        s.tenders = [Line(k, k, D(a)) for k, a in tenders]
        s.cash_over_short = D(over_short)
        return s

    def test_unmapped_tender_blocks_posting(self):
        r = build_journal(self.summary([("TMED:99", "100.00")]), CFG)
        self.assertFalse(r.ok)
        self.assertIsNone(r.payload)

    def test_small_difference_goes_to_rounding(self):
        r = build_journal(self.summary([("TMED:20", "100.02")]), CFG)
        self.assertTrue(r.ok)
        self.assertEqual(total(r), 0)
        self.assertEqual(r.lines[-1].account, CFG["posting"]["rounding_account"])

    def test_large_difference_blocks(self):
        r = build_journal(self.summary([("TMED:20", "90.00")]), CFG)
        self.assertFalse(r.ok)

    def test_cash_short_hits_over_short_account(self):
        r = build_journal(self.summary([("TMED:10", "100.00")], over_short="-3.00"), CFG)
        self.assertTrue(r.ok)
        cash = next(l for l in r.lines if l.source_key == "TMED:10")
        self.assertEqual(cash.amount, D("97.00"))
        self.assertEqual(total(r), 0)

    def test_payload_shape(self):
        r = build_journal(self.summary([("TMED:20", "100.00")]), CFG)
        mj = r.payload["ManualJournals"][0]
        self.assertEqual(mj["Status"], "DRAFT")
        self.assertEqual(mj["LineAmountTypes"], "Inclusive")
        self.assertEqual(mj["JournalLines"][0]["Tracking"][0]["Option"], "Tanjong Pagar")
        self.assertEqual(r.idempotency_key, "pos-simphony-1001-2026-12-01")


class TestAtlas(unittest.TestCase):
    def test_reads_sample(self):
        days = read_atlas_csv(ROOT / "sample_data/atlas/eod_export.csv")
        self.assertEqual(len(days), 2)
        d1 = next(d for d in days if d.business_date == "2026-12-08")
        self.assertEqual(d1.gross_sales, D("3430.70"))
        self.assertEqual(d1.check_count, 142)


if __name__ == "__main__":
    unittest.main()
