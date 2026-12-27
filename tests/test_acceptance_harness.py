"""The acceptance harness, rehearsed at $0 before it is ever paid for.

The whole harness runs here against the whole platform: the real app on a
loopback port, a real Postgres, the real graph, approval, gateway and spend
guard, with only the dry run's edges (the model API, the cluster, Prometheus)
answered in process. Row locks and unique constraints are what is under test,
so SQLite will not do.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import os
import socket
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import test_dry_run_e2e as dry
import test_settings_take_effect as settings
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool
from test_dry_run_e2e import dry_run  # noqa: F401 - the offline harness, as a fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals" / "benchmarks"))

import acceptance  # noqa: E402
import acceptance_inside  # noqa: E402

from backend import auth, crud, models, rate_limit  # noqa: E402
from sre_agent import (  # noqa: E402
    agent_nodes,
    incident_timeline,
    mcp_tool_wrapper,
    mutation_gateway,
    supervisor,
)

DATABASE_URL = os.getenv("DATABASE_URL", "")
EMAIL, PASSWORD = "admin@dry-run.test", "a-long-enough-password"
LOOPBACK = ("127.0.0.1", "localhost", "::1")

# Taken before the dry run replaces them; Postgres and the wire are real here.
REAL = {
    (module, name): getattr(module, name)
    for module, names in (
        (incident_timeline, ("emit_timeline_event", "load_incident_chat_context", "load_pending_human_events", "mark_human_event_handled", "emit_trace_step_event")),
        (supervisor, ("emit_timeline_event", "load_incident_chat_context", "load_pending_human_events", "mark_human_event_handled")),
        (agent_nodes, ("emit_timeline_event",)),
        (mutation_gateway, ("_persist_audit_event", "_incident_mutation_guard")),
    )
    for name in names
}
REAL_SEND = httpx.AsyncHTTPTransport.handle_async_request
REAL_SOCKET = {name: getattr(socket.socket, name) for name in ("connect", "connect_ex")}
REAL_LOOKUP = socket.getaddrinfo


# What the connections page asks GitHub and Slack. Any other call stays refused.
CONNECTION_READS = {
    ("GET", "/repos/before/repo"),
    ("GET", "/before/repo.git/info/refs"),
    ("POST", "/api/auth.test"),
}


# -- a scratch Postgres -------------------------------------------------------


def _sync_url(name: str) -> str:
    return DATABASE_URL.rsplit("/", 1)[0].replace("+asyncpg", "") + f"/{name}"


@pytest.fixture
def scratch():
    """A database of its own, and sessions on it from any event loop."""
    if not DATABASE_URL.startswith("postgresql"):
        pytest.skip("needs a live Postgres: locks and constraints are under test")
    admin = create_engine(_sync_url("postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    name = f"sentinel_accept_{uuid.uuid4().hex[:12]}"
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except Exception:
        pytest.skip("no Postgres is reachable at DATABASE_URL")
    engine = create_engine(_sync_url(name))
    pools: dict = {}

    def sessions():
        # Pooled, as the platform is: a connection per session is slow enough
        # under load to stall a request. A pool belongs to one event loop.
        loop = asyncio.get_running_loop()
        if loop not in pools:
            pools[loop] = async_sessionmaker(
                create_async_engine(
                    DATABASE_URL.rsplit("/", 1)[0] + f"/{name}", pool_size=20, max_overflow=20
                ),
                expire_on_commit=False,
            )
        return pools[loop]()

    try:
        models.Base.metadata.create_all(engine)
        yield SimpleNamespace(engine=engine, sessions=sessions)
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


# -- the timeline -------------------------------------------------------------


def _incident_row(engine) -> uuid.UUID:
    with Session(engine) as db:
        org = models.Organization(name="Timeline", api_key="k")
        db.add(org)
        db.flush()
        cluster = models.Cluster(org_id=org.id, name="c", token="t", token_hash="t")
        db.add(cluster)
        db.flush()
        incident = models.Incident(cluster_id=cluster.id, title="Timeline", status="open")
        db.add(incident)
        db.commit()
        return incident.id


def test_simultaneous_timeline_events_are_all_kept(scratch):
    """The agent and a Slack reply write at once; neither may lose its event."""
    incident = _incident_row(scratch.engine)

    async def write(n):
        async with scratch.sessions() as db:
            await crud.create_incident_timeline_event(
                db, incident, event_type="note", speaker_role="agent", title=str(n), content="x"
            )

    async def main():
        await asyncio.gather(*(write(n) for n in range(20)))

    asyncio.run(main())
    with Session(scratch.engine) as db:
        rows = db.execute(select(models.IncidentTimelineEvent)).scalars().all()
    assert sorted(r.sequence for r in rows) == list(range(1, 21))
    assert {r.title for r in rows} == {str(n) for n in range(20)}


def test_a_timeline_event_waits_for_the_incident_before_taking_a_number(scratch):
    """The incident's holder writes the next event; the other writer comes after it."""
    incident = _incident_row(scratch.engine)

    async def write(db, title):
        await crud.create_incident_timeline_event(
            db, incident, event_type="note", speaker_role="agent", title=title, content="x"
        )

    async def main():
        async with scratch.sessions() as holder, scratch.sessions() as other:
            await holder.get(models.Incident, incident, with_for_update=True)
            waiting = asyncio.create_task(write(other, "other"))
            await asyncio.sleep(0.3)
            assert not waiting.done()
            await write(holder, "holder")
            await waiting

    asyncio.run(main())
    with Session(scratch.engine) as db:
        rows = db.execute(
            select(models.IncidentTimelineEvent).order_by(models.IncidentTimelineEvent.sequence)
        ).scalars()
        assert [r.title for r in rows] == ["holder", "other"]


# -- the platform -------------------------------------------------------------


@pytest.fixture
def served(dry_run, scratch, monkeypatch, tmp_path):  # noqa: F811
    """The dry run's platform on a real database, listening on loopback."""
    import uvicorn
    from litellm.llms.custom_httpx.aiohttp_transport import LiteLLMAiohttpTransport

    h = dry_run
    for (module, name), real in REAL.items():
        monkeypatch.setattr(module, name, real)

    # Loopback and the scratch database are the test's own; the rest stays refused.
    refuse_send = httpx.AsyncHTTPTransport.handle_async_request

    async def send(transport, request):
        if request.url.host in LOOPBACK:
            return await REAL_SEND(transport, request)
        if request.url.host == "api.notion.com":  # the runbooks page: none are saved
            return httpx.Response(200, json={"results": [], "has_more": False}, request=request)
        if (request.method, request.url.path) in CONNECTION_READS:
            return httpx.Response(200, json={"ok": True}, request=request)
        return await refuse_send(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    for name, real in REAL_SOCKET.items():
        refuse = getattr(socket.socket, name)

        def connect(sock, address, real=real, refuse=refuse):
            local = isinstance(address, tuple) and address[0] in LOOPBACK
            return (real if local else refuse)(sock, address)

        monkeypatch.setattr(socket.socket, name, connect)
    refuse_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        local = host is None or (host.decode() if isinstance(host, bytes) else host) in LOOPBACK
        return (REAL_LOOKUP if local else refuse_lookup)(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    # A model takes time to answer. Here that is what lets requests interleave.
    answer = LiteLLMAiohttpTransport.handle_async_request

    async def think(transport, request):
        await asyncio.sleep(0.1)
        return await answer(transport, request)

    monkeypatch.setattr(LiteLLMAiohttpTransport, "handle_async_request", think)

    # Imported by name, so it is still the configured database's.
    monkeypatch.setattr(mcp_tool_wrapper, "SessionLocal", lambda: Session(scratch.engine))

    # As deployed: Bolt behaves differently once "Add to Slack" is configured.
    monkeypatch.setenv("SLACK_CLIENT_ID", "1.2")
    monkeypatch.setenv("SLACK_CLIENT_SECRET", "s")
    monkeypatch.setenv("SPEND_CAP_INCIDENT_USD", "3")
    monkeypatch.setenv("SPEND_CAP_DAILY_USD", "20")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setattr(rate_limit, "_request_log", type(rate_limit._request_log)(list))
    monkeypatch.setattr(acceptance, "RACE_LEAD_SECONDS", 1.5)
    monkeypatch.setattr(acceptance, "container", acceptance_inside.perform)

    with settings.saved_cluster(h, monkeypatch, scratch.engine, scratch.sessions) as p:
        with Session(scratch.engine) as db:
            user = db.get(models.User, uuid.UUID(dry.APPROVER))
            user.hashed_password = auth.get_password_hash(PASSWORD)
            db.commit()

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        p.base_url = f"http://127.0.0.1:{port}"

        @contextlib.asynccontextmanager
        async def listening():
            server = uvicorn.Server(
                uvicorn.Config(p.app, port=port, lifespan="off", log_config=None, access_log=False)
            )
            task = asyncio.create_task(server.serve())
            while not server.started and not task.done():
                await asyncio.sleep(0.01)
            try:
                yield
            finally:
                server.should_exit = True
                server.force_exit = True
                await task

        p.listening = listening
        yield p


def _outcome(p) -> dict:
    """What an incident did: its writes, its end state, and what each model was asked."""
    with Session(p.engine) as db:
        incident = db.get(models.Incident, p.incident_id)
        kinds = db.execute(
            select(models.IncidentTimelineEvent.event_type).where(
                models.IncidentTimelineEvent.incident_id == p.incident_id
            )
        ).scalars().all()
    asked = [c["asked_for"] for c in p.h.api.calls if not c["asked_for"].startswith("text:")]
    return {
        "patches": len(p.h.cluster.patches),
        "image": p.h.cluster.image,
        "status": getattr(incident.status, "value", incident.status),
        "asked": sorted(asked),
        "events": sorted(k for k in kinds if k not in ("human_message", "assistant_message")),
    }


@pytest.fixture
def bench(served, monkeypatch, tmp_path):
    """`main()` as the launch kit starts it, with one offline trial for the bench."""
    import sre_bench

    p = served
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ACCEPT_TOGETHER", "")  # test_simultaneous.py has these
    for name, value in {
        "BENCH_BASE_URL": p.base_url,
        "BENCH_ADMIN_EMAIL": EMAIL,
        "BENCH_ADMIN_PASSWORD": PASSWORD,
        "BENCH_CLUSTER_ID": dry.CLUSTER,
        "BENCH_CLUSTER_TOKEN": "cluster-token",
    }.items():
        monkeypatch.setenv(name, value)
    creds = SimpleNamespace(
        base_url=p.base_url, admin_email=EMAIL, admin_password=PASSWORD, cluster_id=dry.CLUSTER
    )
    monkeypatch.setattr(sre_bench, "AUTO_APPROVE", True)
    monkeypatch.setattr(sre_bench, "GRADER_RESULTS_PATH", tmp_path / "grades.jsonl")
    # `main` replaces it; this puts the original back afterwards.
    monkeypatch.setattr(sre_bench, "_grant_pending_approval", sre_bench._grant_pending_approval)
    scenario = next(s for s in sre_bench.SCENARIOS if s.name in acceptance.quiet_criteria())
    monkeypatch.setattr(sre_bench, "SCENARIOS", [scenario])
    p.criteria = {
        name: {"state": state} for name, state in acceptance.quiet_criteria()[scenario.name].items()
    }

    async def run():
        await p.next_incident()
        # Long enough for the traffic to find the incident before it is decided.
        await asyncio.sleep(1)
        granted = await sre_bench._grant_pending_approval(None, None, str(p.incident_id), creds, set())
        assert granted
        grade = {
            "scenario": scenario.name,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "score": {"structured_grade": {"criteria": p.criteria}},
        }
        sre_bench.GRADER_RESULTS_PATH.write_text(json.dumps(grade) + "\n")
        await asyncio.sleep(2)

    monkeypatch.setattr(sre_bench, "run", run)
    for name, pause in (("DASHBOARD", 1.0), ("QUERY", 1.0), ("INTRUDER", 1.5), ("SLACK", 0.2)):
        monkeypatch.setattr(acceptance, f"{name}_PAUSE", pause)

    async def accept(rehearse=None):
        async with p.listening():
            code = await acceptance.main(rehearse)
        report = json.loads(next(Path("reports").glob("acceptance-*.json")).read_text())
        return code, report

    p.accept = accept
    return p


offline = pytest.mark.parametrize("dry_run", ["litellm"], indirect=True)


def _why(report) -> str:
    return json.dumps({k: v for k, v in report["checks"].items() if v["bad"] or v["missing"]}, indent=1)


@offline
def test_an_incident_is_unchanged_by_everything_happening_beside_it(bench):
    """The whole harness, and the same incident on a quiet platform to compare."""
    p = bench
    code, report = asyncio.run(p.accept())
    assert code == 0, _why(report)
    assert report["verdict"] == "PASS"
    (race,) = report["races"]
    assert race["slack_answered"] and race["intruder"] in (403, 404)
    assert _outcome(p) == QUIET
    assert p.h.network.attempts == [] and p.h.wire.refused == [], set(p.h.wire.refused)
    with Session(p.engine) as db:
        assert db.execute(select(models.Organization.name)).scalars().all() == ["Dry run"]
        assert db.get(models.Cluster, uuid.UUID(dry.CLUSTER)).approval_ttl_minutes != 47


@offline
def test_the_quiet_incident_the_loaded_one_is_compared_with(served):
    p = served

    async def main():
        await p.next_incident()
        await p.approve()

    asyncio.run(main())
    assert _outcome(p) == QUIET


QUIET = {
    "patches": 1,
    "image": "checkout:v1",
    "status": "pending_acknowledgment",
    "asked": sorted(
        ["InvestigationPlan", "ReflectorAnalysis", "RemediationPlan", "runbook_writer"]
        + ["lane:kubernetes", "lane:logs", "lane:metrics"] * 2
        + ["lane:runbooks"] * 3
    ),
    "events": sorted(["act", "approval", "approval_granted", "hypotheses", "plan", "summary"] + ["decision"] * 4 + ["finding"] * 4),
}


@offline
def test_slack_can_win_the_race_and_the_dashboard_then_loses(bench, monkeypatch):
    p = bench
    real = acceptance.Traffic.race

    async def slack_first(traffic, *args):
        # Every other race is Slack's; make this one the second.
        traffic.races.append(None)
        try:
            return await real(traffic, *args)
        finally:
            traffic.races.pop(0)

    monkeypatch.setattr(acceptance.Traffic, "race", slack_first)
    code, report = asyncio.run(p.accept())
    assert code == 0, _why(report)
    (race,) = report["races"]
    assert race["slack_won"] and race["dashboard"] == [409, 409, 409]
    assert _outcome(p) == QUIET


@offline
def test_a_rehearsal_makes_no_model_call_and_every_approver_loses(bench, monkeypatch):
    from sre_agent import spend_guard

    p = bench

    async def finished_incident():
        await p.next_incident()
        await p.approve()

    asyncio.run(finished_incident())
    with pytest.raises(SystemExit, match="halted"):
        asyncio.run(p.accept(2))
    calls = len(p.h.api.calls)
    spend_guard.get_spend_ledger().halt(reason="rehearsal", actor="test")
    code, report = asyncio.run(p.accept(4))
    assert code == 0, _why(report)
    assert len(p.h.api.calls) == calls
    assert report["races"][0]["dashboard"] == [409, 409, 409]
    assert not report["races"][0]["slack_won"]


@offline
def test_simultaneous_questions_cannot_pass_the_day_cap(served, monkeypatch):
    """Every call reserves its worst case first, so a crowd stops short of the cap."""
    from sre_agent import spend_guard

    p = served

    async def main():
        await p.next_incident()
        spent = spend_guard.status()["day_spent_usd"]
        # Room for one or two questions: each reserves $0.05-0.06 at worst.
        cap = spent + 0.15
        monkeypatch.setenv("SPEND_CAP_DAILY_USD", f"{cap:.6f}")
        async with p.listening():
            answers = await asyncio.gather(
                *(
                    acceptance_inside.perform(
                        {"op": "slack", "incident_id": str(p.incident_id), "email": EMAIL,
                         "text": "what is the current status?"}
                    )
                    for _ in range(12)
                )
            )
        after = spend_guard.status()
        assert spent < after["day_spent_usd"] <= cap
        assert after["day_refused"] > 0
        # Refused calls still answer the person who asked.
        assert all(a["replies"] for a in answers)

    asyncio.run(main())


# -- every check can fail -----------------------------------------------------


def _traffic(**changes):
    recorder = acceptance.Recorder()
    owner = SimpleNamespace(name="owner", cluster_id="c", email="o@example.com")
    traffic = acceptance.Traffic(None, owner, SimpleNamespace(name="intruder"), None, recorder)
    traffic.races = [
        {"incident": "i", "approval_id": "a" * 8, "dashboard": [200, 409, 409], "intruder": 404,
         "slack_won": False, "slack_answered": True}
    ]
    traffic.spend = [{"day_spent_usd": 1.0, "incidents": {"i": 1.0}}]
    for name, value in changes.items():
        setattr(traffic, name, value)
    return traffic


def _truth():
    write = {"incident_id": "i", "action": "rollback", "target": "checkout", "command": "undo", "human_approved": True}
    return {
        "cluster": {"approval_ttl_minutes": 47, "llm_model": "m", "missing_write_credentials": []},
        "incidents": {
            "i": {
                "human_modes": {"incoming": 1},
                "jobs": [{"type": "investigation", "status": "completed"}],
                "approvals": [
                    {"id": "a" * 8, "action_hash": "h", "status": "approved", "decided_by": "harness", "ttl_minutes": 47.0}
                ],
                "spent_usd": 1.0,
                "models": ["m"],
            }
        },
        "writes": [write],
        "spend": {"day_spent_usd": 1.0, "daily_cap_usd": 20.0, "incident_cap_usd": 3.0},
    }


def _state(result) -> str:
    checks = acceptance.Checks()
    checks.note("x", **result)
    return checks.state("x")


def _race(**changes):
    return [{**_traffic().races[0], **changes}]


def test_the_approval_check_catches_each_way_to_approve_twice():
    check = acceptance.check_approvals
    assert _state(check(_traffic(), _truth())) == "PASS"
    assert _state(check(_traffic(races=[]), _truth())) == "INCOMPLETE"
    for races in (
        _race(dashboard=[200, 200, 409]),
        _race(slack_won=True),
        _race(dashboard=[409, 409, 409]),
        _race(dashboard=[200, 409, 500]),
        _race(intruder=200),
        _race(slack_answered=False),
    ):
        assert _state(check(_traffic(races=races), _truth())) == "FAIL", races
    twice = _truth()
    twice["writes"] *= 2
    assert _state(check(_traffic(), twice)) == "FAIL"
    approvals = _truth()
    approvals["incidents"]["i"]["approvals"] *= 2
    assert _state(check(_traffic(), approvals)) == "FAIL"
    unapproved = _truth()
    unapproved["incidents"]["i"]["approvals"][0]["status"] = "rejected"
    assert _state(check(_traffic(), unapproved)) == "FAIL"
    human = _truth()
    human["incidents"]["i"]["approvals"][0]["decided_by"] = "human"
    assert _state(check(_traffic(), human)) == "FAIL"


def test_a_run_a_person_approves_wants_a_person_on_every_approval():
    def check(truth):
        return _state(acceptance.check_approvals(_traffic(races=[]), truth, decider="human"))

    assert check(_truth()) == "FAIL"  # the harness decided it
    human = _truth()
    human["incidents"]["i"]["approvals"][0]["decided_by"] = "human"
    assert check(human) == "PASS"
    twice = copy.deepcopy(human)
    twice["writes"] *= 2
    assert check(twice) == "FAIL"
    nobody = _truth()
    nobody["incidents"]["i"]["approvals"] = []
    nobody["writes"] = []
    assert check(nobody) == "INCOMPLETE"


@pytest.mark.parametrize("both", (True, False))
def test_a_paid_run_needs_exactly_one_way_to_approve(monkeypatch, both):
    import sre_bench

    monkeypatch.setattr(sre_bench, "AUTO_APPROVE", both)
    monkeypatch.setattr(sre_bench, "AWAIT_HUMAN_APPROVAL", both)
    with pytest.raises(SystemExit, match="BENCH_AWAIT_HUMAN_APPROVAL"):
        asyncio.run(acceptance.main(None))


def test_the_spend_check_reads_the_peak_and_not_only_the_end():
    check = acceptance.check_spend
    assert _state(check(_traffic(), _truth())) == "PASS"
    assert _state(check(_traffic(spend=[]), _truth())) == "INCOMPLETE"
    assert _state(check(_traffic(spend=[{"day_spent_usd": 20.01, "incidents": {}}]), _truth())) == "FAIL"
    assert _state(check(_traffic(spend=[{"day_spent_usd": 4, "incidents": {"i": 3.01}}]), _truth())) == "FAIL"
    off = _truth()
    off["spend"]["incident_cap_usd"] = None
    assert _state(check(_traffic(), off)) == "FAIL"


def test_the_settings_check_wants_every_saved_value_used():
    check = acceptance.check_settings
    assert _state(check(_truth())) == "PASS"
    for change in (
        lambda t: t["cluster"].update(approval_ttl_minutes=30),
        lambda t: t["cluster"].update(llm_model="other"),
        lambda t: t["cluster"].update(missing_write_credentials=["saved elsewhere"]),
        lambda t: t["incidents"]["i"]["approvals"][0].update(ttl_minutes=30.0),
    ):
        truth = _truth()
        change(truth)
        assert _state(check(truth)) == "FAIL"
    quiet = _truth()
    quiet["incidents"]["i"].update(approvals=[])
    assert _state(check(quiet)) == "INCOMPLETE"


def _isolated():
    recorder = acceptance.Recorder()
    for actor, what, status, facts in (
        ("owner", "GET /api/v1/clusters/c/health", 200, {}),
        ("intruder", "GET /api/v1/clusters/c/health", 404, {}),
        ("intruder", "GET /api/v1/clusters", 200, {"leaked": False}),
        ("owner", "WS /ws/incidents", "open", {"events": 3}),
        ("intruder", "WS /ws/incidents", "open", {"events": 0, "leaked": 0}),
        ("intruder", "WS /ws/incidents/i", 4403, {"events": 0, "leaked": 0}),
    ):
        recorder.add(actor, what, status, **facts)
    return recorder


def test_the_isolation_check_needs_the_owner_to_be_served_where_the_other_is_not():
    check = acceptance.check_isolation
    assert _state(check(_isolated())) == "PASS"
    assert _state(check(acceptance.Recorder())) == "INCOMPLETE"
    refused_to_all = _isolated()
    refused_to_all.rows[0]["status"] = 404
    assert _state(check(refused_to_all)) == "INCOMPLETE"
    for what, status, facts in (
        ("GET /api/v1/clusters/c/audit", 200, {"leaked": False}),
        ("GET /api/v1/clusters", 200, {"leaked": True}),
        ("WS /ws/insights", "open", {"events": 1, "leaked": 1}),
        ("WS /ws/incidents/i", "open", {"events": 0, "leaked": 0}),
        ("POST /api/v1/incidents/i/approve", 500, {}),
    ):
        recorder = _isolated()
        recorder.add("intruder", what, status, **facts)
        assert _state(check(recorder)) == "FAIL", what


def test_the_outcome_check_catches_a_steered_repeated_or_changed_run():
    def check(truth, state="PASS"):
        grade = {"scenario": "s", "score": {"structured_grade": {"criteria": {"root": {"state": state}}}}}
        return acceptance.check_outcome(truth, [grade], {"s": {"root": "PASS"}}, ["s"])

    assert _state(check(_truth())) == "PASS"
    assert _state(check(_truth(), "FAIL")) == "FAIL"
    assert _state(acceptance.check_outcome(_truth(), [], {}, ["s"])) == "INCOMPLETE"
    steered = _truth()
    steered["incidents"]["i"]["human_modes"] = {"pending_supervisor": 1}
    assert _state(check(steered)) == "FAIL"
    repeated = _truth()
    repeated["incidents"]["i"]["jobs"] *= 2
    assert _state(check(repeated)) == "FAIL"


def test_the_traffic_check_catches_errors_and_changing_answers():
    def recorder(*extra):
        r = acceptance.Recorder()
        r.add("owner", "GET /api/v1/clusters", 200)
        r.add("query", "q", "executed", promql="up", error=None)
        r.add("slack", acceptance.SLACK_QUESTIONS[0], 200, replies=1, incident="i")
        for actor, what, status, facts in extra:
            r.add(actor, what, status, **facts)
        return r

    check = acceptance.check_traffic
    assert _state(check(recorder())) == "PASS"
    assert _state(check(acceptance.Recorder())) == "INCOMPLETE"
    for extra in (
        ("owner", "GET /api/v1/clusters", 500, {}),
        ("owner", "GET /api/v1/clusters", "ReadTimeout", {}),
        ("query", "q", "executed", {"promql": "down", "error": None}),
        ("query", "q", "not executed", {"promql": "up", "error": "refused"}),
        ("slack", acceptance.SLACK_QUESTIONS[1], 200, {"replies": 0, "incident": "i"}),
    ):
        assert _state(check(recorder(extra))) == "FAIL", extra
