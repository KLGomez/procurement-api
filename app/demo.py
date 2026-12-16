"""A credential-free local demo, intentionally not exposed as a public endpoint."""
import argparse
import json
import sqlite3
from uuid import uuid4

from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from app.agent_flow import spend, workflow
from app.main import create_app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=None, help="SQLite path; if omitted, respects DATABASE_URL")
    parser.add_argument("--checkpoints", default="procurement-checkpoints.db")
    sub = parser.add_subparsers(dest="action", required=True)
    start = sub.add_parser("start")
    start.add_argument("text")
    start.add_argument("--budget-cents", required=True, type=int)
    start.add_argument("--max-delivery-days", required=True, type=int)
    decide = sub.add_parser("decide")
    decide.add_argument("thread_id")
    decide.add_argument("--decision", required=True, choices=["approve","reject"])
    decide.add_argument("--reason", required=True)
    args = parser.parse_args()
    thread_id = str(uuid4()) if args.action == "start" else args.thread_id
    cfg = {"configurable": {"thread_id": thread_id}}
    with sqlite3.connect(args.checkpoints, check_same_thread=False) as conn, TestClient(create_app(args.db)) as api:
        graph = workflow(api, SqliteSaver(conn))
        if args.action == "start":
            data = graph.invoke({"text":args.text,"budget_cents":args.budget_cents,
                                 "max_delivery_days":args.max_delivery_days}, cfg)
        else:
            before = graph.get_state(cfg)
            if not before.interrupts:
                parser.error("No pending approval for this session.")
            data = graph.invoke(Command(resume={"approve":args.decision == "approve","reason":args.reason}), cfg)
        output = {"demo_session":thread_id, "status":data["phase"]}
        if data.get("__interrupt__"):
            output["approval_required"] = data["__interrupt__"][0].value
        if data.get("message"):
            output["message"] = data["message"]
        if data.get("order"):
            output["simulated_order"] = data["order"]
            output["spend_for_demo_order"] = spend([data["order"]])
        print(json.dumps(output, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
