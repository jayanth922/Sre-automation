"""The labelling page shows a case safely and exports labels calibration loads."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals"))

from benchmarks import grader_calibration, label_sheet  # noqa: E402

SCHEMA = ROOT / "evals/benchmarks/graders/v1/calibration-label.schema.json"


def _case(case_id: str, claim: str = "error rate rose") -> dict:
    return {
        "schema_version": 1,
        "rubric_version": "sre-structured-v1",
        "blind_case_id": case_id,
        "review_input": {
            "summary_text": "narrator prose",
            "benchmark_evaluation": {
                "schema_version": 1,
                "diagnosis": {"service": "checkout-service", "fault_mode": "bad_deploy"},
                "causal_chain": [{"cause": "a bad config shipped", "effect": claim}],
                "evidence": [
                    {"claim": claim, "reference": "get_metric (service=checkout-service)", "source": "metrics_agent"}
                ],
                "timeline": [],
                "uncertainty": [],
            },
            "timeline_events": [
                {"event_type": "finding", "payload": {"agent_name": "metrics_agent", "raw_response": "rate 40%"}},
                {"event_type": "summary", "payload": {"alert_context": "CheckoutHighErrorRate firing"}},
            ],
            "specialist_transcripts": [
                {
                    "source": "metrics_agent",
                    "tool_failures": [],
                    "turns": [
                        {"role": "assistant", "text": "", "tool_calls": [
                            {"name": "get_metric", "args": {"service": "checkout-service", "time": "now"}}
                        ]},
                        {"role": "tool", "name": "get_metric", "status": "success", "content": '{"value": 0.4005}'},
                    ],
                }
            ],
            "missing_transcripts": 0,
            "unattached_sources": [],
        },
    }


def _write(tmp_path: Path, cases: list[dict]) -> Path:
    path = tmp_path / "review.jsonl"
    path.write_text("".join(json.dumps(c) + "\n" for c in cases), encoding="utf-8")
    return path


def _sheet(page: str) -> dict:
    match = re.search(r'<script type="application/json" id=sheet>(.*?)</script>', page, re.S)
    assert match
    return json.loads(match.group(1))


def test_the_page_shows_the_claim_and_the_tool_return(tmp_path):
    page = label_sheet.render(label_sheet.load_cases(_write(tmp_path, [_case("case-a")])), "0" * 64)
    assert "CheckoutHighErrorRate firing" in page
    assert "a bad config shipped" in page
    assert "get_metric (service=checkout-service)" in page
    assert "call 1: <code>get_metric(" in page
    assert "&quot;value&quot;: 0.4005" in page  # the return, pretty-printed and escaped
    assert "rate 40%" in page


def test_agent_text_cannot_break_out_of_the_page(tmp_path):
    hostile = "</script><script>alert(1)</script><img src=x onerror=alert(2)>"
    page = label_sheet.render(label_sheet.load_cases(_write(tmp_path, [_case("case-a", hostile)])), "0" * 64)
    assert hostile not in page
    assert "&lt;/script&gt;&lt;script&gt;alert(1)" in page
    assert page.count("<script") == 2  # the sheet data and the page's own code


def test_the_exported_record_matches_the_label_contract():
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    assert set(label_sheet.LABEL_FIELDS) == set(schema["required"])
    assert label_sheet.CRITERIA == grader_calibration.CRITERIA
    assert label_sheet.RUBRIC_VERSION == grader_calibration.RUBRIC_VERSION
    assert label_sheet.LABEL_SCHEMA_VERSION == schema["properties"]["schema_version"]["const"]


def test_duplicate_or_foreign_cases_are_refused(tmp_path):
    with pytest.raises(label_sheet.LabelSheetError):
        label_sheet.load_cases(_write(tmp_path, [_case("case-a"), _case("case-a")]))
    old = _case("case-b")
    old["rubric_version"] = "sre-structured-v0"
    with pytest.raises(label_sheet.LabelSheetError):
        label_sheet.load_cases(_write(tmp_path, [old]))


_DRIVER = r"""
const fs = require('fs'), vm = require('vm');
const page = fs.readFileSync(process.argv[2], 'utf8');
const plan = JSON.parse(process.argv[3]);
const sheetJson = page.match(/<script type="application\/json" id=sheet>([\s\S]*?)<\/script>/)[1];
const code = page.match(/<script>([\s\S]*?)<\/script><\/body>/)[1];
const SHEET = JSON.parse(sheetJson);
const node = () => ({value: '', textContent: '', checked: false, on: {}, addEventListener(t, f) { this.on[t] = f; }});
const els = {sheet: {textContent: sheetJson}}, radios = {}, areas = {};
for (const id of SHEET.case_ids) for (const k of SHEET.criteria) {
  radios[id + ':' + k] = ['PASS', 'FAIL'].map(v => Object.assign(node(), {value: v}));
  areas[id + '|' + k] = node();
}
const out = [], alerts = [];
global.document = {
  getElementById: id => els[id] = els[id] || node(),
  getElementsByName: n => radios[n] || [],
  querySelector: sel => { const m = sel.match(/data-case="([^"]+)"\]\[data-criterion="([^"]+)"/);
    return m ? areas[m[1] + '|' + m[2]] : node(); },
  createElement: () => ({click() {}}),
};
global.CSS = {escape: s => s};
global.localStorage = {s: {}, getItem(k) { return this.s[k] || null; }, setItem(k, v) { this.s[k] = v; }};
global.Blob = class { constructor(parts) { out.push(parts.join('')); } };
global.URL = {createObjectURL: () => 'blob:'};
global.alert = m => alerts.push(m);
vm.runInThisContext(code);
const who = els.labeler; who.value = plan.labeler; who.on.input();
els.export.on.click();  // incomplete: refused
for (const [id, labels] of Object.entries(plan.labels)) for (const [k, v] of Object.entries(labels)) {
  const r = radios[id + ':' + k].find(x => x.value === v); r.on.change();
  const t = areas[id + '|' + k]; t.value = '  checked link and entry ' + k + '  '; t.on.input();
}
els.export.on.click();
process.stdout.write(JSON.stringify({alerts, files: out}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_two_labellers_exports_load_into_calibration(tmp_path):
    ids = [f"case-{i:02d}" for i in range(3)]
    review = _write(tmp_path, [_case(i) for i in ids])
    page = tmp_path / "sheet.html"
    assert label_sheet.main([str(review), "--output", str(page)]) == 0
    driver = tmp_path / "driver.js"
    driver.write_text(_DRIVER, encoding="utf-8")
    plans = {
        "alice": {"case-00": "PASS", "case-01": "FAIL", "case-02": "PASS"},
        "bob": {"case-00": "PASS", "case-01": "FAIL", "case-02": "FAIL"},
    }
    merged = []
    for labeler, verdicts in plans.items():
        plan = {"labeler": labeler, "labels": {i: {"causal_chain": v, "evidence_support": v} for i, v in verdicts.items()}}
        result = json.loads(
            subprocess.run(
                ["node", str(driver), str(page), json.dumps(plan)],
                check=True, capture_output=True, text=True, timeout=60,
            ).stdout
        )
        assert len(result["alerts"]) == 1 and "3 case(s) still need" in result["alerts"][0]
        assert len(result["files"]) == 1 and result["files"][0].endswith("\n")
        merged.append(result["files"][0])
    labels_path = tmp_path / "labels.jsonl"
    labels_path.write_text("".join(merged), encoding="utf-8")
    labels = grader_calibration.load_human_labels(labels_path)
    assert len(labels) == 6
    assert {label.labeler_id for label in labels} == {"alice", "bob"}
    assert labels[0].rationales["causal_chain"] == "checked link and entry causal_chain"
    report = grader_calibration.measure_agreement(labels)
    assert report is not None
