"""Submit orders to the lab API and save observations for the assignment."""

import argparse
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API = f'http://127.0.0.1:{os.getenv("LAB_API_PORT", "8080")}'
PROMETHEUS = f'http://127.0.0.1:{os.getenv("LAB_PROM_PORT", "9090")}'
EVIDENCE = Path("evidence")
COHORTS = ("baseline", "incident", "fresh")
PHASES = ("baseline", "incident", "recovery")


def request_json(url, payload=None):
    req = Request(url)
    if payload is not None:
        req = Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urlopen(req, timeout=5) as response:
        return response.status, json.load(response)


def query(expression, timestamp=None):
    params = {"query": expression}
    if timestamp is not None:
        params["time"] = timestamp
    _, body = request_json(f"{PROMETHEUS}/api/v1/query?{urlencode(params)}")
    return body["data"]["result"]


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(path)


def send_orders(cohort, count):
    if not 1 <= count <= 100:
        raise ValueError("--count must be between 1 and 100")
    path = EVIDENCE / f"{cohort}-orders.json"
    accepted = json.loads(path.read_text(encoding="utf-8"))["orders"] if path.exists() else []
    try:
        for _ in range(count):
            status, order = request_json(f"{API}/orders", {"order_id": uuid.uuid4().hex})
            if status != 202:
                raise ValueError(f"expected HTTP 202 after POST /orders, got {status}")
            accepted.append({"http_status": status, **order})
    finally:
        if accepted:
            save(path, {"cohort": cohort, "orders": accepted})
    print(f"HTTP 202: {count} new orders ({len(accepted)} in this cohort)")


def capture(phase):
    expressions = (
        'up{job="orders"}',
        "orders_accepted_total",
        "orders_deadline_total",
        "orders_pending",
        "orders:deadline_success_ratio:2m",
        'ALERTS{alertname="OrdersHighBurnRate"}',
    )
    at = time.time()
    save(
        EVIDENCE / f"{phase}-metrics.json",
        {
            "phase": phase,
            "captured_at": datetime.fromtimestamp(at, timezone.utc).isoformat(),
            "queries": {expr: query(expr, at) for expr in expressions},
        },
    )


def reconcile():
    report = {}
    issues = []
    seen = set()
    for cohort in COHORTS:
        orders = json.loads((EVIDENCE / f"{cohort}-orders.json").read_text(encoding="utf-8"))["orders"]
        results = []
        counts = dict(on_time=0, late=0, pending=0, missing=0)
        for accepted in orders:
            order_id = accepted["order_id"]
            if order_id in seen:
                issues.append(f"{cohort}: duplicate order ID {order_id}")
                continue
            seen.add(order_id)
            try:
                _, order = request_json(f"{API}/orders/{order_id}")
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                order = {"order_id": order_id, "status": "missing"}

            outcome = order["status"]
            if outcome == "completed":
                outcome = "on_time" if order["completed_at"] <= order["deadline_at"] else "late"
            counts[outcome] += 1
            results.append({"outcome": outcome, **order})
        report[cohort] = {"accepted": len(orders), **counts, "orders": results}
        print(f"{cohort}: {counts}")
        if not orders:
            issues.append(f"{cohort}: no accepted orders")
        if counts["missing"] or counts["pending"]:
            issues.append(f"{cohort}: some accepted orders have no final status")
        if cohort in ("baseline", "fresh") and counts["late"]:
            issues.append(f"{cohort}: some orders missed their deadline")
        if cohort == "incident" and not counts["late"]:
            issues.append("incident: no completed order demonstrates a missed deadline")

    report["issues"] = issues
    save(EVIDENCE / "reconciliation.json", report)
    for issue in issues:
        print(issue)
    return int(bool(issues))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    send = actions.add_parser("send", help="submit a cohort of orders to the API")
    send.add_argument("cohort", choices=COHORTS)
    send.add_argument("--count", type=int, default=12)
    snapshot = actions.add_parser("snapshot", help="capture current Prometheus query results")
    snapshot.add_argument("phase", choices=PHASES)
    actions.add_parser("reconcile", help="check every accepted order by ID")
    args = parser.parse_args()
    try:
        if args.action == "send":
            send_orders(args.cohort, args.count)
        elif args.action == "snapshot":
            capture(args.phase)
        else:
            return reconcile()
    except (OSError, URLError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
