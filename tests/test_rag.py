import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.portal import create_app
from app.rag import NO_SUPPORT_MESSAGE, PolicyAssistant
from tests.catalog_fixture import CatalogTest


class PolicyRagTests(CatalogTest):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.settings = dict(mode="demo", origin="http://localhost:5173", secret="c" * 48)
        self.db = Path(self.dir.name) / "rag.db"
        self.assistant = PolicyAssistant()
        self.app = create_app(self.db, policy_assistant=self.assistant, **self.settings)

    def client(self):
        return TestClient(
            self.app,
            client=("127.0.0.1", 4000),
            headers={"origin": self.settings["origin"]},
        )

    def login(self, client, role="buyer"):
        self.assertEqual(client.post("/api/auth/demo", json={"role": role}).status_code, 200)

    def test_single_document_question_cites_exact_section(self):
        result = self.assistant.ask(
            "¿Quién tiene que aprobar la compra de 20 notebooks por USD 16.000?"
        )
        self.assertTrue(result.grounded)
        self.assertTrue(result.advisory_only)
        self.assertEqual(result.mode, "local_extractive")
        self.assertGreaterEqual(len(result.citations), 1)
        primary = result.citations[0]
        self.assertEqual(primary.document, "matriz_aprobaciones.md")
        self.assertEqual(primary.section, "2.2 Compras medianas (de USD 5.001 a USD 25.000)")
        self.assertIn("Gerente de Compras", result.answer)
        self.assertIn("Matriz de Aprobaciones — 2.2 Compras medianas", result.answer)

    def test_multi_document_question_combines_two_sources(self):
        result = self.assistant.ask(
            "Si compro 20 notebooks por USD 16.000 a un proveedor no homologado, "
            "¿quién aprueba y puede recibir la orden?"
        )
        self.assertTrue(result.grounded)
        self.assertTrue(result.advisory_only)
        docs = {c.document for c in result.citations}
        self.assertIn("matriz_aprobaciones.md", docs)
        self.assertIn("requisitos_proveedores.md", docs)
        sections = {c.section for c in result.citations}
        self.assertTrue(any(s.startswith("2.2 ") for s in sections))
        self.assertTrue(any(s.startswith("3.1 ") or s.startswith("3.4 ") for s in sections))

    def test_unsupported_questions_return_no_support(self):
        for question in (
            "¿Cuál es la política de viáticos para viajes internacionales en avión?",
            "¿Se pueden pagar compras corporativas con criptomonedas?",
        ):
            result = self.assistant.ask(question)
            self.assertFalse(result.grounded, question)
            self.assertTrue(result.advisory_only)
            self.assertEqual(result.citations, [])
            self.assertEqual(result.answer, NO_SUPPORT_MESSAGE)

    def test_endpoints_require_auth_and_never_mutate_cases(self):
        anon = self.client()
        self.assertEqual(anon.get("/api/policies/documents").status_code, 401)
        self.assertEqual(
            anon.post("/api/policies/ask", json={"question": "¿Quién aprueba USD 16.000?"}).status_code,
            401,
        )
        self.assertEqual(
            anon.post(
                "/api/policies/ask",
                json={"question": "¿Quién aprueba USD 16.000?"},
                headers={"origin": "http://evil.example"},
            ).status_code,
            403,
        )

        buyer = self.client()
        self.login(buyer, "buyer")
        docs_res = buyer.get("/api/policies/documents")
        self.assertEqual(docs_res.status_code, 200)
        names = {d["document"] for d in docs_res.json()["documents"]}
        self.assertEqual(
            names,
            {"politica_compras.md", "matriz_aprobaciones.md", "requisitos_proveedores.md"},
        )

        ask_res = buyer.post(
            "/api/policies/ask",
            json={"question": "¿Quién tiene que aprobar la compra de 20 notebooks por USD 16.000?"},
        )
        self.assertEqual(ask_res.status_code, 200, ask_res.text)
        body = ask_res.json()
        self.assertTrue(body["grounded"])
        self.assertTrue(body["advisory_only"])
        self.assertEqual(body["citations"][0]["document"], "matriz_aprobaciones.md")
        # Consultar políticas no crea ni modifica solicitudes.
        self.assertEqual(buyer.get("/api/requests").json(), [])

        approver = self.client()
        self.login(approver, "approver")
        no_support = approver.post(
            "/api/policies/ask",
            json={"question": "¿Cuál es la política de viáticos para viajes internacionales en avión?"},
        )
        self.assertEqual(no_support.status_code, 200)
        self.assertFalse(no_support.json()["grounded"])
        self.assertEqual(no_support.json()["citations"], [])

    def test_generator_only_called_when_grounded(self):
        calls = []

        def fake_generator(question, citations):
            calls.append((question, citations))
            return f"Respuesta generada con {len(citations)} cita(s)."

        assistant = PolicyAssistant(generator=fake_generator)
        miss = assistant.ask("¿Cuál es la política de viáticos para viajes internacionales?")
        self.assertFalse(miss.grounded)
        self.assertEqual(calls, [])

        hit = assistant.ask("¿Quién tiene que aprobar la compra de 20 notebooks por USD 16.000?")
        self.assertTrue(hit.grounded)
        self.assertEqual(hit.mode, "llm")
        self.assertEqual(len(calls), 1)
        self.assertGreaterEqual(len(calls[0][1]), 1)
        self.assertIn("cita(s)", hit.answer)


if __name__ == "__main__":
    unittest.main()
