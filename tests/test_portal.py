from tests.catalog_fixture import CatalogTest
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.portal import create_app, role_for


class PortalTest(CatalogTest):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.settings = dict(mode="demo", origin="http://localhost:5173", secret="a" * 48)
        self.db = Path(self.dir.name) / "test.db"
        self.app = create_app(self.db, **self.settings)
        self.buyer = self.client()
        self.approver = self.client()

    def client(self, **kw):
        return TestClient(self.app, client=("127.0.0.1", 4000), headers={"origin": self.settings["origin"]}, **kw)

    def login(self, client, role):
        self.assertEqual(client.post("/api/auth/demo", json={"role": role}).status_code, 200)

    def create(self, client):
        res = client.post("/api/requests", json={"text": "necesito 20 notebooks", "budget_cents": 1_700_000, "max_delivery_days": 10})
        self.assertEqual(res.status_code, 201, res.text)
        return res.json()

    def test_end_to_end_and_persistent_audit(self):
        self.assertEqual(self.buyer.get("/api/requests").status_code, 401)
        self.login(self.buyer, "buyer")
        self.login(self.approver, "approver")
        record = self.create(self.buyer)
        self.assertEqual(record["status"], "AWAITING_APPROVAL")
        self.assertEqual(record["recommendation"]["supplier"], "Andes Hardware")
        self.assertEqual({e for q in record["quotes"] for e in q["exclusions"]}, {"delivery_deadline", "supplier_not_approved"})
        rid = record["id"]
        self.assertEqual(self.buyer.post(f"/api/requests/{rid}/order").status_code, 409)
        self.assertEqual(self.buyer.post(f"/api/requests/{rid}/decision", json={"approve": True, "reason": "Cumple"}).status_code, 403)
        self.assertEqual(self.approver.post(f"/api/requests/{rid}/decision", json={"approve": True, "reason": "Cumple"}).status_code, 200)
        self.assertEqual(self.approver.post(f"/api/requests/{rid}/order").status_code, 403)
        order = self.buyer.post(f"/api/requests/{rid}/order").json()
        self.assertEqual(self.buyer.post(f"/api/requests/{rid}/order").json(), order)
        self.app = create_app(self.db, **self.settings)
        renewed = self.client()
        self.login(renewed, "buyer")
        audit = renewed.get(f"/api/requests/{rid}").json()["events"]
        self.assertEqual([e["event"] for e in audit], ["REQUESTED", "EVALUATED", "APPROVED", "ORDERED"])
        self.assertEqual(audit[2]["actor"], "Aprobador demo")
        self.assertEqual([(e.get("actor_role"), e.get("actor_id")) for e in audit], [
            ("buyer", "demo:buyer"), (None, None), ("approver", "demo:approver"),
            ("buyer", "demo:buyer")])
        self.assertEqual(self.client().get("/api/dashboard").status_code, 401)
        dashboard = renewed.get("/api/dashboard").json()
        self.assertEqual(dashboard["records"][0]["events"], audit)
        self.assertEqual(dashboard["spend"], renewed.get("/api/spend").json())
        self.assertEqual(renewed.get("/api/spend").json()[0]["total_cents"], 1_600_000)

    def test_no_self_approval_even_after_role_change(self):
        self.login(self.buyer, "buyer")
        rid = self.create(self.buyer)["id"]
        signed_state = self.buyer.cookies.get("procurement_session")
        from itsdangerous import TimestampSigner
        import json, base64
        signer = TimestampSigner(self.settings["secret"])
        data = json.loads(base64.b64decode(signer.unsign(signed_state)))
        data["identity"]["role"] = "approver"
        updated = signer.sign(base64.b64encode(json.dumps(data).encode())).decode()
        self.buyer.cookies.clear()
        self.buyer.cookies.set("procurement_session", updated)
        res = self.buyer.post(f"/api/requests/{rid}/decision", json={"approve": True, "reason": "Mi solicitud"})
        self.assertEqual(res.status_code, 403)
        self.assertIn("propia", res.json()["detail"])

    def test_catalog_failure_does_not_save_request(self):
        import httpx
        from unittest.mock import patch

        self.login(self.buyer, "buyer")
        for error in (httpx.ReadTimeout("timeout"), ValueError("bad response")):
            with patch("app.catalog.httpx.get", side_effect=error):
                response = self.buyer.post("/api/requests", json={
                    "text": "20 notebooks", "budget_cents": 1700000, "max_delivery_days": 10})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(self.buyer.get("/api/requests").json(), [])

    def test_catalog_startup_retries_only_the_read(self):
        import httpx
        from unittest.mock import patch

        self.login(self.buyer, "buyer")
        request = httpx.Request("GET", "https://example.test/catalog")
        ready = httpx.Response(200, request=request, json=[
            dict(supplier="Andes Hardware", unit_cents=80000, delivery_days=5, approved=True)])
        with patch("app.catalog.httpx.get", side_effect=[
                httpx.Response(503, request=request), ready]) as get:
            record = self.create(self.buyer)
            self.assertEqual(get.call_count, 2)
        self.assertEqual([r["id"] for r in self.buyer.get("/api/requests").json()], [record["id"]])

    def test_csrf_and_input_guard(self):
        self.assertEqual(self.buyer.post("/api/auth/demo", json={"role": "buyer"}, headers={"origin": "http://invalid.example"}).status_code, 403)
        self.login(self.buyer, "buyer")
        self.assertEqual(self.buyer.post("/api/requests", json={"text":"necesito notebooks","budget_cents":1_700_000}).status_code, 422)
        self.assertEqual(self.buyer.get("/api/requests").json(), [])

    def test_google_role_mapping_is_explicit(self):
        roles = {"google-subject": "buyer"}
        self.assertIsNone(role_for({"sub": "google-subject", "email_verified": False}, roles))
        self.assertIsNone(role_for({"sub": "another-subject", "email_verified": True}, roles))
        self.assertEqual(role_for({"sub": "google-subject", "email_verified": True}, roles), "buyer")

    def test_google_login_requests_account_selection(self):
        from unittest.mock import patch
        from fastapi.responses import RedirectResponse

        origin = "https://demo.example"
        app = create_app(self.db, mode="google", origin=origin, secret="b"*48,
                         google_id="dummy", google_secret="dummy", roles={})
        with patch("authlib.integrations.starlette_client.apps.StarletteOAuth2App.authorize_redirect",
                   return_value=RedirectResponse("https://accounts.google.com")) as login:
            response = TestClient(app, base_url=origin).get("/api/auth/google", follow_redirects=False)
            self.assertEqual(response.status_code, 307)
            self.assertEqual(login.await_args.args[1], origin + "/api/auth/google/callback")
            self.assertEqual(login.await_args.kwargs.get("prompt"), "select_account")

    def test_demo_inaccessible_in_google_mode(self):
        app = create_app(self.db, mode="google", origin="https://demo.example", secret="b"*48, google_id="dummy", google_secret="dummy", roles={"id":"buyer"})
        api = TestClient(app, base_url="https://demo.example", headers={"origin":"https://demo.example"})
        self.assertEqual(api.post("/api/auth/demo", json={"role":"buyer"}).status_code, 404)
        self.assertEqual(api.get("/api/auth/session").json()["mode"], "google")
