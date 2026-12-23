#!/usr/bin/env python3
"""The query check, and what the bot answers outside an incident thread."""

import asyncio
from types import SimpleNamespace

import pytest

from sre_agent import model_router
from sre_agent import nl_query as nl

NAMES = frozenset({"web_hits_total", "web_seconds_bucket"})


# ── the query check ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("query", [
    'sum(rate(web_hits_total{app="search"}[5m]))',
    'histogram_quantile(0.90, sum by (le) (rate(web_seconds_bucket{app="search"}[5m])))',
    'histogram_quantile(0.95, sum without (instance, job) (rate(web_seconds_bucket[5m])))',
    'sum(rate(web_hits_total[5m])) / clamp_min(sum(rate(web_hits_total[5m])), 1)',
    '(sum(rate(web_hits_total{code="500"}[5m])) or vector(0)) / sum(rate(web_hits_total[5m]))',
])
def test_a_query_over_the_saved_names_passes(query):
    """Label keys, grouping labels and `or vector(0)` are not metric names."""
    ok, reason = nl.validate_promql(query, NAMES)
    assert ok, reason


@pytest.mark.parametrize("query, why", [
    ("rate(secret_admin_metric[5m])", "secret_admin_metric"),
    ("sum by (le) (rate(secret_admin_metric[5m]))", "secret_admin_metric"),
    ("sum(rate(web_hits_total[5m])) or sum(rate(secret_admin_metric[5m]))", "secret_admin_metric"),
    ("rate(web_hits_total[48h])", "window"),
    ("rate(web_hits_total[5m]); DROP TABLE", ""),
    ("sum(rate(web_hits_total[5m])", ""),
])
def test_anything_else_is_refused(query, why):
    ok, reason = nl.validate_promql(query, NAMES)
    assert not ok and why in reason


# ── what kind of message it is ───────────────────────────────────────────────
@pytest.mark.parametrize("text, mode", [
    ("hi", "greeting"), ("", "greeting"),
    ("what is the search error rate", "query"), ("which service is slowest", "query"),
    ("focus on the logs", "chat"), ("please roll it back", "chat"),
    ("how do I write a good postmortem", "chat"),
])
def test_classify_chat_message(text, mode):
    assert nl.classify_chat_message(text) == mode


def test_a_steer_no_longer_hands_back_a_removed_address():
    """The steer branch used to return a POST descriptor nothing dispatched.

    `POST /incidents/{id}/message` is gone. `slack_bot.format_reply` keys off
    `mode` alone, so dropping the descriptor changes nothing an operator sees
    -- it only stops the dispatcher publishing a 404 address.
    """
    out = asyncio.run(nl.handle_chat_message("focus on the logs", incident_id="inc-1"))
    assert out["mode"] == "steer"
    assert "post" not in out
    assert not hasattr(nl, "build_incident_message_payload")


def test_handle_chat_message_greeting():
    out = asyncio.run(nl.handle_chat_message("hi"))
    assert out["mode"] == "greeting"


# ── ad hoc chat (no tracked incident): genuine LLM conversation ─────────────
class _CapturingChatLLM:
    """Records the messages it was invoked with, for asserting history shape."""

    def __init__(self, content: str):
        self._content = content
        self.seen_messages = None

    async def ainvoke(self, messages):
        self.seen_messages = messages

        class _Resp:
            def __init__(self, content):
                self.content = content

        return _Resp(self._content)


def test_generate_chat_reply_llm_returns_none_without_llm():
    assert asyncio.run(nl.generate_chat_reply_llm("hello there")) is None


def test_generate_chat_reply_llm_returns_none_on_failure():
    class _BrokenLLM:
        async def ainvoke(self, messages):
            raise RuntimeError("provider down")

    assert asyncio.run(nl.generate_chat_reply_llm("anything", llm=_BrokenLLM())) is None


def test_generate_chat_reply_llm_returns_reply_and_replays_history():
    llm = _CapturingChatLLM("Sure — here's what I know.")
    history = ["user: what does sentinel do", "assistant: I watch your services."]
    reply = asyncio.run(nl.generate_chat_reply_llm("tell me more", history=history, llm=llm))
    assert reply == "Sure — here's what I know."
    # system + 2 replayed history turns + the new user message
    assert len(llm.seen_messages) == 4
    assert llm.seen_messages[-1].content == "tell me more"


def test_handle_chat_message_no_incident_falls_back_gracefully_without_llm():
    # No incident_id and no LLM configured/injectable: must not crash and must
    # not claim to be steering a nonexistent investigation.
    out = asyncio.run(nl.handle_chat_message("tell me a joke"))
    assert out["mode"] == "chat"
    assert out["llm_used"] is False
    assert "Mention me inside an incident" in out["reply"]


def test_handle_chat_message_no_incident_uses_injected_llm():
    llm = _CapturingChatLLM("Sure, ask away!")
    out = asyncio.run(nl.handle_chat_message("tell me a joke", llm=llm))
    assert out == {"mode": "chat", "reply": "Sure, ask away!", "llm_used": True}


def test_handle_chat_message_with_incident_id_still_steers_not_chats():
    # Regression guard: an incident_id present must keep using the 'steer'
    # path even though the underlying text would otherwise hit the same
    # default classify_chat_message fallback as the no-incident chat case.
    out = asyncio.run(
        nl.handle_chat_message("tell me a joke", incident_id="inc-1", llm=_CapturingChatLLM("x"))
    )
    assert out["mode"] == "steer"
    assert "post" not in out


# ── metric questions go to the organization's own cluster ────────────────────
def _clusters(*names):
    return [SimpleNamespace(name=n, id=n, llm_router_enabled=False) for n in names]


def test_the_only_cluster_is_used_without_being_named():
    cluster, asked = nl.pick_cluster("what is the error rate", _clusters("North"))
    assert cluster.name == "North" and asked == "what is the error rate"


def test_a_named_cluster_is_picked_and_its_name_left_out_of_the_question():
    clusters = _clusters("prod", "prod east")
    cluster, asked = nl.pick_cluster("what is the error rate on Prod East for search", clusters)
    assert cluster.name == "prod east" and asked == "what is the error rate for search"


@pytest.mark.parametrize("names, said", [((), ["No cluster is connected"]), (("north", "south"), ["north", "south"])])
def test_it_never_guesses_a_cluster(names, said):
    out = asyncio.run(nl.answer_metric_question("what is the error rate", _clusters(*names)))
    assert all(word in out["error"] for word in said)


def test_a_metric_question_reads_that_cluster_as_the_console_does(monkeypatch):
    from sre_agent.api.v1 import services

    asked = []

    async def clusters_of(organization):
        assert organization == "org"
        return _clusters("north", "south")

    async def ask_metrics(cluster, question):
        asked.append((cluster.name, question))
        return {"executed": True, "data": []}

    monkeypatch.setattr(nl, "_organization_clusters", clusters_of)
    monkeypatch.setattr(services, "ask_metrics", ask_metrics)

    out = asyncio.run(nl.handle_chat_message("what is the error rate on south", organization="org"))

    assert asked == [("south", "what is the error rate")]
    assert out == {"mode": "query", "cluster": "south", "executed": True, "data": []}


# ── the chat model is the cluster's own ──────────────────────────────────────
def test_chat_uses_the_routed_model_on_the_clusters_own_key(monkeypatch):
    from sre_agent import cluster_context

    picked, bound = [], []

    class _Bound:
        def __init__(self, cluster):
            self.cluster = cluster

        def __enter__(self):
            bound.append(self.cluster.name)

        def __exit__(self, *_):
            return False

    async def clusters_of(_organization):
        return _clusters("north")

    def route_llm(task_type, **kwargs):
        picked.append((task_type, kwargs))
        return _CapturingChatLLM("routed reply")

    monkeypatch.setattr(nl, "_organization_clusters", clusters_of)
    monkeypatch.setattr(cluster_context, "cluster_llm", _Bound)
    monkeypatch.setattr(model_router, "route_llm", route_llm)

    out = asyncio.run(nl.handle_chat_message("tell me a joke", organization="org"))

    assert out == {"mode": "chat", "reply": "routed reply", "llm_used": True}
    assert bound == ["north"]
    assert picked == [(model_router.TaskType.NARRATION, {"use_fallback": True, "router_enabled": False})]


def test_no_cluster_means_no_model_not_the_servers_own(monkeypatch):
    monkeypatch.setattr(model_router, "route_llm", lambda *a, **k: pytest.fail("used a server-wide model"))
    out = asyncio.run(nl.handle_chat_message("tell me a joke"))
    assert out["llm_used"] is False
