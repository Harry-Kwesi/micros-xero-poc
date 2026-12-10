"""Xero Accounting API client.

Auth: a Xero "Custom Connection" (client-credentials, single organisation) is
the simplest fit for a back-office integration like this one. A standard
OAuth2 app (auth-code + refresh token) also works; only `_token()` changes.

Set XERO_CLIENT_ID / XERO_CLIENT_SECRET (and optionally XERO_SCOPES) to post
for real. Without them the client runs in dry-run mode and only writes the
payload it would have sent.
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://identity.xero.com/connect/token"
API = "https://api.xero.com/api.xro/2.0"


class XeroClient:
    def __init__(self, client_id=None, client_secret=None, scopes=None, dry_run=None):
        self.client_id = client_id or os.getenv("XERO_CLIENT_ID")
        self.client_secret = client_secret or os.getenv("XERO_CLIENT_SECRET")
        self.scopes = scopes or os.getenv("XERO_SCOPES", "accounting.transactions accounting.settings")
        self.dry_run = dry_run if dry_run is not None else not (self.client_id and self.client_secret)
        self._tok, self._exp = None, 0.0

    def _token(self) -> str:
        if self._tok and time.time() < self._exp - 60:
            return self._tok
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        req = urllib.request.Request(
            TOKEN_URL,
            data=urllib.parse.urlencode({"grant_type": "client_credentials", "scope": self.scopes}).encode(),
            headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
        self._tok, self._exp = data["access_token"], time.time() + data.get("expires_in", 1800)
        return self._tok

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        """One call to the Accounting API (used for setup checks; posting has its own retries)."""
        req = urllib.request.Request(
            f"{API}/{path}", method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": f"Bearer {self._token()}",
                     "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Xero {method} {path} failed ({e.code}): {e.read().decode()[:500]}") from e

    def sales_tax_type(self, rate_percent) -> str:
        """The organisation's TaxType for sales at `rate_percent` (e.g. 9 for Singapore GST).

        XERO_TAX_TYPE wins if set. Otherwise the active tax rate with that
        effective rate that can apply to revenue is used.
        """
        if os.getenv("XERO_TAX_TYPE"):
            return os.environ["XERO_TAX_TYPE"]
        if getattr(self, "_tax_type", None):
            return self._tax_type
        rates = self.request("GET", "TaxRates").get("TaxRates", [])
        found = [r for r in rates if r.get("Status") == "ACTIVE" and r.get("CanApplyToRevenue")
                 and abs(float(r.get("EffectiveRate", -1)) - float(rate_percent)) < 0.001]
        if not found:
            raise RuntimeError(
                f"This Xero organisation has no active {rate_percent}% sales tax rate. Add one in Xero "
                f"(Accounting > Advanced > Tax rates > New tax rate, {rate_percent}%), or set XERO_TAX_TYPE.")
        self._tax_type = found[0]["TaxType"]
        return self._tax_type

    def post_manual_journal(self, payload: dict, idempotency_key: str, retries: int = 3,
                            tax_rate_percent=None) -> dict:
        if self.dry_run:
            return {"dry_run": True, "would_post": f"{API}/ManualJournals", "idempotency_key": idempotency_key}
        if any("PLACEHOLDER" in str(l.get("TaxType", "")) for mj in payload.get("ManualJournals", [payload])
               for l in mj.get("JournalLines", [])):
            # The mapping ships with a placeholder; swap in this organisation's real code.
            real = self.sales_tax_type(tax_rate_percent if tax_rate_percent is not None else 9)
            payload = json.loads(json.dumps(payload))
            for mj in payload.get("ManualJournals", [payload]):
                for l in mj.get("JournalLines", []):
                    if "PLACEHOLDER" in str(l.get("TaxType", "")):
                        l["TaxType"] = real
        if os.getenv("XERO_NO_TRACKING") == "1":
            # For organisations that can't take another tracking category (Xero allows two).
            payload = json.loads(json.dumps(payload))
            for mj in payload.get("ManualJournals", [payload]):
                for l in mj.get("JournalLines", []):
                    l.pop("Tracking", None)
        body = json.dumps(payload).encode()
        for attempt in range(retries + 1):
            req = urllib.request.Request(
                f"{API}/ManualJournals", data=body, method="PUT",
                headers={"Authorization": f"Bearer {self._token()}",
                         "Content-Type": "application/json", "Accept": "application/json",
                         "Idempotency-Key": idempotency_key})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = json.load(resp)
                mj = data["ManualJournals"][0]
                return {"dry_run": False, "ManualJournalID": mj.get("ManualJournalID"), "Status": mj.get("Status")}
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < retries:          # rate limited
                    time.sleep(int(e.headers.get("Retry-After", "5")))
                    continue
                if e.code >= 500 and attempt < retries:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f"Xero rejected journal ({e.code}): {e.read().decode()[:500]}") from e
