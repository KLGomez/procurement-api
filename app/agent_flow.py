"""Local workflow. The model, when supplied, is limited to extracting item/quantity."""
import re
from typing import TypedDict

import duckdb
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing import Literal

from app.main import DecisionBody, RequestBody


class Intake(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item: Literal["notebooks"]
    quantity: int = Field(gt=0, le=10000, strict=True)


class GraphState(TypedDict, total=False):
    text: str
    budget_cents: int
    max_delivery_days: int
    request_body: dict
    phase: str
    message: str
    request_id: str
    case: dict
    order: dict


def demo_parse(text):
    match = re.fullmatch(r"\s*(?:necesito\s+)?([0-9]{1,5})\s+notebooks?[.!]?\s*", text, re.I)
    if match is None:
        return None
    return {"item": "notebooks", "quantity": int(match[1])}


def workflow(api, saver, extractor=demo_parse):
    def post(path, body=None):
        res = api.post(path, json=body) if body is not None else api.post(path)
        res.raise_for_status()
        return res.json()

    def intake(state):
        try:
            text = state.get("text", "")
            if not 0 < len(text) <= 300:
                raise ValueError("invalid request length")
            parsed = Intake.model_validate(extractor(text))
            request = RequestBody.model_validate({**parsed.model_dump(), "budget_cents": state.get("budget_cents"),
                                                   "max_delivery_days": state.get("max_delivery_days")})
        except (ValidationError, ValueError):
            return {"phase": "NEEDS_INPUT", "message": "Ingresá cantidad de notebooks, presupuesto y plazo."}
        return {"phase": "READY", "request_body": request.model_dump()}

    def create(state):
        case = post("/requests", state["request_body"])
        return {"request_id": case["id"], "phase": case["status"]}

    def compare(state):
        rid = state["request_id"]
        res = api.get(f"/requests/{rid}")
        res.raise_for_status()
        case = res.json()
        if case["status"] == "REQUESTED":
            case = post(f"/requests/{rid}/evaluate")
        return {"case": case, "phase": case["status"]}

    def review(state):
        match = state["case"]["recommendation"]
        reply = interrupt({"operation": "human_review", "request_id": state["request_id"],
                           "supplier": match["supplier"], "total_cents": match["total_cents"],
                           "currency": match["currency"], "delivery_days": match["delivery_days"],
                           "quotes": state["case"]["quotes"]})
        data = DecisionBody.model_validate(reply)
        rid = state["request_id"]
        res = api.get(f"/requests/{rid}")
        res.raise_for_status()
        case = res.json()
        if case["status"] == "AWAITING_APPROVAL":
            case = post(f"/requests/{rid}/decision", data.model_dump())
        return {"phase": case["status"], "case": case}

    def finalize(state):
        return {"phase": "ORDERED", "order": post(f"/requests/{state['request_id']}/order")}

    graph = StateGraph(GraphState)
    for name, fn in [("intake", intake), ("register", create), ("compare", compare), ("human_review", review), ("simulate_order", finalize)]:
        graph.add_node(name, fn)
    graph.add_edge(START, "intake")
    graph.add_conditional_edges("intake", lambda s: "ready" if s["phase"] == "READY" else "stop",
                                {"ready": "register", "stop": END})
    graph.add_edge("register", "compare")
    graph.add_conditional_edges("compare", lambda s: "review" if s["phase"] == "AWAITING_APPROVAL" else "stop",
                                {"review":"human_review","stop":END})
    graph.add_conditional_edges("human_review", lambda s: "issue" if s["phase"] in {"APPROVED","ORDERED"} else "stop",
                                {"issue":"simulate_order","stop":END})
    graph.add_edge("simulate_order", END)
    return graph.compile(checkpointer=saver)


def spend(orders):
    unique = {o["id"]: o for o in orders if o.get("simulated") is True}
    with duckdb.connect() as conn:
        conn.execute("CREATE TABLE demo_orders (supplier VARCHAR, currency VARCHAR, total_cents BIGINT)")
        if unique:
            conn.executemany("INSERT INTO demo_orders VALUES (?, ?, ?)",
                             [(x["supplier"], x["currency"], x["total_cents"]) for x in unique.values()])
        rows = conn.execute("SELECT supplier, currency, count(*), sum(total_cents) FROM demo_orders GROUP BY supplier,currency ORDER BY supplier,currency").fetchall()
    return [dict(zip(["supplier","currency","orders","total_cents"], row)) for row in rows]
