#!/usr/bin/env python3
"""The executor reports whether it could write into one namespace.

The Settings preflight used to check only the read path (k8s_real, with the
cluster's relayed token), so an executor whose service account had lost
`patch` on deployments showed green until the first rollback failed. A
cluster-wide list cannot answer the question either: least-privilege RBAC
grants namespaced Roles, so that list is refused where every write would
succeed. The executor therefore asks the API server, per namespace, about
exactly the calls its write tools make.
"""

import asyncio
import json


class _AuthzApi:
    """Answers SelfSubjectAccessReviews from a set of denied (verb, resource)."""

    def __init__(self, denied=()):
        self.denied = set(denied)
        self.reviews = []

    def create_self_subject_access_review(self, body):
        attrs = body["spec"]["resourceAttributes"]
        self.reviews.append(attrs)
        return {"status": {"allowed": (attrs["verb"], attrs["resource"]) not in self.denied}}


def _health(server, namespace):
    return json.loads(asyncio.run(server.executor_health(namespace=namespace)))


def test_every_write_call_is_reviewed_in_the_named_namespace(server, monkeypatch):
    monkeypatch.setenv("EXECUTOR_ALLOWED_NAMESPACES", "shop,demo-app")
    api = _AuthzApi()
    monkeypatch.setattr(server, "_authz_api", lambda: api)
    out = _health(server, "shop")
    assert out["status"] == "healthy"
    assert out["namespace_allowed"] is True
    assert {r["namespace"] for r in api.reviews} == {"shop"}
    assert out["permissions"]["patch deployments"] is True
    assert out["permissions"]["delete pods"] is True
    patch = next(r for r in api.reviews if r["verb"] == "patch")
    assert (patch["group"], patch["resource"]) == ("apps", "deployments")


def test_a_denied_call_is_reported_not_hidden(server, monkeypatch):
    monkeypatch.setenv("EXECUTOR_ALLOWED_NAMESPACES", "shop")
    monkeypatch.setattr(server, "_authz_api", lambda: _AuthzApi(denied={("patch", "deployments")}))
    out = _health(server, "shop")
    assert out["status"] == "healthy"
    assert out["permissions"]["patch deployments"] is False
    assert out["permissions"]["get deployments"] is True


def test_a_namespace_off_the_allow_list_is_flagged(server, monkeypatch):
    monkeypatch.setenv("EXECUTOR_ALLOWED_NAMESPACES", "demo-app")
    monkeypatch.setattr(server, "_authz_api", lambda: _AuthzApi())
    out = _health(server, "shop")
    assert out["namespace_allowed"] is False
    assert out["allowed_namespaces"] == ["demo-app"]


def test_an_api_error_is_unhealthy_with_its_status(server, monkeypatch):
    class _Refusing:
        def create_self_subject_access_review(self, body):
            raise server.ApiException(status=401, reason="Unauthorized")

    monkeypatch.setattr(server, "_authz_api", lambda: _Refusing())
    out = _health(server, "shop")
    assert out["status"] == "unhealthy"
    assert out["detail"] == "401 Unauthorized"


def test_no_client_is_unhealthy(server, monkeypatch):
    monkeypatch.setattr(server, "_authz_api", lambda: None)
    assert _health(server, "shop")["status"] == "unhealthy"
