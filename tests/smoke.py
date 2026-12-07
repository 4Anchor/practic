"""Run against a fresh Compose project started with LAB_DEADLINE_SECONDS=4."""

import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from labctl import API, query, request_json


def wait_for(description, check, timeout=30):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            if check():
                print(description, flush=True)
                return
        except URLError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"timed out: {description}")


def submit():
    order_id = uuid.uuid4().hex
    status, order = request_json(f"{API}/orders", {"order_id": order_id})
    assert status == 202, status
    return order


def get(order):
    status, result = request_json(f'{API}/orders/{order["order_id"]}')
    assert status == 200, status
    return result


def metric_is(expression, expected):
    series = query(expression)
    return len(series) == 1 and float(series[0]["value"][1]) == expected


def compose(*args):
    subprocess.run(["docker", "compose", *args], check=True, timeout=30)


def main():
    wait_for("Prometheus scrapes Order API", lambda: metric_is('up{job="orders"}', 1))
    assert metric_is("orders_deadline_seconds", 4), "smoke test requires a 4-second deadline"

    baseline = submit()
    wait_for("Baseline order completed", lambda: get(baseline)["status"] == "completed")
    status, retried = request_json(f"{API}/orders", {"order_id": baseline["order_id"]})
    assert status == 202 and retried["accepted_at"] == baseline["accepted_at"]
    wait_for("One on-time order recorded", lambda: metric_is('orders_deadline_total{result="on_time"}', 1))
    assert metric_is("orders_accepted_total", 1), "repeated order counted twice"

    compose("stop", "worker")
    try:
        incident = submit()
        assert get(incident)["status"] == "pending"
        wait_for("Timeout recorded with API still accepting orders", lambda: metric_is(
            'orders_deadline_total{result="missed_deadline"}', 1
        ))
        assert metric_is("orders_pending", 1)
        assert metric_is('up{job="orders"}', 1)
    finally:
        compose("start", "worker")

    wait_for("Queued order completed after recovery", lambda: get(incident)["status"] == "completed")
    recovered = get(incident)
    assert recovered["completed_at"] > recovered["deadline_at"]
    fresh = submit()
    wait_for("Fresh order completed", lambda: get(fresh)["status"] == "completed")
    checked = get(fresh)
    assert checked["completed_at"] <= checked["deadline_at"]
    wait_for("Prometheus records two on-time orders", lambda: metric_is(
        'orders_deadline_total{result="on_time"}', 2
    ))
    assert metric_is('orders_deadline_total{result="missed_deadline"}', 1)
    assert metric_is("orders_pending", 0)
    print("Smoke test passed", flush=True)


if __name__ == "__main__":
    main()
