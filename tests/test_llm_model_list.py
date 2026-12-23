"""Settings lists models with the key the cluster's runs would really use."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import models, schemas
from sre_agent import anthropic_models
from sre_agent.api.v1 import clusters

OWN = "https://gateway.example.com"


def _list(monkeypatch, *, saved=None, url=None, server="", **body):
    asked = []

    async def fetch(key, base_url=None):
        asked.append((key, base_url))
        return [{"id": "claude-a", "display_name": "A"}, {"id": "claude-b", "display_name": "B"}]

    monkeypatch.setattr(anthropic_models, "fetch_anthropic_models", fetch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", server)
    out = asyncio.run(
        clusters.get_cluster_llm_models(
            cluster_id=None,
            body=schemas.LlmModelsRequest(**body),
            user=None,
            db=None,
            owned_cluster=SimpleNamespace(llm_api_key=saved, llm_base_url=url),
        )
    )
    return asked[0], [m["id"] for m in out["models"]]


def test_the_key_is_the_one_runs_use(monkeypatch):
    monkeypatch.delenv("ALLOWED_LLM_MODELS", raising=False)
    assert _list(monkeypatch, server="srv") == (("srv", None), ["claude-a", "claude-b"])
    assert _list(monkeypatch, server="srv", saved="own", url=OWN)[0] == ("own", OWN)
    assert _list(monkeypatch, server="srv", saved="own", api_key="new")[0] == ("new", None)
    typed = _list(monkeypatch, saved="own", api_key="new", base_url=OWN)
    assert typed[0] == ("new", OWN)
    # A saved key never follows an address that was only typed.
    assert _list(monkeypatch, saved="own", base_url=OWN)[0] == ("own", None)


@pytest.mark.parametrize("over", [{"server": "srv", "url": OWN}, {"server": ""}])
def test_the_servers_key_is_never_sent_to_a_saved_address(monkeypatch, over):
    with pytest.raises(HTTPException) as caught:
        _list(monkeypatch, **over)
    assert caught.value.status_code == 400


def test_models_the_deployment_forbids_are_not_offered(monkeypatch):
    monkeypatch.setenv("ALLOWED_LLM_MODELS", "claude-b")
    assert _list(monkeypatch, server="srv")[1] == ["claude-b"]


def test_the_page_can_say_whose_key_it_is(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "srv")
    assert models.Cluster(llm_api_key="own").llm_key_source == "cluster"
    assert models.Cluster().llm_key_source == "server"
    assert models.Cluster(llm_base_url=OWN).llm_key_source is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert models.Cluster().llm_key_source is None
