"""Xero Accounting API client.

Auth: either a Xero custom connection (client credentials) or a standard
OAuth 2.0 web app (set XERO_REDIRECT_URI too; see XeroClient).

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
from pathlib import Path

TOKEN_URL = "https://identity.xero.com/connect/token"
AUTHORIZE_URL = "https://login.xero.com/identity/connect/authorize"
CONNECTIONS_URL = "https://api.xero.com/connections"
API = "https://api.xero.com/api.xro/2.0"
# Apps created since March 2026 only get Xero's granular scopes.
DEFAULT_SCOPES = "accounting.manualjournals accounting.settings"
OAUTH_EXTRA_SCOPES = "openid profile email offline_access"


class XeroClient:
    """Two ways in:

    - Custom connection (client credentials): XERO_CLIENT_ID + XERO_CLIENT_SECRET.
    - Standard OAuth 2.0 web app: also set XERO_REDIRECT_URI. Someone clicks
      "Connect to Xero" once; the refresh token is kept in `token_file` and
      renewed automatically (Xero rotates it on every refresh).
    """

    def __init__(self, client_id=None, client_secret=None, scopes=None, dry_run=None,
                 redirect_uri=None, token_file=None):
        self.client_id = client_id or os.getenv("XERO_CLIENT_ID")
        self.client_secret = client_secret or os.getenv("XERO_CLIENT_SECRET")
        self.redirect_uri = redirect_uri or os.getenv("XERO_REDIRECT_URI") or None
        self.scopes = scopes or os.getenv("XERO_SCOPES", DEFAULT_SCOPES)
        self.dry_run = dry_run if dry_run is not None else not (self.client_id and self.client_secret)
        self.token_file = Path(token_file or os.getenv("XERO_TOKEN_FILE")
                               or Path(__file__).resolve().parents[1] / "out/xero_token.json")
        self._tok, self._exp = None, 0.0

    # ---- auth -----------------------------------------------------------------
    @property
    def oauth(self) -> bool:
        return bool(self.redirect_uri)

    def _basic(self) -> str:
        return base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()

    def _token_call(self, form: dict) -> dict:
        req = urllib.request.Request(
            TOKEN_URL, data=urllib.parse.urlencode(form).encode(),
            headers={"Authorization": f"Basic {self._basic()}",
                     "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Xero login failed ({e.code}): {e.read().decode()[:300]}") from e

    def _load(self) -> dict:
        try:
            return json.loads(self.token_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.token_file)

    def authorize_url(self, state: str) -> str:
        return AUTHORIZE_URL + "?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri,
            "scope": f"{OAUTH_EXTRA_SCOPES} {self.scopes}", "state": state})

    def finish_connect(self, code: str) -> dict:
        """Swap the code from Xero's redirect for tokens and pick the organisation."""
        tok = self._token_call({"grant_type": "authorization_code", "code": code,
                                "redirect_uri": self.redirect_uri})
        req = urllib.request.Request(CONNECTIONS_URL, headers={
            "Authorization": f"Bearer {tok['access_token']}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            conns = [c for c in json.load(resp) if c.get("tenantType", "ORGANISATION") == "ORGANISATION"]
        if not conns:
            raise RuntimeError("No Xero organisation was chosen on Xero's consent screen.")
        # Prefer the most recently connected organisation.
        conn = sorted(conns, key=lambda c: c.get("updatedDateUtc") or c.get("createdDateUtc") or "")[-1]
        data = {"refresh_token": tok["refresh_token"], "access_token": tok["access_token"],
                "expires_at": time.time() + tok.get("expires_in", 1800),
                "tenant_id": conn["tenantId"], "tenant_name": conn.get("tenantName")}
        self._save(data)
        return {"tenant_id": data["tenant_id"], "tenant_name": data["tenant_name"]}

    def connection(self) -> dict | None:
        """The connected organisation (OAuth mode), or None."""
        d = self._load()
        return {"tenant_id": d["tenant_id"], "tenant_name": d.get("tenant_name")} if d.get("tenant_id") else None

    def disconnect(self) -> None:
        self.token_file.unlink(missing_ok=True)

    def _token(self) -> str:
        if not self.oauth:
            if self._tok and time.time() < self._exp - 60:
                return self._tok
            data = self._token_call({"grant_type": "client_credentials", "scope": self.scopes})
            self._tok, self._exp = data["access_token"], time.time() + data.get("expires_in", 1800)
            return self._tok
        d = self._load()   # always from disk: the refresh token changes on every refresh
        if not d.get("refresh_token"):
            raise RuntimeError("Not connected to Xero yet: click 'Connect to Xero' on the connector page.")
        if d.get("access_token") and time.time() < d.get("expires_at", 0) - 60:
            return d["access_token"]
        tok = self._token_call({"grant_type": "refresh_token", "refresh_token": d["refresh_token"]})
        d.update(access_token=tok["access_token"], refresh_token=tok.get("refresh_token", d["refresh_token"]),
                 expires_at=time.time() + tok.get("expires_in", 1800))
        self._save(d)
        return d["access_token"]

    def _headers(self) -> dict:
        h = {"Authorization": f"Bearer {self._token()}",
             "Content-Type": "application/json", "Accept": "application/json"}
        if self.oauth:
            h["xero-tenant-id"] = self._load()["tenant_id"]
        return h

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        """One call to the Accounting API (used for setup checks; posting has its own retries)."""
        req = urllib.request.Request(
            f"{API}/{path}", method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers=self._headers())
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
                headers={**self._headers(), "Idempotency-Key": idempotency_key})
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
