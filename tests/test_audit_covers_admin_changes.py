"""The audit trail promises every change a person makes to a cluster. Settings
and SLOs used to change without a row."""

import uuid
from types import SimpleNamespace

import pytest

from backend import crud, schemas
from sre_agent.api.v1 import clusters, slos

CLUSTER_ID = uuid.uuid4()
ADMIN = SimpleNamespace(id=uuid.uuid4(), org_id=uuid.uuid4(), email="admin@example.com", role="admin")


@pytest.fixture
def events(monkeypatch):
    rows = []

    async def record(**kwargs):
        rows.append((kwargs["action_type"], kwargs["actor_id"], kwargs["details"]))

    async def allow(_user):
        return None

    monkeypatch.setattr(crud, "create_audit_event", record)
    monkeypatch.setattr(clusters, "require_admin", allow)
    return rows


async def _save(monkeypatch, cluster, **sent):
    async def update_cluster(_db, _cluster_id, _org_id, update):
        for field, value in update.model_dump(exclude_unset=True).items():
            if field == "metrics_config":
                value = clusters.json.dumps(value)
            setattr(cluster, field, value)
        return cluster

    monkeypatch.setattr(crud, "update_cluster", update_cluster)
    await clusters.update_cluster_endpoint(CLUSTER_ID, schemas.ClusterUpdate(**sent), ADMIN, None, cluster)


@pytest.mark.asyncio
async def test_a_settings_change_names_the_settings_and_never_their_values(events, monkeypatch):
    cluster = SimpleNamespace(name="shop", github_token="old", approval_ttl_minutes=None)
    await _save(monkeypatch, cluster, name="shop", github_token="ghp_secret", approval_ttl_minutes=45)
    assert events == [
        ("CLUSTER_SETTINGS_CHANGED", ADMIN.email, "Changed: minutes to approve a fix, GitHub token")
    ]


@pytest.mark.asyncio
async def test_saving_without_a_change_records_nothing(events, monkeypatch):
    cluster = SimpleNamespace(name="shop", namespace=None, metrics_config='{"a": "1", "b": "2"}')
    await _save(monkeypatch, cluster, name="shop", namespace="", metrics_config={"b": "2", "a": "1"})
    assert events == []


def test_every_setting_that_can_be_saved_is_named():
    assert set(schemas.ClusterUpdate.model_fields) == set(clusters._SETTING_NAMES) | {"live_fixes_enabled"}


@pytest.mark.asyncio
async def test_adding_editing_and_deleting_an_slo_are_recorded(events, monkeypatch):
    slo = SimpleNamespace(id=uuid.uuid4(), name="Checkout works")

    async def returns_slo(*_args):
        return slo

    async def deleted(*_args):
        return True

    monkeypatch.setattr(crud, "create_slo", returns_slo)
    monkeypatch.setattr(crud, "update_slo", returns_slo)
    monkeypatch.setattr(crud, "delete_slo", deleted)
    await slos.create_slo(CLUSTER_ID, None, ADMIN, None, None)
    await slos.update_slo_endpoint(CLUSTER_ID, slo.id, None, ADMIN, None, slo)
    await slos.delete_slo_endpoint(CLUSTER_ID, slo.id, ADMIN, None, slo)
    assert events == [
        ("SLO_CREATED", ADMIN.email, "Checkout works"),
        ("SLO_CHANGED", ADMIN.email, "Checkout works"),
        ("SLO_DELETED", ADMIN.email, "Checkout works"),
    ]
