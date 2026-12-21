"""Error-budget burn-rate alerting, compiled from SLO definitions to Prometheus rules.

The policy is the SRE Workbook's multiwindow, multi-burn-rate alert (chapter 5,
"Alerting on SLOs"). Each tier names the share of the period's error budget it
lets burn inside its long window before it fires:

    page     2% of the budget in 1h, confirmed over 5m
    page     5% of the budget in 6h, confirmed over 30m
    ticket  10% of the budget in 3d, confirmed over 6h

The burn-rate factor is derived from that share and the SLO's own period, never
copied from a table: 2% in 1h of a 30-day period is 0.02 * 720h / 1h = 14.4x,
and a 28-day period gets 13.44x.

Why two windows per tier. The long window alone keeps an alert firing for up to
its whole length after the errors stop. The short window (1/12 of the long)
resets the alert minutes after recovery, and a spike that only the short
window sees cannot fire it, because the long window has to agree.

Low traffic. A ratio over a handful of events is mostly noise: one failure in
two attempts is a 50% error ratio. An SLO can set `min_events`, and a tier then
fires only when its long window holds at least that many valid events. The
cost is stated rather than hidden: below that volume, a total outage is caught
by the 3-day ticket tier, not by a page.

`detection_seconds` and `reset_seconds` give the policy's behaviour for a step
change in the error ratio under steady traffic, so its properties are tested
as numbers, not asserted in prose. Prometheus's `rate()` extrapolates at window
edges, so live alerts land within a scrape interval or two of these figures.

`python -m sre_agent.slo_alerting` writes Sentinel's own rules and dashboard
(see `self_slis.py`); `--check` fails when the checked-in files are stale.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import yaml

_DURATION = re.compile(r"^([1-9][0-9]*)([smhd])$")
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
_SLO_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")

RECORD_ERROR_RATIO = "slo:error_ratio:rate{window}"
RECORD_VALID_EVENTS = "slo:valid_events:increase{window}"
RECORD_OBJECTIVE = "slo:objective:ratio"
RECORD_BUDGET_REMAINING = "slo:error_budget_remaining:ratio"

# Alertmanager routes on `severity`; Sentinel's webhook maps critical/warning
# onto incident severities. `notify` says what a human gets.
_SEVERITY = {"page": "critical", "ticket": "warning"}


def duration_seconds(text: str) -> int:
    """Seconds in a single-unit Prometheus duration such as `5m` or `3d`."""
    match = _DURATION.match(text)
    if match is None:
        raise ValueError(f"not a single-unit Prometheus duration: {text!r}")
    return int(match.group(1)) * _UNIT_SECONDS[match.group(2)]


def prom_duration(seconds: int) -> str:
    """The largest whole unit that expresses `seconds` exactly."""
    if seconds <= 0:
        raise ValueError(f"a duration must be positive, got {seconds}s")
    for unit, size in _UNIT_SECONDS.items():
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    raise AssertionError("unreachable: every positive int is whole seconds")


def _num(value: float) -> str:
    """A float as PromQL source, without binary noise (1 - 0.98 = 0.0200...02)."""
    return format(round(value, 12), ".12g")


@dataclass(frozen=True)
class BurnTier:
    """Fire when `budget_share` of the period's budget burns within `long_window`."""

    notify: str  # "page" or "ticket"
    budget_share: float
    long_window: str
    short_window: str

    def __post_init__(self) -> None:
        if self.notify not in _SEVERITY:
            raise ValueError(f"notify must be one of {sorted(_SEVERITY)}")
        if not 0 < self.budget_share <= 1:
            raise ValueError("budget_share is a fraction of the budget, in (0, 1]")
        if duration_seconds(self.short_window) >= duration_seconds(self.long_window):
            raise ValueError("the short window must be shorter than the long one")

    def burn_factor(self, period: str) -> float:
        return (
            self.budget_share
            * duration_seconds(period)
            / duration_seconds(self.long_window)
        )


WORKBOOK_TIERS: Tuple[BurnTier, ...] = (
    BurnTier("page", 0.02, "1h", "5m"),
    BurnTier("page", 0.05, "6h", "30m"),
    BurnTier("ticket", 0.10, "3d", "6h"),
)


@dataclass(frozen=True)
class EventRatioSLI:
    """Errors over valid events, from counters.

    Give the bad events or the good ones, not both: a latency SLI has a good
    counter (the histogram bucket at its threshold) and no bad one. The good
    or bad side falls back to zero when its series does not exist yet (a
    status-code series appears with its first request), so a clean period
    reads 0% errors rather than no data. No valid events reads no data, and
    no data never fires.
    """

    valid: str
    bad: Optional[str] = None
    good: Optional[str] = None

    def __post_init__(self) -> None:
        if (self.bad is None) == (self.good is None):
            raise ValueError("EventRatioSLI takes exactly one of `bad` and `good`")

    def error_ratio(self, window: str) -> str:
        valid = f"sum(rate({self.valid}[{window}]))"
        if self.bad is not None:
            return f"(sum(rate({self.bad}[{window}])) or vector(0))\n/\n{valid}"
        return f"1 - (\n  (sum(rate({self.good}[{window}])) or vector(0))\n  /\n  {valid}\n)"

    def valid_events(self, window: str) -> Optional[str]:
        return f"sum(increase({self.valid}[{window}]))"


@dataclass(frozen=True)
class SuccessPercentSLI:
    """A gauge that already reads as percent success (0-100), as console SLOs are.

    A window's error ratio is the gauge's time-average, which weights every
    instant alike rather than every request -- the most a gauge allows. It
    counts no events, so it cannot carry a low-traffic guard.
    """

    expr: str

    def error_ratio(self, window: str) -> str:
        # ~360 points per window, never finer than 30s.
        step = prom_duration(max(30, duration_seconds(window) // 360))
        return f"clamp(1 - avg_over_time(({self.expr})[{window}:{step}]) / 100, 0, 1)"

    def valid_events(self, window: str) -> Optional[str]:
        return None


SLI = Union[EventRatioSLI, SuccessPercentSLI]


def workable_tiers(
    objective: float, period: str, tiers: Sequence[BurnTier] = WORKBOOK_TIERS
) -> Tuple[Tuple[BurnTier, ...], List[str]]:
    """The tiers that can fire for this objective and period, and why the rest can't.

    A tier whose long window outlasts the period has nothing to measure, and
    one whose threshold is an error ratio of 100% or more never fires: a 90%
    objective has a 10% budget, and 14.4x of it is 144%.
    """
    kept: List[BurnTier] = []
    dropped: List[str] = []
    period_seconds = duration_seconds(period)
    for tier in tiers:
        threshold = tier.burn_factor(period) * (1 - objective)
        if duration_seconds(tier.long_window) > period_seconds:
            dropped.append(
                f"{tier.long_window} tier: its window outlasts the {period} period"
            )
        elif threshold >= 1:
            dropped.append(
                f"{tier.long_window} tier: it needs an error ratio of "
                f"{threshold:.0%}, which cannot happen"
            )
        else:
            kept.append(tier)
    return tuple(kept), dropped


@dataclass(frozen=True)
class SLO:
    name: str
    objective: float
    sli: SLI
    description: str
    period: str = "30d"
    min_events: int = 0
    labels: Mapping[str, str] = field(default_factory=dict)
    tiers: Tuple[BurnTier, ...] = WORKBOOK_TIERS

    def __post_init__(self) -> None:
        if not _SLO_NAME.match(self.name):
            raise ValueError(f"SLO name must be lowercase kebab-case: {self.name!r}")
        if not 0 < self.objective < 1:
            raise ValueError(f"{self.name}: objective is a fraction in (0, 1)")
        if self.min_events < 0:
            raise ValueError(f"{self.name}: min_events cannot be negative")
        if self.min_events and self.sli.valid_events("1h") is None:
            raise ValueError(f"{self.name}: min_events needs an event-counting SLI")
        # A tier that can never fire is a design error in a checked-in SLO;
        # user-defined SLOs go through `workable_tiers` first.
        _, unworkable = workable_tiers(self.objective, self.period, self.tiers)
        if unworkable:
            raise ValueError(f"{self.name}: " + "; ".join(unworkable))

    @property
    def error_budget(self) -> float:
        return 1 - self.objective

    def threshold(self, tier: BurnTier) -> float:
        """The error ratio at which `tier` burns its share of the budget."""
        return tier.burn_factor(self.period) * self.error_budget

    def windows(self) -> List[str]:
        spans = {self.period}
        for tier in self.tiers:
            spans.update((tier.long_window, tier.short_window))
        return sorted(spans, key=duration_seconds)


def _series(record: str, slo: SLO) -> str:
    return f'{record}{{slo="{slo.name}"}}'


def _ratio_record(window: str) -> str:
    return RECORD_ERROR_RATIO.format(window=window)


def alert_labels(
    slo: SLO, tier: BurnTier, extra_labels: Optional[Mapping[str, str]] = None
) -> Dict[str, str]:
    return {
        "slo": slo.name,
        "severity": _SEVERITY[tier.notify],
        "notify": tier.notify,
        "long_window": tier.long_window,
        "short_window": tier.short_window,
        **dict(slo.labels),
        **dict(extra_labels or {}),
    }


def alert_annotations(slo: SLO, tier: BurnTier) -> Dict[str, str]:
    """Fixed text, no `$value`: a tier fires only when its threshold holds,
    so the threshold is the fact, and promtool can check the text exactly."""
    factor = tier.burn_factor(slo.period)
    exhaust_days = duration_seconds(slo.period) / factor / 86400
    return {
        "summary": (
            f"{slo.name}: error budget burning at {_num(factor)}x or more "
            f"over {tier.long_window}"
        ),
        "description": (
            f"More than {_num(slo.threshold(tier) * 100)}% of valid events failed"
            f" over both the last {tier.long_window} and the last "
            f"{tier.short_window}: a burn of {_num(factor)}x or more against the "
            f"{_num(slo.error_budget * 100)}% budget of a "
            f"{_num(slo.objective * 100)}% objective, which empties the "
            f"{slo.period} budget within {exhaust_days:.1f} days. {slo.description}"
        ),
    }


def _alert_rule(
    slo: SLO, tier: BurnTier, alert_name: str, extra_labels: Mapping[str, str]
) -> Dict[str, Any]:
    threshold = _num(slo.threshold(tier))
    clauses = [
        f"{_series(_ratio_record(tier.long_window), slo)} > {threshold}",
        f"{_series(_ratio_record(tier.short_window), slo)} > {threshold}",
    ]
    if slo.min_events:
        clauses.append(
            f"{_series(RECORD_VALID_EVENTS.format(window=tier.long_window), slo)}"
            f" >= {slo.min_events}"
        )
    return {
        "alert": alert_name,
        "expr": "\nand\n".join(clauses),
        "labels": alert_labels(slo, tier, extra_labels),
        "annotations": alert_annotations(slo, tier),
    }


def rule_groups(
    slos: Sequence[SLO],
    *,
    alert_name: str = "ErrorBudgetBurn",
    extra_labels: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, Any]]:
    """One rule group per SLO: its recordings, then the alerts that read them.

    Rules in a group run in order, so each alert sees this evaluation's ratios.
    """
    names = [slo.name for slo in slos]
    if len(set(names)) != len(names):
        raise ValueError(f"SLO names must be unique: {names}")
    extra = dict(extra_labels or {})
    groups: List[Dict[str, Any]] = []
    for slo in slos:
        labels = {"slo": slo.name}
        rules: List[Dict[str, Any]] = [
            {
                "record": _ratio_record(window),
                "expr": slo.sli.error_ratio(window),
                "labels": dict(labels),
            }
            for window in slo.windows()
        ]
        if slo.min_events:
            for window in sorted(
                {tier.long_window for tier in slo.tiers}, key=duration_seconds
            ):
                rules.append(
                    {
                        "record": RECORD_VALID_EVENTS.format(window=window),
                        "expr": slo.sli.valid_events(window),
                        "labels": dict(labels),
                    }
                )
        rules.append(
            {
                "record": RECORD_OBJECTIVE,
                "expr": f"vector({_num(slo.objective)})",
                "labels": dict(labels),
            }
        )
        rules.append(
            {
                "record": RECORD_BUDGET_REMAINING,
                "expr": (
                    f"1 - {_series(_ratio_record(slo.period), slo)}"
                    f" / {_num(slo.error_budget)}"
                ),
                "labels": dict(labels),
            }
        )
        rules.extend(_alert_rule(slo, tier, alert_name, extra) for tier in slo.tiers)
        groups.append({"name": f"slo:{slo.name}", "rules": rules})
    return groups


class _RulesDumper(yaml.SafeDumper):
    pass


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_RulesDumper.add_representer(str, _represent_str)


def render_yaml(document: Mapping[str, Any], *, header: str = "") -> str:
    body: str = yaml.dump(
        dict(document),
        Dumper=_RulesDumper,
        sort_keys=False,
        default_flow_style=False,
        width=100,
    )
    return header + body


def burn_rate(error_ratio: float, objective: float) -> float:
    return error_ratio / (1 - objective)


@dataclass(frozen=True)
class TierVerdict:
    tier: BurnTier
    threshold: float
    long_ratio: Optional[float]
    short_ratio: Optional[float]

    @property
    def firing(self) -> bool:
        return (
            self.long_ratio is not None
            and self.short_ratio is not None
            and self.long_ratio > self.threshold
            and self.short_ratio > self.threshold
        )


def evaluate(
    objective: float,
    period: str,
    error_ratio_by_window: Mapping[str, Optional[float]],
    tiers: Sequence[BurnTier] = WORKBOOK_TIERS,
) -> List[TierVerdict]:
    """The same decision the generated rules make, for ratios already measured.

    A window with no measurement cannot confirm anything, so its tier stays
    quiet -- the rules behave the same way on missing data.
    """
    return [
        TierVerdict(
            tier=tier,
            threshold=tier.burn_factor(period) * (1 - objective),
            long_ratio=error_ratio_by_window.get(tier.long_window),
            short_ratio=error_ratio_by_window.get(tier.short_window),
        )
        for tier in tiers
    ]


def detection_seconds(slo: SLO, tier: BurnTier, error_ratio: float) -> Optional[float]:
    """Seconds until `tier` fires after the error ratio steps from 0 to `error_ratio`.

    Under steady traffic a window's ratio climbs linearly to the new level
    over its length; the tier fires once both windows pass the threshold,
    which the long window always does last. None: this tier never fires.
    """
    threshold = slo.threshold(tier)
    if error_ratio <= threshold:
        return None
    return duration_seconds(tier.long_window) * threshold / error_ratio


def reset_seconds(slo: SLO, tier: BurnTier, error_ratio: float) -> float:
    """Seconds a firing tier keeps firing after the errors stop.

    Assumes the ratio held long enough to fill the long window. The short
    window drains first, so it alone decides the reset.
    """
    threshold = slo.threshold(tier)
    if error_ratio <= threshold:
        return 0.0
    return duration_seconds(tier.short_window) * (1 - threshold / error_ratio)


# ---------------------------------------------------------------------------
# Grafana dashboard
# ---------------------------------------------------------------------------

_DATASOURCE = {"type": "prometheus", "uid": "${datasource}"}


def panel(
    kind: str,
    title: str,
    targets: Sequence[Tuple[str, str]],
    *,
    unit: str = "none",
    width: int = 8,
    height: int = 8,
    description: str = "",
    thresholds: Sequence[Tuple[Optional[float], str]] = ((None, "green"),),
    decimals: Optional[int] = None,
) -> Dict[str, Any]:
    """A Grafana panel; `targets` are (PromQL, legend) pairs. Placed by `dashboard`."""
    defaults: Dict[str, Any] = {
        "unit": unit,
        "thresholds": {
            "mode": "absolute",
            "steps": [{"value": value, "color": color} for value, color in thresholds],
        },
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    built: Dict[str, Any] = {
        "type": kind,
        "title": title,
        "description": description,
        "datasource": dict(_DATASOURCE),
        "gridPos": {"h": height, "w": width},
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "targets": [
            {"refId": chr(ord("A") + index), "expr": expr, "legendFormat": legend}
            for index, (expr, legend) in enumerate(targets)
        ],
    }
    if kind == "timeseries":
        defaults["custom"] = {"thresholdsStyle": {"mode": "line"}}
    return built


def slo_panels(slo: SLO) -> List[Dict[str, Any]]:
    """Attainment, budget left, and burn rate per long window against its line."""
    attainment = f"1 - {_series(_ratio_record(slo.period), slo)}"
    burn_lines: List[Tuple[Optional[float], str]] = [(None, "green")]
    for tier in sorted(slo.tiers, key=lambda tier: tier.burn_factor(slo.period)):
        burn_lines.append(
            (
                round(tier.burn_factor(slo.period), 6),
                "red" if tier.notify == "page" else "orange",
            )
        )
    return [
        panel(
            "stat",
            f"{slo.name}: attainment ({slo.period})",
            [(attainment, "")],
            unit="percentunit",
            width=6,
            decimals=3,
            description=f"Objective {_num(slo.objective * 100)}%. {slo.description}",
            thresholds=((None, "red"), (slo.objective, "green")),
        ),
        panel(
            "stat",
            f"{slo.name}: error budget left",
            [(_series(RECORD_BUDGET_REMAINING, slo), "")],
            unit="percentunit",
            width=6,
            decimals=1,
            thresholds=((None, "red"), (0.25, "orange"), (0.5, "green")),
        ),
        panel(
            "timeseries",
            f"{slo.name}: burn rate",
            [
                (
                    f"{_series(_ratio_record(tier.long_window), slo)}"
                    f" / {_num(slo.error_budget)}",
                    f"{tier.long_window} ({tier.notify} at "
                    f"{_num(tier.burn_factor(slo.period))}x)",
                )
                for tier in slo.tiers
            ],
            width=12,
            decimals=2,
            description="1x spends the budget exactly over the period.",
            thresholds=tuple(burn_lines),
        ),
    ]


def dashboard(
    *,
    title: str,
    uid: str,
    rows: Sequence[Tuple[str, Sequence[Dict[str, Any]]]],
) -> Dict[str, Any]:
    """Lay `rows` of panels out left to right on Grafana's 24-column grid."""
    panels: List[Dict[str, Any]] = []
    y = 0
    next_id = 1
    for row_title, row_panels in rows:
        panels.append(
            {
                "id": next_id,
                "type": "row",
                "title": row_title,
                "collapsed": False,
                "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
                "panels": [],
            }
        )
        next_id += 1
        y += 1
        x = 0
        row_height = 0
        for item in row_panels:
            placed = json.loads(json.dumps(item))
            width = placed["gridPos"]["w"]
            if x + width > 24:
                y += row_height
                x = 0
                row_height = 0
            placed["id"] = next_id
            placed["gridPos"].update({"x": x, "y": y})
            next_id += 1
            x += width
            row_height = max(row_height, placed["gridPos"]["h"])
            panels.append(placed)
        y += row_height
    return {
        "title": title,
        "uid": uid,
        "schemaVersion": 39,
        "version": 1,
        "editable": True,
        "graphTooltip": 1,
        "refresh": "1m",
        "time": {"from": "now-7d", "to": "now"},
        "tags": ["slo", "sentinel"],
        "templating": {
            "list": [
                {
                    "name": "datasource",
                    "label": "Prometheus",
                    "type": "datasource",
                    "query": "prometheus",
                }
            ]
        },
        "annotations": {"list": []},
        "panels": panels,
    }


# ---------------------------------------------------------------------------
# Checked-in artifacts
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[2]
OBSERVABILITY_DIR = _REPO_ROOT / "infra" / "observability"


def artifacts() -> Dict[Path, str]:
    """Every generated file, by path, with its exact contents."""
    try:
        from . import self_slis
    except ImportError:  # loaded as a top-level module
        from sre_agent import self_slis  # type: ignore[no-redef]

    return {
        OBSERVABILITY_DIR / "sentinel-slo-rules.yaml": self_slis.rules_yaml(),
        OBSERVABILITY_DIR / "sentinel-slo-rules.test.yaml": (
            self_slis.promtool_tests_yaml()
        ),
        OBSERVABILITY_DIR / "sentinel-dashboard.json": (
            json.dumps(self_slis.grafana_dashboard(), indent=2, sort_keys=False) + "\n"
        ),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sre_agent.slo_alerting",
        description="Write Sentinel's SLO rules and dashboard from self_slis.py.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if a checked-in file differs from what would be written",
    )
    args = parser.parse_args(argv)
    stale = []
    for path, contents in artifacts().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == contents:
            continue
        if args.check:
            stale.append(path)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
        print(f"wrote {path.relative_to(_REPO_ROOT)}")
    for path in stale:
        print(
            f"stale: {path.relative_to(_REPO_ROOT)} -- run "
            "`uv run python -m sre_agent.slo_alerting` and commit the result",
            file=sys.stderr,
        )
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
