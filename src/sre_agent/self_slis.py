"""Sentinel's own SLOs: what the agent promises the people whose alerts it takes.

Three promises, each an event ratio over counters the API process serves at
`/platform-metrics` (the job worker runs in that process):

* alert-intake (99.9%): Alertmanager's deliveries to the webhook are accepted.
  A 5xx is ours; a 4xx is the sender's (bad token, malformed body) and is not
  a valid event.
* investigation-success (98%): an investigation the queue took on ends in a
  delivered diagnosis with its audit trail. Valid events are terminal job
  outcomes, so a retried attempt counts once, at its end. DEGRADED (the audit
  write failed) is bad: an agent that may act on a cluster owes a record of
  what it did. FAILED is a non-retryable end, a spend refusal today, and is
  bad too: from the alert's side nobody looked, and caps set too low should
  show up as an SLO problem rather than a quiet one. CANCELLED is an
  operator's choice and is not a valid event.
* time-to-diagnosis (95%): a delivered diagnosis lands within 15 minutes of
  the alert being enqueued. Only completed investigations are timed; the ones
  that never finish already spend investigation-success's budget.

The targets are opening positions. Reset them from the first 30 days of data:
an objective tighter than what the system does pages on normal behaviour, and
a looser one never pages at all.

Each SLO needs 10 valid events in a tier's window before that tier fires.
These are low-volume SLIs (a quiet week is a handful of alerts), and paging on
one failure in two is noise, not signal. An investigation that dies already
tells the on-call in its Slack thread; the burn-rate page is for when they
die in bulk.

Model-call health and spend are dashboard panels, not SLOs: they are this
service's dependencies, and their failures reach users through the three
promises above.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from prometheus_client import Counter, Histogram

from sre_agent.slo_alerting import (
    SLO,
    EventRatioSLI,
    alert_annotations,
    alert_labels,
    dashboard,
    panel,
    render_yaml,
    rule_groups,
    slo_panels,
)

logger = logging.getLogger(__name__)

# Alerts carrying this label are Sentinel's own; its webhook refuses them.
SELF_ALERT_LABEL = "sentinel_self"
SCRAPE_JOB = "sentinel-api"
WEBHOOK_HANDLER = "/api/v1/alerts/webhook"
DIAGNOSIS_THRESHOLD_SECONDS = 900

INVESTIGATION_OUTCOMES = ("completed", "degraded", "failed", "dead_letter", "cancelled")
MODEL_TIERS = ("fast", "balanced", "strong")

INVESTIGATIONS = Counter(
    "sentinel_investigations_finished_total",
    "Investigation jobs that reached a terminal status, by that status.",
    ["outcome"],
)
TIME_TO_DIAGNOSIS = Histogram(
    "sentinel_time_to_diagnosis_seconds",
    "Seconds from an investigation's enqueue to its completed diagnosis.",
    buckets=(60, 120, 300, 600, DIAGNOSIS_THRESHOLD_SECONDS, 1800, 3600, 7200),
)
MODEL_CALLS = Counter(
    "sentinel_model_calls_total",
    "Model calls by routed tier and outcome.",
    ["tier", "outcome"],
)
MODEL_COST = Counter(
    "sentinel_model_cost_usd_total",
    "Billed model cost in USD, priced as model_accounting prices each call.",
    ["tier"],
)

# A counter series that first appears at 1 has no earlier sample for rate()
# to difference against, so its first event is invisible. Start every label
# value that an SLO reads at 0.
for _outcome in INVESTIGATION_OUTCOMES:
    INVESTIGATIONS.labels(outcome=_outcome)
for _tier in MODEL_TIERS:
    MODEL_COST.labels(tier=_tier)
    for _call_outcome in ("ok", "error"):
        MODEL_CALLS.labels(tier=_tier, outcome=_call_outcome)


def _as_utc(moment: datetime) -> datetime:
    """A naive timestamp from the database is UTC; never subtract it from an aware one."""
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def investigation_finished(
    status: Any,
    *,
    enqueued_at: Optional[datetime] = None,
    finished_at: Optional[datetime] = None,
) -> None:
    """Count one investigation's terminal status. Call after it is committed.

    Never raises: a metrics fault must not fail the job it is describing.
    """
    try:
        outcome = str(getattr(status, "value", status)).lower()
        if outcome not in INVESTIGATION_OUTCOMES:
            logger.warning("Not a terminal investigation status: %r", status)
            return
        INVESTIGATIONS.labels(outcome=outcome).inc()
        if outcome == "completed" and enqueued_at and finished_at:
            elapsed = _as_utc(finished_at) - _as_utc(enqueued_at)
            TIME_TO_DIAGNOSIS.observe(max(0.0, elapsed.total_seconds()))
    except Exception:  # pragma: no cover - defensive
        logger.exception("Could not record an investigation outcome")


def model_call_finished(
    tier: Optional[str], *, ok: bool, cost_usd: Optional[float]
) -> None:
    """Count one model call, and what it was billed. Never raises."""
    try:
        label = str(tier or "unknown")
        MODEL_CALLS.labels(tier=label, outcome="ok" if ok else "error").inc()
        if cost_usd is not None and cost_usd > 0:
            MODEL_COST.labels(tier=label).inc(cost_usd)
    except Exception:  # pragma: no cover - defensive
        logger.exception("Could not record a model call")


def _webhook(status: str) -> str:
    return (
        f'http_requests_total{{handler="{WEBHOOK_HANDLER}",method="POST",'
        f'status{status}}}'
    )


SENTINEL_SLOS = (
    SLO(
        name="alert-intake",
        objective=0.999,
        sli=EventRatioSLI(valid=_webhook('=~"2xx|5xx"'), bad=_webhook('="5xx"')),
        description="Alertmanager deliveries to Sentinel's webhook are accepted.",
        min_events=10,
    ),
    SLO(
        name="investigation-success",
        objective=0.98,
        sli=EventRatioSLI(
            valid=(
                "sentinel_investigations_finished_total"
                '{outcome=~"completed|degraded|failed|dead_letter"}'
            ),
            bad=(
                "sentinel_investigations_finished_total"
                '{outcome=~"degraded|failed|dead_letter"}'
            ),
        ),
        description="Investigations end in a delivered, audited diagnosis.",
        min_events=10,
    ),
    SLO(
        name="time-to-diagnosis",
        objective=0.95,
        sli=EventRatioSLI(
            valid="sentinel_time_to_diagnosis_seconds_count",
            # prometheus_client writes float bucket bounds, and Prometheus 3
            # normalises ingested `le` values to the same float form.
            good=(
                "sentinel_time_to_diagnosis_seconds_bucket"
                f'{{le="{float(DIAGNOSIS_THRESHOLD_SECONDS)}"}}'
            ),
        ),
        description=(
            f"Diagnoses land within {DIAGNOSIS_THRESHOLD_SECONDS // 60} minutes "
            "of the alert's enqueue."
        ),
        min_events=10,
    ),
)

_SELF = {SELF_ALERT_LABEL: "true"}

_RULES_HEADER = f"""\
# Generated by `uv run python -m sre_agent.slo_alerting` from
# src/sre_agent/self_slis.py. Do not edit: CI fails when the two disagree.
#
# Sentinel's own SLOs, alerted on error-budget burn rate (SRE Workbook ch. 5).
# Load into the Prometheus that scrapes the API's /platform-metrics as job
# "{SCRAPE_JOB}". Route these alerts to the operator's pager, never to
# Sentinel's own webhook: it drops anything labelled {SELF_ALERT_LABEL}="true",
# because an agent investigating its own outage spends the budget it is
# alerting on. See infra/observability/README.md.
"""


def scrape_rules() -> Dict[str, Any]:
    """The outage the SLIs cannot see: no Sentinel left to export them."""
    up = f'up{{job="{SCRAPE_JOB}"}}'
    return {
        "name": "sentinel:scrape",
        "rules": [
            {
                "alert": "SentinelAPIDown",
                "expr": f"sum({up}) == 0",
                "for": "5m",
                "labels": {"severity": "critical", "notify": "page", **_SELF},
                "annotations": {
                    "summary": "Every Sentinel API target is failing its scrape.",
                    "description": (
                        "No alert is being accepted or investigated. The SLO "
                        "ratios read no data while this lasts, so they cannot "
                        "fire in its place."
                    ),
                },
            },
            {
                "alert": "SentinelMetricsAbsent",
                "expr": f"absent({up})",
                "for": "15m",
                "labels": {"severity": "warning", "notify": "ticket", **_SELF},
                "annotations": {
                    "summary": f'Prometheus has no scrape target in job "{SCRAPE_JOB}".',
                    "description": (
                        "Either the scrape config is missing or service "
                        "discovery lost every pod. Until it is back, none of "
                        "Sentinel's SLO alerts can fire."
                    ),
                },
            },
        ],
    }


BURN_ALERT = "SentinelErrorBudgetBurn"


def rules_yaml() -> str:
    groups = rule_groups(SENTINEL_SLOS, alert_name=BURN_ALERT, extra_labels=_SELF)
    groups.append(scrape_rules())
    return render_yaml({"groups": groups}, header=_RULES_HEADER)


# ---------------------------------------------------------------------------
# promtool unit tests for those rules
# ---------------------------------------------------------------------------

_INVESTIGATIONS = "sentinel_investigations_finished_total"
# The fast-burn case starts after four days of clean traffic, so every window
# up to the 3-day ticket window begins full of good events.
_ONSET = 5761


def _burn(slo_name: str, long_window: str) -> Dict[str, Any]:
    slo = next(slo for slo in SENTINEL_SLOS if slo.name == slo_name)
    tier = next(tier for tier in slo.tiers if tier.long_window == long_window)
    return {
        "exp_labels": alert_labels(slo, tier, _SELF),
        "exp_annotations": alert_annotations(slo, tier),
    }


def _scrape(alert: str, **labels: str) -> Dict[str, Any]:
    rule = next(rule for rule in scrape_rules()["rules"] if rule["alert"] == alert)
    return {
        "exp_labels": {**rule["labels"], **labels},
        "exp_annotations": rule["annotations"],
    }


def _case(
    series: Dict[str, str], checks: List[tuple]
) -> Dict[str, Any]:
    return {
        "interval": "1m",
        "input_series": [
            {"series": name, "values": values} for name, values in series.items()
        ],
        "alert_rule_test": [
            {"eval_time": at, "alertname": alert, "exp_alerts": list(expected)}
            for at, alert, expected in checks
        ],
    }


def promtool_cases() -> List[Dict[str, Any]]:
    webhook = {
        status: (
            f'http_requests_total{{handler="{WEBHOOK_HANDLER}",method="POST",'
            f'status="{status}"}}'
        )
        for status in ("2xx", "4xx", "5xx")
    }
    t = _ONSET
    return [
        # Half of all investigations start dead-lettering at t, then stop at
        # t+60m. The 1h tier pages once its window agrees (between t+20m and
        # t+40m), the 6h tier joins by t+60m, the 3-day ticket never fires
        # (1.4% of three days), and each page clears within its short window
        # after recovery.
        _case(
            {
                f'{_INVESTIGATIONS}{{outcome="completed"}}': f"0+10x{t + 101}",
                f'{_INVESTIGATIONS}{{outcome="dead_letter"}}': (
                    f"0x{t} 10+10x59 600x40"
                ),
            },
            [
                (f"{t + 20}m", BURN_ALERT, []),
                (f"{t + 40}m", BURN_ALERT, [_burn("investigation-success", "1h")]),
                (
                    f"{t + 60}m",
                    BURN_ALERT,
                    [
                        _burn("investigation-success", "1h"),
                        _burn("investigation-success", "6h"),
                    ],
                ),
                (f"{t + 70}m", BURN_ALERT, [_burn("investigation-success", "6h")]),
                (f"{t + 92}m", BURN_ALERT, []),
            ],
        ),
        # 6% failing is a 3x burn of a 2% budget: a ticket, never a page.
        _case(
            {
                f'{_INVESTIGATIONS}{{outcome="completed"}}': "0+47x420",
                f'{_INVESTIGATIONS}{{outcome="dead_letter"}}': "0+3x420",
            },
            [("420m", BURN_ALERT, [_burn("investigation-success", "3d")])],
        ),
        # Two investigations, both dead, the second a minute before the check:
        # 100% failing on every long and short window, so only min_events
        # keeps all three tiers quiet.
        _case(
            {
                f'{_INVESTIGATIONS}{{outcome="completed"}}': "0x263",
                f'{_INVESTIGATIONS}{{outcome="dead_letter"}}': "0x240 1 2 2x20",
            },
            [("243m", BURN_ALERT, [])],
        ),
        # Half of deliveries 5xx. The 4xx flood is the senders' fault: were it
        # counted as valid, the error ratio would be under 1% and the 1h tier
        # (1.44%) would stay quiet.
        _case(
            {
                webhook["2xx"]: "0+10x120",
                webhook["4xx"]: "0+1000x120",
                webhook["5xx"]: "0+10x120",
            },
            [
                (
                    "120m",
                    BURN_ALERT,
                    [_burn("alert-intake", window) for window in ("1h", "6h", "3d")],
                )
            ],
        ),
        # Half of diagnoses slower than 15 minutes against a 5% budget: the
        # 1h tier needs more than 72% slow, the 6h tier (30%) and ticket fire.
        _case(
            {
                "sentinel_time_to_diagnosis_seconds_bucket"
                f'{{le="{float(DIAGNOSIS_THRESHOLD_SECONDS)}"}}': "0+5x120",
                "sentinel_time_to_diagnosis_seconds_count": "0+10x120",
            },
            [
                (
                    "120m",
                    BURN_ALERT,
                    [_burn("time-to-diagnosis", window) for window in ("6h", "3d")],
                )
            ],
        ),
        _case(
            {f'up{{job="{SCRAPE_JOB}",instance="api-0"}}': "0x20"},
            [
                ("3m", "SentinelAPIDown", []),
                ("10m", "SentinelAPIDown", [_scrape("SentinelAPIDown")]),
            ],
        ),
        _case(
            {'sentinel_model_calls_total{tier="fast",outcome="ok"}': "0+1x30"},
            [
                ("10m", "SentinelMetricsAbsent", []),
                (
                    "20m",
                    "SentinelMetricsAbsent",
                    [_scrape("SentinelMetricsAbsent", job=SCRAPE_JOB)],
                ),
            ],
        ),
    ]


def promtool_tests_yaml() -> str:
    header = (
        "# Generated with sentinel-slo-rules.yaml; see src/sre_agent/self_slis.py.\n"
        "# promtool test rules infra/observability/sentinel-slo-rules.test.yaml\n"
    )
    return render_yaml(
        {
            "rule_files": ["sentinel-slo-rules.yaml"],
            "evaluation_interval": "1m",
            "tests": promtool_cases(),
        },
        header=header,
    )


def grafana_dashboard() -> Dict[str, Any]:
    investigations = "sentinel_investigations_finished_total"
    bucket = "sentinel_time_to_diagnosis_seconds_bucket"
    calls = "sentinel_model_calls_total"
    slo_row: List[Dict[str, Any]] = []
    for slo in SENTINEL_SLOS:
        slo_row.extend(slo_panels(slo))
    return dashboard(
        title="Sentinel: service level",
        uid="sentinel-slos",
        rows=[
            ("Service level objectives", slo_row),
            (
                "Alerts and investigations",
                [
                    panel(
                        "timeseries",
                        "Webhook deliveries by status",
                        [
                            (
                                "sum by (status) (rate(http_requests_total"
                                f'{{handler="{WEBHOOK_HANDLER}",method="POST"}}[5m]))',
                                "{{status}}",
                            )
                        ],
                        unit="reqps",
                    ),
                    panel(
                        "timeseries",
                        "Investigations finished per hour, by outcome",
                        [
                            (
                                f"sum by (outcome) (increase({investigations}[1h]))",
                                "{{outcome}}",
                            )
                        ],
                    ),
                    panel(
                        "timeseries",
                        "Time to diagnosis",
                        [
                            (
                                f"histogram_quantile({q}, sum by (le) "
                                f"(rate({bucket}[6h])))",
                                f"p{int(q * 100)}",
                            )
                            for q in (0.5, 0.95)
                        ],
                        unit="s",
                        thresholds=(
                            (None, "green"),
                            (float(DIAGNOSIS_THRESHOLD_SECONDS), "red"),
                        ),
                    ),
                ],
            ),
            (
                "Model calls (dependencies, not SLOs)",
                [
                    panel(
                        "timeseries",
                        "Model-call error ratio by tier",
                        [
                            (
                                f'sum by (tier) (rate({calls}{{outcome="error"}}[1h]))'
                                f" / sum by (tier) (rate({calls}[1h]))",
                                "{{tier}}",
                            )
                        ],
                        unit="percentunit",
                    ),
                    panel(
                        "timeseries",
                        "Model calls per hour by tier",
                        [
                            (
                                f"sum by (tier) (increase({calls}[1h]))",
                                "{{tier}}",
                            )
                        ],
                    ),
                    panel(
                        "timeseries",
                        "Billed model spend per hour by tier",
                        [
                            (
                                "sum by (tier) "
                                "(increase(sentinel_model_cost_usd_total[1h]))",
                                "{{tier}}",
                            )
                        ],
                        unit="currencyUSD",
                        description=(
                            "The spend ledger in spend_guard is the record of "
                            "truth for caps; this is the same billed cost, "
                            "graphed."
                        ),
                    ),
                ],
            ),
        ],
    )
