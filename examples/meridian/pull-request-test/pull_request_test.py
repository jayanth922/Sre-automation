#!/usr/bin/env python3
"""Does Sentinel find a bug in the shop's code and open a pull request for it?

The bug is real code on the shop's master branch: checkout reads the last
character of the order id as a digit, so an order id that ends in a letter
crashes it. Nothing fails while every id ends in a digit. Then a new client
starts sending ids that end in a letter, a third of the orders fail, and the
shop's own alert opens an incident. No release is recent enough to blame, so
the answer is in the stack trace and the code.

    pull_request_test.py prepare            $0. Build the images and put the release with the bug live.
    pull_request_test.py check              $0. Say whether the test may start.
    pull_request_test.py run --cap-usd N    PAID. Start the new client, follow the incident, clean up.
    pull_request_test.py undo               $0. Put the healthy images back.

`run --wait` first waits, at no cost, until the release has been live long
enough, so one command can follow `prepare`.

`run` lifts the spending halt and always puts it back, stops the new client and
restores the healthy images, however it ends. An admin answers every gate in
Slack; this script never approves anything.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import json
import random
import signal
import string
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

NAMESPACE = "meridian"
SHOP_REPO = "https://github.com/jayanth922/meridian-shop.git"
SERVICE_FILE = "services/checkout-service/app.py"
BUG = "priority_score = int(order_id[-1])"
OTHER_PLANTED_BUG = "reserve_inventory_hold"
LETTER_IDS = 'random.choices(string.ascii_lowercase + string.digits, k=8))'
DIGIT_IDS = LETTER_IDS + " + random.choice(string.digits)"

CHECKOUT_IMAGE = "meridian-checkout-service:priority-orders"
CLIENT_IMAGE = "meridian-load-generator:numeric-ids"
RUNNER_REPOSITORY = "meridian-shop-tests"
DEPLOYED = {"checkout-service": CHECKOUT_IMAGE, "load-generator": CLIENT_IMAGE}
HEALTHY = {
    "checkout-service": "meridian-checkout-service:latest",
    "load-generator": "meridian-load-generator:latest",
}

ALERT = "CheckoutHighErrorRate"
PROMETHEUS = "http://localhost:9090"
# The runbook sends a release younger than 30 minutes to a rollback instead.
QUIET_SECONDS = 40 * 60
NEW_CLIENT_RPS = 2.0
POLL_SECONDS = 15
OLD_POD_SECONDS = 90
# Long enough for an admin who is away from Slack; the cap limits the money.
RUN_LIMIT_SECONDS = 6 * 3600
SETTLE_SECONDS = 12 * 60

# How the pull request path can end, as the workflow reports it.
FINAL_GATES = {
    ("raise_pr", "PR_CREATED"),
    ("raise_pr", "PR_CREATION_FAILED"),
    ("raise_pr", "PR_SUPPRESSED_ALERT_CLEARED"),
    ("raise_pr", "DENIED"),
    ("raise_pr", "EXPIRED"),
    ("start_fix", "DENIED"),
    ("start_fix", "EXPIRED"),
    ("close_incident", "APPROVED"),
    ("close_incident", "DENIED"),
    ("close_incident", "EXPIRED"),
}


class RefusedError(Exception):
    """The test may not start, or could not continue."""


def say(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S', time.gmtime())}Z {text}", flush=True)


def sh(*args: str, stdin: str | None = None, timeout: int = 900) -> str:
    done = subprocess.run(
        args, input=stdin, capture_output=True, text=True, timeout=timeout, check=False
    )
    if done.returncode != 0:
        raise RefusedError(f"{' '.join(args[:4])} failed: {done.stderr.strip()[-600:]}")
    return done.stdout.strip()


def kubectl(*args: str, timeout: int = 240) -> str:
    return sh("kubectl", "-n", NAMESPACE, *args, timeout=timeout)


def query(sql: str) -> list[list[str]]:
    out = sh(
        "docker", "exec", "-i", "sre-postgres", "sh", "-c",
        'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -F "\t"', stdin=sql, timeout=60,
    )
    return [line.split("\t") for line in out.splitlines()]


def guard(*args: str) -> dict:
    out = sh(
        "docker", "exec", "sre-temporal-worker", "uv", "run", "python", "-m",
        "sre_agent.spend_guard", *args, timeout=60,
    )
    return json.loads(out) if args[0] == "status" else {}


# ── What is running ──────────────────────────────────────────────────────────


def running_images() -> dict[str, str]:
    path = "{.spec.template.spec.containers[0].image}"
    return {name: kubectl("get", "deploy", name, "-o", f"jsonpath={path}") for name in DEPLOYED}


def release_age_seconds() -> float:
    """Seconds since the newest pod template of the release with the bug."""
    sets = json.loads(kubectl("get", "rs", "-l", "app=checkout-service", "-o", "json"))["items"]
    newest = max(
        sets,
        key=lambda s: int(s["metadata"]["annotations"].get("deployment.kubernetes.io/revision", 0)),
    )
    # A ReplicaSet that is reused keeps its creation time, so its pods say when it went live.
    owner = newest["metadata"]["name"]
    pods = json.loads(kubectl("get", "pods", "-l", "app=checkout-service", "-o", "json"))["items"]
    started = [
        p["status"]["startTime"] for p in pods
        if any(o["name"] == owner for o in p["metadata"].get("ownerReferences", []))
        and p["status"].get("startTime")
    ]
    if not started:
        raise RefusedError("no checkout pod of the current release is running")
    return time.time() - calendar.timegm(time.strptime(max(started), "%Y-%m-%dT%H:%M:%SZ"))


def failed_share() -> float:
    ratio = (
        'sum(rate(http_errors_total{service="checkout-service"}[5m]))'
        ' / sum(rate(http_requests_total{service="checkout-service"}[5m]))'
    )
    value = prometheus(ratio)
    return float(value[0]["value"][1]) if value and value[0]["value"][1] != "NaN" else 0.0


def prometheus(expression: str) -> list[dict]:
    url = f"{PROMETHEUS}/api/v1/query?{urllib.parse.urlencode({'query': expression})}"
    with urllib.request.urlopen(url, timeout=15) as reply:
        return json.load(reply)["data"]["result"]


def alert_active() -> bool:
    return bool(prometheus(f'ALERTS{{alertname="{ALERT}"}}'))


def gateway_url() -> str:
    address = kubectl("get", "svc", "api-gateway", "-o", "jsonpath={.spec.clusterIP}")
    return f"http://{address}:8000"


# ── prepare / undo ───────────────────────────────────────────────────────────


def with_digit_ids(source: str) -> str:
    """The shop's traffic, with every order id ending in a digit."""
    if source.count(LETTER_IDS) != 1:
        raise RefusedError("the load generator no longer builds order ids the way this test expects")
    return source.replace(LETTER_IDS, DIGIT_IDS)


def check_source(app: str) -> None:
    if BUG not in app:
        raise RefusedError("the shop's master branch does not have the bug this test is about")
    if OTHER_PLANTED_BUG in app:
        raise RefusedError(
            "the shop's master branch still has the inventory hold bug, which fails a third "
            "of all orders on its own"
        )


def prepare(source: str) -> None:
    dockerfile = Path(__file__).with_name("runner.Dockerfile")
    with tempfile.TemporaryDirectory() as tmp:
        shop = Path(tmp) / "shop"
        sh("git", "clone", "--quiet", "--depth", "1", source, str(shop))
        commit = sh("git", "-C", str(shop), "rev-parse", "--short=7", "HEAD")
        check_source((shop / SERVICE_FILE).read_text())
        runner = f"{RUNNER_REPOSITORY}:{commit}"
        # Built first: it must hold the repository exactly as it is on GitHub.
        sh("docker", "build", "-q", "-t", runner, "-f", str(dockerfile), str(shop))
        sh("docker", "build", "-q", "-t", CHECKOUT_IMAGE, str(shop / "services/checkout-service"))
        generator = shop / "load-generator/load_gen.py"
        generator.write_text(with_digit_ids(generator.read_text()))
        sh("docker", "build", "-q", "-t", CLIENT_IMAGE, str(shop / "load-generator"))
    say(f"images built from the shop's commit {commit}")
    # The traffic changes first, so the release with the bug never sees a letter.
    put_live("load-generator", DEPLOYED["load-generator"])
    wait_for_old_pods("load-generator")
    put_live("checkout-service", DEPLOYED["checkout-service"])
    say(f"live. Put this in Settings as the test image: {runner}")
    say(f"leave it alone for {QUIET_SECONDS // 60} minutes, then use `check`")


def put_live(name: str, image: str) -> None:
    kubectl("set", "image", f"deployment/{name}", f"{name}={image}")
    kubectl("rollout", "status", f"deployment/{name}", "--timeout=180s")


def wait_for_old_pods(name: str) -> None:
    """A rollout is done while the pod it replaced is still sending orders."""
    deadline = time.monotonic() + OLD_POD_SECONDS
    while True:
        pods = json.loads(kubectl("get", "pods", "-l", f"app={name}", "-o", "json"))["items"]
        if not any(p["metadata"].get("deletionTimestamp") for p in pods):
            return
        if time.monotonic() > deadline:
            raise RefusedError(f"the old {name} pod is still running")
        time.sleep(2)


def undo() -> None:
    for name in ("checkout-service", "load-generator"):
        put_live(name, HEALTHY[name])
    say("the healthy images are back")


# ── check ────────────────────────────────────────────────────────────────────


def check(cap_usd: float) -> dict:
    images = running_images()
    if images != DEPLOYED:
        raise RefusedError(f"the release with the bug is not live: {images}")
    open_incidents = query("select count(*) from incidents where status <> 'resolved'")[0][0]
    if open_incidents != "0":
        raise RefusedError(f"{open_incidents} incident(s) are still open")
    if alert_active():
        raise RefusedError(f"{ALERT} is already firing")
    share = failed_share()
    if share > 0.01:
        raise RefusedError(f"{share:.0%} of orders already fail")
    saved = query("select coalesce(sandbox_runner_image, '') from clusters")
    if len(saved) != 1 or not saved[0][0].startswith(f"{RUNNER_REPOSITORY}:"):
        raise RefusedError("the test image is not saved in the cluster's settings")
    sh("docker", "image", "inspect", saved[0][0], "--format", "{{.Id}}")
    kubectl("get", "namespace", "sentinel-sandbox", "-o", "name")
    allowed = sh(
        "docker", "exec", "mcp-sandbox", "printenv", "SANDBOX_ALLOWED_IMAGES", timeout=30
    )
    if saved[0][0] not in [image.strip() for image in allowed.split(",")]:
        raise RefusedError(f"the sandbox does not allow {saved[0][0]}")
    age = release_age_seconds()
    if age < QUIET_SECONDS:
        raise RefusedError(
            f"the release has been live {age / 60:.0f} minutes; wait until {QUIET_SECONDS // 60}"
        )
    status = guard("status")
    left = status["daily_cap_usd"] - status["day_spent_usd"]
    if cap_usd > left:
        raise RefusedError(f"the cap ${cap_usd:.2f} is over the ${left:.2f} left of today's limit")
    if not status.get("halted"):
        raise RefusedError("spending is not halted, so something else may be running")
    say(f"ready: release live {age / 60:.0f} minutes, no failures, ${left:.2f} left today")
    return status


def wait_until_quiet() -> None:
    """Sleep, at no cost, until the release is old enough for `check` to pass."""
    left = QUIET_SECONDS - release_age_seconds()
    if left > 0:
        say(f"waiting {left / 60:.0f} minutes for the release to settle")
        time.sleep(left + POLL_SECONDS)


# ── run ──────────────────────────────────────────────────────────────────────


class NewClient(threading.Thread):
    """Sends orders whose ids end in a letter until told to stop."""

    def __init__(self, gateway: str) -> None:
        super().__init__(daemon=True)
        self.gateway = gateway
        self.stopped = threading.Event()

    @staticmethod
    def order_id() -> str:
        body = "".join(random.choices(string.ascii_lowercase + string.digits, k=7))
        return f"mob-{body}{random.choice(string.ascii_lowercase)}"

    def send(self) -> None:
        request = urllib.request.Request(
            f"{self.gateway}/checkout/{self.order_id()}", method="POST"
        )
        try:
            urllib.request.urlopen(request, timeout=6).close()
        except (urllib.error.URLError, TimeoutError, OSError):
            pass  # failing is what these orders do

    def run(self) -> None:
        while not self.stopped.wait(1 / NEW_CLIENT_RPS):
            threading.Thread(target=self.send, daemon=True).start()


class Meter:
    """What this run has spent, across a change of UTC day."""

    def __init__(self, status: dict) -> None:
        self.day, self.base = status["day"], status["day_spent_usd"]
        self.last, self.carried = self.base, 0.0

    def spent(self, status: dict) -> float:
        if status["day"] != self.day:
            self.carried += self.last - self.base
            self.day, self.base = status["day"], 0.0
        self.last = status["day_spent_usd"]
        return self.carried + self.last - self.base


def gate_events(incident: str) -> list[dict]:
    rows = query(
        "select replace(encode(convert_to(payload_json, 'UTF8'), 'base64'), E'\\n', '') "
        f"from incident_timeline_events where incident_id = '{incident}' "
        "and payload_json like '%incident_remediation_workflow%' order by sequence"
    )
    return [json.loads(base64.b64decode(row[0])) for row in rows if row[0]]


def finished(events: list[dict]) -> dict | None:
    return next((e for e in events if (e.get("gate"), e.get("status")) in FINAL_GATES), None)


def follow(meter: Meter, cap_usd: float, started_at: str, limit_seconds: float) -> str:
    """Watch until the pull request path ends. Returns how it ended."""
    incident, seen, last_status, misses = "", 0, "", 0
    deadline = time.monotonic() + limit_seconds
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        try:
            spent = meter.spent(guard("status"))
            misses = 0
        except (RefusedError, ValueError, KeyError, subprocess.TimeoutExpired):
            misses += 1
            if misses >= 2:
                return "stopped: what was spent could not be read"
            continue
        if spent >= cap_usd:
            return f"stopped: the cap was reached (${spent:.2f})"
        try:
            rows = query(
                "select id, status, title from incidents "
                f"where created_at > '{started_at}' order by created_at limit 1"
            )
            events = gate_events(rows[0][0]) if rows else []
        except (RefusedError, subprocess.TimeoutExpired) as exc:
            say(f"could not read the incident: {exc}")
            continue
        if not rows:
            continue
        if not incident:
            incident = rows[0][0]
            say(f"incident {incident} opened: {rows[0][2]}")
        if rows[0][1] != last_status:
            last_status = rows[0][1]
            say(f"incident is {last_status}, spent ${spent:.2f}")
        for event in events[seen:]:
            say(f"{event['gate']} {event['status']}: {event.get('detail', '')[:300]}")
        seen = len(events)
        end = finished(events)
        if end:
            return f"ended: {end['gate']} {end['status']}"
        if last_status == "resolved":
            return "ended: the incident resolved without a pull request"
    return "stopped: the time limit was reached"


def settle(started_at: str) -> None:
    """With the bad orders gone the alert clears; let Sentinel close the incident."""
    deadline = time.monotonic() + SETTLE_SECONDS
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        still = query(
            "select count(*) from incidents where status <> 'resolved' "
            f"and created_at > '{started_at}'"
        )[0][0]
        if still == "0":
            say("the incident is resolved")
            return
    say("the incident was still open when the wait ended")


def run(cap_usd: float) -> int:
    def stop(*_: object) -> None:
        raise KeyboardInterrupt

    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, stop)
    meter = Meter(check(cap_usd))
    started_at = query("select now()")[0][0]
    client = NewClient(gateway_url())
    outcome = "stopped: interrupted"
    try:
        guard("resume")
        client.start()
        say(f"spending is on, up to ${cap_usd:.2f}; the new client is sending orders")
        outcome = follow(meter, cap_usd, started_at, RUN_LIMIT_SECONDS)
        say(outcome)
        client.stopped.set()
        if outcome.startswith("ended"):
            settle(started_at)
    except KeyboardInterrupt:
        say(outcome)
    finally:
        # A second stop signal must not cut the clean-up short.
        for name in (signal.SIGTERM, signal.SIGINT):
            signal.signal(name, signal.SIG_IGN)
        client.stopped.set()
        for step in (
            lambda: guard("halt", "--reason", "pull-request-test-over", "--actor", "launch"),
            undo,
            lambda: say(f"spent ${meter.spent(guard('status')):.2f} on this run"),
        ):
            try:
                step()
            except Exception as exc:  # every step must be tried
                say(f"CLEAN-UP FAILED: {exc}")
    return 0 if outcome == "ended: raise_pr PR_CREATED" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("prepare")
    first.add_argument("--source", default=SHOP_REPO, help="where to clone the shop from")
    for name in ("check", "run"):
        paid = commands.add_parser(name)
        paid.add_argument("--cap-usd", type=float, required=True)
        if name == "run":
            paid.add_argument("--wait", action="store_true", help="wait out the quiet time first")
    commands.add_parser("undo")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.source)
        elif args.command == "undo":
            undo()
        elif args.command == "check":
            check(args.cap_usd)
        else:
            if args.wait:
                wait_until_quiet()
            return run(args.cap_usd)
    except RefusedError as exc:
        say(f"REFUSED: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
