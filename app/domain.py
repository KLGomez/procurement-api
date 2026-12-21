"""Modelos de dominio y reglas deterministas de comparación de ofertas."""
from datetime import datetime, timezone
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.catalog import offers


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
        quotes.append({
            "supplier": supplier,
            "unit_cents": unit,
            "total_cents": total,
            "delivery_days": days,
            "exclusions": exclusions,
            "currency": "USD",
            "source": "synthetic_catalog",
        })
    chosen = min(
        (q for q in quotes if not q["exclusions"]),
        key=lambda q: (q["total_cents"], q["delivery_days"], q["supplier"]),
        default=None,
    )
    return quotes, chosen


def require_status(record, expected):
    if record["status"] != expected:
        raise HTTPException(409, f"Expected {expected}; current state is {record['status']}")
