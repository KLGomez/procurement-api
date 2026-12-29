import os
import logging
import time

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
    started = time.perf_counter()
    try:
        # Render puede tardar cerca de un minuto en reactivar el catálogo.
        # Solo se repite el GET, nunca la creación de la solicitud.
        for attempt, seconds in enumerate((12, 62)):
            try:
                response = httpx.get(base + "/v1/catalog/notebooks",
                                     timeout=httpx.Timeout(seconds, connect=5))
                if attempt or response.status_code not in (502, 503, 504):
                    break
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                if attempt:
                    raise
            time.sleep(1)
        response.raise_for_status()
        return TypeAdapter(list[Offer]).validate_json(response.content)
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "Cotizaciones no disponibles. Intentá de nuevo.") from exc
    finally:
        logging.getLogger("uvicorn.error").info(
            "catalog duration_ms=%.1f attempts=%d", (time.perf_counter() - started) * 1000, attempt + 1
        )
