"""Persistencia transaccional de expedientes en SQLite o PostgreSQL."""
import json
import sqlite3
from contextlib import contextmanager, nullcontext

from fastapi import HTTPException


class Store:
    def __init__(self, target):
        self.target = str(target)
        self.postgres = self.target.startswith(("postgresql://", "postgres://"))

    @contextmanager
    def transaction(self, write=False):
        if self.postgres:
            import psycopg
            conn = psycopg.connect(self.target, connect_timeout=10)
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS procurement_case (
                    id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    requested_by TEXT,
                    created_at TEXT,
                    has_order INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            columns = {
                "requested_by": "TEXT", "created_at": "TEXT",
                "has_order": "INTEGER NOT NULL DEFAULT 0",
                "creation_key": "TEXT", "input_hash": "TEXT",
            }
            if self.postgres:
                # Una sola ida a Neon para las columnas de todas las versiones.
                changes = ", ".join(
                    f"ADD COLUMN IF NOT EXISTS {name} {kind}" for name, kind in columns.items()
                )
                conn.execute("ALTER TABLE procurement_case " + changes)
            else:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(procurement_case)")}
                for name, kind in columns.items():
                    if name not in cols:
                        conn.execute(f"ALTER TABLE procurement_case ADD COLUMN {name} {kind}")

            indexes = [
                "CREATE INDEX IF NOT EXISTS idx_procurement_case_owner_created "
                "ON procurement_case (requested_by, created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_procurement_case_created "
                "ON procurement_case (created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_procurement_case_has_order "
                "ON procurement_case (has_order)",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_case_creation "
                "ON procurement_case (requested_by, creation_key)",
            ]
            if self.postgres:
                conn.execute("; ".join(indexes))
            else:
                for sql in indexes:
                    conn.execute(sql)

            stale_rows = self.query(
                conn, "SELECT id, payload FROM procurement_case WHERE created_at IS NULL"
            ).fetchall()
            for row_id, raw in stale_rows:
                record = json.loads(raw)
                events = record.get("events") or []
                created_at = events[0]["at"] if events and isinstance(events[0], dict) and events[0].get("at") else ""
                requested_by = record.get("requested_by")
                has_order = 1 if record.get("order") else 0
                self.query(
                    conn,
                    "UPDATE procurement_case SET requested_by=?, created_at=?, has_order=? WHERE id=?",
                    (requested_by, created_at, has_order, row_id),
                )

    def replay(self, owner, key, fingerprint, conn=None):
        with self.transaction() if conn is None else nullcontext(conn) as db:
            row = self.query(
                db, "SELECT input_hash, payload FROM procurement_case WHERE requested_by=? AND creation_key=?",
                (owner, key),
            ).fetchone()
        if row is None:
            return None
        if row[0] != fingerprint:
            raise HTTPException(409, "La clave de solicitud ya se usó con otros datos.")
        return json.loads(row[1])

    def insert(self, record, key=None, fingerprint=None):
        events = record.get("events") or []
        created_at = events[0]["at"] if events and isinstance(events[0], dict) and events[0].get("at") else ""
        has_order = 1 if record.get("order") else 0
        with self.transaction(write=True) as conn:
            inserted = self.query(
                conn,
                "INSERT INTO procurement_case (id, payload, requested_by, created_at, has_order, creation_key, input_hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (requested_by, creation_key) DO NOTHING",
                (record["id"], json.dumps(record), record.get("requested_by"), created_at, has_order, key, fingerprint),
            )
            if inserted.rowcount == 0:
                return self.replay(record["requested_by"], key, fingerprint, conn)
            return record

    def load(self, conn, rid, lock=False):
        suffix = " FOR UPDATE" if lock and self.postgres else ""
        row = self.query(
            conn, "SELECT payload FROM procurement_case WHERE id=?" + suffix, (str(rid),)
        ).fetchone()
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
            has_order = 1 if record.get("order") else 0
            self.query(
                conn,
                "UPDATE procurement_case SET payload=?, has_order=? WHERE id=?",
                (json.dumps(record), has_order, str(rid)),
            )
            return result

    def dashboard(self, actor):
        with self.transaction() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" if self.postgres else "BEGIN")
            return self.list_cases(actor, conn=conn), self.list_orders(actor, conn=conn)

    def list_cases(self, actor, limit=100, conn=None):
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            if actor["role"] == "approver":
                rows = self.query(
                    conn,
                    "SELECT payload FROM procurement_case WHERE requested_by IS NOT NULL "
                    "ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self.query(
                    conn,
                    "SELECT payload FROM procurement_case WHERE requested_by = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (actor["id"], limit),
                ).fetchall()
        return [json.loads(r[0]) for r in rows]

    def list_orders(self, actor, conn=None):
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            if actor["role"] == "approver":
                rows = self.query(
                    conn,
                    "SELECT payload FROM procurement_case "
                    "WHERE requested_by IS NOT NULL AND has_order = 1",
                ).fetchall()
            else:
                rows = self.query(
                    conn,
                    "SELECT payload FROM procurement_case "
                    "WHERE requested_by = ? AND has_order = 1",
                    (actor["id"],),
                ).fetchall()
        orders = []
        for (raw,) in rows:
            order = json.loads(raw).get("order")
            if order:
                orders.append(order)
        return orders

    def clear_all(self):
        with self.transaction(write=True) as conn:
            conn.execute("DELETE FROM procurement_case")
