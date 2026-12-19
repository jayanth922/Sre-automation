"""A log result cut short must say so, and its counts must cover every line.

In the 2026-12-19 rehearsals five 1000-line queries came back as total_logs=250
with nothing to mark the loss, and a newest-first query stopped at 20 lines. The
agent then reported the oldest line it held as the first failure, and "no
payment_dependency_failure" from a sample that could not show that.
"""

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "services/edge_mcp_servers/mcp_servers/loki_real/server.py"
)
_spec = importlib.util.spec_from_file_location("loki_real_partial", MODULE_PATH)
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)

SELECTOR = '{service="checkout-service", namespace="meridian"}'
NEWEST_NS = 1797660299256240899


def _line(index, reason="payment_gateway_timeout"):
    """A line as Loki stores it: the container runtime's JSON around the app's."""
    app = {
        "timestamp": "2026-12-19T06:04:59",
        "level": "ERROR",
        "service": "checkout-service",
        "message": f"Payment failed order=ord-5d{index:06d} reason={reason}",
    }
    envelope = {"log": json.dumps(app) + "\n", "stream": "stderr"}
    return json.dumps(envelope | {"padding": "x" * 150})


def _loki(*streams, honor_window=False, calls=None):
    """Loki's own behaviour: newest first in each stream unless asked for
    `direction=forward`, the limit over all. The window is honoured only when a
    test passes one, since the tools default to the hour before the real now."""

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    def get(url, params=None, timeout=None):
        if calls is not None:
            calls.append(dict(params))
        in_window = (
            (lambda ts: int(params["start"]) <= ts <= int(params["end"]))
            if honor_window
            else (lambda ts: True)
        )
        newest = sorted(
            (
                (ts, pod, line)
                for pod, values in streams
                for ts, line in values
                if in_window(ts)
            ),
            reverse=params.get("direction", "backward") != "forward",
        )[: params["limit"]]
        result = [
            {
                "stream": {"service": "checkout-service", "filename": pod},
                "values": [[str(ts), line] for ts, owner, line in newest if owner == pod],
            }
            for pod, _ in streams
        ]
        result = [stream for stream in result if stream["values"]]
        return Response({"status": "success", "data": {"result": result}})

    return patch.object(server.requests, "get", get)


def _values(count, newest=NEWEST_NS, step=1_000_000):
    return [(newest - index * step, _line(index)) for index in range(count)]


def test_pattern_counts_cover_every_line_not_what_fits_the_response():
    with _loki(("pod-a", _values(900))):
        payload = json.loads(
            server.analyze_log_patterns(SELECTOR, pattern=r"reason=(\w+)")
        )

    assert payload["total_logs"] == 900
    assert payload["pattern_matches"] == 900
    assert payload["match_counts"] == [
        {"match": "payment_gateway_timeout", "count": 900}
    ]
    assert payload["distinct_matches"] == 1
    assert payload["limit_reached"] is False
    assert "partial_result" not in payload


def test_a_rare_match_outside_the_samples_is_still_counted():
    values = _values(300)
    values[200] = (values[200][0], _line(200, reason="payment_dependency_failure"))
    with _loki(("pod-a", values)):
        payload = json.loads(
            server.analyze_log_patterns(SELECTOR, pattern=r"reason=(\w+)")
        )

    assert "payment_dependency_failure" not in json.dumps(payload["sample_matches"])
    assert {"match": "payment_dependency_failure", "count": 1} in payload["match_counts"]


def test_lines_group_by_what_they_say_not_by_id_or_time():
    with _loki(("pod-a", _values(50))):
        payload = json.loads(server.analyze_log_patterns(SELECTOR))

    assert payload["top_patterns"] == [
        {"message": "Payment failed order=# reason=payment_gateway_timeout", "count": 50}
    ]


@pytest.mark.parametrize("tool", ["query_logs", "analyze_log_patterns"])
def test_a_result_at_its_limit_is_marked_partial(tool):
    with _loki(("pod-a", _values(50))):
        payload = json.loads(getattr(server, tool)(SELECTOR, limit=20))

    assert payload["limit_reached"] is True
    assert "NOT the first occurrence" in payload["partial_result"]
    assert "20 is the limit, NOT a total" in payload["partial_result"]
    # A reader that cuts a long answer cuts its end, so the notice comes first.
    keys = list(payload)
    assert keys.index("partial_result") < keys.index(
        "logs" if tool == "query_logs" else "top_patterns"
    )


def test_a_result_cut_to_fit_the_response_says_how_many_matched():
    with _loki(("pod-a", _values(900))):
        payload = json.loads(server.query_logs(SELECTOR, limit=1000))

    assert payload["count"] == 900
    assert payload["logs_returned"] < 900
    assert payload["limit_reached"] is False
    assert "900 lines matched in all" in payload["partial_result"]


def test_a_complete_result_claims_nothing_is_missing():
    with _loki(("pod-a", _values(5))):
        payload = json.loads(server.query_logs(SELECTOR, limit=20))

    assert payload["limit_reached"] is False
    assert "partial_result" not in payload


def test_a_rollouts_two_pods_are_cut_by_time_not_by_pod():
    """Loki orders lines within a stream only, and a rollout makes two."""
    old_pod = _values(450, newest=NEWEST_NS - 500_000)
    new_pod = _values(450, newest=NEWEST_NS)
    with _loki(("pod-old", old_pod), ("pod-new", new_pod)):
        payload = json.loads(server.query_logs(SELECTOR, limit=1000))

    stamps = [int(entry["timestamp"]) for entry in payload["logs"]]
    assert payload["logs_returned"] < 900
    assert stamps == sorted(stamps, reverse=True)
    assert {entry["labels"]["filename"] for entry in payload["logs"]} == {
        "pod-old",
        "pod-new",
    }


@pytest.mark.parametrize(
    "text,expected",
    [
        ('10.42.0.15:48622 - "POST /process HTTP/1.1" 200 OK', '# - "POST /process HTTP/1.1" 200 OK'),
        ("order=ord-5dipbqb8 failed with 503", "order=# failed with 503"),
    ],
)
def test_masking_an_id_keeps_the_status_code(text, expected):
    assert server._ID_RE.sub("#", text) == expected


def test_a_cut_group_key_is_visibly_cut():
    assert server._clip("a" * 500).endswith("…[cut]")


# --------------------------------------------------------------------------
# Onset: when the first matching line in the window was logged.
# Two rehearsal diagnoses (2026-12-19) named the oldest line of a 20-line,
# newest-first answer as when errors began, with the PARTIAL notice in hand.
# --------------------------------------------------------------------------

STEP_NS = 1_000_000_000  # one line a second


def _window(count):
    """A window opening ten minutes before the oldest of `count` lines, in
    whole seconds: a bare number is read as unix seconds."""
    oldest = NEWEST_NS - (count - 1) * STEP_NS
    return oldest // STEP_NS - 600, NEWEST_NS // STEP_NS + 1


@pytest.mark.parametrize("tool", ["query_logs", "analyze_log_patterns"])
def test_a_cut_result_names_the_true_first_match_not_its_oldest_line(tool):
    start_s, end_s = _window(50)
    start_ns, end_ns = start_s * STEP_NS, end_s * STEP_NS
    calls = []
    with _loki(("pod-a", _values(50, step=STEP_NS)), honor_window=True, calls=calls):
        payload = json.loads(
            getattr(server, tool)(
                SELECTOR, limit=20, start_time=str(start_s), end_time=str(end_s)
            )
        )

    oldest_shown = NEWEST_NS - 19 * STEP_NS
    true_first = NEWEST_NS - 49 * STEP_NS
    assert payload["limit_reached"] is True
    assert payload["first_match_in_window"] == server._iso_ns(true_first)
    assert payload["first_match_in_window"] != server._iso_ns(oldest_shown)
    assert payload["searched_from"] == server._iso_ns(start_ns)
    assert "No line matched from" in payload["first_match_note"]
    assert "first_match_in_window" in payload["partial_result"]
    # The onset is found by one oldest-first lookup over the same window.
    lookup = [c for c in calls if c.get("direction") == "forward"]
    assert lookup == [
        {
            "start": start_ns,
            "end": end_ns,
            "query": SELECTOR,
            "limit": 1,
            "direction": "forward",
        }
    ]
    # Ahead of the lines, like the PARTIAL notice: a reader cuts the end.
    keys = list(payload)
    assert keys.index("first_match_in_window") < keys.index(
        "logs" if tool == "query_logs" else "top_patterns"
    )


def test_a_complete_result_takes_its_onset_from_its_own_oldest_line():
    start_s, end_s = _window(5)
    calls = []
    with _loki(("pod-a", _values(5, step=STEP_NS)), honor_window=True, calls=calls):
        payload = json.loads(
            server.query_logs(
                SELECTOR, limit=20, start_time=str(start_s), end_time=str(end_s)
            )
        )

    assert payload["first_match_in_window"] == server._iso_ns(NEWEST_NS - 4 * STEP_NS)
    assert not [c for c in calls if c.get("direction") == "forward"]


def test_a_first_match_at_the_window_start_is_not_called_an_onset():
    """The window may have opened mid-incident: errors could predate it."""
    values = _values(50, step=STEP_NS)
    first_in_window = NEWEST_NS - 30 * STEP_NS
    with _loki(("pod-a", values), honor_window=True):
        payload = json.loads(
            server.query_logs(
                SELECTOR,
                limit=20,
                start_time=str(first_in_window // STEP_NS),
                end_time=str(NEWEST_NS // STEP_NS + 1),
            )
        )

    assert payload["first_match_in_window"] == server._iso_ns(first_in_window)
    assert "may have begun before it" in payload["first_match_note"]
    assert "Query a window that starts earlier" in payload["first_match_note"]


def test_a_failed_onset_lookup_says_unknown_rather_than_guess():
    start_s, end_s = _window(50)
    with _loki(("pod-a", _values(50, step=STEP_NS))), patch.object(
        server, "_one_line_time", return_value=None
    ):
        payload = json.loads(
            server.query_logs(
                SELECTOR, limit=20, start_time=str(start_s), end_time=str(end_s)
            )
        )

    assert payload["first_match_in_window"] is None
    assert payload["first_match_note"].startswith("UNKNOWN")


def test_iso_ns_keeps_milliseconds_without_float_drift():
    assert server._iso_ns(1797660299256240899) == "2026-12-19T06:04:59.256Z"
