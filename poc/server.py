"""Local web server: serves the POS simulator and posts its end-of-day data to Xero.

  python3 -m poc.server                    # dry run, open http://localhost:8000
  XERO_CLIENT_ID=... XERO_CLIENT_SECRET=... python3 -m poc.server --live

The browser sends exactly what the real POS would hand over (Simphony
reporting-API payloads, or an Atlas end-of-day CSV). The server runs it
through the same adapters, mapping and Xero client as the command-line POC.
"""
from __future__ import annotations

import argparse
import io
import secrets
from contextlib import redirect_stdout
from urllib.parse import quote
import copy
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .sources.atlas import read_atlas_text
from .sources.orderrestro import OrderRestroClient, parse_daily_totals
from .sources.simphony import parse_bi_payloads
from .state import State
from .transform import build_journal
from .xero import XeroClient

ROOT = Path(__file__).resolve().parent.parent


def render_pos() -> bytes:
    mapping = (ROOT / "config/mapping.json").read_text()
    html = (ROOT / "demo/pos.html").read_text()
    return html.replace("__MAPPING__", json.dumps(json.loads(mapping)).replace("</", "<\\/")).encode()


OVERRIDES = ROOT / "out/overrides.json"
SECTIONS = {"PAY": "tenders", "CAT": "sales", "DIS": "discounts", "SVC": "service_charges"}


def load_cfg() -> dict:
    """mapping.json plus any mappings added from the dashboard (out/overrides.json)."""
    cfg = copy.deepcopy(json.loads((ROOT / "config/mapping.json").read_text()))
    if OVERRIDES.exists():
        for section, entries in json.loads(OVERRIDES.read_text()).items():
            cfg.setdefault(section, {}).update(entries)
    return cfg


def save_override(key: str, account: str, label: str, tax_type: str | None = None) -> None:
    section = SECTIONS.get(key.split(":", 1)[0])
    if not section:
        raise ValueError(f"can't map {key} from the dashboard")
    data = json.loads(OVERRIDES.read_text()) if OVERRIDES.exists() else {}
    entry = {"account": account, "label": label}
    if section != "tenders":
        entry["tax_type"] = tax_type or "NONE"
    data.setdefault(section, {})[key] = entry
    OVERRIDES.parent.mkdir(parents=True, exist_ok=True)
    OVERRIDES.write_text(json.dumps(data, indent=2))


def journal_view(r) -> dict:
    return {
        "key": r.idempotency_key, "errors": r.errors, "warnings": r.warnings,
        "debits": str(r.debits), "credits": str(r.credits),
        "lines": [{"account": l.account, "amount": str(l.amount), "tax": l.tax_type,
                   "description": l.description, "source_key": l.source_key} for l in r.lines],
    }


def post_journal(r, xero: XeroClient, state: State) -> dict:
    out = journal_view(r)
    if not r.ok:
        out["status"] = "blocked"
        return out
    if state.posted(r.idempotency_key):
        out.update(status="already_posted", xero=state.posted(r.idempotency_key))
        return out
    payload_dir = ROOT / "out/payloads"
    payload_dir.mkdir(parents=True, exist_ok=True)
    (payload_dir / f"{r.idempotency_key}.json").write_text(json.dumps(r.payload, indent=2))
    rate = load_cfg().get("tax", {}).get("rate")
    res = xero.post_manual_journal(r.payload, r.idempotency_key,
                                   tax_rate_percent=float(rate) * 100 if rate is not None else None)
    res = {**res, "debits": str(r.debits)}   # remembered so later sales on the same day can be flagged
    out.update(status="dry_run" if res.get("dry_run") else "posted", xero=res)
    if res.get("dry_run"):
        state.data.setdefault("_dry_run", {})[r.idempotency_key] = res
    else:
        state.mark(r.idempotency_key, res)
    return out


def orderrestro_day(client: OrderRestroClient, date: str, state: State) -> list[dict]:
    cfg, out = load_cfg(), []
    for loc in client.locations():
        raw = client.daily_totals(loc["id"], date)
        s = parse_daily_totals(raw)
        r = build_journal(s, cfg)
        v = journal_view(r)
        posted = state.posted(r.idempotency_key) or state.data.get("_dry_run", {}).get(r.idempotency_key)
        v.update(location={"id": loc["id"], "name": loc["name"]}, feed=raw, posted=posted,
                 changed_since_post=bool(posted and posted.get("debits") not in (None, str(r.debits))),
                 live_posted=bool(state.posted(r.idempotency_key)),
                 summary={"bills": s.check_count, "guests": s.guest_count, "sales": str(s.gross_sales),
                          "takings": str(s.total_tenders), "tax": str(s.tax_collected)})
        out.append(v)
    return out


def handle_post(body: dict, xero: XeroClient, state: State) -> tuple[int, dict]:
    cfg = load_cfg()
    for key, m in (body.get("tender_overrides") or {}).items():
        if isinstance(m, dict) and "account" in m:
            cfg["tenders"][str(key)] = {"account": str(m["account"]), "label": str(m.get("label", key))}
    if body.get("source") == "simphony":
        summary = parse_bi_payloads(body["payloads"])
    elif body.get("source") == "atlas":
        days = read_atlas_text(body["csv"])
        if len(days) != 1:
            return 400, {"error": f"expected one business day in the Atlas export, got {len(days)}"}
        summary = days[0]
    else:
        return 400, {"error": "source must be simphony or atlas"}

    r = build_journal(summary, cfg)
    return 200, post_journal(r, xero, state)


def xero_status(xero: XeroClient) -> dict:
    conn = xero.connection() if xero.oauth else None
    return {"live": not xero.dry_run, "auth": "oauth" if xero.oauth else "client_credentials",
            "configured": bool(xero.client_id and xero.client_secret),
            "connected": bool(conn) if xero.oauth else bool(xero.client_id and xero.client_secret),
            "organisation": conn["tenant_name"] if conn else None}


def make_handler(xero: XeroClient, state: State, orderrestro: OrderRestroClient | None = None):
    class H(BaseHTTPRequestHandler):
        def _send(self, code, data: bytes, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, where: str):
            self.send_response(302)
            self.send_header("Location", where)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            from urllib.parse import parse_qs, urlparse
            path, query = urlparse(self.path).path, parse_qs(urlparse(self.path).query)
            if path == "/xero/connect":
                if not (xero.oauth and xero.client_id):
                    return self._send(400, b"Set XERO_CLIENT_ID, XERO_CLIENT_SECRET and XERO_REDIRECT_URI first.",
                                      "text/plain")
                state.data["_oauth_state"] = secrets.token_urlsafe(24)
                return self._redirect(xero.authorize_url(state.data["_oauth_state"]))
            if path == "/xero/callback":
                if "error" in query:
                    return self._redirect("/connector?xero=" + quote(query["error"][0]))
                expected = state.data.pop("_oauth_state", None)
                if not expected or (query.get("state") or [""])[0] != expected:
                    return self._send(400, b"This Xero sign-in link expired. Go back and click Connect to Xero again.",
                                      "text/plain")
                try:
                    org = xero.finish_connect((query.get("code") or [""])[0])
                    print(f"Connected to Xero: {org['tenant_name']}")
                    return self._redirect("/connector?xero=connected")
                except Exception as e:
                    return self._redirect("/connector?xero=" + quote(f"{type(e).__name__}: {e}"[:200]))
            if path == "/api/xero/status":
                return self._send(200, json.dumps(xero_status(xero)).encode())
            if self.path in ("/", "/index.html"):
                self._send(200, render_pos(), "text/html; charset=utf-8")
            elif self.path == "/api/health":
                self._send(200, json.dumps({"app": "till-to-xero", "live": not xero.dry_run}).encode())
            elif self.path.split("?")[0] == "/connector":
                self._send(200, (ROOT / "demo/connector.html").read_bytes(), "text/html; charset=utf-8")
            elif self.path.startswith("/api/or/day"):
                from urllib.parse import parse_qs, urlparse
                date = (parse_qs(urlparse(self.path).query).get("date") or [""])[0]
                if not orderrestro:
                    return self._send(503, b'{"error":"OrderRestro is not configured: set ORDERRESTRO_API_KEY"}')
                try:
                    data = {"live": not xero.dry_run, "xero": xero_status(xero), "source": orderrestro.base, "date": date,
                            "outlets": orderrestro_day(orderrestro, date, state)}
                    self._send(200, json.dumps(data).encode())
                except Exception as e:
                    self._send(502, json.dumps({"error": f"Could not read OrderRestro: {type(e).__name__}: {e}"}).encode())
            else:
                self._send(404, b'{"error":"not found"}')

        def do_POST(self):
            if self.path == "/api/xero/disconnect":
                xero.disconnect()
                return self._send(200, json.dumps(xero_status(xero)).encode())
            if self.path.startswith("/api/xero/setup"):
                # The same check as `python3 -m poc.xero_setup`, run from the dashboard.
                from . import xero_setup   # imported here: it imports load_cfg from this module
                buf = io.StringIO()
                try:
                    with redirect_stdout(buf):
                        code = xero_setup.main(["--create"] if "create=1" in self.path else [], xero=xero)
                except Exception as e:
                    code = 1
                    buf.write(f"\n{type(e).__name__}: {e}")
                return self._send(200, json.dumps({"ok": code == 0, "report": buf.getvalue()}).encode())
            if self.path not in ("/api/post", "/api/or/post", "/api/or/map"):
                return self._send(404, b'{"error":"not found"}')
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                if self.path == "/api/post":
                    code, out = handle_post(body, xero, state)
                elif self.path == "/api/or/map":
                    save_override(str(body["key"]), str(body["account"]), str(body["label"]), body.get("tax_type"))
                    code, out = 200, {"ok": True, "key": body["key"]}
                else:
                    if not orderrestro:
                        raise RuntimeError("OrderRestro is not configured: set ORDERRESTRO_API_KEY")
                    s = parse_daily_totals(orderrestro.daily_totals(str(body["branchId"]), str(body["date"])))
                    code, out = 200, post_journal(build_journal(s, load_cfg()), xero, state)
            except Exception as e:  # surface the reason to the till instead of a blank failure
                code, out = 500, {"error": f"{type(e).__name__}: {e}"}
            print(f"POST {out.get('key', '?')}: {out.get('status', out.get('error'))}")
            self._send(code, json.dumps(out).encode())

        def log_message(self, *a):
            pass
    return H


def main(argv=None):
    p = argparse.ArgumentParser(description="POS simulator + Xero integration server")
    p.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    p.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"),
                   help="address to listen on (0.0.0.0 inside Docker)")
    p.add_argument("--live", action="store_true", default=os.getenv("XERO_LIVE") == "1",
                   help="post to Xero (needs XERO_CLIENT_ID/SECRET); or set XERO_LIVE=1")
    args = p.parse_args(argv)
    xero = XeroClient(dry_run=not args.live)
    if args.live and not (xero.client_id and xero.client_secret):
        raise SystemExit("--live needs XERO_CLIENT_ID and XERO_CLIENT_SECRET")
    state = State(ROOT / "out/posted.json")
    (ROOT / "out").mkdir(exist_ok=True)
    orderrestro = None
    if os.getenv("ORDERRESTRO_API_KEY"):
        orderrestro = OrderRestroClient()
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(xero, state, orderrestro))
    print(f"Xero: {'LIVE' if args.live else 'dry run'}")
    print(f"  POS simulator:        http://localhost:{args.port}/")
    if orderrestro:
        print(f"  OrderRestro connector: http://localhost:{args.port}/connector  (reading {orderrestro.base})")
    else:
        print("  OrderRestro connector: off (set ORDERRESTRO_URL and ORDERRESTRO_API_KEY to turn it on)")
    sys.stdout.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
