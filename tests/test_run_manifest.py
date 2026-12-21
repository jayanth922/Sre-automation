"""A01 run-manifest provenance, immutability, and comparison tests."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sre_agent.prompt_loader import PromptLoader
from sre_agent.run_manifest import (
    RunManifestImmutableError,
    build_run_manifest,
    compare_run_manifests,
    persist_run_manifest,
    sanitize_for_manifest,
)

ROOT = Path(__file__).resolve().parents[1]


class _ArgsSchema:
    @classmethod
    def model_json_schema(cls):
        return {
            "type": "object",
            "properties": {"namespace": {"type": "string"}},
            "required": ["namespace"],
        }


class _Tool:
    name = "query_metrics"
    description = "Read scoped metrics"
    args_schema = _ArgsSchema
    version = "metrics/v2"


def _context() -> SimpleNamespace:
    return SimpleNamespace(
        organization_id=str(uuid.UUID(int=1)),
        cluster_id=str(uuid.UUID(int=2)),
        namespace="payments",
        environment="production",
        context_version=4,
        llm_provider="anthropic",
        llm_model=None,
        credentials={"llm_api_key": "never-store-me"},
    )


def _prompt_loader(tmp_path: Path) -> PromptLoader:
    (tmp_path / "agent_base_prompt.txt").write_text("  Base prompt\n", encoding="utf-8")
    (tmp_path / "logs_agent_prompt.txt").write_text("Logs prompt", encoding="utf-8")
    return PromptLoader(str(tmp_path))


def test_manifest_is_deterministic_tamper_evident_and_secret_free(tmp_path):
    kwargs = {
        "execution_context": _context(),
        "tools": [_Tool()],
        "incident_id": uuid.UUID(int=3),
        "job_id": uuid.UUID(int=4),
        "input_payload": {
            "labels": {"service": "payments", "api_token": "input-secret"},
            "endpoint": "https://user:pass@example.test/api?token=secret",
        },
        "root_trace_id": "trace-123",
        "code_sha": "0123456789abcdef",
        "prompts": _prompt_loader(tmp_path),
        "created_at": datetime(2026, 8, 26, tzinfo=timezone.utc),
    }

    first = build_run_manifest(**kwargs)
    second = build_run_manifest(**kwargs)

    assert first.sha256 == second.sha256
    assert first.comparable is True
    assert first.data["provenance"]["code_sha"] == "0123456789abcdef"
    assert (
        first.data["provenance"]["prompts"]["files"]["agent_base_prompt"]["bytes"] == 11
    )
    assert first.data["tools"]["schemas"][0]["version"] == "metrics/v2"
    assert first.data["runtime"]["investigation_limits"] == {
        "specialist_model_turns": 6,
        "specialist_timeout_seconds": 120,
        "specialist_max_output_tokens": 8192,
        "reflection_max_output_tokens": 12000,
        "planning_max_output_tokens": 8192,
        "reinvestigation_rounds": 1,
    }
    assert first.data["input"]["sanitized"]["labels"]["api_token"] == "[REDACTED]"
    assert first.data["input"]["sanitized"]["endpoint"] == "https://example.test/api"
    rendered = json.dumps(first.data)
    assert "input-secret" not in rendered
    assert "never-store-me" not in rendered
    assert "user:pass" not in rendered


def test_missing_required_provenance_marks_run_non_comparable(tmp_path, monkeypatch):
    import sre_agent.run_manifest as module

    monkeypatch.setattr(module, "_resolve_code_sha", lambda explicit=None: None)
    built = build_run_manifest(
        execution_context=_context(),
        tools=[],
        incident_id=uuid.UUID(int=3),
        job_id=uuid.UUID(int=4),
        input_payload={"alert": "test"},
        prompts=_prompt_loader(tmp_path),
    )

    assert built.comparable is False
    assert "missing provenance.code_sha" in built.non_comparable_reasons
    assert "missing tools.schemas" in built.non_comparable_reasons


def test_investigation_limits_are_part_of_configuration_identity(tmp_path, monkeypatch):
    kwargs = {
        "execution_context": _context(),
        "tools": [_Tool()],
        "incident_id": uuid.UUID(int=3),
        "job_id": uuid.UUID(int=4),
        "input_payload": {"alert": "test"},
        "root_trace_id": "trace-123",
        "code_sha": "0123456789abcdef",
        "prompts": _prompt_loader(tmp_path),
        "created_at": datetime(2026, 8, 26, tzinfo=timezone.utc),
    }
    baseline = build_run_manifest(**kwargs)
    monkeypatch.setenv("SPECIALIST_MAX_MODEL_TURNS", "7")
    changed = build_run_manifest(**kwargs)

    assert (
        changed.data["runtime"]["investigation_limits"]["specialist_model_turns"] == 7
    )
    assert changed.sha256 != baseline.sha256


def test_comparison_reports_exact_configuration_and_input_drift(tmp_path, monkeypatch):
    common = {
        "execution_context": _context(),
        "tools": [_Tool()],
        "incident_id": uuid.UUID(int=3),
        "root_trace_id": "trace-123",
        "prompts": _prompt_loader(tmp_path),
        "created_at": datetime(2026, 8, 26, tzinfo=timezone.utc),
    }
    left_built = build_run_manifest(
        **common,
        job_id=uuid.UUID(int=4),
        input_payload={"alert": "left"},
        code_sha="aaaaaaaa",
    )
    monkeypatch.setenv("MODEL_ROUTER_FAST_MODEL", "different-fast-model")
    right_built = build_run_manifest(
        **common,
        job_id=uuid.UUID(int=5),
        input_payload={"alert": "right"},
        code_sha="bbbbbbbb",
    )
    left = SimpleNamespace(
        job_id=uuid.UUID(int=4),
        manifest=left_built.data,
        comparable=True,
        non_comparable_reasons=[],
    )
    right = SimpleNamespace(
        job_id=uuid.UUID(int=5),
        manifest=right_built.data,
        comparable=True,
        non_comparable_reasons=[],
    )

    comparison = compare_run_manifests(left, right)

    assert comparison["comparable"] is True
    assert comparison["configuration_equal"] is False
    paths = {item["path"] for item in comparison["configuration_differences"]}
    assert "provenance.code_sha" in paths
    assert any(path.startswith("models.routes") for path in paths)
    assert comparison["input_differences"]


def test_persist_refuses_replacement_of_existing_manifest():
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=SimpleNamespace(manifest_sha256="existing"))
    )
    built = SimpleNamespace(sha256="replacement")

    with pytest.raises(RunManifestImmutableError, match="different digest"):
        asyncio.run(
            persist_run_manifest(
                session,
                built=built,
                job_id=uuid.UUID(int=4),
                incident_id=uuid.UUID(int=3),
                cluster_id=uuid.UUID(int=2),
                organization_id=uuid.UUID(int=1),
            )
        )


def test_sanitizer_redacts_nested_credentials_and_bounds_values():
    sanitized = sanitize_for_manifest(
        {"nested": {"authorization": "Bearer secret"}, "message": "x" * 3000}
    )
    assert sanitized["nested"]["authorization"] == "[REDACTED]"
    assert len(sanitized["message"]) == 2048
    assert sanitize_for_manifest({"values": {"b", "a"}}) == {"values": ["a", "b"]}


def test_model_migration_runtime_and_api_wire_manifest_contract():
    model_source = (ROOT / "src" / "backend" / "models.py").read_text()
    migration_source = (
        ROOT / "src" / "backend" / "alembic" / "versions" / "d3e4f5a6b7c8_add_run_manifests.py"
    ).read_text()
    runtime_source = (ROOT / "src" / "sre_agent" / "agent_runtime.py").read_text()
    route_source = (ROOT / "src" / "sre_agent" / "api" / "v1" / "jobs.py").read_text()
    ci_source = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    docker_source = (ROOT / "infra" / "local" / "Dockerfile").read_text()
    compose_source = (ROOT / "infra" / "local" / "docker-compose.yaml").read_text()

    assert "class RunManifest" in model_source
    assert 'down_revision: Union[str, None] = "c2d3e4f5a6b7"' in migration_source
    assert "run_manifests_reject_update" in migration_source
    persist_index = runtime_source.index("persist_run_manifest(")
    assert runtime_source.index("agent_graph.astream(", persist_index) > persist_index
    assert "get_job_manifest" in route_source
    assert "compare_job_manifests" in route_source
    assert "cluster.org_id != user.org_id" in route_source
    assert '"run_stage": "startup_failed"' in runtime_source
    assert "uv run alembic upgrade head" in ci_source
    assert "ARG SENTINEL_CODE_SHA=unknown" in docker_source
    assert "SENTINEL_CODE_SHA: ${SENTINEL_CODE_SHA:-unknown}" in compose_source


def _release_kwargs(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("SENTINEL_") and name.endswith("_IMAGE"):
            monkeypatch.delenv(name)
    return {
        "execution_context": _context(),
        "tools": [_Tool()],
        "incident_id": uuid.UUID(int=3),
        "job_id": uuid.UUID(int=4),
        "input_payload": {"alert": "test"},
        "root_trace_id": "trace-123",
        "code_sha": "0123456789abcdef",
        "prompts": _prompt_loader(tmp_path),
        "created_at": datetime(2026, 12, 18, tzinfo=timezone.utc),
    }


PINNED = "ghcr.io/jayanth922/sentinel-{}@sha256:" + "a" * 64


def test_a_release_records_the_images_it_pinned(tmp_path, monkeypatch):
    kwargs = _release_kwargs(tmp_path, monkeypatch)
    local = build_run_manifest(**kwargs)
    monkeypatch.setenv("SENTINEL_API_IMAGE", PINNED.format("api"))
    monkeypatch.setenv("SENTINEL_EDGE_K8S_REAL_IMAGE", PINNED.format("edge-k8s_real"))
    released = build_run_manifest(**kwargs)

    # Outside a release no image is claimed, and none is held against the run.
    assert local.data["provenance"]["images"] == {}
    assert released.data["provenance"]["images"] == {
        "SENTINEL_API_IMAGE": PINNED.format("api"),
        "SENTINEL_EDGE_K8S_REAL_IMAGE": PINNED.format("edge-k8s_real"),
    }
    assert not any("image" in reason for reason in released.non_comparable_reasons)
    assert released.sha256 != local.sha256


def test_an_image_named_by_tag_makes_the_run_non_comparable(tmp_path, monkeypatch):
    kwargs = _release_kwargs(tmp_path, monkeypatch)
    monkeypatch.setenv("SENTINEL_API_IMAGE", "ghcr.io/jayanth922/sentinel-api:latest")
    built = build_run_manifest(**kwargs)

    assert not built.comparable
    assert (
        "provenance image SENTINEL_API_IMAGE is not pinned by digest"
        in built.non_comparable_reasons
    )


def test_the_manifest_records_the_rates_each_route_is_priced_at(tmp_path, monkeypatch):
    built = build_run_manifest(**_release_kwargs(tmp_path, monkeypatch))
    models = built.data["models"]
    prices = models["prices"]

    assert set(prices) == {route["model_id"] for route in models["routes"]}
    for model, price in prices.items():
        assert price is not None, model
        assert price["table"], model
        base = price["tiers"][0]
        assert base["above_tokens"] is None
        assert base["input_cost_per_token"] > 0 and base["output_cost_per_token"] > 0
