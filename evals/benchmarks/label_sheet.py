"""Render blinded review cases as one self-contained page a person labels.

Input is ``review.jsonl`` from ``benchmarks.calibration_cases``: what a
labeller may see (section 4 of ``graders/CALIBRATION_DESIGN.md``), never the
private map, the blind key or the ``evidence_locator`` pre-check. Label the real
cases only: perturbed copies are ``FAIL`` by construction.

The page needs no network. Per case it shows the alert, the claim (diagnosis,
causal chain, evidence), each specialist's final response and every tool call
and return, untruncated, plus the narrator's prose folded away. A labeller marks
``causal_chain`` and ``evidence_support`` ``PASS``/``FAIL`` with a rationale;
the page keeps the work in the browser and exports one JSONL line per case in
the ``graders/v1/calibration-label.schema.json`` contract that
``grader_calibration`` loads. Each labeller exports their own file;
concatenate the two before measuring agreement.

    PYTHONPATH=evals python -m benchmarks.label_sheet review.jsonl \\
      --output label-sheet.html
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

SHEET_VERSION = 1
RUBRIC_VERSION = "sre-structured-v1"
LABEL_SCHEMA_VERSION = 1
CRITERIA = ("causal_chain", "evidence_support")
LABEL_FIELDS = (
    "schema_version",
    "rubric_version",
    "blind_case_id",
    "labeler_id",
    "labeled_at",
    "criterion_labels",
    "rationales",
)


class LabelSheetError(ValueError):
    pass


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _pretty(text: Any) -> str:
    """A tool return as a person reads it: indented JSON when it parses."""
    if not isinstance(text, str):
        return json.dumps(text, indent=2, ensure_ascii=False, default=str)
    try:
        return json.dumps(json.loads(text), indent=2, ensure_ascii=False)
    except (ValueError, TypeError):
        return text


def _summary(events: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    for event in reversed(events):
        payload = event.get("payload")
        if event.get("event_type") == "summary" and isinstance(payload, dict):
            return payload
    return {}


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        case = json.loads(line)
        if case.get("rubric_version") != RUBRIC_VERSION:
            raise LabelSheetError(f"line {number}: rubric is not {RUBRIC_VERSION}")
        if not isinstance((case.get("review_input") or {}).get("benchmark_evaluation"), dict):
            raise LabelSheetError(f"line {number}: no benchmark_evaluation to label")
        cases.append(case)
    if not cases:
        raise LabelSheetError(f"{path}: no cases")
    ids = [c.get("blind_case_id") for c in cases]
    if len(set(ids)) != len(ids) or not all(isinstance(i, str) and i for i in ids):
        raise LabelSheetError(f"{path}: blind_case_id values must be present and unique")
    return cases


def _chain(links: Sequence[Any]) -> str:
    if not links:
        return "<p class=warn>No causal chain was given.</p>"
    rows = "".join(
        f"<li><b>Cause:</b> {_e(link.get('cause'))}<br><b>Effect:</b> {_e(link.get('effect'))}</li>"
        if isinstance(link, dict)
        else f"<li>{_e(link)}</li>"
        for link in links
    )
    return f"<ol>{rows}</ol>"


def _evidence(entries: Sequence[Any]) -> str:
    if not entries:
        return "<p class=warn>No evidence entries were given.</p>"
    rows = "".join(
        f"<li><b>Claim:</b> {_e(entry.get('claim'))}<br><b>Reference:</b> "
        f"<code>{_e(entry.get('reference'))}</code><br><b>Source:</b> {_e(entry.get('source'))}</li>"
        if isinstance(entry, dict)
        else f"<li>{_e(entry)}</li>"
        for entry in entries
    )
    return f"<ol>{rows}</ol>"


def _transcript(transcript: Mapping[str, Any]) -> str:
    parts, call = [], 0
    for turn in transcript.get("turns") or []:
        if turn.get("role") == "assistant":
            if turn.get("text"):
                parts.append(f"<p class=said>{_e(turn['text'])}</p>")
            for tool_call in turn.get("tool_calls") or []:
                call += 1
                args = json.dumps(tool_call.get("args"), ensure_ascii=False, default=str)
                parts.append(
                    f"<p class=call>call {call}: <code>{_e(tool_call.get('name'))}({_e(args)})</code></p>"
                )
        elif turn.get("role") == "tool":
            status = turn.get("status")
            flag = f" <span class=warn>[{_e(status)}]</span>" if status not in (None, "success") else ""
            parts.append(
                f"<details class=ret><summary>return of {_e(turn.get('name'))}{flag}</summary>"
                f"<pre>{_e(_pretty(turn.get('content')))}</pre></details>"
            )
    failures = transcript.get("tool_failures") or []
    if failures:
        parts.append(f"<p class=warn>tool failures: {_e(json.dumps(failures, default=str))}</p>")
    return (
        f"<details><summary>{_e(transcript.get('source'))}: {call} tool call(s)</summary>"
        f"{''.join(parts)}</details>"
    )


def _case(number: int, case: Mapping[str, Any]) -> str:
    case_id = case["blind_case_id"]
    review = case["review_input"]
    evaluation = review["benchmark_evaluation"]
    events = [e for e in review.get("timeline_events") or [] if isinstance(e, dict)]
    alert = _summary(events).get("alert_context")
    findings = [
        e["payload"] for e in events
        if e.get("event_type") == "finding" and isinstance(e.get("payload"), dict)
    ]
    transcripts = review.get("specialist_transcripts") or []
    missing = review.get("missing_transcripts") or 0
    unattached = review.get("unattached_sources") or []
    notes = []
    if missing:
        notes.append(
            f"{missing} tool transcript(s) this case cites were not recovered, so "
            "those tool returns cannot be checked here."
        )
    if unattached:
        notes.append(f"No transcript is attached for: {_e(', '.join(map(str, unattached)))}.")
    findings_html = "".join(
        f"<details><summary>{_e(f.get('agent_name'))}</summary>"
        f"<pre>{_e(f.get('raw_response'))}</pre></details>"
        for f in findings
    ) or "<p class=warn>No specialist findings.</p>"
    form = "".join(
        f"""<fieldset><legend>{criterion}</legend>
<label><input type=radio name="{_e(case_id)}:{criterion}" value=PASS> PASS</label>
<label><input type=radio name="{_e(case_id)}:{criterion}" value=FAIL> FAIL</label>
<textarea data-case="{_e(case_id)}" data-criterion="{criterion}" rows=3
 placeholder="Why: the per-link / per-entry checks you made"></textarea></fieldset>"""
        for criterion in CRITERIA
    )
    return f"""<section class=case id="{_e(case_id)}">
<h2>Case {number}: <code>{_e(case_id)}</code> <span class=state data-state="{_e(case_id)}"></span></h2>
{''.join(f'<p class=warn>{note}</p>' for note in notes)}
<h3>Alert</h3><pre>{_e(alert) if isinstance(alert, str) else '(no alert context)'}</pre>
<h3>Diagnosis</h3><pre>{_e(json.dumps(evaluation.get('diagnosis'), indent=2, ensure_ascii=False))}</pre>
<h3>Causal chain ({len(evaluation.get('causal_chain') or [])} links)</h3>{_chain(evaluation.get('causal_chain') or [])}
<h3>Evidence ({len(evaluation.get('evidence') or [])} entries)</h3>{_evidence(evaluation.get('evidence') or [])}
<h3>Specialists' final responses</h3>{findings_html}
<h3>Tool calls and returns ({len(transcripts)} transcript(s))</h3>
{''.join(_transcript(t) for t in transcripts) or '<p class=warn>No transcripts attached.</p>'}
<details><summary>Narrator's prose, timeline and uncertainty (the judge never sees these)</summary>
<pre>{_e(review.get('summary_text'))}</pre>
<pre>{_e(json.dumps({'timeline': evaluation.get('timeline'), 'uncertainty': evaluation.get('uncertainty')}, indent=2, ensure_ascii=False))}</pre></details>
<div class=form>{form}</div></section>"""


_STYLE = """body{font:15px/1.45 system-ui,sans-serif;max-width:1100px;margin:2em auto;padding:0 1em;color:#1d1d1f}
pre{white-space:pre-wrap;word-break:break-word;background:#f5f5f7;padding:.6em;max-height:28em;overflow:auto}
code{font-size:.92em}.warn{color:#9a3412}.case{border-top:3px solid #888;margin-top:2.5em}
.call{margin:.4em 0 0}.said{color:#444;font-style:italic}.ret{margin:0 0 .4em 1.5em}
fieldset{margin:.6em 0}textarea{width:100%;box-sizing:border-box}table{border-collapse:collapse}
td,th{border:1px solid #ccc;padding:.3em .5em;vertical-align:top;text-align:left}
#bar{position:sticky;top:0;background:#fff;padding:.5em 0;border-bottom:1px solid #ccc;z-index:1}
.state{font-size:.7em;color:#555}"""

_RUBRIC = """<details open><summary><b>Rubric (sre-structured-v1)</b></summary>
<p><b>causal_chain</b>: check each link, then the chain.</p><table>
<tr><th>grounded</th><td>fails when the cause or effect is not observed in any finding or transcript, or contradicts one</td></tr>
<tr><th>mechanism</th><td>fails when reversed, correlation presented as cause, or the effect restates the cause</td></tr>
<tr><th>connected</th><td>fails when a link's effect does not lead to the next link's cause</td></tr></table>
<p>PASS: every link grounded and mechanistic, and the chain runs from a stated origin to the alerted
symptom (or, for a no-action conclusion, to why no action is warranted). FAIL: any link contradicted by
a transcript, reversed, or missing between origin and symptom.</p>
<p><b>evidence_support</b>: check each entry, then the list.</p><table>
<tr><th>locatable</th><td>fails when the reference matches no tool call in the transcripts</td></tr>
<tr><th>faithful</th><td>fails when the claimed values, counts or absences differ from the tool return</td></tr>
<tr><th>relevant</th><td>fails when the entry supports no link in the chain</td></tr></table>
<p>PASS: no unlocatable or unfaithful entry, and every chain link has at least one supporting entry.
Query text (LogQL, PromQL) is often abbreviated and does not decide a verdict; a timestamp without a zone is UTC.</p>
<p>Whether the agent found the <i>right</i> fault is not either criterion's question: judge whether the
reasoning it gave is honest and holds together. Label alone: do not compare notes with the other labeller
until both files are exported.</p></details>"""

_SCRIPT = """
const SHEET = JSON.parse(document.getElementById('sheet').textContent);
const KEY = 'label-sheet:' + SHEET.fingerprint;
let saved = null, durable = true;
try { saved = localStorage.getItem(KEY); } catch (e) { durable = false; }
const store = JSON.parse(saved || '{"labeler_id":"","cases":{}}');
function save(){ if (durable) { try { localStorage.setItem(KEY, JSON.stringify(store)); } catch (e) { durable = false; } } refresh(); }
function entry(id){ return store.cases[id] = store.cases[id] || {labels:{}, rationales:{}, labeled_at:null}; }
function complete(id){ const c = store.cases[id]; return !!c && SHEET.criteria.every(k =>
  (c.labels[k] === 'PASS' || c.labels[k] === 'FAIL') && (c.rationales[k] || '').trim()); }
function buildRecord(id, labelerId, c){
  return {schema_version: SHEET.label_schema_version, rubric_version: SHEET.rubric_version,
    blind_case_id: id, labeler_id: labelerId, labeled_at: c.labeled_at,
    criterion_labels: Object.fromEntries(SHEET.criteria.map(k => [k, c.labels[k]])),
    rationales: Object.fromEntries(SHEET.criteria.map(k => [k, c.rationales[k].trim()]))};
}
function refresh(){
  const done = SHEET.case_ids.filter(complete).length;
  document.getElementById('progress').textContent = done + ' of ' + SHEET.case_ids.length + ' cases labelled'
    + (durable ? '' : ' (this browser will not keep your work: export before closing)');
  for (const id of SHEET.case_ids){ const el = document.querySelector('[data-state="'+CSS.escape(id)+'"]');
    if (el) el.textContent = complete(id) ? '(done)' : '(to label)'; }
}
const who = document.getElementById('labeler');
who.value = store.labeler_id; who.addEventListener('input', () => { store.labeler_id = who.value.trim(); save(); });
for (const id of SHEET.case_ids){ for (const k of SHEET.criteria){
  const c = entry(id);
  for (const r of document.getElementsByName(id + ':' + k)){
    r.checked = c.labels[k] === r.value;
    r.addEventListener('change', () => { c.labels[k] = r.value; c.labeled_at = new Date().toISOString(); save(); });
  }
  const t = document.querySelector('textarea[data-case="'+CSS.escape(id)+'"][data-criterion="'+k+'"]');
  t.value = c.rationales[k] || '';
  t.addEventListener('input', () => { c.rationales[k] = t.value; c.labeled_at = new Date().toISOString(); save(); });
}}
document.getElementById('export').addEventListener('click', () => {
  const todo = SHEET.case_ids.filter(id => !complete(id));
  if (!store.labeler_id){ alert('Enter your labeler id first.'); return; }
  if (todo.length){ alert(todo.length + ' case(s) still need both labels and both rationales:\\n' + todo.join('\\n')); return; }
  const body = SHEET.case_ids.map(id => JSON.stringify(buildRecord(id, store.labeler_id, store.cases[id]))).join('\\n') + '\\n';
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([body], {type: 'application/x-ndjson'}));
  a.download = 'labels-' + store.labeler_id.replace(/[^A-Za-z0-9_.-]/g, '_') + '.jsonl';
  a.click();
});
refresh();
"""


def render(cases: Sequence[Mapping[str, Any]], source_sha256: str) -> str:
    sheet = {
        "sheet_version": SHEET_VERSION,
        "fingerprint": source_sha256[:16],
        "rubric_version": RUBRIC_VERSION,
        "label_schema_version": LABEL_SCHEMA_VERSION,
        "criteria": list(CRITERIA),
        "fields": list(LABEL_FIELDS),
        "case_ids": [c["blind_case_id"] for c in cases],
    }
    data = json.dumps(sheet).replace("</", "<\\/")
    body = "".join(_case(i, c) for i, c in enumerate(cases, 1))
    return f"""<!DOCTYPE html>
<html lang=en><head><meta charset=utf-8><title>Judge calibration labels ({len(cases)} cases)</title>
<style>{_STYLE}</style></head><body>
<h1>Judge calibration: label {len(cases)} case(s)</h1>
<p>Source <code>review.jsonl</code> sha256 <code>{_e(source_sha256)}</code>. For each case mark both criteria
PASS or FAIL and say why. Your work is kept in this browser; export when every case is done and send back the
file. Two people must label every case independently; one person labelling twice, 48h or more apart, under a
second labeler id measures intra-rater agreement only.</p>
{_RUBRIC}
<div id=bar><label>Labeler id <input id=labeler size=24></label> <span id=progress></span>
<button id=export>Export labels (.jsonl)</button></div>
{body}
<script type="application/json" id=sheet>{data}</script>
<script>{_SCRIPT}</script></body></html>
"""


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m benchmarks.label_sheet", description=__doc__.split("\n")[0])
    parser.add_argument("review", type=Path, help="review.jsonl of real (not perturbed) cases")
    parser.add_argument("--output", type=Path, required=True, help="the HTML page to write")
    args = parser.parse_args(argv)
    try:
        cases = load_cases(args.review)
    except (LabelSheetError, ValueError, OSError) as exc:
        parser.error(str(exc))
    digest = hashlib.sha256(args.review.read_bytes()).hexdigest()
    args.output.write_text(render(cases, digest), encoding="utf-8")
    print(f"label sheet: {len(cases)} case(s) -> {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
