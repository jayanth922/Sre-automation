"""One service of the sample library app. Standard library only.

`desk` calls `shelf` for every request it makes to itself, so a fault in `shelf`
shows up in both. FAIL_RATE is the share of requests that fail.
"""

import json
import os
import random
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NAME = os.environ["UNIT"]
NAMESPACE = os.environ["NAMESPACE"]
FAIL_RATE = float(os.environ.get("FAIL_RATE", "0"))
CALLS = os.environ.get("CALLS", "")
LOKI = os.environ["LOKI_URL"]
BOUNDS = (0.01, 0.05, 0.1, 0.5, 1.0, 5.0)

lock = threading.Lock()
outcomes = {"done": 0, "crashed": 0}
buckets = [0] * len(BOUNDS)
seconds = 0.0


def log(level: str, text: str) -> None:
    line = json.dumps({"lvl": level, "msg": text})
    print(line, flush=True)
    body = {
        "streams": [
            {
                "stream": {"unit": NAME, "namespace": NAMESPACE},
                "values": [[str(time.time_ns()), line]],
            }
        ]
    }
    request = urllib.request.Request(
        LOKI + "/loki/api/v1/push",
        json.dumps(body).encode(),
        {"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(request, timeout=2).close()
    except OSError:
        pass  # the log store may start after the app


def handle() -> bool:
    global seconds
    started = time.time()
    ok = random.random() >= FAIL_RATE
    if ok and CALLS:
        try:
            urllib.request.urlopen(CALLS, timeout=2).close()
        except OSError:
            ok = False
            log("error", f"call to {CALLS} failed")
    elif not ok:
        log("error", f"index lookup failed, FAIL_RATE={FAIL_RATE}")
    took = time.time() - started
    with lock:
        outcomes["done" if ok else "crashed"] += 1
        seconds += took
        for i, bound in enumerate(BOUNDS):
            buckets[i] += took <= bound
    return ok


def metrics() -> str:
    with lock:
        total = sum(outcomes.values())
        lines = ["# TYPE library_calls_total counter"]
        lines += [f'library_calls_total{{outcome="{k}"}} {v}' for k, v in outcomes.items()]
        lines.append("# TYPE library_call_seconds histogram")
        lines += [
            f'library_call_seconds_bucket{{le="{b}"}} {n}' for b, n in zip(BOUNDS, buckets)
        ]
        lines += [
            f'library_call_seconds_bucket{{le="+Inf"}} {total}',
            f"library_call_seconds_sum {seconds}",
            f"library_call_seconds_count {total}",
            "# TYPE library_busy_ratio gauge",
            "library_busy_ratio 0.2",
        ]
    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/metrics":
            status, body = 200, metrics()
        elif self.path == "/ready":
            status, body = 200, "ok"
        else:
            status, body = (200, "ok") if handle() else (500, "failed")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *_args) -> None:
        pass


def traffic() -> None:
    while True:
        time.sleep(0.3)
        try:
            urllib.request.urlopen("http://127.0.0.1:9000/", timeout=5).close()
        except OSError:
            pass


log("info", f"{NAME} started, FAIL_RATE={FAIL_RATE}")
if CALLS:
    threading.Thread(target=traffic, daemon=True).start()
ThreadingHTTPServer(("", 9000), Handler).serve_forever()
