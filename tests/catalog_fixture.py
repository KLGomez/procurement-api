import os
import unittest
from unittest.mock import patch

import httpx


class CatalogTest(unittest.TestCase):
    def setUp(self):
        if os.getenv("LIVE_QUOTES") == "1":
            return
        response = httpx.Response(200, request=httpx.Request("GET", "http://fixture"), json=[
            dict(supplier="Andes Hardware", unit_cents=80000, delivery_days=5, approved=True),
            dict(supplier="Delta Empresas", unit_cents=76000, delivery_days=14, approved=True),
            dict(supplier="Sur Equipos", unit_cents=73000, delivery_days=4, approved=False),
        ])
        self.enterContext(patch("app.catalog.httpx.get", return_value=response))
