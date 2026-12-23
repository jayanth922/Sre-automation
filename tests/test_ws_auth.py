#!/usr/bin/env python3
"""Focused tests for authenticated, organization-scoped WebSockets (T03)."""

from pathlib import Path

import asyncio

from sre_agent.ws_auth import event_visible_to_org, org_id_matches, validate_ws_ticket

_ROOT = Path(__file__).resolve().parents[1]


def test_missing_ticket_is_rejected_without_decoding():
    def decoder(_ticket):
        raise AssertionError("missing tickets must not be decoded")

    assert validate_ws_ticket(None, decoder=decoder) is None


def test_expired_or_invalid_ticket_is_rejected():
    assert validate_ws_ticket("expired", decoder=lambda _ticket: None) is None


def test_non_websocket_access_token_is_rejected():
    payload = {"purpose": "access", "org_id": "org-a"}
    assert validate_ws_ticket("token", decoder=lambda _ticket: payload) is None


def test_ticket_without_organization_is_rejected():
    payload = {"purpose": "ws"}
    assert validate_ws_ticket("token", decoder=lambda _ticket: payload) is None


def test_valid_websocket_ticket_returns_claims():
    payload = {"purpose": "ws", "org_id": "org-a", "user_id": "user-a", "sid": "session-a"}
    assert validate_ws_ticket("token", decoder=lambda _ticket: payload) == payload


def test_a_ticket_that_names_no_session_is_refused():
    payload = {"purpose": "ws", "org_id": "org-a", "user_id": "user-a"}
    assert validate_ws_ticket("token", decoder=lambda _ticket: payload) is None


def test_organization_match_fails_closed():
    assert org_id_matches("org-a", "org-a") is True
    assert org_id_matches("org-b", "org-a") is False
    assert org_id_matches(None, "org-a") is False


def test_global_feed_event_filter_enforces_organization_scope():
    async def incident_org(incident_id):
        return {"inc-a": "org-a", "inc-b": "org-b"}.get(incident_id)

    async def cluster_org(cluster_id):
        return {"cluster-a": "org-a", "cluster-b": "org-b"}.get(cluster_id)

    async def visible(event):
        return await event_visible_to_org(
            event, "org-a", incident_org, cluster_org
        )

    assert asyncio.run(visible({"org_id": "org-a"})) is True
    assert asyncio.run(visible({"payload": {"org_id": "org-b"}})) is False
    assert asyncio.run(visible({"incident_id": "inc-a"})) is True
    assert asyncio.run(visible({"incident_id": "inc-b"})) is False
    assert asyncio.run(visible({"payload": {"cluster_id": "cluster-a"}})) is True
    assert asyncio.run(visible({"payload": {"cluster_id": "cluster-b"}})) is False
    assert asyncio.run(visible({"type": "unscoped"})) is False


def test_ticket_endpoint_is_authenticated_short_lived_and_not_cached():
    src = (_ROOT / "src" / "sre_agent" / "api" / "v1" / "ws_tickets.py").read_text()
    assert "dependencies=[Depends(get_current_user_and_org)]" in src
    assert "WS_TICKET_TTL_SECONDS = 45" in src
    assert '"purpose": WS_TICKET_PURPOSE' in src
    assert 'response.headers["Cache-Control"] = "no-store"' in src


def test_runtime_authenticates_all_websocket_handlers_and_filters_global_feeds():
    src = (_ROOT / "src" / "sre_agent" / "agent_runtime.py").read_text()
    for function_name in ("ws_incident", "ws_insights", "ws_incidents"):
        start = src.index(f"async def {function_name}(")
        next_route = src.find("\n@app.", start)
        block = src[start : next_route if next_route != -1 else len(src)]
        assert "await _authenticate_websocket(websocket)" in block
    assert "await _incident_org_id(incident_id)" in src
    assert src.count("event_visible_to_org(") >= 2


def test_dashboard_mints_a_fresh_ticket_inside_every_connect_attempt():
    src = (_ROOT / "apps" / "dashboard" / "lib" / "useLiveStream.ts").read_text()
    connect_start = src.index("private async connect(gen: number) {")
    connect_end = src.index("\n    private accept(", connect_start)
    ticket_call = src.index('api.post<WsTicketResponse>("/ws-tickets")')
    websocket_call = src.index("new WebSocket(`", ticket_call)
    assert connect_start < ticket_call < websocket_call < connect_end
    # Reconnects go back through connect(), so they mint their own ticket.
    assert "void this.connect(gen)" in src[src.index("private scheduleReconnect("):connect_start]
    connect_body = src[ticket_call:connect_end]
    # Ticket must be query-encoded (URLSearchParams or encodeURIComponent).
    assert (
        'params.set("ticket", ticket)' in connect_body
        or "encodeURIComponent(ticket)" in connect_body
    )


def test_dashboard_websocket_uses_the_console_origin_on_every_deploy():
    # The browser opens /ws on the console's own origin. Behind the ingress the
    # route goes to the API directly; everywhere else proxy.ts forwards it. No
    # build-time WebSocket origin exists: a NEXT_PUBLIC_* value is frozen into
    # the bundle, so setting one at deploy time silently did nothing.
    hook = (_ROOT / "apps" / "dashboard" / "lib" / "useLiveStream.ts").read_text()
    assert 'return `${proto}//${window.location.host}${path}`' in hook
    assert "/agent${path}" not in hook
    assert "NEXT_PUBLIC_WS_BASE" not in hook

    proxy = (_ROOT / "apps" / "dashboard" / "proxy.ts").read_text()
    assert '"/ws/"' in proxy
    assert "process.env.API_URL" in proxy

    ingress = (
        _ROOT / "infra" / "helm" / "sentinel" / "templates" / "ingress.yaml"
    ).read_text()
    assert "- path: /ws" in ingress
    assert "name: sentinel-api" in ingress

    for manifest in (
        _ROOT / "infra" / "helm" / "sentinel" / "templates" / "web.yaml",
        _ROOT / "infra" / "k8s" / "web.yaml",
        _ROOT / "infra" / "local" / "Dockerfile.dashboard",
    ):
        assert "NEXT_PUBLIC_WS_BASE" not in manifest.read_text(), manifest
    values = (_ROOT / "infra" / "helm" / "sentinel" / "values.yaml").read_text()
    assert "wsBase" not in values


def test_helm_generates_a_missing_signing_key_and_rejects_a_placeholder():
    src = (
        _ROOT / "infra" / "helm" / "sentinel" / "templates" / "secret.yaml"
    ).read_text()
    assert '"SECRET_KEY" (randAlphaNum 64)' in src
    assert 'contains "change-me"' in src and "fail (printf" in src
    values = (_ROOT / "infra" / "helm" / "sentinel" / "values.yaml").read_text()
    assert '  secretKey: ""\n' in values
