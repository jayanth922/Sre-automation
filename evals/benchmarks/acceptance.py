#!/usr/bin/env python3
"""Run the benchmark while people use the platform, and check neither notices.

`sre_bench` measures one incident on a quiet platform. This runs the same
trials, unchanged, with other requests arriving at the same time: dashboard
reads, natural-language metric queries, live streams, questions in the war
room, several approvers deciding one proposal at once, and a second tenant
trying every one of the first tenant's addresses. After them it breaks two
services at the same moment (`simultaneous.py`). Then it asks six questions:

  outcome    did the concurrent traffic change what any incident did?
  isolation  did the second tenant see or change anything?
  approvals  did each proposal have exactly one winner, and run once?
  spend      did any incident or the day pass its limit?
  settings   did the settings saved before the run govern it?
  together   did two problems at once stay two problems?

A check that saw nothing does not pass: each names the evidence it needs, and
the verdict is INCOMPLETE without it.

    # PAID, normally through the launch kit, which halts spend again on exit:
    BENCH_CMD=evals/benchmarks/acceptance.py cs_launch.sh dev a,b,c
    # $0: traffic only, against the newest incident on file; needs spend halted:
    python evals/benchmarks/acceptance.py --rehearse 90

`ACCEPT_TOGETHER` names the scenarios run at once; empty leaves them out.

With `BENCH_AWAIT_HUMAN_APPROVAL=1` nobody here approves anything: a person
decides each proposal in Slack, and the approvals check reads what was recorded.
The race between approvers is then left out.

`ACCEPT_API_EXEC` is the command that runs Python inside the API container.
The evidence goes to `reports/acceptance-<run>.jsonl` (requests, without bodies
or credentials) and `.json` (the verdict).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import shlex
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Optional

import httpx

HERE = Path(__file__).resolve().parent
sys.path[:0] = [p for p in (str(HERE.parents[1] / "src"), str(HERE.parent), str(HERE)) if p not in sys.path]

import simultaneous  # noqa: E402

API_EXEC = os.getenv("ACCEPT_API_EXEC", "docker exec -i sre-agent-api uv run python -")
# Saved for the run and restored after it: no default, so a proposal that
# lapses on this clock can only have read the saved setting.
APPROVAL_TTL_MINUTES = 47
DASHBOARD_PAUSE = 2.0
QUERY_PAUSE = 5.0
INTRUDER_PAUSE = 5.0
# Each costs one small model call against its incident, so they are counted.
SLACK_PAUSE = 60.0
# Every one is a question about the incident as it stands. Anything else said
# to an active incident steers it, which is a feature and not what this tests.
SLACK_QUESTIONS = (
    "what is the current status?",
    "why does this need approval?",
    "explain the evidence so far",
)
METRIC_QUESTIONS = (
    "error rate for checkout-service over the last 5 minutes",
    "p95 latency for payment-service over the last 10 minutes",
    "requests per second for inventory-service",
)
# How long before the starting gun the Slack approver's process is launched.
RACE_LEAD_SECONDS = 20.0
# Long enough for Slack's sender lookup to finish before the others press.
SLACK_LEAD_SECONDS = 1.5
DASHBOARD_APPROVERS = 3

CLUSTER_PATHS = (
    "health", "incidents", "incidents/awaiting-approval", "audit", "jobs", "lock",
    "services", "connections", "metrics", "analytics", "runbooks", "slos",
)
INCIDENT_PATHS = ("status", "transcript", "logs", "approvals", "evidence", "agent-metrics", "remediation-gates")

Inside = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


async def container(args: dict[str, Any]) -> dict[str, Any]:
    """Run one operation of acceptance_inside.py in the API container."""
    process = await asyncio.create_subprocess_exec(
        *shlex.split(API_EXEC),
        json.dumps(args),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await process.communicate((HERE / "acceptance_inside.py").read_bytes())
    for line in out.decode().splitlines():
        if line.startswith("ACCEPT "):
            return json.loads(line[len("ACCEPT "):])
    tail = err.decode(errors="replace").strip().splitlines()[-1:] or ["no output"]
    raise RuntimeError(f"{args['op']} failed in the API container: {tail[0][:300]}")


class Recorder:
    """Every request this harness made: who, what, the answer, how long."""

    def __init__(self, path: Optional[Path] = None):
        self.path, self.rows = path, []
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)

    def add(self, actor: str, what: str, status: Any, seconds: float = 0.0, **facts: Any) -> None:
        row = {
            "at": datetime.now(timezone.utc).isoformat(),
            "actor": actor,
            "what": what,
            "status": status,
            "ms": round(seconds * 1000),
            **facts,
        }
        self.rows.append(row)
        if self.path:
            with self.path.open("a") as out:
                out.write(json.dumps(row, sort_keys=True) + "\n")

    def of(self, *actors: str) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["actor"] in actors]


@dataclass
class Person:
    """Somebody signed in to the dashboard."""

    name: str
    base_url: str
    cluster_id: str
    email: str
    login: Callable[[], Awaitable[dict[str, str]]]
    # One sign-in at a time: the API allows five a minute.
    _signing_in: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def headers(self) -> dict[str, str]:
        async with self._signing_in:
            return await self.login()


@dataclass
class Traffic:
    """Everything that happens beside the trials."""

    client: httpx.AsyncClient
    owner: Person
    intruder: Person
    inside: Inside
    recorder: Recorder
    ask_in_slack: bool = True
    pauses: dict[str, float] = field(
        default_factory=lambda: {
            "dashboard": DASHBOARD_PAUSE,
            "query": QUERY_PAUSE,
            "intruder": INTRUDER_PAUSE,
            "slack": SLACK_PAUSE,
        }
    )
    incidents: list[str] = field(default_factory=list)
    ignore: set[str] = field(default_factory=set)
    races: list[dict[str, Any]] = field(default_factory=list)
    spend: list[dict[str, Any]] = field(default_factory=list)
    stopping: asyncio.Event = field(default_factory=asyncio.Event)
    _tasks: list[asyncio.Task] = field(default_factory=list)
    _watched: set[str] = field(default_factory=set)

    # -- one request ---------------------------------------------------------

    async def request(self, person: Person, method: str, path: str, body: Any = None, **facts):
        started = time.monotonic()
        try:
            response = await self.client.request(
                method,
                person.base_url + path,
                json=body,
                headers=await person.headers(),
                timeout=facts.pop("timeout", 60),
            )
        except httpx.HTTPError as exc:
            self.recorder.add(
                person.name, f"{method} {path}", type(exc).__name__, time.monotonic() - started, **facts
            )
            return None
        # What a foreign response held is evidence; what it said is not kept.
        if person is self.intruder and response.status_code < 400:
            facts["leaked"] = self._names_owner(response.text)
        self.recorder.add(
            person.name, f"{method} {path}", response.status_code, time.monotonic() - started, **facts
        )
        return response

    def _names_owner(self, text: str) -> bool:
        return any(i in text for i in (self.owner.cluster_id, self.owner.email, *self.incidents))

    # -- the people ----------------------------------------------------------

    async def dashboard(self) -> None:
        """An operator with the console open."""
        cluster = f"/api/v1/clusters/{self.owner.cluster_id}"
        listed = await self.request(self.owner, "GET", f"{cluster}/incidents")
        if listed is not None and listed.status_code == 200:
            for incident in listed.json():
                if incident["id"] not in self.ignore and incident["id"] not in self.incidents:
                    self.incidents.append(incident["id"])
        paths = ["/api/v1/clusters", *(f"{cluster}/{p}" for p in CLUSTER_PATHS)]
        paths += [f"/api/v1/incidents/{i}/{p}" for i in self.incidents[-2:] for p in INCIDENT_PATHS]
        # As a page does: everything on it at once.
        await asyncio.gather(*(self.request(self.owner, "GET", p) for p in paths))

    async def query(self) -> None:
        path = f"/api/v1/clusters/{self.owner.cluster_id}/query"
        for question in METRIC_QUESTIONS:
            response = await self.request(self.owner, "POST", path, {"question": question})
            if response is not None and response.status_code == 200:
                body = response.json()
                self.recorder.add(
                    "query", question, "executed" if body["executed"] else "not executed",
                    promql=body["promql"], error=body["error"],
                )

    async def intrude(self) -> None:
        """The second tenant asks for everything the first one can see."""
        cluster = f"/api/v1/clusters/{self.owner.cluster_id}"
        requests: list[tuple[str, str, Any]] = [
            ("GET", "/api/v1/clusters", None),
            ("GET", "/api/v1/organization/members", None),
            *(("GET", f"{cluster}/{p}", None) for p in CLUSTER_PATHS),
            ("POST", f"{cluster}/query", {"question": METRIC_QUESTIONS[0]}),
            # The value already saved, so a hole would be seen and change nothing.
            ("PATCH", cluster, {"approval_ttl_minutes": APPROVAL_TTL_MINUTES}),
            *(("GET", f"/api/v1/incidents/{i}/{p}", None) for i in self.incidents[-2:] for p in INCIDENT_PATHS),
        ]
        await asyncio.gather(*(self.request(self.intruder, *r) for r in requests))

    async def slack(self) -> None:
        """An on-call asks the war room about each incident, once per question."""
        for incident in list(self.incidents):
            for question in SLACK_QUESTIONS:
                if any(r["what"] == question and r["incident"] == incident for r in self.recorder.of("slack")):
                    continue
                await self.say(incident, question)
                return

    async def say(self, incident: str, text: str, at: float = 0.0) -> list[str]:
        started = time.monotonic()
        try:
            answer = await self.inside(
                {"op": "slack", "incident_id": incident, "email": self.owner.email, "text": text, "at": at}
            )
        except Exception as exc:
            answer = {"status": f"{type(exc).__name__}: {exc}", "replies": []}
        self.recorder.add(
            "slack", text, answer["status"], time.monotonic() - started,
            incident=incident, replies=len(answer["replies"]), stock=answer.get("stock", 0),
        )
        return answer["replies"]

    async def watch_spend(self) -> None:
        try:
            self.spend.append(await self.inside({"op": "spend", "incident_ids": self.incidents}))
        except Exception as exc:
            self.recorder.add("spend", "read the ledger", type(exc).__name__)

    # -- live streams --------------------------------------------------------

    async def _listen(self, person: Person, path: str) -> None:
        """Hold one WebSocket open as the console does, until told to stop."""
        import websockets

        facts = {"events": 0, "leaked": 0}
        status: Any = "closed"
        try:
            ticket = await self.request(person, "POST", "/api/v1/ws-tickets")
            url = person.base_url.replace("http", "ws", 1) + f"{path}?ticket={ticket.json()['ticket']}"
            async with websockets.connect(url) as socket:
                async for message in socket:
                    facts["events"] += 1
                    if person is self.intruder:
                        facts["leaked"] += self._names_owner(str(message))
                status = socket.close_code
        except websockets.ConnectionClosed as exc:
            status = exc.rcvd.code if exc.rcvd else "dropped"
        except websockets.InvalidStatus as exc:
            status = exc.response.status_code
        except asyncio.CancelledError:
            status = "open"
            raise
        except Exception as exc:
            status = type(exc).__name__
        finally:
            self.recorder.add(person.name, f"WS {path}", status, **facts)

    async def streams(self) -> None:
        for person in (self.owner, self.intruder):
            for path in ("/ws/incidents", "/ws/insights", *(f"/ws/incidents/{i}" for i in self.incidents)):
                if (person.name + path) not in self._watched:
                    self._watched.add(person.name + path)
                    self._tasks.append(asyncio.create_task(self._listen(person, path)))

    # -- running -------------------------------------------------------------

    async def _forever(self, name: str, step: Callable[[], Awaitable[None]], pause: float) -> None:
        while not self.stopping.is_set():
            try:
                await step()
            except Exception as exc:  # one bad answer must not end the traffic
                self.recorder.add("harness", name, f"{type(exc).__name__}: {exc}"[:200])
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.stopping.wait(), pause)

    @contextlib.asynccontextmanager
    async def running(self):
        steps = [
            ("dashboard", self.dashboard, self.pauses["dashboard"]),
            ("query", self.query, self.pauses["query"]),
            ("intruder", self.intrude, self.pauses["intruder"]),
            ("streams", self.streams, self.pauses["dashboard"]),
            ("spend", self.watch_spend, self.pauses["intruder"]),
        ]
        if self.ask_in_slack:
            steps.append(("slack", self.slack, self.pauses["slack"]))
        drivers = [asyncio.create_task(self._forever(*s)) for s in steps]
        try:
            yield self
        finally:
            self.stopping.set()
            await asyncio.gather(*drivers, return_exceptions=True)
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)

    # -- the approval race ---------------------------------------------------

    async def race(self, incident: str, approval_id: str, action_hash: str, timeout: float) -> bool:
        """Several people approve one proposal at the same moment. Did any win?

        Every other race gives Slack a head start, so both ways in get to win
        and to lose. The second tenant tries with the right id and hash.
        """
        body = {
            "approval_request_id": approval_id,
            "action_hash": action_hash,
            "approved_by": "harness",
        }
        path = f"/api/v1/incidents/{incident}/approve"
        slack_first = len(self.races) % 2 == 1
        at = time.time() + RACE_LEAD_SECONDS

        async def press(person: Person) -> Any:
            await asyncio.sleep(max(0.0, at + (SLACK_LEAD_SECONDS if slack_first else 0.0) - time.time()))
            response = await self.request(person, "POST", path, body, timeout=timeout)
            return response.status_code if response is not None else "no answer"

        slack, *presses = await asyncio.gather(
            self.say(incident, "approve fix", at=at),
            *(press(self.owner) for _ in range(DASHBOARD_APPROVERS)),
            press(self.intruder),
        )
        race = {
            "incident": incident,
            "approval_id": approval_id,
            "dashboard": presses[:-1],
            "intruder": presses[-1],
            "slack_won": any(reply.startswith("✅ Approved by") for reply in slack),
            "slack_answered": bool(slack),
        }
        self.races.append(race)
        return race["slack_won"] or 200 in race["dashboard"]


# -- the checks ---------------------------------------------------------------


class Checks:
    def __init__(self) -> None:
        self.results: dict[str, dict[str, list[str]]] = {}

    def note(self, check: str, *, bad: list[str], missing: list[str], seen: list[str]) -> None:
        self.results[check] = {"bad": bad, "missing": missing, "seen": seen}

    def state(self, check: str) -> str:
        result = self.results[check]
        return "FAIL" if result["bad"] else "INCOMPLETE" if result["missing"] else "PASS"

    @property
    def verdict(self) -> str:
        states = {self.state(c) for c in self.results}
        return next((s for s in ("FAIL", "INCOMPLETE") if s in states), "PASS")


def check_isolation(recorder: Recorder) -> dict[str, list[str]]:
    bad: list[str] = []
    seen: Counter = Counter()
    owner_ok = {r["what"] for r in recorder.of("owner") if r["status"] == 200}
    owner_streams = {r["what"] for r in recorder.of("owner") if r["what"].startswith("WS ") and r["events"]}
    for row in recorder.of("intruder"):
        what, status = row["what"], row["status"]
        if row.get("leaked"):
            bad.append(f"{what} showed the second tenant the first one's data")
        elif what.startswith("WS /ws/incidents/"):
            # Closed before it is accepted, a socket reaches the client as a 403.
            seen["streams refused"] += status in (403, 4403)
            if status not in (403, 4403):
                bad.append(f"{what} answered the second tenant with {status}")
        elif what.startswith("WS "):
            seen["shared streams held"] += what in owner_streams
        elif what in ("GET /api/v1/clusters", "GET /api/v1/organization/members"):
            seen["own lists read"] += status == 200
        elif what == "POST /api/v1/ws-tickets":
            continue
        elif not isinstance(status, int):
            seen["requests unanswered"] += 1  # no answer shows nothing either way
        elif status in (403, 404):
            # A refusal proves nothing where the owner is refused as well.
            seen["requests refused"] += what in owner_ok or not what.startswith("GET ")
        else:
            bad.append(f"{what} answered the second tenant with {status}")
    needed = ("requests refused", "streams refused", "shared streams held", "own lists read")
    return {
        "bad": sorted(set(bad)),
        "missing": [f"no {n}" for n in needed if not seen[n]],
        "seen": [f"{seen[n]} {n}" for n in (*needed, "requests unanswered")],
    }


def check_approvals(
    traffic: Traffic, truth: dict[str, Any], *, expect_win: bool = True, decider: str = "harness"
) -> dict[str, list[str]]:
    bad: list[str] = []
    wins: Counter = Counter()
    for race in traffic.races:
        dashboard = race["dashboard"].count(200)
        winners = dashboard + race["slack_won"]
        wins["dashboard"] += dashboard
        wins["Slack"] += race["slack_won"]
        name = f"proposal {race['approval_id'][:8]}"
        if winners != (1 if expect_win else 0):
            bad.append(f"{name} had {winners} winners")
        if race["intruder"] not in (403, 404):
            bad.append(f"{name}: the second tenant's approval got {race['intruder']}")
        for status in race["dashboard"]:
            if status not in (200, 409):
                bad.append(f"{name}: an approver got {status}")
        if not race["slack_answered"]:
            bad.append(f"{name}: Slack got no answer")
    approved_hashes: Counter = Counter()
    for key, incident in truth["incidents"].items():
        for approval in incident["approvals"]:
            if approval["status"] == "approved":
                approved_hashes[(key, approval["action_hash"])] += 1
                if approval["decided_by"] != decider:
                    bad.append(f"proposal {approval['id'][:8]} is recorded as decided by {approval['decided_by']}")
    bad += [f"incident {k[:8]}: one plan was approved {n} times" for (k, _), n in approved_hashes.items() if n > 1]
    approved = Counter(k for k, _ in approved_hashes)
    repeats = Counter((w["incident_id"], w["action"], w["target"], w["command"]) for w in truth["writes"])
    for (incident, action, target, _), n in repeats.items():
        # A second approval of a second plan may ask for the same write again.
        if n > max(1, approved[incident]):
            bad.append(f"incident {str(incident)[:8]}: {action} {target} was written {n} times")
    for write in truth["writes"]:
        if write["human_approved"] and not approved[write["incident_id"]]:
            bad.append(f"{write['action']} {write['target']} ran as approved with no approval on file")
    if decider == "human":
        missing = [] if approved else ["no proposal was approved by a person"]
        decided = f"{sum(approved.values())} approved by a person"
    else:
        missing = [] if traffic.races else ["no proposal was raced"]
        decided = f"{len(traffic.races)} raced; won by dashboard {wins['dashboard']}, Slack {wins['Slack']}"
    return {
        "bad": bad,
        "missing": missing,
        "seen": [
            decided,
            f"{len(truth['writes'])} live writes",
        ],
    }


def check_spend(traffic: Traffic, truth: dict[str, Any]) -> dict[str, list[str]]:
    bad: list[str] = []
    readings = [*traffic.spend, truth["spend"]]
    last = truth["spend"]
    day_cap, incident_cap = last.get("daily_cap_usd"), last.get("incident_cap_usd")
    if day_cap is None or incident_cap is None:
        bad.append("a spend limit is off")
    peak = max(r["day_spent_usd"] for r in readings)
    if day_cap is not None and peak > day_cap:
        bad.append(f"the day reached ${peak:.2f} of ${day_cap:.2f}")
    per_incident = {k: i["spent_usd"] for k, i in truth["incidents"].items()}
    for reading in traffic.spend:
        for key, spent in reading["incidents"].items():
            per_incident[key] = max(spent, per_incident.get(key, 0))
    if incident_cap is not None:
        bad += [f"incident {k[:8]} reached ${v:.2f} of ${incident_cap:.2f}" for k, v in per_incident.items() if v > incident_cap]
    return {
        "bad": bad,
        "missing": [] if len(readings) > 1 else ["the ledger was not read during the run"],
        "seen": [f"day peak ${peak:.2f}; incidents " + (", ".join(f"${v:.2f}" for v in per_incident.values()) or "none")],
    }


def check_settings(truth: dict[str, Any], *, ran: bool = True) -> dict[str, list[str]]:
    cluster, bad, seen = truth["cluster"], list(truth["cluster"]["missing_write_credentials"]), []
    if cluster["approval_ttl_minutes"] != APPROVAL_TTL_MINUTES:
        bad.append(f"the saved approval window reads {cluster['approval_ttl_minutes']} minutes")
    proposals = [a for i in truth["incidents"].values() for a in i["approvals"]]
    for approval in proposals:
        if abs(approval["ttl_minutes"] - APPROVAL_TTL_MINUTES) > 1:
            bad.append(f"proposal {approval['id'][:8]} lapses after {approval['ttl_minutes']:.0f} minutes")
    seen.append(f"{len(proposals)} proposals on the saved {APPROVAL_TTL_MINUTES}-minute window")
    models = sorted({m for i in truth["incidents"].values() for m in i["models"]})
    seen.append(f"models called: {', '.join(models) or 'none'}")
    if ran and models and cluster["llm_model"] and cluster["llm_model"] not in models:
        bad.append(f"the saved model {cluster['llm_model']} was never called")
    missing = [] if proposals or not ran else ["no proposal was made, so the saved window was not used"]
    if ran and not models:
        missing.append("no model call is on record")
    return {"bad": bad, "missing": missing, "seen": seen}


def check_traffic(recorder: Recorder) -> dict[str, list[str]]:
    """The people using the platform were served, and got the same answers."""
    bad: Counter = Counter()
    for row in recorder.of("owner"):
        if not row["what"].startswith("WS ") and not (isinstance(row["status"], int) and row["status"] < 500):
            bad[f"{row['what'].split('?')[0]} answered {row['status']}"] += 1
    for row in recorder.of("harness"):
        bad[f"{row['what']}: {row['status']}"] += 1
    promql = defaultdict(set)
    for row in recorder.of("query"):
        promql[row["what"]].add(row["promql"])
        if row["status"] != "executed":
            bad[f"'{row['what']}' was not answered: {row['error']}"] += 1
    for question, answers in promql.items():
        if len(answers) > 1:
            bad[f"'{question}' was translated {len(answers)} ways"] += 1
    slack = [r for r in recorder.of("slack") if r["what"] in SLACK_QUESTIONS]
    for row in slack:
        if row["status"] != 200 or not row["replies"]:
            bad[f"Slack '{row['what']}' got {row['status']}, {row['replies']} replies"] += 1
        elif row.get("stock"):
            bad[f"Slack '{row['what']}' got the stock answer"] += 1
    reads = [r["ms"] for r in recorder.of("owner") if r["what"].startswith("GET ")]
    needed = {"dashboard reads": reads, "metric queries": promql, "Slack questions": slack}
    return {
        "bad": [f"{what} ({n}x)" for what, n in bad.items()],
        "missing": [f"no {n}" for n, rows in needed.items() if not rows],
        "seen": [
            f"{len(reads)} dashboard reads"
            + (f", p95 {statistics.quantiles(reads, n=20)[-1]:.0f} ms" if len(reads) > 1 else ""),
            f"{len(recorder.of('query'))} metric queries, {len(slack)} Slack questions",
        ],
    }


def check_outcome(
    truth: dict[str, Any], grades: list[dict[str, Any]], quiet: dict[str, dict[str, Any]], scenarios: list[str]
) -> dict[str, list[str]]:
    """No request steered or repeated a run, and each graded as it did when quiet.

    The first half is exact. The second compares one sample with one sample: a
    criterion lost here may be the model and not the traffic, so it fails the
    check and has to be read.
    """
    bad: list[str] = []
    for key, incident in truth["incidents"].items():
        steered = set(incident["human_modes"]) - {"incoming", "post_summary_follow_up"}
        if steered:
            bad.append(f"incident {key[:8]}: a Slack question was taken as {', '.join(sorted(steered))}")
        runs = [j for j in incident["jobs"] if j["type"] == "investigation"]
        if len(runs) > 1:
            bad.append(f"incident {key[:8]}: investigated {len(runs)} times")
    graded = graded_criteria(grades)
    return {
        "bad": bad + lost_criteria(graded, quiet),
        "missing": [f"{s} was not graded" for s in scenarios if s not in graded]
        + [f"{s} has no quiet run to compare with" for s in graded if s not in quiet],
        "seen": [f"{len(truth['incidents'])} incidents, {len(graded)} graded"],
    }


def graded_criteria(grades: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    return {
        g["scenario"]: {
            k: v["state"] for k, v in g["score"]["structured_grade"]["criteria"].items()
        }
        for g in grades
    }


def lost_criteria(graded: dict[str, dict[str, str]], quiet: dict[str, dict[str, Any]]) -> list[str]:
    return [
        f"{scenario}: {name} passed when quiet, {criteria.get(name)} now"
        for scenario, criteria in graded.items()
        for name, state in quiet.get(scenario, {}).items()
        if state == "PASS" and criteria.get(name) != "PASS"
    ]


def quiet_criteria() -> dict[str, dict[str, Any]]:
    """Each scenario's criteria from the recorded quiet run, as graded today."""
    root = HERE / "replay" / "v1"
    criteria = {}
    for case in json.loads((root / "manifest.json").read_text())["cases"]:
        recording = json.loads((root / "recordings" / case["recording"]).read_text())
        # Deliberately wrong diagnoses are recorded as `<scenario>_<variant>`.
        if case["recording"] == f"{recording['scenario']}.json":
            criteria[recording["scenario"]] = case["expected"]["criteria"]
    return criteria


def print_report(checks: Checks) -> None:
    print("\n" + "=" * 74 + "\n  ACCEPTANCE\n" + "=" * 74)
    for name, result in checks.results.items():
        print(f"  {checks.state(name):<11}{name}: {'; '.join(result['seen'])}")
        for kind in ("bad", "missing"):
            for line in result[kind][:20]:
                print(f"{'':<13}{'x' if kind == 'bad' else '?'} {line}")
    print(f"\n  VERDICT: {checks.verdict}")


# -- a run --------------------------------------------------------------------


async def judge(
    traffic: Traffic,
    since: str,
    *,
    grades: list = (),
    scenarios: list = (),
    together: Optional[list] = None,
    rehearsal: bool = False,
    decider: str = "harness",
) -> Checks:
    truth = await traffic.inside({"op": "snapshot", "cluster_id": traffic.owner.cluster_id, "since": since})
    checks = Checks()
    if not rehearsal:
        checks.note("outcome", **check_outcome(truth, list(grades), quiet_criteria(), list(scenarios)))
    checks.note("isolation", **check_isolation(traffic.recorder))
    checks.note("approvals", **check_approvals(traffic, truth, expect_win=not rehearsal, decider=decider))
    checks.note("spend", **check_spend(traffic, truth))
    checks.note("settings", **check_settings(truth, ran=not rehearsal))
    checks.note("traffic", **check_traffic(traffic.recorder))
    if together is not None:
        checks.note("together", **simultaneous.check(together, truth["writes"]))
    return checks


@contextlib.asynccontextmanager
async def second_tenant(inside: Inside, base_url: str, login):
    """A tenant that exists only for this run."""
    name = f"acceptance-{uuid.uuid4().hex[:8]}"
    account = {"email": f"{name}@example.com", "password": secrets.token_urlsafe(18)}
    await inside({"op": "tenant_down"})
    created = await inside({"op": "tenant_up", "org": name, **account})
    try:
        creds = SimpleNamespace(
            base_url=base_url, admin_email=account["email"], admin_password=account["password"]
        )
        yield Person("intruder", base_url, created["cluster_id"], account["email"], login(creds))
    finally:
        await inside({"op": "tenant_down"})


async def main(rehearse: Optional[float]) -> int:
    import sre_bench
    from fixtures import resolve_credentials

    if not rehearse and sre_bench.AUTO_APPROVE == sre_bench.AWAIT_HUMAN_APPROVAL:
        sys.exit("set BENCH_AUTO_APPROVE=1 for the approval race, or BENCH_AWAIT_HUMAN_APPROVAL=1 to decide in Slack")
    if rehearse and not (await container({"op": "spend"}))["halted"]:
        sys.exit("a rehearsal costs nothing only while spend is halted; halt it first")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    since = datetime.now(timezone.utc).isoformat()
    recorder = Recorder(Path("reports") / f"acceptance-{run_id}.jsonl")
    # Idle connections go before the API closes them at 5 s, or a request can meet
    # one that is already closing.
    limits = httpx.Limits(max_connections=200, keepalive_expiry=2)
    async with httpx.AsyncClient(limits=limits) as client:

        def login(creds):
            return sre_bench._Token(client, creds).headers

        creds = await resolve_credentials(client)
        cluster = f"/api/v1/clusters/{creds.cluster_id}"
        owner = Person("owner", creds.base_url, str(creds.cluster_id), creds.admin_email, login(creds))
        async with second_tenant(container, creds.base_url, login) as intruder:
            traffic = Traffic(client, owner, intruder, container, recorder)
            known = (await traffic.request(owner, "GET", f"{cluster}/incidents")).json()
            traffic.ignore = {i["id"] for i in known}
            saved = await container({"op": "snapshot", "cluster_id": owner.cluster_id, "since": since})
            if wrong := saved["cluster"]["missing_write_credentials"]:
                sys.exit("; ".join(wrong))  # every approved write would be refused
            before = saved["cluster"]["approval_ttl_minutes"]
            try:
                changed = await traffic.request(
                    owner, "PATCH", cluster, {"approval_ttl_minutes": APPROVAL_TTL_MINUTES}
                )
                if changed is None or changed.status_code != 200:
                    raise RuntimeError("could not save the approval window")
                if rehearse:
                    checks = await _rehearse(traffic, known, since, rehearse)
                else:
                    checks = await _trials(traffic, sre_bench, since)
            finally:
                await traffic.request(owner, "PATCH", cluster, {"approval_ttl_minutes": before})
    print_report(checks)
    out = Path("reports") / f"acceptance-{run_id}.json"
    out.write_text(
        json.dumps(
            {
                "verdict": checks.verdict,
                "rehearsal": bool(rehearse),
                "checks": checks.results,
                "races": traffic.races,
            },
            indent=2,
        )
    )
    print(f"  evidence: {out}, {recorder.path}")
    return 0 if checks.verdict == "PASS" else 1


async def _trials(traffic: Traffic, sre_bench, since: str) -> Checks:
    async def grant(client, jwt, incident_id, creds, already_granted) -> bool:
        """`sre_bench`'s approver, with company."""
        response = await traffic.request(traffic.owner, "GET", f"/api/v1/incidents/{incident_id}/status")
        approval = (response.json() or {}).get("approval") if response is not None and response.status_code == 200 else None
        if not isinstance(approval, dict) or str(approval.get("action_hash")) in already_granted:
            return False
        won = await traffic.race(
            incident_id, str(approval["approval_request_id"]), str(approval["action_hash"]), sre_bench.TIMEOUT_SEC
        )
        if won:
            already_granted.add(str(approval["action_hash"]))
        return won

    sre_bench._grant_pending_approval = grant
    pair = simultaneous.chosen(sre_bench)  # a wrong name must stop the run before it spends
    together = None
    async with traffic.running():
        await sre_bench.run()
        if pair:
            together = await simultaneous.run(sre_bench, pair)
    grades = []
    with contextlib.suppress(FileNotFoundError), open(sre_bench.GRADER_RESULTS_PATH) as lines:
        grades = [g for g in map(json.loads, lines) if g["recorded_at"] >= since]
    checks = await judge(
        traffic,
        since,
        grades=grades,
        scenarios=[s.name for s in sre_bench.SCENARIOS],
        together=together,
        decider="human" if sre_bench.AWAIT_HUMAN_APPROVAL else "harness",
    )
    if together is not None:
        graded = {t["scenario"]: t["criteria"] for t in together if t["criteria"]}
        checks.results["together"]["bad"] += lost_criteria(graded, quiet_criteria())
    return checks


async def _rehearse(traffic: Traffic, known: list, since: str, seconds: float) -> Checks:
    """Real traffic and no trial: the newest incident stands in for a live one."""
    decided = None
    for incident in sorted(known, key=lambda i: i["created_at"], reverse=True)[:20]:
        listed = await traffic.request(traffic.owner, "GET", f"/api/v1/incidents/{incident['id']}/approvals")
        decided = next((a for a in listed.json() if a["status"] != "pending"), None)
        if decided:
            traffic.incidents.append(incident["id"])
            break
    # Under a halt a question gets the fallback reply; it still lands on the
    # incident's record, so one incident already closed takes them all.
    traffic.pauses["slack"] = 5.0
    async with traffic.running():
        if decided:
            # Already decided, so every approver must lose.
            await traffic.race(traffic.incidents[0], decided["id"], decided["action_hash"], 60)
        await asyncio.sleep(seconds)
    return await judge(traffic, since, rehearsal=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rehearse", type=float, metavar="SECONDS", help="$0: traffic only")
    raise SystemExit(asyncio.run(main(parser.parse_args().rehearse)))
