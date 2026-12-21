"""The burn-rate compiler: its policy math, and the rules it writes."""

import json
import re

import pytest
import yaml

from sre_agent import self_slis, slo_alerting
from sre_agent.slo_alerting import (
    SLO,
    WORKBOOK_TIERS,
    BurnTier,
    EventRatioSLI,
    SuccessPercentSLI,
    detection_seconds,
    duration_seconds,
    evaluate,
    prom_duration,
    reset_seconds,
    rule_groups,
    workable_tiers,
)

PAGE_1H, PAGE_6H, TICKET_3D = WORKBOOK_TIERS


def _slo(objective=0.999, period="30d", **kwargs):
    return SLO(
        name="checkout",
        objective=objective,
        sli=EventRatioSLI(valid="requests_total", bad='requests_total{code="5xx"}'),
        description="Checkout requests succeed.",
        period=period,
        **kwargs,
    )


def test_durations_round_trip_through_the_largest_exact_unit():
    assert duration_seconds("5m") == 300
    assert duration_seconds("3d") == 259200
    assert prom_duration(7200) == "2h"
    assert prom_duration(90) == "90s"
    for text in ("1h30m", "0m", "5", "1w", "-5m"):
        with pytest.raises(ValueError):
            duration_seconds(text)


@pytest.mark.parametrize(
    ("period", "factors"),
    [("30d", (14.4, 6.0, 1.0)), ("28d", (13.44, 5.6, 0.9333333333))],
)
def test_burn_factors_follow_from_budget_share_and_period(period, factors):
    for tier, factor in zip(WORKBOOK_TIERS, factors):
        assert tier.burn_factor(period) == pytest.approx(factor)


def test_thresholds_are_written_without_float_noise():
    slo = _slo(objective=0.98)
    rules = rule_groups([slo])[0]["rules"]
    alert = next(rule for rule in rules if rule.get("labels", {}).get("long_window") == "1h")
    # 14.4 * (1 - 0.98) is 0.28800000000000003 in binary.
    assert "> 0.288\n" in alert["expr"]


def test_tiers_validate_their_shape():
    with pytest.raises(ValueError, match="notify"):
        BurnTier("email", 0.02, "1h", "5m")
    with pytest.raises(ValueError, match="budget_share"):
        BurnTier("page", 1.5, "1h", "5m")
    with pytest.raises(ValueError, match="shorter"):
        BurnTier("page", 0.02, "5m", "5m")


def test_a_loose_objective_cannot_page_on_the_fast_tier():
    kept, dropped = workable_tiers(0.90, "30d")
    # 14.4x of a 10% budget is a 144% error ratio.
    assert kept == (PAGE_6H, TICKET_3D)
    assert dropped == ["1h tier: it needs an error ratio of 144%, which cannot happen"]


def test_a_short_period_has_no_room_for_the_ticket_window():
    kept, dropped = workable_tiers(0.999, "2d")
    assert TICKET_3D not in kept
    assert dropped == ["3d tier: its window outlasts the 2d period"]


def test_slo_rejects_what_could_never_alert_correctly():
    with pytest.raises(ValueError, match="kebab-case"):
        SLO("Checkout", 0.99, EventRatioSLI(valid="a", bad="b"), "x")
    with pytest.raises(ValueError, match="objective"):
        _slo(objective=1.0)
    with pytest.raises(ValueError, match="144%"):
        _slo(objective=0.90)
    with pytest.raises(ValueError, match="event-counting"):
        SLO("console", 0.99, SuccessPercentSLI("slo_success"), "x", min_events=5)
    with pytest.raises(ValueError, match="exactly one"):
        EventRatioSLI(valid="a", bad="b", good="c")
    with pytest.raises(ValueError, match="unique"):
        rule_groups([_slo(), _slo()])


@pytest.mark.parametrize("tier", WORKBOOK_TIERS, ids=lambda t: t.long_window)
@pytest.mark.parametrize("error_ratio", [0.02, 0.1, 0.5, 1.0])
def test_a_tier_fires_after_exactly_its_share_of_the_budget_is_spent(tier, error_ratio):
    """The policy's definition, checked against the detection model."""
    slo = _slo(objective=0.999)
    detected = detection_seconds(slo, tier, error_ratio)
    assert detected is not None
    assert detected <= duration_seconds(tier.long_window)
    # Steady traffic: budget spent = bad seconds / (budget x period seconds).
    spent = error_ratio * detected / (slo.error_budget * duration_seconds(slo.period))
    assert spent == pytest.approx(tier.budget_share)


def test_a_burn_at_or_below_the_threshold_never_fires():
    slo = _slo(objective=0.999)
    assert detection_seconds(slo, PAGE_1H, slo.threshold(PAGE_1H)) is None
    assert reset_seconds(slo, PAGE_1H, slo.threshold(PAGE_1H)) == 0.0


@pytest.mark.parametrize("tier", WORKBOOK_TIERS, ids=lambda t: t.long_window)
def test_a_page_clears_within_its_short_window_of_recovery(tier):
    slo = _slo(objective=0.999)
    for error_ratio in (0.02, 0.2, 1.0):
        reset = reset_seconds(slo, tier, error_ratio)
        assert 0 < reset < duration_seconds(tier.short_window)
    # A total outage resets almost a full short window later; the long
    # window alone would have kept paging for most of an hour.
    assert reset_seconds(slo, PAGE_1H, 1.0) == pytest.approx(300 * (1 - 0.0144))


def test_evaluate_needs_both_windows_over_the_threshold():
    ratios = {"5m": 0.5, "1h": 0.5, "30m": 0.5, "6h": 0.005, "3d": 0.002}
    verdicts = {v.tier.long_window: v for v in evaluate(0.999, "30d", ratios)}
    assert verdicts["1h"].threshold == pytest.approx(0.0144)
    assert verdicts["1h"].firing
    assert not verdicts["6h"].firing  # 0.5% < 0.6%: the long window disagrees
    assert verdicts["3d"].firing  # 0.2% and 0.5% both over 0.1%
    # A window with no measurement confirms nothing, as in the rules.
    del ratios["6h"]
    verdicts = {v.tier.long_window: v for v in evaluate(0.999, "30d", ratios)}
    assert not verdicts["6h"].firing and not verdicts["3d"].firing
    # Exactly at the threshold is not over it.
    at = {"5m": 0.0144, "1h": 0.0144}
    assert not evaluate(0.999, "30d", at)[0].firing


@pytest.mark.parametrize(
    ("objective", "ratio", "firing"),
    [
        (0.98, 0.06, ["3d"]),  # promtool case: a 3x burn tickets, never pages
        (0.999, 0.5, ["1h", "6h", "3d"]),  # webhook half failing
        (0.95, 0.5, ["6h", "3d"]),  # half the diagnoses slow; 1h needs 72%
    ],
)
def test_steady_burns_fire_the_tiers_the_promtool_cases_expect(objective, ratio, firing):
    windows = {w: ratio for w in ("5m", "30m", "1h", "6h", "3d")}
    verdicts = evaluate(objective, "30d", windows)
    assert [v.tier.long_window for v in verdicts if v.firing] == firing


def _alerts(groups):
    return [rule for group in groups for rule in group["rules"] if "alert" in rule]


def test_every_alert_reads_only_recordings_its_group_already_made():
    """Prometheus runs a group's rules in order: a recording made after the
    alert that reads it is a whole evaluation interval stale."""
    for group in rule_groups(self_slis.SENTINEL_SLOS):
        recorded = set()
        for rule in group["rules"]:
            if "record" in rule:
                recorded.add(rule["record"])
                continue
            read = set(re.findall(r"slo:[a-z_]+:[a-z_]+[0-9]+[smhd]", rule["expr"]))
            assert read and read <= recorded, (group["name"], read - recorded)


def test_each_window_is_recorded_once_per_slo():
    for group, slo in zip(rule_groups(self_slis.SENTINEL_SLOS), self_slis.SENTINEL_SLOS):
        records = [rule["record"] for rule in group["rules"] if "record" in rule]
        assert len(records) == len(set(records))
        assert {f"slo:error_ratio:rate{w}" for w in ("5m", "30m", "1h", "6h", "3d", "30d")} <= set(records)
        assert all(rule["labels"]["slo"] == slo.name for rule in group["rules"])


def test_the_low_traffic_guard_joins_every_alert():
    for alert in _alerts(rule_groups(self_slis.SENTINEL_SLOS)):
        window = alert["labels"]["long_window"]
        assert alert["expr"].endswith(
            f'slo:valid_events:increase{window}{{slo="{alert["labels"]["slo"]}"}} >= 10'
        )


def test_every_self_alert_carries_the_label_the_webhook_drops():
    document = yaml.safe_load(self_slis.rules_yaml())
    alerts = _alerts(document["groups"])
    assert len(alerts) == 3 * len(self_slis.SENTINEL_SLOS) + 2
    for alert in alerts:
        assert alert["labels"][self_slis.SELF_ALERT_LABEL] == "true"
        assert alert["labels"]["notify"] in ("page", "ticket")
        assert "$value" not in json.dumps(alert["annotations"])


def test_promtool_cases_expect_only_alerts_the_rules_define():
    rules = yaml.safe_load(self_slis.rules_yaml())
    defined = {alert["alert"] for alert in _alerts(rules["groups"])}
    tests = yaml.safe_load(self_slis.promtool_tests_yaml())
    assert tests["rule_files"] == ["sentinel-slo-rules.yaml"]
    checked = {
        check["alertname"] for case in tests["tests"] for check in case["alert_rule_test"]
    }
    assert checked == defined
    # Each SLO is shown to page or ticket in at least one case.
    expected = [
        alert["exp_labels"]
        for case in tests["tests"]
        for check in case["alert_rule_test"]
        for alert in check["exp_alerts"]
    ]
    assert {labels.get("slo") for labels in expected} >= {
        slo.name for slo in self_slis.SENTINEL_SLOS
    }


def test_dashboard_panels_fit_the_grid_and_use_the_datasource_variable():
    board = self_slis.grafana_dashboard()
    panels = board["panels"]
    ids = [p["id"] for p in panels]
    assert len(ids) == len(set(ids))
    recorded = {
        rule["record"]
        for group in rule_groups(self_slis.SENTINEL_SLOS)
        for rule in group["rules"]
        if "record" in rule
    }
    for p in panels:
        grid = p["gridPos"]
        assert grid["x"] + grid["w"] <= 24
        if p["type"] == "row":
            continue
        assert p["datasource"]["uid"] == "${datasource}"
        for target in p["targets"]:
            read = set(re.findall(r"slo:[a-z_]+:[a-z_]+[0-9]*[smhd]?", target["expr"]))
            assert read <= recorded, (p["title"], read - recorded)
    variables = [v["name"] for v in board["templating"]["list"]]
    assert "datasource" in variables


def test_checked_in_files_match_the_generator():
    assert slo_alerting.main(["--check"]) == 0


def test_check_fails_and_names_a_stale_file(tmp_path, monkeypatch, capsys):
    stale = tmp_path / "rules.yaml"
    stale.write_text("groups: []\n", encoding="utf-8")
    monkeypatch.setattr(slo_alerting, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(slo_alerting, "artifacts", lambda: {stale: "groups: [x]\n"})
    assert slo_alerting.main(["--check"]) == 1
    assert "stale: rules.yaml" in capsys.readouterr().err
    assert stale.read_text(encoding="utf-8") == "groups: []\n"
    assert slo_alerting.main([]) == 0
    assert stale.read_text(encoding="utf-8") == "groups: [x]\n"
