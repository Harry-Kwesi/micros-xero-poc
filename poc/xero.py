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

    def post_manual_journal(self, payload: dict, idempotency_key: str, retries: int = 3) -> dict:
        if self.dry_run:
            return {"dry_run": True, "would_post": f"{API}/ManualJournals", "idempotency_key": idempotency_key}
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
