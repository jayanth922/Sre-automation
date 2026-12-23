"""Per-cluster operational policy: the approval window.

These are unit tests on purpose: resolution is a pure function of
(column, default), so it can be pinned without a database.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend import schemas
from sre_agent.approval_flow import approval_ttl


@pytest.fixture(autouse=True)
def _no_inherited_operator_defaults(monkeypatch):
    """The setting may not read a value this process happened to inherit.

    Without this the fallback tests below would pass or fail depending on the
    shell that launched pytest, which is exactly the coupling the change is
    meant to remove.
    """
    monkeypatch.delenv("APPROVAL_TTL_MINUTES", raising=False)
    yield


def _cluster(**overrides):
    row = {"approval_ttl_minutes": None}
    row.update(overrides)
    return SimpleNamespace(**row)


# ------------------------------------------------------------- approval TTL


def test_the_cluster_ttl_beats_the_operator_default(monkeypatch):
    monkeypatch.setenv("APPROVAL_TTL_MINUTES", "30")
    assert approval_ttl(_cluster(approval_ttl_minutes=5)) == timedelta(minutes=5)


def test_a_cluster_without_a_ttl_follows_the_operator(monkeypatch):
    monkeypatch.setenv("APPROVAL_TTL_MINUTES", "45")
    assert approval_ttl(_cluster()) == timedelta(minutes=45)


def test_no_cluster_at_all_is_the_old_env_path_unchanged():
    """approval_ttl() keeps working for callers that have no cluster in scope."""
    assert approval_ttl() == timedelta(minutes=30)
    assert approval_ttl(None) == timedelta(minutes=30)


def test_a_ttl_is_clamped_to_something_a_human_can_act_on():
    """Zero would expire every approval at the instant it was created."""
    assert approval_ttl(_cluster(approval_ttl_minutes=0)) == timedelta(minutes=1)
    assert approval_ttl(_cluster(approval_ttl_minutes=-10)) == timedelta(minutes=1)


def test_a_nonsense_ttl_falls_back_rather_than_raising(monkeypatch):
    """A bad env var must not take the approval path down with it."""
    monkeypatch.setenv("APPROVAL_TTL_MINUTES", "soon")
    assert approval_ttl(_cluster()) == timedelta(minutes=30)


def test_the_schema_rejects_a_ttl_outside_the_usable_range():
    with pytest.raises(ValidationError):
        schemas.ClusterUpdate(approval_ttl_minutes=0)
    with pytest.raises(ValidationError):
        schemas.ClusterUpdate(approval_ttl_minutes=100_000)
    assert schemas.ClusterUpdate(approval_ttl_minutes=15).approval_ttl_minutes == 15


def test_the_ttl_is_clearable_back_to_the_default():
    """Sending null is how an admin stops overriding.

    crud.update_cluster puts it in its clearable loop, so the API has to
    accept an explicit null rather than treating it as "field omitted".
    """
    update = schemas.ClusterUpdate(approval_ttl_minutes=None)
    dumped = update.model_dump(exclude_unset=True)
    assert dumped == {"approval_ttl_minutes": None}
