"""API histórica v0.1/v0.2 sin autenticación. Solo para pruebas y CLI local."""
import os
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import FastAPI

from app.domain import DecisionBody, RequestBody, compare, event, require_status
from app.store import Store

__all__ = [
    "DecisionBody",
    "RequestBody",
    "Store",
    "compare",
    "create_app",
    "event",
    "require_status",
]


def create_app(db_path=None):
    store = Store(db_path or os.getenv("DATABASE_URL") or Path("procurement.db"))
    store.initialize()
    app = FastAPI(title="Procurement Orchestrator · Simulation", version="0.2.0")

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": "simulation"}

    @app.post("/requests", status_code=201)
    def create(body: RequestBody):
        record = {
            "id": str(uuid4()),
            "status": "REQUESTED",
            "request": body.model_dump(),
            "currency": "USD",
            "quotes": [],
            "recommendation": None,
            "order": None,
            "events": [event("REQUESTED")],
        }
        store.insert(record)
        return record

    @app.get("/requests/{rid}")
    def get_request(rid: UUID):
        return store.read(rid)

    @app.post("/requests/{rid}/evaluate")
    def evaluate(rid: UUID):
        # Leer y llamar al catálogo HTTP fuera de la transacción de escritura.
        snapshot = store.read(rid)
        require_status(snapshot, "REQUESTED")
        quotes, chosen = compare(snapshot["request"])

        def transition(record):
            require_status(record, "REQUESTED")
            record.update(
                quotes=quotes,
                recommendation=chosen,
                status="AWAITING_APPROVAL" if chosen else "NO_ELIGIBLE_QUOTE",
            )
            record["events"].append(event("EVALUATED", eligible=chosen is not None))
            return record

        return store.change(rid, transition)

    @app.post("/requests/{rid}/decision")
    def decide(rid: UUID, body: DecisionBody):
        def transition(record):
            require_status(record, "AWAITING_APPROVAL")
            status = "APPROVED" if body.approve else "REJECTED"
            record["status"] = status
            record["events"].append(event(status, reason=body.reason, actor="demo_human"))
            return record

        return store.change(rid, transition)

    @app.post("/requests/{rid}/order")
    def order(rid: UUID):
        def transition(record):
            if record["status"] == "ORDERED":
                return record["order"]
            require_status(record, "APPROVED")
            q = record["recommendation"]
            record["order"] = {
                "id": str(uuid4()),
                "request_id": record["id"],
                "supplier": q["supplier"],
                "total_cents": q["total_cents"],
                "currency": q["currency"],
                "quantity": record["request"]["quantity"],
                "item": record["request"]["item"],
                "simulated": True,
            }
            record["status"] = "ORDERED"
            record["events"].append(event("ORDERED"))
            return record["order"]

        return store.change(rid, transition)

    return app
