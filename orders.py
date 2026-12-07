"""Order API and queue worker for the reliability lab."""

import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATABASE = os.getenv("ORDER_DB", "/data/orders.sqlite")
DEADLINE = int(os.getenv("ORDER_DEADLINE_SECONDS", "60"))
ORDER_ID = re.compile(r"[0-9a-f]{32}")


def connect():
    db = sqlite3.connect(DATABASE, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def initialize():
    with closing(connect()) as db, db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute(
            """CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                accepted_at REAL NOT NULL,
                completed_at REAL
            )"""
        )


def order_payload(row):
    order = dict(row)
    order["status"] = "pending" if order["completed_at"] is None else "completed"
    order["deadline_at"] = order["accepted_at"] + DEADLINE
    return order


def metrics():
    maturity_cutoff = time.time() - DEADLINE
    with closing(connect()) as db:
        totals = db.execute(
            """SELECT COUNT(*) AS accepted,
                      COUNT(*) FILTER (WHERE completed_at IS NULL) AS pending,
                      COUNT(*) FILTER (WHERE accepted_at <= ?) AS evaluated,
                      COUNT(*) FILTER (
                          WHERE accepted_at <= ? AND completed_at <= accepted_at + ?
                      ) AS on_time
               FROM orders""",
            (maturity_cutoff, maturity_cutoff, DEADLINE),
        ).fetchone()

    missed = totals["evaluated"] - totals["on_time"]
    return (
        "# TYPE orders_accepted_total counter\n"
        f'orders_accepted_total {totals["accepted"]}\n'
        "# TYPE orders_pending gauge\n"
        f'orders_pending {totals["pending"]}\n'
        "# TYPE orders_deadline_total counter\n"
        f'orders_deadline_total{{result="on_time"}} {totals["on_time"]}\n'
        f'orders_deadline_total{{result="missed_deadline"}} {missed}\n'
        "# TYPE orders_deadline_seconds gauge\n"
        f"orders_deadline_seconds {DEADLINE}\n"
    )


class OrderAPI(BaseHTTPRequestHandler):
    def respond(self, status, payload, content_type="application/json"):
        if content_type == "application/json":
            payload = json.dumps(payload)
        body = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            self.respond(200, {"status": "ok"})
            return
        if self.path == "/metrics":
            self.respond(200, metrics(), "text/plain; version=0.0.4; charset=utf-8")
            return
        order_id = self.path.removeprefix("/orders/")
        if self.path.startswith("/orders/") and ORDER_ID.fullmatch(order_id):
            with closing(connect()) as db:
                row = db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if row is not None:
                self.respond(200, order_payload(row))
                return
        self.respond(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/orders":
            self.respond(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 2048:
                raise ValueError("invalid body length")
            payload = json.loads(self.rfile.read(length))
            order_id = payload["order_id"]
            if not isinstance(order_id, str) or not ORDER_ID.fullmatch(order_id):
                raise ValueError("invalid order_id")
        except (ValueError, KeyError, TypeError):
            self.respond(400, {"error": "order_id must be a UUID encoded as 32 lowercase hex digits"})
            return

        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO orders (order_id, accepted_at) VALUES (?, ?) ON CONFLICT DO NOTHING",
                (order_id, time.time()),
            )
            row = db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        self.respond(202, order_payload(row))

    def log_request(self, code="-", size="-"):
        if self.path not in {"/metrics", "/healthz"} or code != 200:
            super().log_request(code, size)


def worker():
    with closing(connect()) as db:
        while True:
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """UPDATE orders SET completed_at = ? WHERE order_id IN (
                           SELECT order_id FROM orders WHERE completed_at IS NULL
                           ORDER BY accepted_at, order_id LIMIT 10
                       )""",
                    (time.time(),),
                )
            time.sleep(0.25)


if __name__ == "__main__":
    if sys.argv[1:] == ["api"]:
        initialize()
        with ThreadingHTTPServer(("0.0.0.0", 8080), OrderAPI) as server:
            server.serve_forever()
    elif sys.argv[1:] == ["worker"]:
        worker()
    else:
        sys.exit("usage: orders.py api|worker")
