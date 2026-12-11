import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from poc import server
from poc.state import State
from poc.xero import XeroClient


def response(obj):
    return io.BytesIO(json.dumps(obj).encode())


class FakeXeroIdentity:
    """Stands in for identity.xero.com and api.xero.com/connections."""

    def __init__(self):
        self.refreshes = 0
        self.seen = []

    def __call__(self, req, timeout=0):
        url = req.full_url
        self.seen.append((url, dict(req.header_items()), req.data))
        if url.endswith("/connect/token"):
            form = urllib.parse.parse_qs(req.data.decode())
            if form["grant_type"] == ["authorization_code"]:
                assert form["code"] == ["good-code"]
                return response({"access_token": "a1", "refresh_token": "r1", "expires_in": 1800})
            if form["grant_type"] == ["refresh_token"]:
                self.refreshes += 1
                return response({"access_token": f"a{self.refreshes + 1}",
                                 "refresh_token": f"r{self.refreshes + 1}", "expires_in": 1800})
        if url.endswith("/connections"):
            return response([{"tenantId": "t-demo", "tenantName": "Demo Company (Global)",
                              "tenantType": "ORGANISATION", "updatedDateUtc": "2026-12-11T00:00:00"}])
        if "/api.xro/2.0/Organisation" in url:
            return response({"Organisations": [{"Name": "Demo Company (Global)"}]})
        raise AssertionError(url)


class OAuthClientTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.x = XeroClient(client_id="cid", client_secret="sec", dry_run=False,
                            redirect_uri="https://xero.example/xero/callback",
                            token_file=Path(self.tmp.name) / "tok.json")
        self.fake = FakeXeroIdentity()

    def tearDown(self):
        self.tmp.cleanup()

    def test_authorize_url_asks_for_granular_scopes_and_offline_access(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.x.authorize_url("st")).query)
        self.assertEqual(q["redirect_uri"], ["https://xero.example/xero/callback"])
        self.assertIn("offline_access", q["scope"][0])
        self.assertIn("accounting.manualjournals", q["scope"][0])
        self.assertNotIn("accounting.transactions", q["scope"][0])

    def test_connect_then_refresh_rotates_and_sends_tenant(self):
        with mock.patch("urllib.request.urlopen", self.fake):
            org = self.x.finish_connect("good-code")
            self.assertEqual(org["tenant_name"], "Demo Company (Global)")
            self.assertEqual(self.x.connection()["tenant_id"], "t-demo")
            # Force the access token to look expired: the next call must refresh and save the new refresh token.
            d = json.loads(self.x.token_file.read_text()); d["expires_at"] = time.time() - 5
            self.x.token_file.write_text(json.dumps(d))
            self.x.request("GET", "Organisation")
        saved = json.loads(self.x.token_file.read_text())
        self.assertEqual((self.fake.refreshes, saved["refresh_token"]), (1, "r2"))
        headers = {k.lower(): v for k, v in self.fake.seen[-1][1].items()}
        self.assertEqual(headers["xero-tenant-id"], "t-demo")
        self.assertEqual(headers["authorization"], "Bearer a2")

    def test_not_connected_says_what_to_do(self):
        with self.assertRaisesRegex(RuntimeError, "Connect to Xero"):
            self.x.request("GET", "Organisation")


class OAuthRoutesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.x = XeroClient(client_id="cid", client_secret="sec", dry_run=False,
                            redirect_uri="https://xero.example/xero/callback",
                            token_file=Path(self.tmp.name) / "tok.json")
        self.state = State(Path(self.tmp.name) / "posted.json")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.x, self.state, None))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); self.tmp.cleanup()

    def get(self, path):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        try:
            r = opener.open(self.base + path)
            return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_full_connect_flow(self):
        code, h, _ = self.get("/xero/connect")
        self.assertEqual(code, 302)
        st = urllib.parse.parse_qs(urllib.parse.urlparse(h["Location"]).query)["state"][0]
        self.assertEqual(self.get("/xero/callback?code=good-code&state=wrong")[0], 400)
        code, h, _ = self.get("/xero/connect")
        st = urllib.parse.parse_qs(urllib.parse.urlparse(h["Location"]).query)["state"][0]
        with mock.patch.object(XeroClient, "finish_connect", return_value={"tenant_name": "Demo", "tenant_id": "t"}) as fc:
            code, h, _ = self.get(f"/xero/callback?code=good-code&state={st}")
        fc.assert_called_once_with("good-code")
        self.assertEqual((code, h["Location"]), (302, "/connector?xero=connected"))

    def test_status_and_declined_consent(self):
        st = json.loads(self.get("/api/xero/status")[2])
        self.assertEqual((st["auth"], st["connected"]), ("oauth", False))
        code, h, _ = self.get("/xero/callback?error=access_denied")
        self.assertEqual((code, h["Location"]), (302, "/connector?xero=access_denied"))


if __name__ == "__main__":
    unittest.main()
