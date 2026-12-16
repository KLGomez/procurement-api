from tests.catalog_fixture import CatalogTest
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient
from app.main import create_app


class ProcurementTests(CatalogTest):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.getenv("TEST_DATABASE_URL") or str(Path(self.tmp.name) / "test.db")
        self.client = TestClient(create_app(self.db))

    def request(self, **overrides):
        response = self.client.post("/requests", json={
            "item": "notebooks", "quantity": 20, "budget_cents": 1700000,
            "max_delivery_days": 10, **overrides
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def test_approved_order_survives_restart_and_replay(self):
        rid = self.request()
        comparison = self.client.post(f"/requests/{rid}/evaluate").json()
        self.assertEqual(comparison["recommendation"]["supplier"], "Andes Hardware")
        self.assertEqual(comparison["recommendation"]["total_cents"], 1600000)
        decisions = {q["supplier"]: q["exclusions"] for q in comparison["quotes"]}
        self.assertEqual(decisions["Delta Empresas"], ["delivery_deadline"])
        self.assertEqual(decisions["Sur Equipos"], ["supplier_not_approved"])
        response = self.client.post(f"/requests/{rid}/decision", json={"approve": True, "reason": "Approved within budget"})
        self.assertEqual(response.status_code, 200, response.text)
        first = self.client.post(f"/requests/{rid}/order")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertTrue(first.json()["simulated"])
        reboot = TestClient(create_app(self.db))
        self.assertEqual(first.json(), reboot.post(f"/requests/{rid}/order").json())
        case = reboot.get(f"/requests/{rid}").json()
        self.assertEqual(case["status"], "ORDERED")
        self.assertEqual([e["event"] for e in case["events"]], ["REQUESTED", "EVALUATED", "APPROVED", "ORDERED"])

    def test_order_requires_approval_and_rejection_is_final(self):
        rid = self.request()
        self.assertEqual(self.client.post(f"/requests/{rid}/order").status_code, 409)
        self.client.post(f"/requests/{rid}/evaluate")
        self.assertEqual(self.client.post(f"/requests/{rid}/order").status_code, 409)
        response = self.client.post(f"/requests/{rid}/decision", json={"approve": False, "reason": "No longer needed"})
        self.assertEqual(response.json()["status"], "REJECTED")
        self.assertEqual(self.client.post(f"/requests/{rid}/order").status_code, 409)
        self.assertEqual(self.client.post(f"/requests/{rid}/decision", json={"approve": True, "reason": "Changed mind"}).status_code, 409)

    def test_exceeded_budget_cannot_be_approved(self):
        rid = self.request(budget_cents=10000)
        response = self.client.post(f"/requests/{rid}/evaluate")
        self.assertIsNone(response.json()["recommendation"])
        self.assertEqual(response.json()["status"], "NO_ELIGIBLE_QUOTE")
        self.assertEqual(self.client.post(f"/requests/{rid}/decision", json={"approve": True, "reason": "Try bypass"}).status_code, 409)

    def test_rejects_zero_quantity(self):
        response = self.client.post("/requests", json={"item":"notebooks","quantity":0,"budget_cents":1700000,"max_delivery_days":10})
        self.assertEqual(response.status_code, 422)

    def test_unknown_item_does_not_fabricate_quotes(self):
        rid = self.request(item="desks")
        result = self.client.post(f"/requests/{rid}/evaluate").json()
        self.assertEqual(result["quotes"], [])
        self.assertIsNone(result["recommendation"])

    def test_simultaneous_retries_return_one_order(self):
        rid = self.request()
        self.client.post(f"/requests/{rid}/evaluate")
        self.client.post(f"/requests/{rid}/decision", json={"approve": True,"reason":"Approved"})
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.client.post(f"/requests/{rid}/order"), range(4)))
        self.assertEqual([r.status_code for r in results], [200] * 4)
        self.assertEqual(len({r.json()["id"] for r in results}), 1)
        record = self.client.get(f"/requests/{rid}").json()
        self.assertEqual(sum(e["event"] == "ORDERED" for e in record["events"]), 1)

if __name__ == "__main__":
    unittest.main()
