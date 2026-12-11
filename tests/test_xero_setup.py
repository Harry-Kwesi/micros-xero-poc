import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest import mock

from poc import xero_setup
from poc.xero import XeroClient


class FakeXero(XeroClient):
    """Answers the Accounting API calls the connector makes, from memory."""

    def __init__(self, accounts=(), rates=None, cats=None):
        super().__init__(client_id="id", client_secret="secret")
        self.accounts = [dict(a) for a in accounts]
        self.rates = rates if rates is not None else [
            {"TaxType": "OUTPUT", "EffectiveRate": "10", "Status": "ACTIVE", "CanApplyToRevenue": True},
            {"TaxType": "TAX003", "EffectiveRate": "9", "Status": "ACTIVE", "CanApplyToRevenue": True}]
        self.cats = cats if cats is not None else []
        self.calls = []

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if path == "Organisation":
            return {"Organisations": [{"Name": "Demo Company (SG)", "CountryCode": "SG", "BaseCurrency": "SGD"}]}
        if path == "TaxRates":
            return {"TaxRates": self.rates}
        if path == "Accounts" and method == "GET":
            return {"Accounts": self.accounts}
        if path == "Accounts" and method == "PUT":
            self.accounts.append({**payload, "Status": "ACTIVE"})
            return {"Accounts": [payload]}
        if path == "TrackingCategories" and method == "GET":
            return {"TrackingCategories": self.cats}
        if path == "TrackingCategories" and method == "PUT":
            c = {"Name": payload["Name"], "TrackingCategoryID": "tc1", "Options": []}
            self.cats.append(c)
            return {"TrackingCategories": [c]}
        if path.endswith("/Options"):
            self.cats[0]["Options"].append(payload)
            return {}
        raise AssertionError(path)


class TaxTypeTest(unittest.TestCase):
    def test_placeholder_is_swapped_for_the_orgs_9pct_rate(self):
        x = FakeXero()
        sent = {}

        def fake_urlopen(req, timeout=0):
            sent["body"] = json.loads(req.data)
            return io.BytesIO(json.dumps({"ManualJournals": [{"ManualJournalID": "mj1", "Status": "DRAFT"}]}).encode())

        payload = {"ManualJournals": [{"JournalLines": [
            {"AccountCode": "200", "TaxType": "SR_9_PLACEHOLDER", "LineAmount": -10},
            {"AccountCode": "091", "TaxType": "NONE", "LineAmount": 10}]}]}
        with mock.patch.object(XeroClient, "_token", return_value="t"), \
                mock.patch("urllib.request.urlopen", fake_urlopen):
            res = x.post_manual_journal(payload, "k1", tax_rate_percent=9)
        self.assertEqual(res["ManualJournalID"], "mj1")
        self.assertEqual([l["TaxType"] for l in sent["body"]["ManualJournals"][0]["JournalLines"]], ["TAX003", "NONE"])
        self.assertEqual(payload["ManualJournals"][0]["JournalLines"][0]["TaxType"], "SR_9_PLACEHOLDER")

    def test_missing_rate_gives_a_clear_error(self):
        x = FakeXero(rates=[{"TaxType": "OUTPUT", "EffectiveRate": "10", "Status": "ACTIVE", "CanApplyToRevenue": True}])
        with self.assertRaisesRegex(RuntimeError, "no active 9"):
            x.sales_tax_type(9)

    def test_env_override_wins(self):
        with mock.patch.dict(os.environ, {"XERO_TAX_TYPE": "MYGST"}):
            self.assertEqual(FakeXero().sales_tax_type(9), "MYGST")


class SetupToolTest(unittest.TestCase):
    def run_tool(self, x, *args):
        buf = io.StringIO()
        with mock.patch.object(xero_setup, "XeroClient", return_value=x), redirect_stdout(buf):
            code = xero_setup.main(list(args))
        return code, buf.getvalue()

    def test_report_only_changes_nothing(self):
        x = FakeXero(accounts=[{"Code": "200", "Name": "Sales", "Type": "REVENUE", "Status": "ACTIVE"}])
        code, out = self.run_tool(x)
        self.assertEqual(code, 1)
        self.assertIn("MISSING 201", out)
        self.assertFalse([c for c in x.calls if c[0] == "PUT"])

    def test_create_adds_accounts_and_tracking_then_reports_clean(self):
        x = FakeXero(accounts=[{"Code": "200", "Name": "Sales", "Type": "REVENUE", "Status": "ACTIVE"}])
        code, out = self.run_tool(x, "--create")
        self.assertEqual(code, 0, out)
        self.assertIn("new 201", out)
        self.assertIn("ok  200", out)
        code, out = self.run_tool(x)
        self.assertEqual(code, 0, out)
        self.assertIn("All set", out)

    def test_same_type_but_different_purpose_is_flagged(self):
        x = FakeXero(accounts=[{"Code": "827", "Name": "Employee Tax Payable", "Type": "CURRLIAB", "Status": "ACTIVE"},
                               {"Code": "860", "Name": "Rounding", "Type": "CURRLIAB", "Status": "ACTIVE"},
                               {"Code": "200", "Name": "Sales", "Type": "REVENUE", "Status": "ACTIVE"}])
        code, out = self.run_tool(x, "--create")
        self.assertEqual(code, 1)
        self.assertIn("CHECK 827", out)
        self.assertIn("ok  860", out)
        self.assertIn("ok  200", out)

    def test_bank_account_on_a_revenue_code_is_flagged(self):
        x = FakeXero(accounts=[{"Code": "200", "Name": "Cheque", "Type": "BANK", "Status": "ACTIVE"}])
        code, out = self.run_tool(x, "--create")
        self.assertEqual(code, 1)
        self.assertIn("CHECK 200", out)


if __name__ == "__main__":
    unittest.main()
