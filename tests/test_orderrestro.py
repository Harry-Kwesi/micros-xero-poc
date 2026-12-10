import json
import unittest
from decimal import Decimal
from pathlib import Path

from poc.sources.orderrestro import parse_daily_totals
from poc.transform import build_journal

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config/mapping.json").read_text())
FEED = json.loads((ROOT / "sample_data/orderrestro/daily-totals.json").read_text())


class TestOrderRestro(unittest.TestCase):
    def test_parses_real_feed(self):
        s = parse_daily_totals(FEED)
        self.assertEqual(s.location_name, "Holland Village")
        self.assertEqual(s.total_tenders, Decimal(FEED["check"]["receivedPayments"]))
        self.assertEqual(s.expected_tenders, s.total_tenders)
        self.assertEqual({l.key for l in s.sales}, {"CAT:Food", "CAT:Soft Drinks", "CAT:Alcohol"})

    def test_grabfood_paid_as_other_is_held_until_mapped(self):
        s = parse_daily_totals(FEED)
        r = build_journal(s, CFG)
        self.assertFalse(r.ok)
        self.assertIn("PAY:OTHER", r.errors[0])
        cfg = json.loads(json.dumps(CFG))
        cfg["tenders"]["PAY:OTHER"] = {"account": "096", "label": "GrabFood Clearing"}
        r = build_journal(s, cfg)
        self.assertTrue(r.ok, r.errors)
        self.assertEqual(r.debits, r.credits)
        self.assertEqual(r.payload["ManualJournals"][0]["JournalLines"][0]["Tracking"][0]["Option"], "Holland Village")
        self.assertEqual(r.warnings, [])  # GST cross-check agrees with the POS

    def test_refund_reverses_sale_and_tender(self):
        feed = json.loads(json.dumps(FEED))
        feed["refunds"] = [{"code": "CARD", "name": "CARD", "amount": "10.90", "count": 1}]
        cfg = json.loads(json.dumps(CFG))
        cfg["tenders"]["PAY:OTHER"] = {"account": "096", "label": "GrabFood Clearing"}
        r = build_journal(parse_daily_totals(feed), cfg)
        self.assertTrue(r.ok, r.errors)
        self.assertEqual(r.debits, r.credits)
        self.assertTrue(any(l.source_key == "REFUND" and l.amount == Decimal("10.90") for l in r.lines))


if __name__ == "__main__":
    unittest.main()
