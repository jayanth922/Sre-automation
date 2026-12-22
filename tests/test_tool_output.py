"""A tool result loses its noise before a model reads it, and nothing else."""

import json

import pytest

from sre_agent import context_compaction as cc
from sre_agent.tool_output import strip_tool_output

BASE = 1_766_289_600  # 2025-12-21T04:00:00Z


def _line(second, message, level="ERROR", pod="shop-1", own=None, **extra):
    inner = json.dumps({"level": level, "message": message, "service": "shop", **extra})
    if message.startswith("INFO:"):
        inner = message
    return {
        "timestamp": str((BASE + second) * 10**9),
        "labels": {
            "filename": f"/var/log/pods/ns_{pod}_0f3c-aa/shop/0.log",
            "namespace": "ns",
            "service": "shop",
        },
        "message": json.dumps(
            {
                "log": inner + "\n",
                "stream": "stderr",
                "time": own or f"2025-12-21T04:00:{second:02d}.123456789Z",
            }
        ),
    }


def _logs(lines, **envelope):
    return json.dumps({"query": "{}", **envelope, "logs": lines, "count": len(lines)})


def _strip(text):
    return json.loads(strip_tool_output(text))


def test_repeats_become_one_row_with_every_line_counted():
    lines = [_line(s, f"Payment failed order=ord-a{s:02d}x9 status=503") for s in range(20)]
    text = _logs(lines, partial_result="PARTIAL: newest 20", limit_reached=True)
    out = _strip(text)

    (row,) = out["logs"]
    assert row["count"] == 20
    assert row["message"] == "Payment failed order=ord-a00x9 status=503"
    assert (row["first"], row["last"]) == (
        "2025-12-21T04:00:00.000Z",
        "2025-12-21T04:00:19.000Z",
    )
    assert row["ids"]["distinct"] == 20
    assert out["logs_labels_shared_by_all"]["filename"] == "shop-1/shop/0.log"
    # What the tool says about its own coverage is not noise.
    assert out["partial_result"] == "PARTIAL: newest 20"
    assert out["limit_reached"] is True and out["count"] == 20
    assert len(strip_tool_output(text)) < len(text) / 5


def test_an_id_that_drew_no_digit_folds_with_its_siblings():
    ids = ["ord-yrqcpb72", "ord-gvebazzu", "ord-an7ulgcl"] * 3
    out = _strip(_logs([_line(i, f"failed order={x}") for i, x in enumerate(ids)]))
    assert [row["count"] for row in out["logs"]] == [9]


def test_measurements_are_never_folded_away():
    texts = ["heap 316MiB of 512", "heap 498MiB of 512", "took 1024ms", "took 9876ms"] * 2
    out = _strip(_logs([_line(i, t) for i, t in enumerate(texts)]))
    assert sorted(row["message"] for row in out["logs"]) == sorted(set(texts))


def test_severity_pod_and_extra_fields_keep_rows_apart():
    out = _strip(
        _logs(
            [
                _line(1, "boom", level="ERROR", trace="t1"),
                _line(2, "boom", level="WARNING"),
                _line(3, "boom", level="WARNING", pod="shop-2"),
            ]
        )
    )
    assert len(out["logs"]) == 3
    assert "trace=t1" in out["logs"][0]["message"]
    assert out["logs"][2]["labels"]["filename"].startswith("shop-2/")


def test_successful_reads_are_tallied_by_sender_and_failures_stay():
    ok = [
        _line(i, f'INFO:     10.42.0.7:{4000 + i} - "GET /health HTTP/1.1" 200 OK')
        for i in range(10)
    ]
    bad = [_line(11, 'INFO:     10.42.0.7:9 - "GET /health HTTP/1.1" 500 Internal')]
    write = [_line(12, 'INFO:     10.42.0.9:9 - "POST /buy HTTP/1.1" 200 OK')]
    out = _strip(_logs(ok + bad + write))
    (reads,) = out["routine_requests"]
    assert (reads["request"], reads["client"], reads["count"]) == (
        "GET /health 200",
        "10.42.0.7",
        10,
    )
    assert any("500 Internal" in row["message"] for row in out["logs"])
    # Who sends the traffic is evidence: the pod is looked up by this address.
    assert any("10.42.0.9" in row["message"] for row in out["logs"])
    counted = sum(row.get("count", 1) for row in out["logs"]) + reads["count"]
    assert counted == 12


def test_a_line_delivered_late_shows_when_it_was_written():
    out = _strip(_logs([_line(i, "slow", own="2025-12-21T02:00:00.5Z") for i in range(5)]))
    assert out["logs"][0]["logged_at"].startswith("2025-12-21T02:00:00")


def test_pod_log_text_folds_repeats_but_leaves_stack_traces_alone():
    trace = ["Traceback (most recent call last):", '  File "a.py", line 3', "ValueError: x"]
    lines = trace + trace + ['{"level":"ERROR","message":"db down"}'] * 40
    content = "\n".join(
        f"2025-12-21T04:00:{i % 60:02d}.000000000Z {x}" for i, x in enumerate(lines)
    )
    out = _strip(json.dumps({"pod_name": "p", "content": content}))
    assert out["content"].count("Traceback") == 2
    assert out["content"].count("db down") == 1 and "[40 lines" in out["content"]


def test_event_keeps_what_happened_and_loses_its_own_bookkeeping():
    event = {
        "name": "shop.17c2",
        "namespace": "ns",
        "type": "Warning",
        "reason": "BackOff",
        "message": "Back-off restarting",
        "count": 7,
        "first_timestamp": "2025-12-21T04:00:00+00:00",
        "last_timestamp": "2025-12-21T04:09:00+00:00",
        "involved_object": {"kind": "Pod", "name": "shop-1", "namespace": "ns", "uid": "u"},
        "source": {"component": "kubelet", "host": "node-a"},
    }
    out = _strip(json.dumps({"scope": {"covers": "x"}, "events": [event] * 3}))
    assert out["scope"] == {"covers": "x"}
    assert out["events"][0] == {
        "type": "Warning",
        "reason": "BackOff",
        "object": "Pod/shop-1",
        "namespace": "ns",
        "message": "Back-off restarting",
        "count": 7,
        "first_timestamp": "2025-12-21T04:00:00+00:00",
        "last_timestamp": "2025-12-21T04:09:00+00:00",
        "node": "node-a",
    }


def test_missing_limits_stay_visible():
    pod = {"name": "p", "uid": "u" * 40, "limits": None, "conditions": [{"type": "Ready", "reason": None}]}
    out = _strip(json.dumps({"pods": [pod] * 12}))
    assert out["pods"][0] == {"name": "p", "limits": None, "conditions": [{"type": "Ready"}]}


def test_series_keep_their_shape_and_what_tells_them_apart():
    def series(uid, values):
        points = [[f"2025-12-21T04:{i:02d}:00Z", v] for i, v in enumerate(values)]
        return {"metric": {"job": "j", "uid": uid}, "values": points}

    flat = ["0"] * 10 + ["0.07994321987654321", "1536000123.5"] + ["0"] * 10
    out = _strip(json.dumps({"result": [series("a", flat), series("b", flat)]}))
    assert out["result_labels_shared_by_all"] == {"job": "j"}
    first = out["result"][0]
    assert first["metric"] == {"uid": "a"}
    assert [point[1] for point in first["values"]] == ["0", "0", "0.0799432", "1536000123.5", "0", "0"]
    assert first["values"][1][0] == "2025-12-21T04:09:00Z"
    assert first["values_note"].startswith("22 readings")


@pytest.mark.parametrize(
    "text",
    [
        "Error: 503 from Loki " * 60,
        '{"cut": "off' + "x" * 900,
        json.dumps({"a": 1}),
        json.dumps({"content": "# Runbook\n" + "step " * 300}, separators=(",", ":")),
    ],
)
def test_anything_unrecognised_comes_back_as_it_was(text):
    assert strip_tool_output(text) == text


def test_fitting_strips_before_it_cuts_and_reports_it(monkeypatch):
    monkeypatch.setenv("CONTEXT_TOKENIZER", "heuristic")
    lines = [_line(s % 60, "Payment failed status=503") for s in range(150)]
    lines.insert(75, _line(30, "the one line that matters"))
    text = _logs(lines)
    assert len(text) > cc.tool_result_max_chars()
    messages = [
        {"role": "user", "content": "go"},
        {"role": "tool", "content": text, "tool_call_id": "1"},
    ]
    fitted, report = cc.fit_to_budget(messages, 50_000)
    assert "the one line that matters" in fitted[1]["content"]
    assert report.stripped_results == 1 and report.capped_results == 0
    assert report.stripped_chars == len(text) - len(fitted[1]["content"])
    assert messages[1]["content"] == text
    assert cc.summarize_fit_reports([report])["stripped_results"] == 1
