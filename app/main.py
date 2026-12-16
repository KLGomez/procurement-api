from app.catalog import offers
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    quantity: int = Field(gt=0, le=10000, strict=True)
    budget_cents: int = Field(gt=0, le=10**12, strict=True)
    max_delivery_days: int = Field(ge=1, le=365, strict=True)


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve: bool = Field(strict=True)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


def event(name, **details):
    return {"event": name, "at": datetime.now(timezone.utc).isoformat(), **details}


def compare(data):
    if data["item"].casefold() not in {"notebook", "notebooks"}:
        return [], None
    quotes = []
    for offer in offers():
        supplier, unit = offer.supplier, offer.unit_cents
        days, approved = offer.delivery_days, offer.approved
        total = unit * data["quantity"]
        exclusions = []
        if not approved:
            exclusions.append("supplier_not_approved")
        if days > data["max_delivery_days"]:
            exclusions.append("delivery_deadline")
        if total > data["budget_cents"]:
            exclusions.append("budget_exceeded")
        quotes.append({"supplier": supplier, "unit_cents": unit, "total_cents": total,
                       "delivery_days": days, "exclusions": exclusions,
                       "currency": "USD", "source": "synthetic_catalog"})
    chosen = min((q for q in quotes if not q["exclusions"]),
                 key=lambda q: (q["total_cents"], q["delivery_days"], q["supplier"]), default=None)
    return quotes, chosen


class Store:
    def __init__(self, target):
        self.target = str(target)
        self.postgres = self.target.startswith(("postgresql://", "postgres://"))

    @contextmanager
    def transaction(self, write=False):
        if self.postgres:
            import psycopg
            conn = psycopg.connect(self.target)
        else:
            conn = sqlite3.connect(self.target, timeout=10)
        try:
            if write and not self.postgres:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def query(self, conn, sql, params=()):
        return conn.execute(sql.replace("?", "%s") if self.postgres else sql, params)

    def initialize(self):
        with self.transaction(write=True) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS procurement_case (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")

    def insert(self, record):
        with self.transaction(write=True) as conn:
            self.query(conn, "INSERT INTO procurement_case (id,payload) VALUES (?,?)",
                       (record["id"], json.dumps(record)))

    def load(self, conn, rid, lock=False):
        suffix = " FOR UPDATE" if lock and self.postgres else ""
        row = self.query(conn, "SELECT payload FROM procurement_case WHERE id=?" + suffix, (str(rid),)).fetchone()
        if row is None:
            raise HTTPException(404, "Request not found")
        return json.loads(row[0])

    def read(self, rid):
        with self.transaction() as conn:
            return self.load(conn, rid)

    def change(self, rid, transition):
        with self.transaction(write=True) as conn:
            record = self.load(conn, rid, lock=True)
            result = transition(record)
            self.query(conn, "UPDATE procurement_case SET payload=? WHERE id=?", (json.dumps(record), str(rid)))
            return result


def require_status(record, expected):
    if record["status"] != expected:
        raise HTTPException(409, f"Expected {expected}; current state is {record['status']}")


def create_app(db_path=None):
    store = Store(db_path or os.getenv("DATABASE_URL") or Path("procurement.db"))
    store.initialize()
    app = FastAPI(title="Procurement Orchestrator · Simulation", version="0.2.0")

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": "simulation"}

    @app.post("/requests", status_code=201)
    def create(body: RequestBody):
        record = {"id": str(uuid4()), "status": "REQUESTED", "request": body.model_dump(),
                  "currency": "USD", "quotes": [], "recommendation": None, "order": None,
                  "events": [event("REQUESTED")]}
        store.insert(record)
        return record

    @app.get("/requests/{rid}")
    def get_request(rid: UUID):
        return store.read(rid)

    @app.post("/requests/{rid}/evaluate")
    def evaluate(rid: UUID):
        def transition(record):
            require_status(record, "REQUESTED")
            quotes, chosen = compare(record["request"])
            record.update(quotes=quotes, recommendation=chosen,
                          status="AWAITING_APPROVAL" if chosen else "NO_ELIGIBLE_QUOTE")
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
            record["order"] = {"id": str(uuid4()), "request_id": record["id"],
                               "supplier": q["supplier"], "total_cents": q["total_cents"],
                               "currency": q["currency"], "quantity": record["request"]["quantity"],
                               "item": record["request"]["item"], "simulated": True}
            record["status"] = "ORDERED"
            record["events"].append(event("ORDERED"))
            return record["order"]
        return store.change(rid, transition)
    return app
