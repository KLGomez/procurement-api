import os

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class Offer(BaseModel):
    model_config = ConfigDict(strict=True)
    supplier: str = Field(min_length=1, max_length=120)
    unit_cents: int = Field(gt=0, le=10**12)
    delivery_days: int = Field(gt=0)
    approved: bool


def offers() -> list[Offer]:
    base = os.getenv("QUOTES_URL", "http://127.0.0.1:8001").rstrip("/")
    try:
        response = httpx.get(base + "/v1/catalog/notebooks", timeout=10)
        response.raise_for_status()
        return TypeAdapter(list[Offer]).validate_json(response.content)
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "Cotizaciones no disponibles. Intentá de nuevo.") from exc
