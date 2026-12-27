#!/usr/bin/env python3
"""A mounted router with no caller is a feature nobody can reach.

The jobs router was mounted, authenticated and invisible: nothing in the
dashboard ever called it. Neither the type check nor the production build can
notice that, because an unreferenced endpoint is not a type error. These tests pin the call sites instead.
"""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_DASH = _ROOT / "apps" / "dashboard"
_JOBS_PAGE = _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "jobs" / "page.tsx"
_INCIDENT_PAGE = (
    _DASH
    / "app"
    / "(dashboard)"
    / "clusters"
    / "[id]"
    / "incidents"
    / "[incidentId]"
    / "page.tsx"
)
_BREAK_GLASS = _DASH / "components" / "console" / "BreakGlass.tsx"
_HOME_PAGE = _DASH / "app" / "(dashboard)" / "page.tsx"
_SLOS_PAGE = _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "slos" / "page.tsx"
_INSIGHTS_PAGE = (
    _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "insights" / "page.tsx"
)
_TOASTS = _DASH / "components" / "console" / "IncidentToasts.tsx"
_CLUSTER_LAYOUT = _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "layout.tsx"
_REMOVE_CLUSTER = _DASH / "components" / "console" / "RemoveCluster.tsx"
_AUTH = _DASH / "lib" / "auth-context.tsx"
_SETTINGS_PAGE = (
    _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "settings" / "page.tsx"
)


def test_a_failed_cluster_list_is_not_rendered_as_an_empty_account():
    """"Could not ask" and "you have none" are different answers.

    The picker falls back to an empty array so it can leave its loading state,
    which meant an unreachable API rendered the first-run onboarding page and
    invited an operator with running clusters to connect another one.
    """
    src = _HOME_PAGE.read_text()
    assert "setLoadErr(true)" in src
    assert "if (loadErr) {" in src
    layout = _CLUSTER_LAYOUT.read_text()
    assert 'setState("error")' in layout
    assert "Could not load this cluster" in layout


def test_general_chat_is_not_an_unbounded_execution_surface():
    """Slack incident threads are the only user-facing conversation surface."""
    runtime = (_ROOT / "src" / "sre_agent" / "agent_runtime.py").read_text()

    assert "chat_router" not in runtime
    assert not (_ROOT / "src" / "sre_agent" / "api" / "v1" / "chat.py").exists()


def test_an_incident_message_cannot_queue_an_agent_turn_over_http():
    """The follow-up route is gone, and so are the two components that called it.

    `POST /incidents/{id}/message` spent a full agent turn for any org member
    holding an incident id, while its only callers sat in
    `components/dashboard/` -- a directory nothing imports. Reachable route, no
    reachable UI: the same shape as `POST /chat`.

    The conversational handler itself stays. Slack routes thread replies
    straight into it, and that is the one surface the product commits to.
    """
    mc = (_ROOT / "src" / "sre_agent" / "api" / "v1" / "mission_control.py").read_text()
    assert '"/{incident_id}/message"' not in mc
    assert "async def send_incident_message" not in mc
    assert "IncidentMessageRequest" not in mc
    assert "IncidentMessageRequest" not in (_ROOT / "src" / "backend" / "schemas.py").read_text()

    assert "async def handle_incident_message" in mc
    assert "handle_incident_message" in (_ROOT / "src" / "sre_agent" / "war_room.py").read_text()

    legacy = _DASH / "components" / "dashboard"
    assert not (legacy / "IncidentChatPanel.tsx").exists()
    assert not (legacy / "IncidentCommandCenter.tsx").exists()


def test_the_console_can_reach_the_emergency_lock():
    """Both lock endpoints have a caller.

    This is the pair a path-level audit found stranded. It is enforced for
    real -- `mutation_gateway.py` rejects every mutation with `cluster_locked`
    while it is set -- and Slack has no command for it, whose vocabulary is
    `approve fix`, `deny`, `acknowledge` and `mark resolved`. Until these call
    sites existed, pulling the break glass meant hand-rolling an authenticated
    HTTP request.
    """
    src = _BREAK_GLASS.read_text()
    assert "`/clusters/${clusterId}/lock`" in src
    assert "api.post(`/clusters/${clusterId}/lock`, { locked: next })" in src


def test_an_unknown_lock_state_is_never_rendered_as_released():
    """`locked === null` is a third state, and collapsing it is the bug.

    The backend read fails open -- `is_cluster_locked` returns False when Redis
    is down -- so "false" and "we could not ask" arrive looking identical
    unless `state_available` is consulted. The banner renders on `=== true`
    only, and the control refuses to offer a toggle it cannot ground.
    """
    src = _BREAK_GLASS.read_text()
    assert "data.state_available !== false" in src
    assert "if (locked !== true) return null" in src
    assert "disabled={!isAdmin || locked === null}" in src


def test_the_lock_is_visible_from_every_cluster_page():
    """A banner only on Settings would be a banner nobody sees in an incident."""
    layout = _CLUSTER_LAYOUT.read_text()
    assert "<LockProvider clusterId={id}>" in layout
    assert "<BreakGlassBanner />" in layout


def test_the_break_glass_does_not_sit_under_the_save_bar():
    """The settings save bar claims "Applies to all tabs above".

    The lock acts on click, so that claim is false for its tab and the bar is
    excluded from it rather than left to imply the toggle needs saving.
    """
    page = _SETTINGS_PAGE.read_text()
    safety = page.split('{tab === "safety" && (', 1)[1].split(")}", 1)[0]
    assert "<BreakGlassControl clusterId={id} />" in safety
    assert '{tab !== "safety" && (' in page


def test_the_console_can_remove_a_cluster():
    """`DELETE /clusters/{id}` had no caller anywhere until this control.

    It sits on the Safety tab, which the save bar excludes, because it too
    acts on click. It asks for the cluster's name typed out rather than a
    browser confirm, since a removal takes the cluster's whole history.
    """
    page = _SETTINGS_PAGE.read_text()
    safety = page.split('{tab === "safety" && (', 1)[1].split(")}", 1)[0]
    assert '<RemoveClusterControl clusterId={id} clusterName={cluster?.name ?? ""} />' in safety

    src = _REMOVE_CLUSTER.read_text()
    assert "api.delete(`/clusters/${clusterId}`)" in src
    assert 'typed.trim() === clusterName' in src
    assert "disabled={!matches || busy}" in src
    assert "disabled={!isAdmin" in src
    assert "window.confirm" not in src
    # A 409 names the work still running; the operator must see that, not a
    # generic failure.
    assert "detail" in src


def test_the_name_to_type_is_shown_exactly_as_it_must_be_typed():
    """`.sx-label` uppercases. A name rendered through it reads "MERIDIAN-X"
    while only "meridian-x" matches, which the click-through caught."""
    src = _REMOVE_CLUSTER.read_text()
    assert 'textTransform: "none"' in src.split('htmlFor="remove-cluster-name"', 1)[1].split("</label>", 1)[0]


def test_a_page_load_restores_the_session_before_its_first_request():
    """The access token lives in memory, so every hard load starts without one.

    Page effects run before the AuthProvider's, so without a shared restore
    the page's first requests went out bare: a 401 for `/clusters` and
    `/ws-tickets` on every load, then a retry. The click-through counted 15 of
    20 signed-in views doing it.
    """
    src = _AUTH.read_text()
    interceptor = src.split("api.interceptors.request.use(", 1)[1].split("\n})", 1)[0]
    assert "await restoreSession()" in interceptor
    assert interceptor.index("await restoreSession()") < interceptor.index("if (accessToken)")
    bootstrap = src.split("// Bootstrap:", 1)[1].split("}, [isPublicPage])", 1)[0]
    assert "restoreSession()" in bootstrap
    assert "refreshAccessToken()" not in bootstrap, "the load must refresh once, not twice"


def test_the_console_reaches_every_jobs_endpoint_it_should():
    """List, cancel and manifest-compare all have a caller.

    /jobs/trigger has no caller because it no longer exists. Tracing showed the
    row it wrote - PENDING, investigation, no payload - is exactly what
    `claim_jobs` selects, so the worker claimed it and dead-lettered it. Both
    sides of that absence are pinned: the console below, the router with it.
    """
    page = _JOBS_PAGE.read_text()
    assert "api.get<Job[]>(`/clusters/${id}/jobs`)" in page
    assert "api.post(`/clusters/${id}/jobs/${jobId}/cancel`)" in page
    assert "<RunCompare" in page
    detail = (_DASH / "components" / "console" / "RunDetail.tsx").read_text()
    assert "/jobs/${job.id}/manifest/compare/${other.id}" in detail
    assert "/jobs/trigger" not in page
    router = _ROOT / "src" / "sre_agent" / "api" / "v1" / "jobs.py"
    assert "/jobs/trigger" not in router.read_text()


def test_the_incident_page_can_read_its_own_flight_recorder():
    """The audit page is cluster-wide, so per-incident tool calls needed a home.

    /transcript is the curated timeline; /logs is the raw `agent_audit_logs`
    trail folded together with the Redis step logs. On demand rather than on
    mount, so the loader is bound to a control and not to an effect: it is the
    one response on the page whose size grows with how long the agent ran.
    """
    page = _INCIDENT_PAGE.read_text()
    assert "api.get<AuditRow[]>(`/incidents/${incidentId}/logs`)" in page
    assert "onClick={loadAudit}" in page


def test_the_jobs_page_is_in_the_rail():
    """A page with no nav entry is only marginally less orphaned than no page."""
    rail = (_DASH / "components" / "console" / "Rail.tsx").read_text()
    assert '{ label: "Agent runs", seg: "jobs" }' in rail
    assert '{ label: "Settings", seg: "settings" }' in rail


def test_console_incident_status_vocabulary_matches_the_backend():
    """A new durable status must not silently render as a critical "Open" row."""
    from backend.models import IncidentStatus

    console = (_DASH / "lib" / "console.ts").read_text()
    status_type = console.split("export type IncidentStatusT =", 1)[1].split(
        "\n\n", 1
    )[0]
    frontend_statuses = set(re.findall(r'"([a-z_]+)"', status_type))
    backend_statuses = {status.value for status in IncidentStatus}

    assert frontend_statuses == backend_statuses
    badge_map = console.split("const INCIDENT_STATUS_BADGE", 1)[1].split("\n}\n", 1)[0]
    for status in backend_statuses:
        assert f'"{status}":' in badge_map


def test_incident_approval_cue_survives_graph_status_outage():
    """Either source alone is enough to say a fix is waiting for an answer."""
    account = (_DASH / "lib" / "account.ts").read_text()
    assert (
        'graphStatus === "WAITING_APPROVAL" || status === "awaiting_approval"'
    ) in account
    assert "fixPhase(inc.status, status?.status" in _INCIDENT_PAGE.read_text()


def test_remediation_gate_status_vocabulary_matches_the_backend():
    """Pydantic serializes ApprovalStatus by its lowercase string value."""
    from backend.models import ApprovalStatus

    page = _INCIDENT_PAGE.read_text()
    gate_interface = page.split("interface GateApproval", 1)[1].split("\n}", 1)[0]
    status_line = next(
        line for line in gate_interface.splitlines() if line.strip().startswith("status:")
    )
    frontend_statuses = set(re.findall(r'"([a-z_]+)"', status_line))

    assert frontend_statuses == {status.value for status in ApprovalStatus}
    assert 'gates.filter((g) => g.status === "pending")' in page
    assert 'g.status === "approved"' in page


_OVERVIEW_PAGE = _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "page.tsx"
_AUDIT_PAGE = _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "audit" / "page.tsx"
_CONSOLE_LIB = _DASH / "lib" / "console.ts"

_STREAM_REFRESH_ONLY = [
    ("slos", _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "slos" / "page.tsx"),
    (
        "services",
        _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "services" / "page.tsx",
    ),
    (
        "service detail",
        _DASH
        / "app"
        / "(dashboard)"
        / "clusters"
        / "[id]"
        / "services"
        / "[svc]"
        / "page.tsx",
    ),
    (
        "incidents",
        _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "incidents" / "page.tsx",
    ),
    ("jobs", _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "jobs" / "page.tsx"),
    (
        "audit",
        _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "audit" / "page.tsx",
    ),
    ("cluster layout", _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "layout.tsx"),
    (
        "analytics",
        _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "analytics" / "page.tsx",
    ),
    ("overview", _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "page.tsx"),
]


def test_the_other_stream_consumers_only_count_events_they_never_read_them():
    """Nine cluster pages subscribe to the org-wide incidents feed.

    They are safe for one reason: each uses the stream as a doorbell. They read
    `events.length`, notice it moved, and re-fetch over REST — where the route
    carries a cluster and the server enforces ownership. None of them touches
    `events[i].payload`, so none can render a sibling cluster's data.

    That is a property, not an accident, and it is the property that broke in
    `IncidentToasts` the moment a payload got rendered directly. Asserting it
    here means the next page to read a payload has to justify it.
    """
    offenders = []
    for name, path in _STREAM_REFRESH_ONLY:
        src = path.read_text()
        assert "useLiveStream(" in src, f"{name} no longer subscribes at all"
        if ".payload" in src:
            offenders.append(name)
    assert not offenders, (
        "these pages now read a stream payload directly and must filter it by "
        f"cluster: {offenders}"
    )


def test_the_incident_page_refuses_another_cluster_s_incident():
    """`get_owned_incident` joins on org, not cluster.

    So /clusters/<A>/incidents/<B's incident> loads B's transcript and renders
    it under A's breadcrumb. No call on the page is cluster-scoped, so nothing
    fails and the page looks correct. The page has the cluster on the incident
    it just fetched; it has to check it.
    """
    src = _INCIDENT_PAGE.read_text()
    assert "if (tx.incident.cluster_id !== id) {" in src
    assert "This incident belongs to a different cluster." in src


def test_the_insights_page_reads_no_stream_payloads():
    """The insights stream is org-scoped; the page it fed was not.

    The page drew health snapshots from it, and twice rendered a sibling
    cluster's services under this cluster's heading before the filter was
    pinned. The snapshots' publisher, the platform pull monitor, was then
    removed, which left those sections waiting forever under a LIVE badge. The
    page now has no stream at all. If one comes back it needs a cluster filter
    and a test for it.
    """
    src = _INSIGHTS_PAGE.read_text()
    assert "useLiveStream(" not in src
    assert ".payload" not in src
    assert "cluster_health" not in src


def test_incident_toasts_are_scoped_to_the_cluster_on_screen():
    """Toasts are mounted in the cluster layout, so they are on every page.

    An unscoped event cannot be placed and is dropped rather than shown. The
    match against the current cluster happens at render, not at ingest,
    because Next reuses this layout across sibling `[id]` routes: `id` changes
    without a remount, so an ingest-time filter would read a stale closure and
    already-queued toasts would strand on the wrong cluster's page.
    """
    src = _TOASTS.read_text()
    assert 'const clusterId = typeof p.cluster_id === "string" ? p.cluster_id : undefined' in src
    assert "if (!clusterId) continue" in src
    assert "const mine = toasts.filter((t) => t.clusterId === id)" in src
    assert "if (mine.length === 0) return null" in src


def test_a_toast_cannot_be_built_without_its_cluster():
    """`clusterId` is required on the type, so the drop above cannot be skipped."""
    src = _TOASTS.read_text()
    assert "\n  clusterId: string\n" in src


def test_an_slo_can_be_removed_from_the_console():
    """Create, edit and delete all reachable from the same table.

    `DELETE /clusters/{cluster_id}/slos/{slo_id}` was mounted with no caller,
    so an objective could be created and edited from the UI but removed only
    by hand-rolling an authenticated request. This is also the dashboard's
    first `api.delete`, so it is the idiom the next one should copy.
    """
    src = _SLOS_PAGE.read_text()
    assert "api.delete(`/clusters/${id}/slos/${slo.id}`)" in src


def test_deleting_an_slo_asks_first():
    """Two-step inline confirm, matching the break glass.

    `window.confirm` is deliberately not used anywhere in the console: it is
    unstyleable, it blocks the event loop while the 20s poll is running, and
    it cannot carry the sentence explaining what is actually destroyed.
    """
    src = _SLOS_PAGE.read_text()
    assert "confirmDelete === r.slo.id" in src
    assert "setConfirmDelete(r.slo.id)" in src
    assert "window.confirm" not in src


def test_a_failed_delete_says_the_objective_is_still_there():
    """A row that does not disappear is not an explanation."""
    src = _SLOS_PAGE.read_text()
    assert "setDeleteError(" in src
    assert "It is unchanged." in src


def test_deleting_the_objective_being_edited_closes_its_form():
    """Otherwise the open form saves a PATCH against a deleted SLO."""
    src = _SLOS_PAGE.read_text()
    assert "if (editingId === slo.id) closeForm()" in src


def test_the_delete_confirmation_does_not_claim_alerting_stops():
    """Nothing in the runtime reads the `slos` table.

    Severity is derived from measured evidence and incidents are opened by the
    tenant's own Alertmanager (`agent_runtime.py:519`), so deleting an
    objective removes a tracker and its recorded budget history and nothing
    else. Copy that implied alerts would stop would be false, and would make
    operators keep dead objectives out of fear.
    """
    src = _SLOS_PAGE.read_text()
    assert "Alerting is unaffected." in src


# ---------------------------------------------------------------------------
# Frontend audit, 2026-12-21: the page must not state what it does not know.
# ---------------------------------------------------------------------------


def test_the_incident_page_does_not_claim_an_origin_it_cannot_know():
    """The incident row has no record of whether an alert or a person opened
    it, and a manual trigger is a person."""
    src = _INCIDENT_PAGE.read_text()
    assert "opened by telemetry" not in src
    assert "not by hand" not in src


def test_the_gate_line_does_not_claim_every_action_was_dry_run():
    """Only autonomous actions are dry-run first, so neither the page nor its
    list of actions may say it of all of them."""
    ran = _CONSOLE_LIB.parents[1] / "components" / "console" / "Ran.tsx"
    assert "<Ran" in _INCIDENT_PAGE.read_text()
    for page in (_INCIDENT_PAGE, ran):
        assert "dry-run verified" not in page.read_text(), page


def test_a_budget_that_was_not_measured_is_never_drawn_as_full():
    """A failed status request, or one with no data, used to read as 100%
    remaining and Healthy on both the overview and the SLOs page."""
    for page in (_OVERVIEW_PAGE, _SLOS_PAGE):
        src = page.read_text()
        assert "remaining: 100" not in src, page
        assert "budgetView(null)" in src, page
    lib = _CONSOLE_LIB.read_text()
    assert 'note: "status unavailable"' in lib
    assert 'note: "no data for this window"' in lib


def test_a_failed_incident_fetch_is_not_rendered_as_all_clear():
    src = _OVERVIEW_PAGE.read_text()
    assert '"all clear"' not in src
    assert "useState<Incident[] | null>(null)" in src
    assert "failNote(failed.incidents, incidents !== null)" in src


def test_the_audit_trail_shows_dates_reasons_and_incidents():
    src = _AUDIT_PAGE.read_text()
    assert "fmtDateTimeUTC(a.timestamp)" in src
    assert "fmtTimeUTC(" not in src, "time alone is ambiguous across days"
    assert "readDetails(a.details)" in src
    assert "/incidents/${d.incidentId}" in src


_RAIL = _DASH / "components" / "console" / "Rail.tsx"


def test_the_rail_says_what_the_status_square_means():
    """A red square with no words read as "cluster down" when it only meant
    Alertmanager had not called lately."""
    src = _RAIL.read_text()
    assert "clusterSignal(cluster)" in src
    lib = _CONSOLE_LIB.read_text()
    assert "export function clusterSignal(" in lib
    assert "last signal" in lib


def test_a_second_cluster_can_be_connected():
    """One cluster used to redirect straight into it, and the picker had no
    connect button, so a second cluster could never be added."""
    assert 'href="/?pick=1"' in _RAIL.read_text()
    src = _HOME_PAGE.read_text()
    assert 'has("pick")' in src
    assert "pick === false && clusters && clusters.length === 1" in src
    assert "Connect another cluster" in src


def test_the_token_screen_gives_the_webhook_and_receiver():
    src = _HOME_PAGE.read_text()
    assert "/api/v1/alerts/webhook" in src
    assert "credentials: ${token}" in src
    assert "type: Bearer" in src


_TEAM_PAGE = _DASH / "app" / "(dashboard)" / "clusters" / "[id]" / "team" / "page.tsx"


def test_a_failed_connection_check_says_why():
    """It said only "Could not run the connection check.", so a 403, a 500
    and a dead API all looked the same."""
    src = _SETTINGS_PAGE.read_text()
    assert "Could not run the connection check: ${connsErr" in src
    assert "ax.response?.data?.detail" in src
    # A configured row with an unknown result is not "not set".
    assert 'c.configured ? "Unknown" : "Not set"' in src


def test_a_password_can_be_changed_from_the_console():
    """POST /auth/password existed with no form calling it."""
    src = _TEAM_PAGE.read_text()
    flat = re.sub(r"\s+", " ", src)
    assert 'api.post<{ message: string }>( "/auth/password", { current_password: pwCurrent, new_password: pwNew }, { baseURL: "/" }, )' in flat
    # The success line is the server's: it says what happened to the others.
    assert "setPwDone(`${res.data.message} This session stays signed in.`)" in src
    assert 'autoComplete="current-password"' in src
    assert 'aria-label="Confirm the new password"' in src
    assert 'id="account"' in src
    assert "/team#account" in _RAIL.read_text()


def test_a_failed_org_load_is_shown_not_swallowed():
    """It was swallowed, so Slack and Langfuse read as never connected."""
    src = _TEAM_PAGE.read_text()
    assert "setOrgErr(" in src
    assert "{orgErr && <ErrorNote>{orgErr}</ErrorNote>}" in src


def test_auth_routes_are_not_called_under_the_api_v1_base():
    """The auth router is mounted at /auth with no /api/v1 prefix, and the
    shared client's base is /api/v1, so `api.post("/auth/x")` without its own
    baseURL reaches /api/v1/auth/x and 404s. The change-password form shipped
    that way in one commit: its string-pinning test passed regardless."""
    runtime = (_ROOT / "src" / "sre_agent" / "agent_runtime.py").read_text()
    assert "app.include_router(auth_router.router)\n" in runtime
    calls = []
    for path in [*(_DASH / "app").rglob("*.tsx"), *(_DASH / "components").rglob("*.tsx"), *(_DASH / "lib").rglob("*.ts*")]:
        text = path.read_text()
        for m in re.finditer(r"\bapi\.(?:get|post|put|patch|delete)(?:<[^>]*>)?\(\s*[\"`]/auth/", text):
            # The whole call, however it is wrapped: up to its closing paren.
            open_paren = m.start() + m.group(0).index("(")
            depth, end = 0, open_paren
            for end in range(open_paren, len(text)):
                depth += {"(": 1, ")": -1}.get(text[end], 0)
                if depth == 0:
                    break
            calls.append((path.name, text[m.start() : end + 1]))
    assert calls, "expected at least the change-password call"
    bad = [c for c in calls if 'baseURL: "/"' not in c[1]]
    assert not bad, bad


# ---------------------------------------------------------------- why panel

_WHY_PANEL = _DASH / "components" / "console" / "WhyPanel.tsx"
_EVIDENCE_VIEW = _DASH / "components" / "console" / "Evidence.tsx"
_WHY_LIB = _DASH / "lib" / "why.ts"


def test_incident_page_feeds_the_why_panel_from_status_metrics_and_jobs():
    """The panel explains a run from the graph's act report, the in-memory
    trace recorders and the run manifest, so the page must fetch all three
    and hand the panel their errors, not just their data."""
    src = _INCIDENT_PAGE.read_text()
    assert "`/incidents/${incidentId}/status`" in src
    assert "`/incidents/${incidentId}/agent-metrics`" in src
    assert "`/clusters/${id}/jobs`" in src
    assert "<WhyPanel" in src
    for prop in ("metricsError={agentErr}", "jobsError={jobsErr}", "source={whySource}"):
        assert prop in src, prop
    # One report for the whole page, chosen and labelled by reportSource from
    # the timeline's act/approval events and graph state.
    assert "reportSource(status, statusErr, timelineReports(events))" in src
    # Every writer keeps the act report under `metadata`; nothing sets a
    # top-level `values.act_report`, so reading it found none for any incident.
    assert "values?.act_report" not in src
    lib = _WHY_LIB.read_text()
    assert "values?.metadata" in lib and "values?.act_report" not in lib
    # The claim was untrue: the panel shows cost and tokens from the trace now.
    assert "Langfuse when enabled" not in src


def test_why_panel_shows_every_field_or_says_it_is_missing():
    """A missing field renders its reason, never an empty cell or a zero."""
    panel = _WHY_PANEL.read_text()
    lib = _WHY_LIB.read_text()
    assert 'className="na"' in panel
    assert "export type Field<T> = { value: T } | { missing: string }" in lib
    for label in ("Chance it is right", "Can it be undone", "Safety lock", "Before", "After",
                  "Threshold", "Run version", "Models", "Most it could have cost", "Tokens", "Trace"):
        assert f">{label}<" in panel, label
    # The run strip links the manifest to its comparison on the Jobs page.
    assert "/jobs?job=${m.jobId}" in panel


def test_why_panel_reads_the_approval_binding_from_its_route():
    """`approval_requests` holds the plan hash each request bound, who decided
    it and when it lapses; the panel reads them from /approvals, with the
    route's error, and ties the request to the plan the run names."""
    src = _INCIDENT_PAGE.read_text()
    assert "`/incidents/${incidentId}/approvals`" in src
    for prop in ("approvals={approvals}", "approvalsError={approvalsErr}",
                 "approvalLink={approvalLink(whySource, events)}"):
        assert prop in src, prop
    # Approvals change without a stream frame (a window closing), so they are
    # polled with graph state while the incident is live.
    poll = src.split("const t = setInterval(", 1)[1].split("}, 8000)", 1)[0]
    assert "loadApprovals()" in poll
    panel = _WHY_PANEL.read_text()
    for label in ("Plan fingerprint", "Approver", "Requested", "Expires", "Closed"):
        assert f">{label}<" in panel, label
    assert "approvalsWhy(approvals, approvalsError, approvalLink)" in panel
    route = (_ROOT / "src" / "sre_agent" / "api" / "v1" / "mission_control.py").read_text()
    assert '"/{incident_id}/approvals"' in route


def test_why_panel_shows_evidence_hypotheses_and_learning():
    src = _INCIDENT_PAGE.read_text()
    assert "`/incidents/${incidentId}/evidence`" in src
    for prop in ("events={events}", "artifacts={artifacts}", "artifactsError={artifactsErr}"):
        assert prop in src, prop
    panel = _WHY_PANEL.read_text()
    # One transcript is read when opened, never with the list.
    evidence = _EVIDENCE_VIEW.read_text()
    assert "`/incidents/${incidentId}/evidence/${row.id}`" in evidence
    for call in ("severityEvidenceWhy(report)", "hypothesesWhy(events, status)", "learningWhy(source)"):
        assert call in panel, call
    # A model's own confidence must not read as a measured one.
    assert "are not calibrated" in panel
    assert "omitted_chars" in evidence and "omitted_messages" in evidence
    # The event type and report key the panel reads are the ones written.
    graph = (_ROOT / "src" / "sre_agent" / "graph_builder.py").read_text()
    assert 'event_type="hypotheses"' in graph
    assert '"learning_outcomes"' in graph


def test_why_panel_names_where_the_run_figures_come_from():
    """The recorders are in memory; after a restart /agent-metrics serves the
    summary the run saved on its job row, and the panel says which it shows."""
    panel = _WHY_PANEL.read_text()
    assert "evidenceWhy(metrics, metricsError)" in panel
    assert ">Figures from<" in panel
    route = (_ROOT / "src" / "sre_agent" / "api" / "v1" / "mission_control.py").read_text()
    metrics_route = route.split('"/{incident_id}/agent-metrics"', 1)[1].split("@router.", 1)[0]
    assert "await _saved_run_evidence(db, owned_incident)" in metrics_route
    assert '"evidence_source": evidence_source' in metrics_route


def test_jobs_page_opens_the_job_named_in_the_url():
    src = _JOBS_PAGE.read_text()
    assert 'new URLSearchParams(window.location.search).get("job")' in src
    assert "ref={detailRef}" in src
    assert "is not one of this cluster&apos;s runs" in src


def test_lib_unit_tests_pass():
    """lib/ holds the decisions about what pages show and why a field is
    missing; its node:test suites run here and in the CI frontend job."""
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    major = int(subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v").split(".")[0])
    if major < 23:
        pytest.skip(f"node {major} cannot run .ts files without a loader")
    run = subprocess.run(
        [node, "--disable-warning=MODULE_TYPELESS_PACKAGE_JSON", "--test", *map(str, sorted((_DASH / "lib").glob("*.test.ts")))],
        capture_output=True, text=True, cwd=_DASH, timeout=120,
    )
    assert run.returncode == 0, (run.stdout + run.stderr)[-3000:]
    assert re.search(r"^ℹ fail 0$", run.stdout, re.M), run.stdout[-2000:]


def test_a_failed_sign_out_does_not_look_like_one():
    """The browser used to drop its token and show /login whatever the server
    said, leaving the session and its cookie live."""
    auth = _AUTH.read_text()
    logout = auth.split("const logout = ", 1)[1].split("}, [])", 1)[0]
    failed = logout.split("} catch {", 1)[1].split("}", 1)[0]
    assert "return " in failed and "still signed in" in failed
    assert logout.index("catch") < logout.index("endSession()") < logout.index("leaveForLogin()")
    # The router caches where /login led. Followed while signed in, that was the
    # dashboard, so a client-side push after sign-out went back to it.
    assert 'router.push("/login")' not in auth
    assert 'window.location.assign("/login")' in auth
    # A server that did not answer has not ended the session: the cookie is
    # still here, and a full load of /login would loop back to the dashboard.
    assert "if (sessionRefused) onAuthFail()" in auth
    # An invitee must not land in the session of whoever used this browser.
    accept = (_DASH / "app" / "(auth)" / "accept-invite" / "page.tsx").read_text()
    assert "<SignOut" in accept.split("if (done)", 1)[1].split("return (", 2)[1]
    # Every sign-out control goes through the one that shows the reason.
    callers = [p.name for d in ("app", "components") for p in (_DASH / d).rglob("*.tsx") if "logout" in p.read_text()]
    assert callers == ["SignOut.tsx"]
    # The sidebar is taller than a laptop window; its footer must not scroll away.
    who = re.search(r"^\.sx-who\{([^}]*)\}", (_DASH / "app" / "console.css").read_text(), re.M).group(1)
    assert "position:sticky" in who and "bottom:0" in who
    # A stream left to its idle grace would ask for a ticket it cannot have.
    assert "onSessionEnd(" in (_DASH / "lib" / "useLiveStream.ts").read_text()


def test_signed_out_pages_do_not_ask_for_a_session():
    auth = _AUTH.read_text()
    assert "if (!PUBLIC_PAGES.has(window.location.pathname)) await restoreSession()" in auth
    assert "if (isPublicPage) return" in auth
    assert "PUBLIC_PAGES.has(pathname)" in (_DASH / "proxy.ts").read_text()


def test_the_slack_token_has_one_control():
    team = _TEAM_PAGE.read_text()
    assert "<SlackConnection" in team
    control = (_DASH / "components" / "console" / "SlackConnection.tsx").read_text()
    assert 'api.post<SlackStatus>("/organization/slack"' in control
    settings = (_TEAM_PAGE.parent.parent / "settings" / "page.tsx").read_text()
    assert "set-slack" not in settings
    assert "/team#connections" in settings
    assert "unknown: ${slackLoadErr}" in settings
