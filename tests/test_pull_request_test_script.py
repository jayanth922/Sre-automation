"""The pull request test lifts the spending halt, so how it stops is what matters."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).parents[1] / "examples/meridian/pull-request-test/pull_request_test.py"
)


@pytest.fixture
def prt(monkeypatch):
    spec = importlib.util.spec_from_file_location("pull_request_test_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "POLL_SECONDS", 0)
    return module


def ledger(spent, day="2026-12-28", halted=True):
    return {"day": day, "day_spent_usd": spent, "daily_cap_usd": 20.0, "halted": halted}


def feed(prt, monkeypatch, statuses, incident_status="investigating", events=()):
    """Answer the script's reads from a list of ledgers and one incident."""
    readings = iter(statuses)

    def guard(*args):
        value = next(readings)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(prt, "guard", guard)
    monkeypatch.setattr(prt, "query", lambda sql: [["i-1", incident_status, "title"]])
    monkeypatch.setattr(prt, "gate_events", lambda incident: list(events))


def test_the_source_must_hold_this_bug_and_not_the_other_one(prt):
    prt.check_source(prt.BUG)
    with pytest.raises(prt.RefusedError, match="does not have the bug"):
        prt.check_source("print()")
    with pytest.raises(prt.RefusedError, match="inventory hold"):
        prt.check_source(f"{prt.BUG}\n{prt.OTHER_PLANTED_BUG}()")


def test_quiet_traffic_ends_in_a_digit_and_the_new_client_in_a_letter(prt):
    line = 'return "ord-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))'
    assert prt.with_digit_ids(line).endswith("k=8)) + random.choice(string.digits)")
    with pytest.raises(prt.RefusedError):
        prt.with_digit_ids("return uuid4()")
    assert all(prt.NewClient.order_id()[-1].isalpha() for _ in range(200))


def test_prepare_waits_until_the_old_client_has_stopped(prt, monkeypatch):
    stopping = {"metadata": {"deletionTimestamp": "2026-12-28T02:36:51Z"}}
    current = {"metadata": {}}
    answers = [[stopping, current], [stopping, current], [current]]
    monkeypatch.setattr(prt, "kubectl", lambda *a: json.dumps({"items": answers.pop(0)}))
    monkeypatch.setattr(prt.time, "sleep", lambda seconds: None)
    prt.wait_for_old_pods("load-generator")
    assert answers == []

    monkeypatch.setattr(prt, "OLD_POD_SECONDS", -1)
    monkeypatch.setattr(prt, "kubectl", lambda *a: json.dumps({"items": [stopping]}))
    with pytest.raises(prt.RefusedError, match="still running"):
        prt.wait_for_old_pods("load-generator")


def test_run_can_wait_out_the_quiet_time_before_it_spends(prt, monkeypatch):
    slept, order = [], []
    monkeypatch.setattr(prt, "release_age_seconds", lambda: 60)
    monkeypatch.setattr(prt, "say", lambda text: None)
    monkeypatch.setattr(prt.time, "sleep", lambda s: (slept.append(s), order.append("wait")))
    monkeypatch.setattr(prt, "run", lambda cap: order.append(f"run {cap}") or 0)
    monkeypatch.setattr(prt.sys, "argv", ["prt", "run", "--cap-usd", "3", "--wait"])
    assert prt.main() == 0
    assert order == ["wait", "run 3.0"] and slept[0] >= prt.QUIET_SECONDS - 60


def test_spending_is_counted_across_midnight(prt):
    meter = prt.Meter(ledger(19.0, day="2026-12-27"))
    assert meter.spent(ledger(19.5, day="2026-12-27")) == pytest.approx(0.5)
    assert meter.spent(ledger(0.25)) == pytest.approx(0.75)


def test_it_stops_at_the_cap(prt, monkeypatch):
    feed(prt, monkeypatch, [ledger(1.0), ledger(4.1)])
    assert "cap was reached" in prt.follow(prt.Meter(ledger(1.0)), 3.0, "now", 60)


def test_it_stops_when_spending_cannot_be_read_twice(prt, monkeypatch):
    feed(prt, monkeypatch, [prt.RefusedError("x"), ledger(1.0), prt.RefusedError("x"), prt.RefusedError("x")])
    assert "could not be read" in prt.follow(prt.Meter(ledger(1.0)), 3.0, "now", 60)


def test_it_ends_with_the_pull_request_or_the_incident(prt, monkeypatch):
    created = {"gate": "raise_pr", "status": "PR_CREATED", "detail": "open"}
    waiting = {"gate": "raise_pr", "status": "PENDING"}
    feed(prt, monkeypatch, [ledger(1.0)], events=[waiting, created])
    assert prt.follow(prt.Meter(ledger(1.0)), 3.0, "now", 60) == "ended: raise_pr PR_CREATED"
    feed(prt, monkeypatch, [ledger(1.0)], incident_status="resolved", events=[waiting])
    assert "without a pull request" in prt.follow(prt.Meter(ledger(1.0)), 3.0, "now", 60)


@pytest.mark.parametrize("ending", ["ended: raise_pr PR_CREATED", KeyboardInterrupt()])
def test_every_ending_halts_spending_and_restores_the_shop(prt, monkeypatch, ending):
    done = []

    class Client:
        def __init__(self, gateway):
            self.stopped = self

        def start(self):
            done.append("traffic")

        def set(self):
            done.append("traffic off")

    def follow(*args):
        if isinstance(ending, BaseException):
            raise ending
        return ending

    monkeypatch.setattr(prt.signal, "signal", lambda *args: None)
    monkeypatch.setattr(prt, "check", lambda cap: ledger(1.0))
    monkeypatch.setattr(prt, "query", lambda sql: [["0"]])
    monkeypatch.setattr(prt, "gateway_url", lambda: "http://x")
    monkeypatch.setattr(prt, "NewClient", Client)
    monkeypatch.setattr(prt, "follow", follow)
    monkeypatch.setattr(prt, "guard", lambda *a: done.append(a[0]) or ledger(1.0))
    monkeypatch.setattr(prt, "undo", lambda: done.append("undo"))
    code = prt.run(3.0)
    assert code == (0 if isinstance(ending, str) else 1)
    assert done[:2] == ["resume", "traffic"]
    assert "traffic off" in done and done.index("halt") < done.index("undo")


def test_events_survive_line_breaks_in_their_text(prt, monkeypatch):
    import base64

    row = base64.b64encode(json.dumps({"gate": "g", "detail": "a\nb\tc"}).encode()).decode()
    monkeypatch.setattr(prt, "query", lambda sql: [[row]])
    assert prt.gate_events("i") == [{"gate": "g", "detail": "a\nb\tc"}]
