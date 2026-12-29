from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from authlib.integrations.base_client import OAuthError
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

from app.portal import create_app, role_for
from app.store import Store
from tests.catalog_fixture import CatalogTest


class PortalTest(CatalogTest):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.settings = dict(mode="demo", origin="http://localhost:5173", secret="a" * 48)
        self.db = os.getenv("TEST_DATABASE_URL") or str(Path(self.dir.name) / "test.db")
        if os.getenv("TEST_DATABASE_URL"):
            store = Store(self.db)
            store.initialize()
            store.clear_all()
        self.app = create_app(self.db, **self.settings)
        self.buyer = self.client()
        self.approver = self.client()

    def client(self, app=None, **kw):
        return TestClient(
            app or self.app,
            client=("127.0.0.1", 4000),
            headers={"origin": self.settings["origin"]},
            **kw,
        )

    def login(self, client, role):
        self.assertEqual(client.post("/api/auth/demo", json={"role": role}).status_code, 200)

    def create(self, client, *, budget_cents=1_700_000, max_delivery_days=10):
        res = client.post(
            "/api/requests",
            json={
                "text": "necesito 20 notebooks",
                "budget_cents": budget_cents,
                "max_delivery_days": max_delivery_days,
            },
        )
        self.assertEqual(res.status_code, 201, res.text)
        return res.json()

    def _signed_cookie(self, secret, payload):
        signer = TimestampSigner(secret)
        return signer.sign(base64.b64encode(json.dumps(payload).encode())).decode()

    def test_migrate_previous_schema_twice_and_read_dashboard_once(self):
        store = Store(self.db)
        self.login(self.buyer, "buyer")
        original = self.create(self.buyer)
        # Reconstruir las columnas de v0.5 únicamente en la base descartable de pruebas.
        with store.transaction(write=True) as conn:
            conn.execute("DROP INDEX idx_case_creation")
            conn.execute("ALTER TABLE procurement_case DROP COLUMN creation_key")
            conn.execute("ALTER TABLE procurement_case DROP COLUMN input_hash")
        store.initialize()
        store.initialize()
        with patch.object(store, "transaction", wraps=store.transaction) as transaction:
            records, orders = store.dashboard({"id": original["requested_by"], "role": "buyer"})
            self.assertEqual(transaction.call_count, 1)
        self.assertEqual(records, [original])
        self.assertEqual(orders, [])

    def test_creation_key_replay_conflict_and_scope(self):
        self.login(self.buyer, "buyer")
        headers = {"Idempotency-Key": str(uuid4())}
        body = dict(text="20 notebooks", budget_cents=1700000, max_delivery_days=10)

        def submit():
            return self.buyer.post("/api/requests", headers=headers, json=body)

        first = submit()
        self.assertEqual(first.status_code, 201, first.text)
        self.assertIn("api;dur=", first.headers["server-timing"])
        with patch("app.portal.build_graph", side_effect=AssertionError):
            replay = submit()
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.json(), first.json())
            body["max_delivery_days"] = 1
            self.assertEqual(submit().status_code, 409)
        self.assertIsNone(Store(self.db).replay("other", headers["Idempotency-Key"], "different"))
        headers["Idempotency-Key"] = "invalid"
        self.assertEqual(submit().status_code, 422)
        headers["Idempotency-Key"] = str(uuid4())
        body["max_delivery_days"] = 10
        self.assertNotEqual(submit().json()["id"], first.json()["id"])

    def test_concurrent_creation(self):
        headers = {"Idempotency-Key": str(uuid4())}
        body = dict(text="20 notebooks", budget_cents=1700000, max_delivery_days=10)
        clients = [self.client() for _ in range(4)]
        for client in clients:
            self.login(client, "buyer")

        def submit(client):
            return client.post("/api/requests", headers=headers, json=body)

        with ThreadPoolExecutor(4) as pool:
            responses = list(pool.map(submit, clients))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 200, 200, 201])
        self.assertEqual(len({r.json()["id"] for r in responses}), 1)
        records = clients[0].get("/api/dashboard").json()["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(len(records[0]["events"]), 2)

    def test_security_headers_present(self):
        response = self.buyer.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(response.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")

    def test_end_to_end_and_persistent_audit(self):
        self.assertEqual(self.buyer.get("/api/requests").status_code, 401)
        self.login(self.buyer, "buyer")
        self.login(self.approver, "approver")
        record = self.create(self.buyer)
        self.assertEqual(record["status"], "AWAITING_APPROVAL")
        self.assertEqual(record["recommendation"]["supplier"], "Andes Hardware")
        self.assertEqual(
            {e for q in record["quotes"] for e in q["exclusions"]},
            {"delivery_deadline", "supplier_not_approved"},
        )
        rid = record["id"]
        self.assertEqual(self.buyer.post(f"/api/requests/{rid}/order").status_code, 409)
        self.assertEqual(
            self.buyer.post(f"/api/requests/{rid}/decision", json={"approve": True, "reason": "Cumple"}).status_code,
            403,
        )
        self.assertEqual(
            self.approver.post(f"/api/requests/{rid}/decision", json={"approve": True, "reason": "Cumple"}).status_code,
            200,
        )
        self.assertEqual(self.approver.post(f"/api/requests/{rid}/order").status_code, 403)
        order = self.buyer.post(f"/api/requests/{rid}/order").json()
        self.assertEqual(self.buyer.post(f"/api/requests/{rid}/order").json(), order)
        self.app = create_app(self.db, **self.settings)
        renewed = self.client()
        self.login(renewed, "buyer")
        audit = renewed.get(f"/api/requests/{rid}").json()["events"]
        self.assertEqual([e["event"] for e in audit], ["REQUESTED", "EVALUATED", "APPROVED", "ORDERED"])
        self.assertEqual(audit[2]["actor"], "Aprobador demo")
        self.assertEqual(
            [(e.get("actor_role"), e.get("actor_id")) for e in audit],
            [
                ("buyer", "demo:buyer"),
                (None, None),
                ("approver", "demo:approver"),
                ("buyer", "demo:buyer"),
            ],
        )
        self.assertEqual(self.client().get("/api/dashboard").status_code, 401)
        dashboard = renewed.get("/api/dashboard").json()
        self.assertEqual(dashboard["records"][0]["events"], audit)
        self.assertEqual(dashboard["spend"], renewed.get("/api/spend").json())
        self.assertEqual(renewed.get("/api/spend").json()[0]["total_cents"], 1_600_000)

    def test_rejection_and_no_eligible_quote_in_portal(self):
        self.login(self.buyer, "buyer")
        self.login(self.approver, "approver")

        rejected = self.create(self.buyer)
        rid = rejected["id"]
        res = self.approver.post(f"/api/requests/{rid}/decision", json={"approve": False, "reason": "Sin prioridad"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "REJECTED")
        self.assertEqual(self.buyer.post(f"/api/requests/{rid}/order").status_code, 409)

        ineligible = self.create(self.buyer, budget_cents=100_000)
        self.assertEqual(ineligible["status"], "NO_ELIGIBLE_QUOTE")
        self.assertIsNone(ineligible["recommendation"])
        self.assertEqual(
            self.approver.post(
                f"/api/requests/{ineligible['id']}/decision",
                json={"approve": True, "reason": "Intentar forzar"},
            ).status_code,
            409,
        )

    def test_isolation_between_two_buyers_in_google_mode(self):
        origin = "https://demo.example"
        secret = "d" * 48
        roles = {"sub-a": "buyer", "sub-b": "buyer", "sub-ap": "approver"}
        app = create_app(
            self.db,
            mode="google",
            origin=origin,
            secret=secret,
            google_id="dummy",
            google_secret="dummy",
            roles=roles,
        )
        buyer_a = TestClient(app, base_url=origin, headers={"origin": origin})
        buyer_b = TestClient(app, base_url=origin, headers={"origin": origin})
        approver = TestClient(app, base_url=origin, headers={"origin": origin})

        buyer_a.cookies.set(
            "procurement_session",
            self._signed_cookie(secret, {"identity": {"id": "google:sub-a", "name": "Ana", "role": "buyer"}}),
        )
        buyer_b.cookies.set(
            "procurement_session",
            self._signed_cookie(secret, {"identity": {"id": "google:sub-b", "name": "Beto", "role": "buyer"}}),
        )
        approver.cookies.set(
            "procurement_session",
            self._signed_cookie(secret, {"identity": {"id": "google:sub-ap", "name": "Clara", "role": "approver"}}),
        )

        rec_a = buyer_a.post(
            "/api/requests",
            json={"text": "necesito 20 notebooks", "budget_cents": 1_700_000, "max_delivery_days": 10},
        ).json()
        rid_a = rec_a["id"]
        self.assertEqual(approver.post(f"/api/requests/{rid_a}/decision", json={"approve": True, "reason": "OK"}).status_code, 200)
        self.assertEqual(buyer_b.get(f"/api/requests/{rid_a}").status_code, 404)
        self.assertEqual(buyer_b.post(f"/api/requests/{rid_a}/order").status_code, 404)
        self.assertEqual(buyer_b.get("/api/requests").json(), [])
        self.assertEqual(buyer_b.get("/api/spend").json(), [])
        self.assertEqual(buyer_a.post(f"/api/requests/{rid_a}/order").status_code, 200)
        self.assertEqual(len(buyer_a.get("/api/spend").json()), 1)
        self.assertEqual(buyer_b.get("/api/spend").json(), [])

    def test_no_self_approval_even_after_role_change(self):
        self.login(self.buyer, "buyer")
        rid = self.create(self.buyer)["id"]
        signed_state = self.buyer.cookies.get("procurement_session")
        signer = TimestampSigner(self.settings["secret"])
        data = json.loads(base64.b64decode(signer.unsign(signed_state)))
        data["identity"]["role"] = "approver"
        updated = self._signed_cookie(self.settings["secret"], data)
        self.buyer.cookies.clear()
        self.buyer.cookies.set("procurement_session", updated)
        res = self.buyer.post(f"/api/requests/{rid}/decision", json={"approve": True, "reason": "Mi solicitud"})
        self.assertEqual(res.status_code, 403)
        self.assertIn("propia", res.json()["detail"])

    def test_catalog_failure_does_not_save_request(self):
        import httpx

        self.login(self.buyer, "buyer")
        for error in (httpx.ReadTimeout("timeout"), ValueError("bad response")):
            with patch("app.catalog.httpx.get", side_effect=error):
                response = self.buyer.post(
                    "/api/requests",
                    json={"text": "20 notebooks", "budget_cents": 1700000, "max_delivery_days": 10},
                )
                self.assertEqual(response.status_code, 503)
                self.assertEqual(self.buyer.get("/api/requests").json(), [])

    def test_catalog_startup_retries_only_the_read(self):
        import httpx

        self.login(self.buyer, "buyer")
        request = httpx.Request("GET", "https://example.test/catalog")
        ready = httpx.Response(
            200,
            request=request,
            json=[dict(supplier="Andes Hardware", unit_cents=80000, delivery_days=5, approved=True)],
        )
        with patch(
            "app.catalog.httpx.get",
            side_effect=[httpx.Response(503, request=request), ready],
        ) as get:
            record = self.create(self.buyer)
            self.assertEqual(get.call_count, 2)
        self.assertEqual([r["id"] for r in self.buyer.get("/api/requests").json()], [record["id"]])

    def test_csrf_and_input_guard(self):
        self.assertEqual(
            self.buyer.post(
                "/api/auth/demo",
                json={"role": "buyer"},
                headers={"origin": "http://invalid.example"},
            ).status_code,
            403,
        )
        self.login(self.buyer, "buyer")
        self.assertEqual(
            self.buyer.post("/api/requests", json={"text": "necesito notebooks", "budget_cents": 1_700_000}).status_code,
            422,
        )
        self.assertEqual(self.buyer.get("/api/requests").json(), [])

    def test_google_role_mapping_is_explicit(self):
        roles = {"google-subject": "buyer"}
        self.assertIsNone(role_for({"sub": "google-subject", "email_verified": False}, roles))
        self.assertIsNone(role_for({"sub": "another-subject", "email_verified": True}, roles))
        self.assertEqual(role_for({"sub": "google-subject", "email_verified": True}, roles), "buyer")

    def test_google_login_requests_account_selection(self):
        origin = "https://demo.example"
        app = create_app(
            self.db,
            mode="google",
            origin=origin,
            secret="b" * 48,
            google_id="dummy",
            google_secret="dummy",
            roles={},
        )
        with patch(
            "authlib.integrations.starlette_client.apps.StarletteOAuth2App.authorize_redirect",
            return_value=RedirectResponse("https://accounts.google.com"),
        ) as login:
            response = TestClient(app, base_url=origin).get("/api/auth/google", follow_redirects=False)
            self.assertEqual(response.status_code, 307)
            self.assertEqual(login.await_args.args[1], origin + "/api/auth/google/callback")
            self.assertEqual(login.await_args.kwargs.get("prompt"), "select_account")

    def test_google_callback_authorized_unassigned_and_error(self):
        origin = "https://demo.example"
        app = create_app(
            self.db,
            mode="google",
            origin=origin,
            secret="e" * 48,
            google_id="dummy",
            google_secret="dummy",
            roles={"ok-sub": "buyer"},
        )
        client = TestClient(app, base_url=origin)

        # Autorizado -> 303 / y sesión establecida.
        with patch(
            "authlib.integrations.starlette_client.apps.StarletteOAuth2App.authorize_access_token",
            return_value={"userinfo": {"sub": "ok-sub", "email_verified": True, "name": "Lucía"}},
        ):
            res = client.get("/api/auth/google/callback", follow_redirects=False)
            self.assertEqual(res.status_code, 303)
            self.assertEqual(res.headers.get("location"), "/")
        sess = client.get("/api/auth/session").json()
        self.assertEqual(sess["user"], {"id": "google:ok-sub", "name": "Lucía", "role": "buyer"})

        # Sin rol asignado (JSON) -> 403 con google_subject.
        with patch(
            "authlib.integrations.starlette_client.apps.StarletteOAuth2App.authorize_access_token",
            return_value={"userinfo": {"sub": "new-sub-123", "email_verified": True}},
        ):
            res_json = client.get(
                "/api/auth/google/callback",
                headers={"accept": "application/json"},
            )
            self.assertEqual(res_json.status_code, 403)
            self.assertEqual(res_json.json()["google_subject"], "new-sub-123")

        # Sin rol asignado (navegador HTML) -> 403 HTML escapado.
        with patch(
            "authlib.integrations.starlette_client.apps.StarletteOAuth2App.authorize_access_token",
            return_value={"userinfo": {"sub": "<script>x</script>", "email_verified": True}},
        ):
            res_html = client.get(
                "/api/auth/google/callback",
                headers={"accept": "text/html,application/xhtml+xml"},
            )
            self.assertEqual(res_html.status_code, 403)
            self.assertIn("text/html", res_html.headers.get("content-type", ""))
            self.assertNotIn("<script>x</script>", res_html.text)
            self.assertIn("&lt;script&gt;x&lt;/script&gt;", res_html.text)

        # Error OAuth -> 401.
        with patch(
            "authlib.integrations.starlette_client.apps.StarletteOAuth2App.authorize_access_token",
            side_effect=OAuthError(error="invalid_grant"),
        ):
            res_err = client.get("/api/auth/google/callback")
            self.assertEqual(res_err.status_code, 401)

    def test_demo_inaccessible_in_google_mode(self):
        app = create_app(
            self.db,
            mode="google",
            origin="https://demo.example",
            secret="b" * 48,
            google_id="dummy",
            google_secret="dummy",
            roles={"id": "buyer"},
        )
        api = TestClient(app, base_url="https://demo.example", headers={"origin": "https://demo.example"})
        self.assertEqual(api.post("/api/auth/demo", json={"role": "buyer"}).status_code, 404)
        self.assertEqual(api.get("/api/auth/session").json()["mode"], "google")
