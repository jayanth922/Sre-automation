"""An alert's service is read with the label the cluster itself uses."""

import json

import pytest

from sre_agent.alert_lifecycle_reconciler import (
    AlertIdentity,
    AlertRuleSnapshot,
    observe_alert_source,
)
from sre_agent.api.v1.alerts import _incident_title, _parse_alertmanager_payload
from sre_agent.metrics_profile import alert_service, service_label


def _parse(labels, label):
    return _parse_alertmanager_payload(
        {"alerts": [{"labels": {"alertname": "TooSlow", **labels}}]}, label
    )[0]


def test_the_clusters_own_label_names_the_service_everywhere():
    alert = _parse({"component": "ledger", "service": "ledger-metrics"}, "component")
    assert _incident_title(alert) == "[ledger] TooSlow"
    # Severity, the plan and the report all read it from here.
    assert alert["labels"]["service"] == "ledger"
    assert alert["labels"]["component"] == "ledger"


@pytest.mark.parametrize(
    "labels,expected",
    [({"service": "a"}, "a"), ({"app": "b"}, "b"), ({"pod": "c"}, None), (None, None)],
)
def test_common_labels_are_used_when_the_clusters_own_is_absent(labels, expected):
    assert alert_service(labels, "component") == expected


def test_an_alert_that_names_no_service_says_so():
    alert = _parse({"pod": "x"}, None)
    assert alert["service"] == "unknown"
    assert "service" not in alert["labels"]


@pytest.mark.parametrize("raw", [None, "", "not json", "[]", "{}", '{"service_label": 3}'])
def test_an_unset_label_is_none(raw):
    assert service_label(raw) is None


def test_another_services_alert_does_not_keep_this_one_open():
    identity = AlertIdentity("TooSlow", "ledger", {"component": "ledger"})
    label = service_label(json.dumps({"service_label": "component"}))

    def seen(component):
        rule = {
            "name": "TooSlow",
            "health": "ok",
            "alerts": [{"labels": {"component": component}}],
        }
        return observe_alert_source(AlertRuleSnapshot(True, (rule,)), identity, label).state

    assert seen("ledger") == "firing"
    assert seen("search") == "absent"
