"""Authenticated browser entry point. All orders and suppliers are synthetic."""
import html
import hashlib
from time import perf_counter
import json
import os
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Literal, TypedDict
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from authlib.integrations.base_client import OAuthError
from authlib.integrations.starlette_client import OAuth
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.middleware.sessions import SessionMiddleware

from app.domain import DecisionBody, RequestBody, compare, event, require_status
from app.rag import PolicyAssistant, PolicyQuestionBody
from app.store import Store


class IntakeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=300)
    budget_cents: int = Field(gt=0, le=10**12, strict=True)
    max_delivery_days: int = Field(ge=1, le=365, strict=True)


class FlowState(TypedDict, total=False):
    input: dict
    request: dict
    quotes: list
    recommendation: dict | None


class LoginDemo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["buyer", "approver"]


def validate_request(state):
    from app.agent_flow import Intake, demo_parse

    try:
        incoming = dict(state["input"])
        parsed = Intake.model_validate(demo_parse(incoming.pop("text")))
        values = RequestBody.model_validate({**parsed.model_dump(), **incoming})
    except ValidationError as exc:
        raise HTTPException(422, "Indicá una cantidad: «necesito 20 notebooks».") from exc
    return {"request": values.model_dump()}


def evaluate_quotes(state):
    quotes, recommendation = compare(state["request"])
    return {"quotes": quotes, "recommendation": recommendation}


@lru_cache(maxsize=1)
def build_graph():
    from langgraph.graph import END, START, StateGraph

    graph = StateGraph(FlowState)
    graph.add_node("intake", validate_request)
    graph.add_node("compare_and_apply_policy", evaluate_quotes)
    graph.add_edge(START, "intake")
    graph.add_edge("intake", "compare_and_apply_policy")
    graph.add_edge("compare_and_apply_policy", END)
    return graph.compile()


@lru_cache(maxsize=1)
def get_policy_assistant() -> PolicyAssistant:
    return PolicyAssistant()


DEMO = {
    "buyer": {"id": "demo:buyer", "name": "Comprador demo", "role": "buyer"},
    "approver": {"id": "demo:approver", "name": "Aprobador demo", "role": "approver"},
}
ROLES = {"buyer", "approver"}
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def actor_event(name, actor, **details):
    return event(
        name,
        actor=actor["name"],
        actor_id=actor["id"],
        actor_role=actor["role"],
        **details,
    )


def total_spend(orders):
    if not orders:
        return []
    from app.analytics import spend
    return spend(orders)


def role_for(claims, roles):
    subject = claims.get("sub")
    if not isinstance(subject, str) or claims.get("email_verified") is not True:
        return None
    role = roles.get(subject)
    return role if role in ROLES else None


def _unassigned_role_response(request: Request, subject: str):
    detail = (
        "Tu cuenta no tiene un rol habilitado. "
        "Compartí este identificador con quien administre la demo."
    )
    accept = request.headers.get("accept", "")
    if "text/html" in accept and "application/json" not in accept:
        safe_subject = html.escape(subject)
        safe_detail = html.escape(detail)
        body = (
            "<!doctype html><html lang='es'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Acceso pendiente · Orquestador de compras</title></head>"
            "<body style='font-family:system-ui,sans-serif;max-width:560px;margin:48px auto;padding:0 20px;color:#182534'>"
            "<h1>Acceso pendiente</h1>"
            f"<p>{safe_detail}</p>"
            f"<p><strong>Identificador Google:</strong> <code>{safe_subject}</code></p>"
            "<p><a href='/'>Volver al portal</a></p></body></html>"
        )
        return HTMLResponse(body, status_code=403)
    return JSONResponse({"detail": detail, "google_subject": subject}, status_code=403)


def create_app(
    db_path=None,
    *,
    mode=None,
    origin=None,
    secret=None,
    google_id=None,
    google_secret=None,
    roles=None,
    policy_assistant=None,
):
    mode = mode or os.getenv("PROCUREMENT_AUTH_MODE", "google")
    origin = (origin or os.getenv("PROCUREMENT_ORIGIN", "http://127.0.0.1:5173")).rstrip("/")
    origin_url = urlsplit(origin)
    if mode not in {"demo", "google"} or origin_url.path or origin_url.query or origin_url.fragment or origin_url.username:
        raise RuntimeError("Revisá PROCUREMENT_AUTH_MODE y PROCUREMENT_ORIGIN.")
    if mode == "demo" and (origin_url.hostname not in LOOPBACK or origin_url.scheme != "http"):
        raise RuntimeError("El modo demo requiere un origen HTTP de loopback.")
    if mode == "google" and (not origin_url.hostname or not (origin_url.scheme == "https" or (origin_url.scheme == "http" and origin_url.hostname in LOOPBACK))):
        raise RuntimeError("El modo Google requiere HTTPS salvo en desarrollo local.")
    secret = secret or os.getenv("PROCUREMENT_SESSION_SECRET")
    if mode == "google" and (not secret or len(secret) < 32):
        raise RuntimeError("Definí PROCUREMENT_SESSION_SECRET (mínimo 32 caracteres aleatorios).")
    secret = secret or secrets.token_urlsafe(48)
    roles = roles if roles is not None else json.loads(os.getenv("PROCUREMENT_GOOGLE_ROLES", "{}"))
    if not isinstance(roles, dict) or any(
        not isinstance(k, str) or not k.strip() or v not in ROLES for k, v in roles.items()
    ):
        raise RuntimeError("PROCUREMENT_GOOGLE_ROLES debe mapear identificadores Google a buyer o approver.")
    oauth = OAuth()
    if mode == "google":
        google_id = google_id or os.getenv("GOOGLE_CLIENT_ID")
        google_secret = google_secret or os.getenv("GOOGLE_CLIENT_SECRET")
        if not google_id or not google_secret:
            raise RuntimeError("Configurá GOOGLE_CLIENT_ID y GOOGLE_CLIENT_SECRET.")
        oauth.register(
            "google",
            client_id=google_id,
            client_secret=google_secret,
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256"},
        )
    store = Store(db_path or os.getenv("DATABASE_URL") or Path("procurement-web.db"))
    store.initialize()
    def assistant():
        return policy_assistant if policy_assistant is not None else get_policy_assistant()

    app = FastAPI(title="Procurement Orchestrator", version="0.6.0-alpha.1", docs_url=None, redoc_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie="procurement_session",
        https_only=origin_url.scheme == "https",
        same_site="lax",
        max_age=3600,
    )

    @app.middleware("http")
    async def protect_origin(request: Request, call_next):
        started = perf_counter()
        if mode == "demo" and (request.client is None or request.client.host not in LOOPBACK):
            response = JSONResponse({"detail": "La demo está restringida a la computadora local."}, status_code=403)
        elif request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") != origin:
            response = JSONResponse({"detail": "Origen no permitido."}, status_code=403)
        else:
            response = await call_next(request)
        response.headers.append("Server-Timing", f"api;dur={(perf_counter() - started) * 1000:.1f}")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def identity(request, role=None):
        user = request.session.get("identity")
        if not isinstance(user, dict):
            raise HTTPException(401, "Iniciá sesión para continuar.")
        user = dict(user)
        if mode == "google":
            uid = str(user.get("id", ""))
            user["role"] = roles.get(uid.removeprefix("google:")) if uid.startswith("google:") else None
        if user.get("role") not in ROLES or (role and user["role"] != role):
            raise HTTPException(403, "Tu rol no permite esta acción.")
        return user

    def visible(record, actor):
        if not record.get("requested_by") or (actor["role"] == "buyer" and record["requested_by"] != actor["id"]):
            raise HTTPException(404, "Solicitud no encontrada.")
        return record

    @app.get("/api/health")
    def health():
        return {"status": "ok", "simulation": True}

    @app.get("/api/auth/session")
    def session(request: Request):
        if not request.session.get("identity"):
            return {"user": None, "mode": mode}
        try:
            return {"user": identity(request), "mode": mode}
        except HTTPException:
            return {"user": None, "mode": mode}

    @app.post("/api/auth/demo")
    def demo_login(body: LoginDemo, request: Request):
        if mode != "demo":
            raise HTTPException(404, "Modo no habilitado.")
        request.session.clear()
        request.session["identity"] = DEMO[body.role]
        return {"user": DEMO[body.role], "mode": mode}

    @app.post("/api/auth/logout")
    def logout(request: Request):
        request.session.clear()
        return {"user": None, "mode": mode}

    @app.get("/api/auth/google")
    async def login(request: Request):
        if mode != "google":
            raise HTTPException(404, "Modo no habilitado.")
        return await oauth.google.authorize_redirect(
            request, origin + "/api/auth/google/callback", prompt="select_account"
        )

    @app.get("/api/auth/google/callback")
    async def callback(request: Request):
        if mode != "google":
            raise HTTPException(404, "Modo no habilitado.")
        try:
            token = await oauth.google.authorize_access_token(request)
            claims = token.get("userinfo") or {}
        except OAuthError as exc:
            raise HTTPException(401, "No se pudo validar la sesión de Google.") from exc
        role = role_for(claims, roles)
        if not role:
            if claims.get("email_verified") is True and isinstance(claims.get("sub"), str):
                return _unassigned_role_response(request, claims["sub"])
            raise HTTPException(403, "La identidad de Google no tiene un rol habilitado.")
        request.session.clear()
        request.session["identity"] = {
            "id": "google:" + claims["sub"],
            "name": str(claims.get("name") or "Usuario")[:80],
            "role": role,
        }
        return RedirectResponse("/", status_code=303)

    @app.get("/api/dashboard")
    def dashboard(request: Request):
        actor = identity(request)
        records, orders = store.dashboard(actor)
        return {"records": records, "spend": total_spend(orders)}

    @app.get("/api/requests")
    def list_requests(request: Request):
        return store.list_cases(identity(request), limit=100)

    @app.get("/api/requests/{rid}")
    def get_request(rid: UUID, request: Request):
        return visible(store.read(rid), identity(request))

    @app.post("/api/requests", status_code=201)
    def create_request(
        body: IntakeBody, request: Request, response: Response,
        idempotency_key: UUID | None = Header(default=None),
    ):
        actor = identity(request, "buyer")
        key = str(idempotency_key) if idempotency_key else None
        fingerprint = None
        if key:
            fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
            existing = store.replay(actor["id"], key, fingerprint)
            if existing:
                response.status_code = 200
                return existing
        result = build_graph().invoke({"input": body.model_dump()})
        chosen = result["recommendation"]
        record = {
            "id": str(uuid4()),
            "status": "AWAITING_APPROVAL" if chosen else "NO_ELIGIBLE_QUOTE",
            "requested_by": actor["id"],
            "request": result["request"],
            "quotes": result["quotes"],
            "recommendation": chosen,
            "order": None,
            "events": [
                actor_event("REQUESTED", actor),
                event("EVALUATED", actor="LangGraph / política", eligible=chosen is not None),
            ],
        }
        saved = store.insert(record, key, fingerprint)
        if saved["id"] != record["id"]:
            response.status_code = 200
        return saved

    @app.post("/api/requests/{rid}/decision")
    def decision(rid: UUID, body: DecisionBody, request: Request):
        actor = identity(request, "approver")

        def change(record):
            visible(record, actor)
            if record["requested_by"] == actor["id"]:
                raise HTTPException(403, "No podés aprobar tu propia solicitud.")
            require_status(record, "AWAITING_APPROVAL")
            record["status"] = "APPROVED" if body.approve else "REJECTED"
            record["events"].append(actor_event(record["status"], actor, reason=body.reason))
            return record

        return store.change(rid, change)

    @app.post("/api/requests/{rid}/order")
    def issue(rid: UUID, request: Request):
        actor = identity(request, "buyer")

        def change(record):
            visible(record, actor)
            if record["status"] == "ORDERED":
                return record["order"]
            require_status(record, "APPROVED")
            quote, data = record["recommendation"], record["request"]
            record["order"] = {
                "id": str(uuid4()),
                "request_id": record["id"],
                "supplier": quote["supplier"],
                "total_cents": quote["total_cents"],
                "currency": quote["currency"],
                "quantity": data["quantity"],
                "item": data["item"],
                "simulated": True,
            }
            record["status"] = "ORDERED"
            record["events"].append(actor_event("ORDERED", actor))
            return record["order"]

        return store.change(rid, change)

    @app.get("/api/spend")
    def spending(request: Request):
        return total_spend(store.list_orders(identity(request)))

    @app.get("/api/policies/documents")
    def policy_documents(request: Request):
        identity(request)
        return {"documents": assistant().documents(), "advisory_only": True}

    @app.post("/api/policies/ask")
    def ask_policies(body: PolicyQuestionBody, request: Request):
        identity(request)
        return assistant().ask(body.question)

    return app
