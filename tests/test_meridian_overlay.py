#!/usr/bin/env python3
"""P06: base platform config is Meridian-free; overlay restores the contract."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_base_k8s_config_has_no_meridian():
    text = (ROOT / "infra" / "k8s" / "config.yaml").read_text()
    assert "meridian" not in text.lower()
    assert 'MCP_SERVERS_JSON: ""' in text or "MCP_SERVERS_JSON: ''" in text


def test_base_helm_values_have_no_meridian():
    text = (ROOT / "infra" / "helm" / "sentinel" / "values.yaml").read_text()
    assert "meridian" not in text.lower()
    assert 'namespace: "default"' in text


PER_CLUSTER = (
    "EXECUTOR_ALLOWED_NAMESPACES", "EXECUTOR_K8S_API_SERVER", "GITHUB_TOKEN", "GITHUB_REPO",
    "NOTION_API_KEY", "NOTION_DATABASE_ID", "PROMETHEUS_URL", "LOKI_URL", "K8S_TOKEN",
    "K8S_API_SERVER", "RELAY_K8S_VERIFY_SSL",
    "ANTHROPIC_API_KEY", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "EXECUTOR_LIVE",
    "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_WAR_ROOM_CHANNEL", "SENTINEL_CLUSTER_ENVIRONMENT",
    "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_HOST",
)


def test_no_deployment_file_sets_what_a_cluster_saves_in_the_dashboard():
    files = [ROOT / ".env.example", ROOT / "services/edge_mcp_servers/.env.example"]
    files += [ROOT / "services/edge_mcp_servers/docker-compose.yaml"]
    for folder in ("infra/k8s", "infra/local", "infra/helm/sentinel", "infra/terraform"):
        files += [p for p in (ROOT / folder).rglob("*") if p.is_file()]
    found = [
        f"{path.relative_to(ROOT)}: {name}"
        for path in files
        # Git-ignored: a developer's own copy, which this repository does not ship.
        if path.name not in ("secret.yaml", ".env")
        for name in PER_CLUSTER
        if re.search(rf"(?<![A-Z_]){name}(?![A-Z_])", path.read_text(errors="ignore"))
    ]
    assert found == []


def test_only_the_sandbox_has_an_identity_in_sentinels_own_cluster():
    edge = (ROOT / "infra/k8s/edge.yaml").read_text()
    assert "serviceAccountName" not in edge
    assert edge.count("kind: Deployment") == edge.count("automountServiceAccountToken: false")


def test_meridian_overlay_contract():
    overlay = ROOT / "examples" / "meridian" / "deployment"
    helm_values = (overlay / "helm-values.yaml").read_text()
    patch = (overlay / "patch-config.yaml").read_text()
    readme = (overlay / "README.md").read_text()

    assert "meridian-signals.meridian.svc.cluster.local" in helm_values
    assert 'namespace: "meridian"' in helm_values
    assert "meridian-signals" in patch
    assert "Optional example client" in readme or "optional example client" in readme.lower()
