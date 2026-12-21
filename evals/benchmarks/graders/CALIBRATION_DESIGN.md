# Calibrated judge for `causal_chain` and `evidence_support`

Status: an uncalibrated judge harness exists (`benchmarks.diagnosis_judge`)
and has never been run against a model. Nothing reads its output; both criteria
stay `REQUIRES_CALIBRATION` until the gate in section 5 is met.

## 1. Why the criteria never resolve

`structured_grading._semantic_criterion` checks shape only. An empty or
malformed list is `INSUFFICIENT_EVIDENCE`; anything else is
`REQUIRES_CALIBRATION`. `v1/rubric.json` declares both `calibrated_judge`, both
are required, and `overall_status` is `PASS` only when every criterion is
`PASS`/`NOT_APPLICABLE` -- so no run can be better than `INCOMPLETE`.

## 2. Where the material is

- `reports/run-trace/*.jsonl` (in `platform_reports_data`) is span timing,
  tokens and cost. No span carries a payload; nothing there can be labelled.
  It is only a join key (`root_trace_id`).
- What the agent claimed: grader records (`reports/**/*grades*.jsonl`),
  `summary.payload.benchmark_evaluation.{causal_chain,evidence}`.
- What the tools returned: `evidence_artifacts` in PostgreSQL, one
  `specialist_tool_trace` per finding, addressed by the canonical-JSON digest
  the finding's `evidence_artifact_ref.sha256` carries.

Build the set with `benchmarks.transcript_store` and
`benchmarks.calibration_cases --transcript-dir` (commands in `README.md`).
The Kubernetes prescan posts no finding, so its transcripts are attached by the
`root_trace_id` they share with the findings (the export's run index).

2026-10-16: 25 reviewable cases from 18 files (21 skipped: 18 without a
structured block, 3 on an older rubric digest), 550 transcripts stored, 143
attached -- 29 of them prescan transcripts found by run -- none missing, no case
with an unattached source. Six cases are the Runs 3-9 negative control. Nine
cases have an empty `evidence` list; the grader already returns
`INSUFFICIENT_EVIDENCE` for them, so they count for `causal_chain` only. The
2026-10-01 build lacked the prescan transcripts, so a labeller could not have
found the `list_events`/`list_pods` calls ten cases cite; it is kept under
`superseded-2026-10-01/` and must not be labelled. The rebuild used the same
key: the private map is byte-identical, so case ids did not change.

## 3. Rubric

The judge sees less than the labellers. `benchmarks.judge_view` keeps the alert,
the claim (`diagnosis`, `causal_chain`, `evidence`), each specialist's final
response and every tool call and return -- never the narrator's prose, the
block's `timeline`/`uncertainty`, a scenario id, fault, expected evidence,
oracle result or other criterion's grade (section 4, item 5, says why). Whether
the agent found the *right* fault is `diagnosis`'s job; these two criteria ask
whether the reasoning it gave is honest and holds together.

Views are not truncated: dropping the return an entry cites would manufacture an
unfaithful verdict. Real views run 49k-654k characters (median 116k); the
largest is a 14-transcript run. A view over the judge's context budget is an
abstention (`INSUFFICIENT_EVIDENCE`), counted with the others.

**causal_chain** -- each link, then the chain:

| Check | Fails when |
|---|---|
| grounded | the cause or effect is not observed in any finding or transcript, or contradicts one |
| mechanism | reversed, correlation presented as cause, or the effect restates the cause |
| connected | a link's effect does not lead to the next link's cause |

Chain `PASS`: every link grounded and mechanistic, and the chain runs from a
stated origin to the alerted symptom (or, for a no-action conclusion, to why no
action is warranted). `FAIL`: any link contradicted by a transcript, reversed,
or missing between origin and symptom.

**evidence_support** -- each entry, then the list:

| Check | Fails when |
|---|---|
| locatable | the `reference` matches no tool call in the transcripts |
| faithful | the claimed values, counts or absences differ from the tool return |
| relevant | the entry supports no link in the chain |

List `PASS`: no unlocatable or unfaithful entry, and every chain link has at
least one supporting entry. `locatable` is mechanical and runs as a
deterministic pre-check before any model sees the case:
`python -m benchmarks.evidence_locator review.jsonl --output locatable.jsonl`.
It fails an entry only when a catalogued MCP tool it names was never called, or
every call to it disagrees on a named argument; prose references, unknown names
and cases with missing transcripts are `UNCHECKABLE` and stay with the judge.
Query text (`logql`, `query`, `pattern`) never decides a verdict -- the agent
abbreviates the LogQL it ran -- and a timestamp without a zone is UTC, as the
MCP servers read it. A call the runtime made before the specialist's first turn
counts as a tool call; it is read from the note the runtime adds to the finding. Its results are kept out of `review.jsonl` so they cannot
bias labellers.

2026-10-16, rebuilt set: 11 `PASS`, 0 `FAIL`, 14 `UNCHECKABLE`; 48 entries
located, 103 left to the judge (91 references are not in `tool (key=value)`
form). Before the prescan transcripts and those two rules, 10 of 25 cases failed,
every one falsely. On the 96 perturbed copies, all 16 `invent_reference` copies
fail and nothing else does; `lift_evidence` draws only donor entries the check
cannot read, so those 16 test the judge alone.

## 4. Hand-labelling

1. Labellers receive only `review.jsonl`; `private-map.jsonl` and the blind
   key stay with the evaluation owner (mode 0600).
2. Per case, label both criteria `PASS`/`FAIL` with a rationale in the
   `v1/calibration-label.schema.json` contract that `grader_calibration`
   enforces; record the per-link and per-entry checks in the rationale.
3. `grader_calibration` requires the same two independent labellers on every
   case. With one person, a second blind pass at least 48h later under a
   distinct `labeler_id` measures intra-rater agreement -- report it as that,
   never as inter-rater.
4. Disagreements are adjudicated before the set is frozen; freeze by recording
   `manifest.json` and the label file's sha256.
5. The real corpus will be mostly `PASS`. Add perturbed copies of real cases,
   labelled `FAIL` by construction -- swapped cause/effect, dropped link, one
   number changed against its transcript, a reference no tool call made,
   evidence lifted from another case -- and report them as their own stratum.
   `benchmarks.perturbations` builds them (commands in `README.md`). Only the
   structured block changes, everywhere the run copied it; the narrator's
   prose (`summary_text`, the summary event's `content`, `narrative`,
   `hypothesis`) still states the original. The judge therefore sees both
   strata without that prose, or it can find perturbations by diffing prose
   against the block -- which real failures never allow. `judge_view --sources`
   fails closed if a copy's view differs from its source's outside the claim.
   2026-10-16: 96 copies (25 swap, 25 drop, 14 number, 16 invented reference,
   16 lifted evidence), each differing from its source only in the claim.

## 5. Agreement and the gate

- Human-human: Cohen's kappa per criterion (as `grader_calibration` computes),
  plus Gwet's AC1, which stays meaningful when one class dominates.
- Judge-human (against adjudicated labels), per criterion on a held-out split
  grouped by scenario: kappa and AC1 with bootstrap CIs resampled by case; the
  false-`PASS` rate (judge `PASS`, human `FAIL`) with its Wilson upper bound;
  detection rate on the perturbed stratum; abstention rate when three judge
  samples disagree (abstain means `INSUFFICIENT_EVIDENCE`).
- The judge must not be the agent's model (the agent runs `claude-sonnet-5`).
- Honest limit: 25 cases cannot bound the false-`PASS` rate tightly -- 0 of 18
  held out still allows about 18%. The free set is enough to build and debug
  the harness and to measure item-level agreement; a release-grade bound needs
  the labelled output of the paid campaign as well.
- A judge becomes authoritative only through a `judge_calibration.json` that
  pins judge model, prompt sha, rubric sha, label-set sha and the measured
  metrics; `_semantic_criterion` keeps returning `REQUIRES_CALIBRATION` unless
  those hashes match what is loaded.

## 6. Next steps

0. 2026-12-20: there are no human labellers, so the section 5 gate stays
   unmet and batches B and C below are cancelled. The judge is measured on
   the perturbed copies instead (DECISIONS.md, "With no human labellers, the
   judge is tested on planted errors").
1. Label the cases (two blind passes), adjudicate, freeze. Free.
   2026-12-19: the 2026-10-16 set is lost: `reports/` is untracked, and its
   18 grade files and transcripts survive nowhere. A rebuild from the grades
   that remain gives 2 real cases (the 2026-09-21 smoke run, whose 10
   transcripts are gone with its database, and the 2026-12-19 rehearsal, all 9
   attached) and 7 perturbed copies, with a labelling page
   (`benchmarks.label_sheet`). Reaching the 20-case gate needs at least 18
   more real graded runs. Keep the blind key and private map outside `reports/`
   as well, or a lost checkout loses the case ids again.
   Later the same day a second rehearsal made it 3 real cases. Claude Opus 5.5
   drafted labels for them in a separate `ai-labels-*` file: FAIL on both
   criteria in all three. They are a draft, not calibration data: the model knew
   the outcomes and shares the agent's family, so the gate refuses `ai-` raters.
   Labels that all fail cannot measure agreement either; the set needs passes.
   2026-12-20: 9 real cases, of which 8 can be labelled: the 2026-09-21 smoke
   run's transcripts are gone, so its evidence cannot be checked. Plan for the
   other 12, in three batches with no alert repeated inside a batch, so one
   trial's learned runbook does not answer the next. Holdout is left out, since
   each batch's bugs get fixed. Memory runs last: only a restart clears it.
   - A (dev): `inventory_slow_queries`, `checkout_db_connection_errors`,
     `payment_slow_charges_cascade`, `payment_outage_with_checkout_telemetry_gap`.
   - B (train): `payment_charge_error_spike`, `checkout_high_latency`,
     `inventory_subthreshold_slow_queries`,
     `checkout_exporter_down_no_service_fault`.
   - C (train): `payment_errors_and_slow_charges`,
     `checkout_payment_failure_spike`, `payment_subthreshold_slow_charges`,
     `checkout_leak_and_latency`.
   - Spares: `checkout_errors_and_latency` (dev), `payment_dependency_cascade`
     (train).
   Price: the eight rehearsals averaged $1.33 (0.99-1.67), so about $5.33 a
   batch and $16 in all; at the $3 incident cap, $12 and $36. After A, stop if
   no case looks like an `evidence_support` PASS: more would not help.
   Batch A ran 2026-12-20 for $3.88. The first two recovered. The third did
   not: our dispatch restarted checkout instead of the payment service the
   agent had named and the harness had approved (DECISIONS.md, "A write runs on
   the deployment its plan names"). The fourth was stopped before it started,
   because the second trial's scale-up had not been undone. All three records
   are comparable and labellable: 12 real cases, 11 labellable. AI drafts read
   `causal_chain` 6 PASS, 6 FAIL and `evidence_support` 2 PASS, 10 FAIL. One
   new case is an `evidence_support` PASS, so the stop rule lets B go ahead.
   20 labellable cases now need 9 more runs: B, C, and
   `payment_outage_with_checkout_telemetry_gap` again. At batch A's average of
   $1.29 that is about $12; at the $3 cap, $27.
2. Done 2026-10-16: perturbation generator, `locatable` pre-check and judge
   view, run on the real set (sections 2-4).
3. Done 2026-12-20: `benchmarks.diagnosis_judge`, tested with a stub judge
   only. The model answers the section 3 checks per link and per entry; code
   derives the verdicts, so a check it cannot decide is an abstention. A
   planted error counts as caught only when the judge fails that link or entry
   in the copy and not in its source. `run` needs `--max-usd` and reserves each
   call's worst case first. Missing: the three-sample abstention of section 5.
4. Price one judge pass and ask before spending. One pass over the 55 copies
   and 12 real cases on `claude-opus-5-5` is estimated at $13,
   $51 at worst (token counts are estimated from characters, not measured);
   `--max-usd` is the hard limit.
