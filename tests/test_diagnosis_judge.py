import copy
import json
from types import SimpleNamespace

import pytest
from benchmarks import diagnosis_judge as dj

MODEL = dj.DEFAULT_MODEL


def _view(case_id="case-a", n=3, record="up is 0"):
    return {
        "view_version": 1,
        "blind_case_id": case_id,
        "alert": "PaymentProviderDown",
        "diagnosis": {"service": "payment-service"},
        "causal_chain": [{"cause": f"c{i}", "effect": f"c{i + 1}"} for i in range(n)],
        "evidence": [{"reference": f"get_metric(q{i})", "claim": str(i)} for i in range(n)],
        "findings": [{"agent_name": "metrics_agent", "response": record}],
        "transcripts": [],
        "missing_transcripts": 0,
        "unattached_sources": [],
    }


def _answer(n=3):
    return {
        "links": [
            {
                "link": i,
                "reason": "r",
                "grounded": "PASS",
                "mechanism": "PASS",
                "leads_to_next": "LAST_LINK" if i == n - 1 else "PASS",
            }
            for i in range(n)
        ],
        "starts_at_origin": "PASS",
        "ends_at_alert": "PASS",
        "entries": [
            {"entry": i, "reason": "r", "faithful": "PASS", "supports_links": [i]} for i in range(n)
        ],
    }


def _message(answer, *, stop="end_turn", model=MODEL, **usage):
    tokens = {
        "input_tokens": 100,
        "output_tokens": 1000,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        **usage,
    }
    text = answer if isinstance(answer, str) else json.dumps(answer)
    return SimpleNamespace(
        model=model,
        stop_reason=stop,
        usage=SimpleNamespace(**tokens),
        content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=text)],
    )


def test_all_passing_checks_pass_both_criteria():
    assert dj.verdicts(_answer()) == {"causal_chain": "PASS", "evidence_support": "PASS"}


@pytest.mark.parametrize("check", ["grounded", "mechanism", "leads_to_next"])
def test_one_failed_link_check_fails_the_chain_only(check):
    answer = _answer()
    answer["links"][0][check] = "FAIL"
    assert dj.verdicts(answer) == {"causal_chain": "FAIL", "evidence_support": "PASS"}


@pytest.mark.parametrize("check", ["starts_at_origin", "ends_at_alert"])
def test_a_chain_that_misses_an_end_fails(check):
    assert dj.verdicts({**_answer(), check: "FAIL"})["causal_chain"] == "FAIL"


def test_undecided_checks_abstain_but_never_hide_a_failure():
    answer = _answer()
    answer["links"][0]["grounded"] = "CANNOT_TELL"
    answer["entries"][0]["faithful"] = "CANNOT_TELL"
    assert set(dj.verdicts(answer).values()) == {"INSUFFICIENT_EVIDENCE"}
    answer["links"][1]["mechanism"] = "FAIL"
    answer["entries"][1]["faithful"] = "FAIL"
    assert set(dj.verdicts(answer).values()) == {"FAIL"}


def test_evidence_fails_on_an_unsupported_link_or_an_unlocatable_entry():
    answer = _answer()
    answer["entries"][2]["supports_links"] = [0]
    assert dj.verdicts(answer)["evidence_support"] == "FAIL"
    assert dj.verdicts(_answer(), unlocatable=[1])["evidence_support"] == "FAIL"


def test_an_empty_claim_is_never_a_pass():
    assert set(dj.verdicts(_answer(0)).values()) == {"INSUFFICIENT_EVIDENCE"}


@pytest.mark.parametrize(
    "spoil",
    [
        lambda a: a["links"].pop(),
        lambda a: a["entries"].reverse(),
        lambda a: a["links"][0].update(leads_to_next="LAST_LINK"),
        lambda a: a["links"][-1].update(leads_to_next="PASS"),
        lambda a: a["entries"][0].update(supports_links=[9]),
    ],
)
def test_an_answer_that_does_not_cover_the_claim_is_refused(spoil):
    answer = _answer()
    spoil(answer)
    with pytest.raises(dj.JudgeError):
        dj.validate_answer(answer, _view())


def test_a_copy_shares_its_sources_cached_record_and_shows_no_case_id():
    source, planted = _view("case-a"), _view("case-b")
    planted["evidence"][0]["claim"] = "9"
    first, second = (dj.request(v, MODEL)["messages"][0]["content"] for v in (source, planted))
    assert first[0] == second[0] and first[0]["cache_control"] == {"type": "ephemeral"}
    assert first[1] != second[1]
    assert "case-" not in json.dumps(dj.request(planted, MODEL))


def test_the_request_uses_only_parameters_the_model_accepts():
    params = dj.request(_view(), MODEL)
    assert not {"temperature", "top_p", "top_k", "thinking", "tool_choice"} & set(params)


def test_views_of_one_record_are_judged_together():
    views = [_view("a", record="x"), _view("b", record="y"), _view("c", record="x")]
    assert [v["blind_case_id"] for v in dj.ordered(views)] == ["a", "c", "b"]


@pytest.mark.parametrize(
    "message",
    [
        _message(_answer(), stop="refusal"),
        _message(_answer(), stop="max_tokens"),
        _message("not json"),
        _message(_answer(2)),
        _message(_answer(), model="claude-opus-4-8"),
    ],
)
def test_a_bad_answer_is_an_abstention_that_still_costs(message):
    row = dj.judge_one(lambda _: message, _view(), MODEL)
    assert row["answer"] is None and row["error"] and row["cost_usd"] > 0


def test_cost_counts_cache_reads_and_writes_at_their_own_rates():
    message = _message(
        _answer(), input_tokens=1_000, output_tokens=0,
        cache_read_input_tokens=100_000, cache_creation_input_tokens=10_000,
    )
    row = dj.judge_one(lambda _: message, _view(), MODEL)
    assert row["cost_usd"] == pytest.approx((1_000 * 4 + 100_000 * 0.20 + 10_000 * 5) / 1e6)
    assert row["tokens"]["cache_read_input_tokens"] == 100_000


def test_run_writes_private_answers_and_a_rerun_pays_only_for_what_is_missing(tmp_path):
    calls, out = [], tmp_path / "answers.jsonl"

    def send(params):
        calls.append(params)
        return _message(_answer())

    quiet = {"model": MODEL, "max_usd": 5, "send": send, "log": lambda _: None}
    dj.run([_view("a")], out, **quiet)
    spent = dj.run([_view("a"), _view("b")], out, **quiet)
    assert len(calls) == 2
    assert out.stat().st_mode & 0o777 == 0o600
    assert spent == pytest.approx(sum(r["cost_usd"] for r in dj.read_jsonl(out)))


def test_run_stops_before_a_call_that_could_pass_the_cap(tmp_path):
    view, calls = _view(), []
    cap = dj.worst_case_usd(view, MODEL) * 1.01

    def send(params):
        calls.append(params)
        return _message(_answer())

    with pytest.raises(dj.BudgetExceededError):
        dj.run([view, _view("b")], tmp_path / "o", model=MODEL, max_usd=cap, send=send, log=lambda _: None)
    assert len(calls) == 1


@pytest.mark.parametrize("cap", [0, -1, float("nan"), float("inf")])
def test_run_needs_a_real_cap(tmp_path, cap):
    with pytest.raises(dj.JudgeError):
        dj.run([_view()], tmp_path / "o", model=MODEL, max_usd=cap, send=pytest.fail)


def test_run_refuses_the_agents_model_an_unpriced_model_and_mixed_judges(tmp_path, monkeypatch):
    common = {"max_usd": 5, "send": lambda _: _message(_answer()), "log": lambda _: None}
    with pytest.raises(dj.JudgeError, match="agent's own"):
        dj.run([_view()], tmp_path / "a", model="claude-sonnet-5", **common)
    with pytest.raises(dj.JudgeError, match="no price"):
        dj.run([_view()], tmp_path / "b", model="claude-unknown", **common)
    dj.run([_view()], tmp_path / "c", model=MODEL, **common)
    monkeypatch.setattr(dj, "SYSTEM_PROMPT", "another judge")
    with pytest.raises(dj.JudgeError, match="another judge"):
        dj.run([_view("b")], tmp_path / "c", model=MODEL, **common)


def test_price_charges_a_shared_record_once():
    long = "x" * 400_000
    one = dj.price([_view("a", record=long)], MODEL)
    two = dj.price([_view("a", record=long), _view("b", record=long)], MODEL)
    assert two["distinct_records"] == 1
    assert two["expected_usd"] < 1.5 * one["expected_usd"]
    assert two["worst_usd"] > two["expected_usd"]


def _row(case_id, answer):
    return {
        "blind_case_id": case_id, "answer": answer, "cost_usd": 0.1,
        "requested_model": MODEL, "judge_sha256": "s",
    }


def _plant(kind, detail):
    return {"blind_case_id": "copy", "source_blind_case_id": "src", "kind": kind, "detail": detail}


@pytest.mark.parametrize(
    ("kind", "detail", "spot"),
    [
        ("swap_cause_effect", {"link": 1}, ("links", 1, "mechanism")),
        ("drop_link", {"link": 1}, ("links", 0, "leads_to_next")),
        ("change_number", {"evidence": 2}, ("entries", 2, "faithful")),
        ("invent_reference", {"evidence": 0}, ("entries", 0, "faithful")),
        ("lift_evidence", {"evidence": 1}, ("entries", 1, "faithful")),
    ],
)
def test_a_plant_is_caught_only_at_its_own_spot_and_only_if_the_source_passed(kind, detail, spot):
    group, index, check = spot
    failed = _answer()
    failed[group][index][check] = "FAIL"
    plant = [_plant(kind, detail)]

    def tally(source, planted):
        return dj.score([_row("src", source), _row("copy", planted)], plant)["planted"][kind]

    assert tally(_answer(), failed)["caught"] == 1
    assert tally(_answer(), _answer())["missed"] == 1
    elsewhere = _answer()
    elsewhere["ends_at_alert"] = "FAIL"
    assert tally(_answer(), elsewhere)["missed"] == 1
    both = tally(copy.deepcopy(failed), failed)
    assert both["already_failed"] == 1 and both["detection"] is None
    assert tally(_answer(), None)["no_answer"] == 1


def test_the_report_never_claims_calibration():
    report = dj.score([_row("src", _answer())], [])
    assert report["calibrated"] is False
    assert report["real_case_verdicts"]["src"]["causal_chain"] == "PASS"


def test_command_line_prices_and_scores_without_calling_anything(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(dj, "anthropic_sender", pytest.fail)
    (tmp_path / "v").write_text(json.dumps(_view()) + "\n")
    assert dj.main(["price", str(tmp_path / "v")]) == 0
    assert json.loads(capsys.readouterr().out)["views"] == 1
    (tmp_path / "a").write_text(
        json.dumps(_row("src", _answer())) + "\n" + json.dumps(_row("copy", _answer())) + "\n"
    )
    (tmp_path / "p").write_text(json.dumps(_plant("invent_reference", {"evidence": 0})) + "\n")
    entries = [{"index": i, "state": "UNLOCATABLE" if i == 0 else "LOCATED"} for i in range(3)]
    (tmp_path / "l").write_text(json.dumps({"blind_case_id": "copy", "entries": entries}) + "\n")
    argv = ["score", str(tmp_path / "a"), "--plants", str(tmp_path / "p"), "--locatable", str(tmp_path / "l")]
    assert dj.main(argv) == 0
    tally = json.loads(capsys.readouterr().out)["planted"]["invent_reference"]
    assert tally["precheck"] == 1 and tally["missed"] == 1


def test_the_score_shows_how_the_judge_does_on_text_nobody_edited():
    source, copy = _answer(), _answer()
    source["entries"][0]["faithful"] = "FAIL"  # not repeated in the copy
    copy["entries"][1]["faithful"] = "FAIL"  # the planted spot, not noise
    copy["entries"][2]["faithful"] = "FAIL"  # noise
    copy["links"][0]["grounded"] = "FAIL"  # noise
    plant = [_plant("change_number", {"evidence": 1})]
    report = dj.score([_row("src", source), _row("copy", copy)], plant)
    assert report["planted"]["change_number"]["caught"] == 1
    assert report["untouched"]["faithful"] == {
        "not_failed": 1, "then_failed": 1, "failed": 1, "failed_again": 0,
    }
    assert report["untouched"]["grounded"]["then_failed"] == 1
    assert report["untouched"]["grounded"]["not_failed"] == 3


def test_the_links_a_plant_touches_are_not_counted_as_untouched():
    copy = _answer()
    copy["links"][0]["leads_to_next"] = copy["links"][1]["mechanism"] = "FAIL"
    swapped = dj.score(
        [_row("src", _answer()), _row("copy", copy)],
        [_plant("swap_cause_effect", {"link": 1})],
    )["untouched"]
    assert sum(row["then_failed"] for row in swapped.values()) == 0
    dropped = dj.score(
        [_row("src", _answer()), _row("copy", _answer(2))], [_plant("drop_link", {"link": 1})]
    )["untouched"]
    assert set(dropped) == {"faithful"}
