"""Every setting an admin can save changes the next incident.

Each test saves through the real API route (real auth, real CRUD, a real
database), then runs the next incident through the entry point the job worker
uses, with the model API, the MCP servers and Prometheus answered in process.
Nothing leaves the machine and nothing is spent.

The agent runtime is always built and cached *before* the save: a setting that
only takes effect in a fresh process is the failure this module looks for.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import test_dry_run_e2e as dry
from sqlalchemy import UUID, create_engine, event, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from test_dry_run_e2e import dry_run  # noqa: F401 - the offline harness, as a fixture

CLUSTER = uuid.UUID(dry.CLUSTER)
ORG = uuid.UUID(dry.ORG)
SESSION = uuid.uuid4()
NOTION_DB = "0123abcd01234abc8def0123456789ab"
NEW_NOTION_DB = "fedcba9876543210fedcba9876543210"
SAVED_MODEL = "claude-haiku-4-5-20251001"
METRICS_PROFILE = {"slo_target": "0.99"}


@compiles(UUID, "sqlite")
def _uuid_column(_type, _compiler, **_kw):
    # "UUID" has numeric affinity in SQLite, which reads an all-digit id as a number.
    return "CHAR(32)"


class AsyncDb:
    """The part of ``AsyncSession`` this code uses, over a synchronous session.

    The suite has no async SQLite driver, and a stubbed session would only
    prove what the stub was told.
    """

    def __init__(self, engine):
        self._session = Session(engine, expire_on_commit=False, autoflush=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        self._session.close()

    def add(self, row):
        self._session.add(row)

    @contextlib.asynccontextmanager
    async def begin_nested(self):
        with self._session.begin_nested():
            yield

    def __getattr__(self, name):
        method = getattr(self._session, name)

        async def call(*args, **kwargs):
            return method(*args, **kwargs)

        return call


class Store(dry.FakeStore):
    """Redis: the emergency lock is written by the route and read by the gateway."""

    def __init__(self):
        super().__init__()
        self.locks = {}

    def set_cluster_lock(self, cluster_id, locked):
        self.locks[cluster_id] = locked
        return True

    def is_cluster_locked(self, cluster_id):
        return self.locks.get(cluster_id, False)

    def get(self, *_args, **_kwargs):
        return None

    def set(self, *_args, **_kwargs):
        return True

    def append_log(self, *_args, **_kwargs):
        return True


class Platform:
    """One saved cluster, its API, and the incidents that run against it."""

    def __init__(self, h, engine, app, runtime_module, store):
        self.h, self.engine, self.app, self.runtime = h, engine, app, runtime_module
        self.store = store
        self.mcp_configs = []
        self.model_requests = []
        self.prometheus_hosts = []
        self.published = []
        self.accepted_key = dry.API_KEY
        self.incident_id = None

    # -- the API ------------------------------------------------------------

    async def call(self, method, path, body, status=200):
        from backend.auth import create_access_token

        token = create_access_token({"sub": "admin@dry-run.test", "sid": str(SESSION)})
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
            response = await client.request(
                method, path, json=body, headers={"Authorization": f"Bearer {token}"}
            )
        assert response.status_code == status, response.text
        return response.json()

    async def save(self, **fields):
        return await self.call("PATCH", f"/api/v1/clusters/{CLUSTER}", fields)

    # -- the next incident --------------------------------------------------

    async def cache_runtime(self):
        """Leave a runtime cached, as an earlier incident would have."""
        bundle = await self.runtime.get_agent_runtime(CLUSTER)
        assert await self.runtime.get_agent_runtime(CLUSTER) is bundle
        return bundle

    async def next_incident(self, *, fails=False):
        """What the job worker runs for an alert, up to the approval pause."""
        from backend import models

        self.incident_id = uuid.UUID(dry.INCIDENT)
        job_id = uuid.UUID(dry.JOB)
        with Session(self.engine) as db:
            db.add(
                models.Incident(
                    id=self.incident_id, cluster_id=CLUSTER, title=dry.ALERT, status="open"
                )
            )
            db.commit()
            db.add(
                models.Job(
                    id=job_id,
                    cluster_id=CLUSTER,
                    organization_id=ORG,
                    incident_id=self.incident_id,
                    status="running",
                )
            )
            db.commit()
        self.mcp_calls_before = len(self.mcp_configs)
        await self.runtime._run_graph_impl(
            self.incident_id,
            CLUSTER,
            dry.ALERT,
            job_id=job_id,
            alert_labels=dry.LABELS,
            # Already attached, so the run does not go looking for one.
            alert_annotations={**dry.ANNOTATIONS, "runbook_context": "none on file"},
            alert_starts_at=dry.ONSET.isoformat(),
            alert_severity="critical",
        )
        with Session(self.engine) as db:
            job = db.get(models.Job, job_id)
            assert (job.status == "failed") is fails, job.last_error
        if not fails:
            self.bundle = await self.runtime.get_agent_runtime(CLUSTER)
        assert self.h.network.attempts == []

    async def state(self):
        from sre_agent.checkpointer import thread_config, thread_id_from_state

        thread_id = thread_id_from_state(
            {
                "session_id": str(self.incident_id),
                "metadata": {
                    "incident_id": str(self.incident_id),
                    "cluster_id": dry.CLUSTER,
                    "organization_id": dry.ORG,
                },
            }
        )
        return (await self.bundle.graph.aget_state(thread_config(thread_id, {}))).values

    def approval(self):
        from backend import models

        with Session(self.engine) as db:
            return db.execute(select(models.ApprovalRequest)).scalars().one_or_none()

    async def approve(self, via="slack"):
        from sre_agent.approval_flow import decide_action_approval

        if via == "dashboard":
            approval = self.approval()
            body = {
                "approval_request_id": str(approval.id),
                "action_hash": approval.action_hash,
            }
            path = f"/api/v1/incidents/{self.incident_id}/approve"
            return await self.call("POST", path, body)
        return await decide_action_approval(
            approval_request_id=str(self.approval().id),
            incident_id=str(self.incident_id),
            organization_id=dry.ORG,
            cluster_id=dry.CLUSTER,
            approver_user_id=dry.APPROVER,
        )

    async def after(self, **fields):
        """Cache a runtime, save ``fields``, and run the next incident."""
        await self.cache_runtime()
        saved = await self.save(**fields)
        await self.next_incident()
        return saved

    async def act_report(self):
        return (await self.state())["metadata"]["act_report"]

    def model_hosts(self):
        return {r["host"] for r in self.model_requests}

    def relayed(self):
        """The headers the run's MCP tools were opened with."""
        return {
            name: value
            for server in self.mcp_configs[-1].values()
            for name, value in server["headers"].items()
        }


@pytest.fixture
def platform(dry_run, monkeypatch, tmp_path):  # noqa: F811
    engine = create_engine(f"sqlite:///{tmp_path / 'platform.db'}")
    with saved_cluster(dry_run, monkeypatch, engine, lambda: AsyncDb(engine)) as p:
        yield p


@contextlib.contextmanager
def saved_cluster(h, monkeypatch, engine, open_session):
    """One saved cluster and its runtime over a database; yields its `Platform`."""
    from backend import database, models
    from sre_agent import (
        agent_runtime,
        approval_flow,
        checkpointer,
        incident_remediation_workflow,
        multi_agent_langgraph,
        mutation_gateway,
        notion_runbooks,
        redis_state_store,
        runtime_cache,
        severity_telemetry,
    )

    models.Base.metadata.create_all(engine)

    # SQLite drops the offset Postgres keeps.
    @event.listens_for(models.ApprovalRequest, "load")
    @event.listens_for(models.ApprovalRequest, "refresh")
    def _utc(row, *_args):
        if row.expires_at is not None and row.expires_at.tzinfo is None:
            row.__dict__["expires_at"] = row.expires_at.replace(tzinfo=timezone.utc)

    with Session(engine) as db:
        db.add(models.Organization(id=ORG, name="Dry run", api_key="org-key"))
        db.commit()
        db.add(
            models.User(
                id=uuid.UUID(dry.APPROVER),
                email="admin@dry-run.test",
                hashed_password="x",
                role="admin",
                is_active=True,
                org_id=ORG,
            )
        )
        db.flush()
        db.add(
            models.RefreshSession(
                user_id=uuid.UUID(dry.APPROVER),
                family_id=SESSION,
                token_hash="settings-test",
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
        )
        db.add(
            models.Cluster(
                id=CLUSTER,
                org_id=ORG,
                name="saved",
                token="cluster-token",
                token_hash="t",
                namespace=dry.NAMESPACE,
                prometheus_url="http://prometheus.dry-run",
                metrics_config=json.dumps(_profile()),
                llm_provider="anthropic",
                llm_model=dry.ANCHOR,
                llm_api_key=dry.API_KEY,
                live_fixes_enabled=True,
                k8s_api_server="https://k8s.before",
                k8s_token="k8s-before",
                github_repo="before/repo",
                github_token="gh-before",
                notion_api_key="secret_before",
                notion_database_id=NOTION_DB,
            )
        )
        db.commit()

    monkeypatch.setattr(database, "AsyncSessionLocal", open_session)
    monkeypatch.setattr(database, "SessionLocal", lambda: Session(engine))

    async def get_db():
        async with open_session() as db:
            yield db

    monkeypatch.setitem(agent_runtime.app.dependency_overrides, database.get_db, get_db)

    store = Store()
    for module in (mutation_gateway, redis_state_store):
        monkeypatch.setattr(module, "get_state_store", lambda: store)
    monkeypatch.setattr(agent_runtime, "state_store", store)
    p = Platform(h, engine, agent_runtime.app, agent_runtime, store)

    # A fresh cache, and MCP servers that answer from the dry run's world.
    monkeypatch.setattr(agent_runtime, "_runtime_cache", runtime_cache.AgentRuntimeCache())
    for name in ("K8S", "METRICS", "LOGS", "RUNBOOKS", "GITHUB"):
        monkeypatch.setenv(f"MCP_{name}_URI", f"http://mcp.dry-run/{name.lower()}")
    monkeypatch.setenv("MCP_SERVICE_TOKEN", "dry-run-service-token")

    class McpClient:
        def __init__(self, config):
            p.mcp_configs.append(config)

        async def get_tools(self):
            return dry.world_tools(h.world)

    monkeypatch.setattr(multi_agent_langgraph, "MultiServerMCPClient", McpClient)

    saver = checkpointer._memory_saver()

    async def get_checkpointer():
        return saver

    monkeypatch.setattr(checkpointer, "get_checkpointer", get_checkpointer)
    monkeypatch.setattr(checkpointer, "durable_checkpointer_configured", lambda: True)

    # The dry run replaces these because it has no database. This one does.
    monkeypatch.setattr(approval_flow, "create_or_reuse_pending_approval", _real("approval"))
    monkeypatch.setattr(severity_telemetry, "measure_for_incident", _real("severity"))
    monkeypatch.setattr(
        incident_remediation_workflow, "_execution_context_for", _real("write_context")
    )

    async def publish(api_key, database_id, *, title, markdown_body, **_fields):
        p.published.append((api_key, database_id))
        return {"id": "page", "path": "https://www.notion.so/page"}

    monkeypatch.setattr(notion_runbooks, "upsert_notion_runbook", publish)

    # Record what each model request carried.
    answer = h.api

    def model_api(request, body):
        # The provider's side of a saved key: only the accepted one works.
        accepted = request.headers.get("x-api-key") == p.accepted_key
        p.model_requests.append(
            {"key": request.headers.get("x-api-key"), "host": request.url.host,
             "model": json.loads(body)["model"], "body": body.decode()}
        )
        if accepted:
            request.headers["x-api-key"] = dry.API_KEY
        else:
            request.headers["x-api-key"] = "refused"
        return answer(request, body)

    h.wire.routes[dry.API_HOST] = model_api
    h.wire.routes["llm.saved"] = model_api

    def prometheus(request, body):
        p.prometheus_hosts.append(request.url.host)
        return h.world.prometheus_http(request, body)

    h.wire.routes["prometheus.dry-run"] = prometheus
    h.wire.routes["prometheus.saved"] = prometheus
    try:
        yield p
    finally:
        event.remove(models.ApprovalRequest, "load", _utc)
        event.remove(models.ApprovalRequest, "refresh", _utc)
        engine.dispose()


def _profile(**changes):
    from sre_agent import metrics_profile as mp

    return {**mp.EXAMPLES, **METRICS_PROFILE, **changes}


# Taken at import, before the dry-run fixture replaces them.
import sre_agent.agent_runtime  # noqa: E402,F401 - connects to Redis on import
from sre_agent import approval_flow as _approval_flow  # noqa: E402
from sre_agent import executor as _executor  # noqa: E402
from sre_agent import incident_remediation_workflow as _workflow  # noqa: E402
from sre_agent import severity_telemetry as _severity_telemetry  # noqa: E402

_BUILD_MCP_TOOL_CALLER = _executor.build_mcp_tool_caller
_REAL = {
    "approval": _approval_flow.create_or_reuse_pending_approval,
    "write_context": _workflow._execution_context_for,
    "severity": _severity_telemetry.measure_for_incident,
}


def _real(name):
    return _REAL[name]


pytestmark = pytest.mark.parametrize("dry_run", ["litellm"], indirect=True)




def run(coroutine):
    asyncio.run(coroutine)


def _plan(monkeypatch, tmp_path, action_type, tool, parameters):
    """The planner proposes, and the runbook prescribes, this one action."""
    plan = copy.deepcopy(dry.STRUCTURED["RemediationPlan"])
    plan["actions"][0].update(action_type=action_type, parameters=parameters)
    monkeypatch.setitem(dry.STRUCTURED, "RemediationPlan", plan)
    runbook = tmp_path / "runbook.md"
    runbook.write_text(dry.RUNBOOK.read_text().replace("rollback_deployment(", f"{tool}("))
    monkeypatch.setattr(dry, "RUNBOOK", runbook)


# -- where the evidence comes from -------------------------------------------


def test_prometheus_url_moves_severity_measurement(platform):
    async def body():
        await platform.after(prometheus_url="http://prometheus.saved")
        assert set(platform.prometheus_hosts) == {"prometheus.saved"}

    run(body())


def test_metrics_config_changes_the_measured_burn_rate(platform):
    async def body():
        # The dry run's 0.6 error ratio burns a 99% objective 60 times over,
        # and a 90% objective 6 times.
        await platform.after(metrics_config=_profile(slo_target="0.9"))
        evidence = {e["field"]: e["value"] for e in (await platform.act_report())["severity_evidence"]}
        assert evidence["slo_burn_rate"] == pytest.approx(6)

    run(body())


def test_namespace_scopes_the_run(platform):
    async def body():
        await platform.after(namespace="payments")
        assert platform.relayed()["X-Sentinel-Namespace"] == "payments"
        assert (await platform.state())["metadata"]["cluster_namespace"] == "payments"

    run(body())


@pytest.mark.parametrize(
    "field, value, header",
    [
        ("k8s_api_server", "https://k8s.saved", "X-Sentinel-Relay-K8s-Api-Server"),
        ("k8s_token", "k8s-saved", "X-Sentinel-Relay-K8s-Token"),
        ("github_repo", "saved/repo", "X-Sentinel-Relay-Github-Repo"),
        ("github_token", "gh-saved", "X-Sentinel-Relay-Github-Token"),
        ("notion_api_key", "secret_saved", "X-Sentinel-Relay-Notion-Key"),
        ("notion_database_id", NEW_NOTION_DB, "X-Sentinel-Relay-Notion-Database"),
    ],
)
def test_read_credentials_reach_the_tool_servers(platform, field, value, header):
    async def body():
        await platform.cache_runtime()
        assert platform.relayed()[header] != value
        await platform.save(**{field: value})
        await platform.next_incident()
        assert platform.relayed()[header] == value

    run(body())


def test_the_saved_ca_certificate_reaches_the_kubernetes_servers(platform):
    import base64
    import ssl

    import certifi

    der = ssl.create_default_context(cafile=certifi.where()).get_ca_certs(binary_form=True)[0]
    pem = ssl.DER_cert_to_PEM_cert(der)
    path = f"/api/v1/clusters/{CLUSTER}"

    async def body():
        await platform.save(k8s_ca_cert=pem)
        await platform.cache_runtime()
        sent = platform.relayed()["X-Sentinel-Relay-K8s-Ca"]
        assert base64.b64decode(sent).decode().strip() == pem.strip()
        await platform.call("PATCH", path, {"k8s_ca_cert": "not a certificate"}, status=422)
        # A token must not travel in the clear.
        await platform.call("PATCH", path, {"k8s_api_server": "http://k8s.saved"}, status=422)

    run(body())


@pytest.mark.parametrize(
    "fields, published",
    [
        ({"notion_api_key": "secret_saved"}, ("secret_saved", NOTION_DB)),
        ({"notion_database_id": NEW_NOTION_DB}, ("secret_before", NEW_NOTION_DB)),
    ],
)
def test_notion_settings_move_the_generated_runbook(platform, fields, published):
    async def body():
        await platform.after(**fields)
        await platform.approve()
        assert platform.published == [published]

    run(body())


# -- the model ---------------------------------------------------------------


approved_in = pytest.mark.parametrize("via", ["slack", "dashboard"])


@approved_in
def test_llm_model_is_the_model_every_call_uses(platform, via):
    async def body():
        await platform.after(llm_model=SAVED_MODEL)
        investigated = len(platform.model_requests)
        await platform.approve(via)
        assert len(platform.model_requests) > investigated  # the runbook writer
        assert {r["model"] for r in platform.model_requests} == {SAVED_MODEL}

    run(body())


def test_llm_router_picks_a_model_per_call(platform):
    async def body():
        saved = await platform.after(llm_router_enabled=True)
        assert saved["llm_model"] is None
        assert len({r["model"] for r in platform.model_requests}) > 1

    run(body())


@approved_in
def test_llm_api_key_is_the_key_every_call_sends(platform, via):
    async def body():
        platform.accepted_key = "sk-ant-saved"
        await platform.after(llm_api_key="sk-ant-saved")
        await platform.approve(via)
        assert {r["key"] for r in platform.model_requests} == {"sk-ant-saved"}

    run(body())


def test_llm_settings_reach_the_console(platform):
    """Chat and recommendations call the model outside any incident run."""
    from backend import models
    from sre_agent.api.v1 import mission_control, recommendations

    async def body():
        platform.accepted_key = "sk-ant-saved"
        await platform.save(llm_api_key="sk-ant-saved", llm_model=SAVED_MODEL)
        with Session(platform.engine) as db:
            cluster = db.get(models.Cluster, CLUSTER)
            incident = models.Incident(id=uuid.uuid4(), cluster_id=CLUSTER, title="t", status="open")
            db.add(incident)
            db.commit()
            await mission_control._build_chat_reply("hello", incident, cluster)
            assert len(platform.model_requests) == 1
            summary = dict(
                cluster_name="c", total=1, resolved=1, resolution_rate=100,
                mttr_minutes=1, top_alerts=[], severity=[],
            )
            await recommendations._generate_recommendations(summary, cluster)
        calls = [(r["key"], r["model"]) for r in platform.model_requests]
        assert calls == [("sk-ant-saved", SAVED_MODEL)] * 2

    run(body())


# Part of a line the offline checkout service logs.
LOGGED_ERROR = "nil pointer dereference in cart.Total"


def _code_fix_params():
    return _workflow.IncidentRemediationInput(
        incident_id=dry.INCIDENT,
        organization_id=dry.ORG,
        cluster_id=dry.CLUSTER,
        action_type="code_fix",
        target="checkout",
        runner_image="runner:1",
        baseline_command=[],
        candidate_command=[],
        patch="",
        failure_signature="x",
        repo="before/repo",
    )


def test_llm_settings_reach_the_code_fix_writer(platform, monkeypatch):
    from temporalio.testing import ActivityEnvironment

    from sre_agent import actor_runtime, model_router

    used = []

    class Actor:
        name = "fake"

        def run(self, _task):
            used.append((model_router._current_api_key.get(), model_router._current_anchor_model.get()))
            return actor_runtime.ActorResult("fake", "FAILED", "", "")

    async def git(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(actor_runtime, "get_agent_runtime", lambda **_kw: Actor())
    monkeypatch.setattr(_workflow, "_run_git", git)

    async def body():
        await platform.save(llm_api_key="sk-ant-saved", llm_model=SAVED_MODEL)
        params = _code_fix_params()
        await ActivityEnvironment().run(_workflow.generate_patch_activity, params)
        assert used == [("sk-ant-saved", SAVED_MODEL)]

    run(body())


def test_an_unsupported_llm_provider_is_refused_at_the_save(platform):
    async def body():
        refused = await platform.call(
            "PATCH", f"/api/v1/clusters/{CLUSTER}", {"llm_provider": "groq"}, status=422
        )
        assert "groq" in refused["detail"]

    run(body())


def test_llm_provider_is_refused_at_the_next_run_once_cleared(platform):
    """Anthropic is the only provider, so the one change to make is clearing it."""

    async def body():
        await platform.cache_runtime()
        await platform.save(llm_provider="")
        await platform.next_incident(fails=True)
        assert platform.model_requests == []

    run(body())


# -- what may be done, and for how long ---------------------------------------


def test_every_cluster_gets_the_production_rules(platform, monkeypatch, tmp_path):
    """No setting relaxes them: scaling to zero is blocked, not offered for approval."""
    scale = {"namespace": dry.NAMESPACE, "replicas": 0}
    _plan(monkeypatch, tmp_path, "scale", "scale_deployment", scale)

    async def body():
        await platform.after(environment="staging")
        [action] = (await platform.act_report())["action_reports"]
        assert action["decision"] == "blocked"

    run(body())


def test_approval_ttl_sets_when_a_proposal_expires(platform):
    async def body():
        await platform.after(approval_ttl_minutes=5)
        approval = platform.approval()
        created = approval.created_at.replace(tzinfo=timezone.utc)
        assert abs(approval.expires_at - created - timedelta(minutes=5)) < timedelta(seconds=10)

    run(body())


def test_approval_ttl_sets_how_long_the_code_fix_gates_wait(platform, monkeypatch, tmp_path):
    from sre_agent import temporal_client

    _plan(
        monkeypatch, tmp_path, "code_fix", "create_fix_pr",
        {"description": "fix", "sandbox_failure_signature": LOGGED_ERROR},
    )
    monkeypatch.setenv("TEMPORAL_ENABLED", "true")
    started = []

    async def start_workflow(_workflow, args, *, workflow_id, **_options):
        started.extend(args)
        return workflow_id

    monkeypatch.setattr(temporal_client, "start_workflow", start_workflow)

    async def body():
        await platform.after(approval_ttl_minutes=5, sandbox_runner_image=" shop-tests:1 ")
        if not started:
            await platform.approve()
        [params] = started
        assert params.approval_timeout_seconds == 300
        assert params.runner_image == "shop-tests:1"
        assert params.failure_signature == LOGGED_ERROR

    run(body())


@pytest.mark.parametrize(
    "image, quoted, reason",
    [("", LOGGED_ERROR, "Test image"), ("shop-tests:1", "a line no service logged", "not in anything the tools")],
)
def test_a_code_fix_that_could_not_be_tested_is_never_written(
    platform, monkeypatch, tmp_path, image, quoted, reason
):
    from sre_agent import temporal_client

    _plan(
        monkeypatch, tmp_path, "code_fix", "create_fix_pr",
        {"description": "fix", "sandbox_failure_signature": quoted},
    )
    monkeypatch.setenv("TEMPORAL_ENABLED", "true")

    async def start_workflow(*_args, **_options):
        raise AssertionError("no fix may start")

    monkeypatch.setattr(temporal_client, "start_workflow", start_workflow)

    async def body():
        await platform.after(sandbox_runner_image=image)
        await platform.approve()
        fix = (await platform.act_report())["code_fix"]
        assert fix["status"] == "INCONCLUSIVE"
        assert reason in fix["detail"]

    run(body())


@pytest.mark.parametrize("locked", [True, False])
def test_emergency_lock_stops_an_approved_write(platform, locked):
    async def body():
        await platform.cache_runtime()
        await platform.call("POST", f"/api/v1/clusters/{CLUSTER}/lock", {"locked": locked})
        await platform.next_incident()
        await platform.approve()
        assert bool(platform.h.cluster.patches) is not locked

    run(body())


@pytest.mark.parametrize("on", [True, False])
def test_live_fixes_decide_whether_an_approved_fix_runs(platform, on):
    async def body():
        await platform.after(live_fixes_enabled=on)
        await platform.approve()
        assert bool(platform.h.cluster.patches) is on

    run(body())


# -- writes go where the reads came from --------------------------------------


@pytest.mark.parametrize(
    "saved_server, allowed",
    [("https://k8s.before", True), ("https://k8s.other", True), ("", False)],
)
def test_a_plan_can_only_write_to_a_saved_kubernetes(platform, saved_server, allowed):
    async def body():
        await platform.after(k8s_api_server=saved_server)
        [action] = (await platform.act_report())["action_reports"]
        assert (action["decision"] == "requires_approval") is allowed
        assert action.get("write_target") == (saved_server or None)
        if not allowed:
            assert "Kubernetes API server address" in action["reason"]
            # A blocked plan still pauses for a person; approving releases nothing.
            await platform.approve()
            assert platform.h.cluster.patches == []

    run(body())


def test_a_target_saved_after_the_plan_stops_the_approved_write(platform):
    async def body():
        await platform.cache_runtime()
        await platform.next_incident()
        await platform.save(k8s_api_server="https://k8s.other")
        try:
            await platform.approve()
        except _approval_flow.ApprovalValidationError:
            pass  # refusing the approval itself is as good
        assert platform.h.cluster.patches == []

    run(body())


def test_a_code_fix_for_another_repository_is_never_written(platform, monkeypatch):
    from temporalio.testing import ActivityEnvironment

    from sre_agent import executor

    async def unreachable(*_args, **_kwargs):
        raise AssertionError("reached the repository")

    monkeypatch.setattr(_workflow, "_run_git", unreachable)
    monkeypatch.setattr(executor, "build_github_exec_tool_caller", unreachable)

    async def body():
        await platform.save(github_repo="other/repo")
        params = _code_fix_params()
        env = ActivityEnvironment()
        patch = await env.run(_workflow.generate_patch_activity, params)
        assert patch.status == "FAILED" and "other/repo" in patch.detail
        pr = await env.run(_workflow.raise_pr_activity, params)
        assert pr.status == "PR_CREATION_FAILED" and "other/repo" in pr.detail

    run(body())


# -- URLs a tenant saves -------------------------------------------------------


@approved_in
@pytest.mark.parametrize("transport", ["litellm", "provider"])
def test_llm_base_url_is_where_the_model_is_called(platform, monkeypatch, via, transport):
    monkeypatch.setenv("MODEL_ROUTER_BACKEND", transport)

    async def body():
        platform.accepted_key = "sk-ant-saved"
        await platform.after(llm_base_url="http://llm.saved/v1", llm_api_key="sk-ant-saved")
        investigated = len(platform.model_requests)
        await platform.approve(via)
        assert len(platform.model_requests) > investigated  # the runbook writer
        sent = {(r["host"], r["key"]) for r in platform.model_requests}
        assert sent == {("llm.saved", "sk-ant-saved")}

    run(body())


@pytest.mark.parametrize(
    "field, header",
    [
        ("prometheus_url", "X-Sentinel-Relay-Prometheus-Url"),
        ("loki_url", "X-Sentinel-Relay-Loki-Url"),
    ],
)
def test_telemetry_urls_reach_the_agents_tools(platform, field, header):
    """What the servers do with them is in ``test_edge_telemetry_target.py``."""

    async def body():
        await platform.after(**{field: "http://prometheus.saved"})
        assert platform.relayed()[header] == "http://prometheus.saved"
        # Cleared: nothing is relayed, and nothing old is left behind.
        await platform.save(**{field: ""})
        await platform.cache_runtime()
        assert header not in platform.relayed()

    run(body())


def test_the_reading_before_a_write_uses_the_saved_prometheus(platform, monkeypatch):
    """The executor opens its own connection to the metrics server."""
    from backend import models
    from sre_agent.execution_context import ExecutionContext

    opened = []

    class Client:
        def __init__(self, config):
            opened.append(config)

        async def get_tools(self):
            return []

    monkeypatch.setattr("langchain_mcp_adapters.client.MultiServerMCPClient", Client)
    monkeypatch.setenv("MCP_EXECUTOR_URI", "http://mcp.dry-run/executor")
    header = "X-Sentinel-Relay-Prometheus-Url"

    async def body():
        await platform.save(prometheus_url="http://prometheus.saved")
        with Session(platform.engine) as db:
            context = ExecutionContext.from_cluster(db.get(models.Cluster, CLUSTER))
        for name in ("metrics", "executor"):
            await _BUILD_MCP_TOOL_CALLER(context, name, uri=f"http://mcp.dry-run/{name}")
        metrics, writes = opened
        assert metrics["metrics"]["headers"][header] == "http://prometheus.saved"
        # The write server gets what a Kubernetes write needs and nothing else.
        assert {h for h in writes["executor"]["headers"] if "Relay" in h} == {
            "X-Sentinel-Relay-K8s-Api-Server",
            "X-Sentinel-Relay-K8s-Token",
        }

    run(body())


@pytest.mark.parametrize("field", ["prometheus_url", "loki_url", "llm_base_url"])
@pytest.mark.parametrize("url", ["http://169.254.169.254/latest", "http://localhost:9090", "nonsense"])
def test_an_unsafe_url_is_refused_at_the_save(platform, field, url):
    from backend import models

    async def body():
        path = f"/api/v1/clusters/{CLUSTER}"
        refused = await platform.call("PATCH", path, {field: url, "name": "renamed"}, status=422)
        assert "Nothing was saved" in refused["detail"] and url not in refused["detail"]
        created = {"name": "new", field: url}
        await platform.call("POST", "/api/v1/clusters", created, status=422)

    run(body())
    with Session(platform.engine) as db:
        [cluster] = db.execute(select(models.Cluster)).scalars().all()
        assert cluster.name == "saved" and getattr(cluster, field) != url


def _write_row(platform, **fields):
    """A row saved before these checks existed."""
    from backend import models

    with Session(platform.engine) as db:
        cluster = db.get(models.Cluster, CLUSTER)
        for name, value in fields.items():
            setattr(cluster, name, value)
        db.commit()


@pytest.mark.parametrize(
    "fields",
    [
        {"llm_base_url": "http://169.254.169.254"},
        # No key of its own: this server's must not be sent in its place.
        {"llm_base_url": "http://llm.saved", "llm_api_key": None},
    ],
)
def test_an_unusable_saved_llm_url_fails_the_run_and_calls_nobody(platform, monkeypatch, fields):
    monkeypatch.setenv("ANTHROPIC_API_KEY", dry.API_KEY)
    _write_row(platform, **fields)

    async def body():
        await platform.next_incident(fails=True)
        assert platform.model_requests == []

    run(body())


def test_a_saved_key_is_not_sent_to_a_new_host(platform):
    """The key cannot be read back, so moving the URL must not reveal it."""

    async def body():
        path = f"/api/v1/clusters/{CLUSTER}"
        for url in ("http://llm.saved", "http://api.anthropic.com"):
            refused = await platform.call("PATCH", path, {"llm_base_url": url}, status=422)
            assert "API key again" in refused["detail"]
            await platform.call("PATCH", path, {"llm_base_url": url, "llm_api_key": ""}, status=422)
        await platform.save(llm_base_url="https://api.anthropic.com/v1")  # same host
        await platform.save(llm_base_url="http://llm.saved", llm_api_key="sk-ant-saved")
        await platform.save(llm_base_url="http://llm.saved/", name="kept")
        await platform.save(llm_base_url="")

    run(body())


OTHER_CLUSTER, OTHER_ORG = uuid.UUID(int=0xB), uuid.UUID(int=0xC)
OTHER = {
    "prometheus_url": "http://prometheus.other",
    "loki_url": "http://loki.other",
    "llm_base_url": "http://llm.other",
    "llm_api_key": "sk-ant-other",
}


@pytest.fixture
def other_tenant(platform):
    from backend import models

    with Session(platform.engine) as db:
        db.add(models.Organization(id=OTHER_ORG, name="Other", api_key="other-key"))
        db.commit()
        db.add(
            models.Cluster(
                id=OTHER_CLUSTER, org_id=OTHER_ORG, name="other", token="other-token",
                token_hash="o", llm_provider="anthropic", llm_model=dry.ANCHOR, **OTHER,
            )
        )
        db.commit()
    platform.h.wire.routes["llm.other"] = platform.h.wire.routes["llm.saved"]


SAVED = {
    "prometheus_url": "http://prometheus.saved",
    "loki_url": "http://loki.saved",
    "llm_base_url": "http://llm.saved",
    "llm_api_key": "sk-ant-saved",
}


def test_saved_urls_stay_with_their_tenant(platform, other_tenant):
    def telemetry(config):
        return [
            config[server]["headers"].get(f"X-Sentinel-Relay-{name}-Url")
            for server, name in (("metrics", "Prometheus"), ("logs", "Loki"))
        ]

    async def body():
        platform.accepted_key = "sk-ant-saved"
        await platform.runtime.get_agent_runtime(OTHER_CLUSTER)
        others = platform.mcp_configs[-1]
        assert telemetry(others) == [OTHER["prometheus_url"], OTHER["loki_url"]]

        await platform.after(**SAVED)
        assert telemetry(platform.mcp_configs[-1]) == [SAVED["prometheus_url"], SAVED["loki_url"]]
        assert set(platform.prometheus_hosts) == {"prometheus.saved"}
        sent = {(r["host"], r["key"]) for r in platform.model_requests}
        assert sent == {("llm.saved", "sk-ant-saved")}
        # This tenant's save left the other's runtime as it was.
        assert telemetry(others) == [OTHER["prometheus_url"], OTHER["loki_url"]]

        path = f"/api/v1/clusters/{OTHER_CLUSTER}"
        await platform.call("PATCH", path, {"loki_url": "http://loki.saved"}, status=404)

    run(body())


def test_two_tenants_at_once_each_call_their_own_model(platform, other_tenant):
    from backend import models
    from sre_agent import model_router
    from sre_agent.cluster_context import cluster_llm

    async def ask(cluster):
        with cluster_llm(cluster):
            for _ in range(3):
                await asyncio.sleep(0)
                llm = model_router.route_llm("narration")
                with contextlib.suppress(Exception):  # only where it went matters
                    await llm.ainvoke("hello")

    async def body():
        await platform.save(**SAVED)
        with Session(platform.engine) as db:
            clusters = [db.get(models.Cluster, c) for c in (CLUSTER, OTHER_CLUSTER)]
        await asyncio.gather(*(ask(cluster) for cluster in clusters))
        sent = {(r["host"], r["key"]) for r in platform.model_requests}
        assert sent == {("llm.saved", "sk-ant-saved"), ("llm.other", "sk-ant-other")}

    run(body())


def test_every_saved_setting_is_covered(dry_run):  # noqa: F811
    """A new setting must come with a test above (``name`` is only a label)."""
    from pathlib import Path

    from backend.schemas import ClusterUpdate

    source = Path(__file__).read_text().split("def run(coroutine)")[1]
    missing = [f for f in ClusterUpdate.model_fields if f != "name" and f not in source]
    assert missing == []
