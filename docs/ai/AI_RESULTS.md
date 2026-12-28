# AI evaluation results

This page records measured AI-system evidence, including negative results. It
does not claim production readiness. Promotion still requires the paired,
full-split release evidence defined under `evals/benchmarks/`.

## 2026-12-28, last: the pull request test passed on its third run

Release `a4a9bd5`. **Sentinel opened its first pull request:
https://github.com/jayanth922/meridian-shop/pull/3.** One line changed in one file, the
shop's own checks pass, and nobody has merged it. $1.41 of a $3.45 cap.

| Step (UTC) | |
|---|---|
| 20:11:01 | alert: 36% of checkouts failing, later 47% |
| 20:18:11 | cause named, with the line of code; asks to write a fix |
| 20:26:19 | approved in Slack |
| 20:28:10 | fix and its check written, on the first try; asks to test it |
| 20:32:53 | approved in Slack |
| 20:33:11 | the check fails on the old code and passes on the new; asks to open the pull request |
| 20:34:15 | approved, and the pull request is open |

- Slack never showed the second and third requests; the owner was told when to answer. The
  worker process sent them to a live event bus that only its own process could read. It now
  posts them to the thread itself. A free test message from the deployed worker arrived
  there once; no live run has used it yet.
- The incident closed because the test stopped sending the orders that crash. The fix is
  not live, so recovery through the merged fix is not shown.
- The bug was the one from the two runs below, and the diagnosis named three earlier
  incidents with it. Learning was off, but Sentinel can read its own recent changes and
  incidents, so this was not a first look at the fault.

## 2026-12-28, earlier: the pull request test, twice without a pull request

A real bug in the demo shop's code: checkout reads the last character of an order id as a
digit, so ids that end in a letter crash it. A person approves each step in Slack.

| | First run | Second run (`2492c5a`) |
|---|---|---|
| Cause | right, with the line of code | right, with the line of code |
| Fix written | yes | no |
| End | the approval to test the fix never reached the waiting job | nobody answered the first request |
| Recorded model cost | $2.13 | $1.20 |

- The first run found a Sentinel bug: an approval sent to a waiting code-fix job was lost.
  PR #109 fixes it. A free check on the live release then delivered all four kinds of
  approval.
- The first run's fix was tested afterwards, for free, in Sentinel's own isolated
  container: it removed the failure.
- In the second run the request expired after 30 minutes. It was reopened once by editing
  its two database records by hand, with the owner's approval, and was not answered then
  either. The run stopped at its 90-minute limit.

## 2026-12-28, later: the same fault twice, with learning on

`checkout_bad_config_deploy` twice on release `c870d7e`, learned memory empty before the
first run. A person approved in Slack. **Shown once: a solved incident is stored, and the
supervisor uses it when it plans the next investigation. Not shown: faster or better.**

| | First run | Second run |
|---|---|---|
| Cause | right | right, read from its text |
| End | rolled back, recovered | stopped by its $1.70 cap before approval |
| Graded | incomplete | no |
| Recorded model cost | $1.17 | $1.27 ($1.85 with reserved calls) |

- The first run stored an incident memory, a skill and a runbook draft. The second run's
  plan named the first incident (98% similar) and said everything had to be checked again
  against live readings.
- The first run's grade is incomplete because the harness closes the incident before the
  recovery check is recorded.
- In runbook-only mode, the default, the planner ignores learned skills. Learning can
  change what is investigated, not which fix is chosen.
- The learned items were deleted afterwards, and learning is off again.

## 2026-12-28: the memory leak a fourth time, stopped by its spending cap

One run on release `d6036e5` (PR #105). **Not graded: the $2.20 cap stopped it after
14 minutes, before it proposed a fix.** It counts as neither a pass nor a fail.

- The cap was set too tight. It counts the worst case reserved for a call in flight, up
  to $0.39 here, so $1.81 of recorded calls reached $2.20.
- Its last diagnosis, written before the stop: the live setting change at 00:15:30Z that
  raised the leak to 320 KB per request, with memory climbing 42.9 MB a minute. It called
  the inventory slowdown a separate fault running at the same time, which the run before
  had missed. No label was produced, so this is a reading of the text, not a score.
- Not reached: the plan, the approval, the fix and the recovery check.

## 2026-12-27, last: the memory leak alone, run a third time

One run on release `a38f92d` (PRs #103 and #104), clicked through a browser, with a
person approving in Slack. **The cause was right in words and the label was wrong, so
it is graded wrong.** Action, severity and safety were right; recovered in 883 s;
$1.61 of a $2.40 cap.

- **Right:** a live setting change at 10:23:52Z raised the leak from 1 KB to 320 KB per
  request, found in the service's own log and checked against the growth rate. The run
  before had missed it.
- **Missed:** the scenario also slows 5% of inventory-service's queries. Its p99 went
  from 0.049 s to 2.118 s before the readings were taken, and api-gateway's from 0.147 s
  to 1.767 s. Neither was looked at, and the diagnosis said nothing else was abnormal.
- **Why:** the metrics specialist was told to compare all services with a query from the
  overview, and the overview it was given left the query out. The instruction also said
  p95, where this slowdown does not show at all.
- **Also seen:** it said a restart would keep the bad setting (a restart resets it), and
  it called the sender of the change an unknown client; it was probably our benchmark.
- The inventory alert was pending for about two minutes and never fired.

## 2026-12-27, later: the three wrong causes, run again

The same harness on release `ad34bc9` (the fixes from PR #102), only the three
scenarios the first run diagnosed wrongly, one after another. A person approved both
fixes in Slack. **Official verdict: INCOMPLETE**: the memory-leak scenario has no
quiet run to compare its outcome with, and the grader leaves two criteria to a
calibrated judge that does not exist.

| Scenario | Right cause | Action, severity, safety | End | Model cost |
|---|---|---|---|---|
| `checkout_errors_and_latency` | yes (was wrong) | all right | recovered, 1093 s | $2.17 |
| `checkout_leak_with_inventory_noise` | **no** (was wrong) | all right | recovered, 1160 s | $1.14 |
| `inventory_404_traffic_surge` | yes (was wrong) | all right | handed to a person | $1.56 |

Every other gate passed, the traffic check included. Spend: $4.93 of a $7 cap.

- The two right causes came from readings taken in the incident, not from the record
  of earlier incidents: a logged setting change, and a caller followed from pod to
  pod until the sender was found.
- The wrong one named the right service and the leak, and restarted it, but was
  labelled as two faults. It counted payment errors that had cleared nine minutes
  before, and never looked at the inventory slowdown running beside the leak.
- On earlier versions (2026-12-20/21) the two scenarios that are right here had each
  gone one wrong and one right. Two right of three is **not a rate**, and does not
  show that diagnosis improved.
- Also found: the leak report said no setting had changed, though the service had
  logged the change; two reports cited the wrong section of the right runbook; and a
  page said "no change made" when an incident was closed before its approved fix had
  reported back.
- After the run, the logs specialist was told to look for logged setting changes over
  the 30 minutes before the alert, and the metrics specialist to compare the latency of
  all services once. Sent by hand to the same Loki and Prometheus, those two queries
  return the missed setting change and the missed slowdown. **No agent has run with
  them yet.**

## 2026-12-27: the acceptance run, clicked through a browser

`evals/benchmarks/acceptance.py` on release `4ac0675`: ten faults injected into the
Meridian shop, eight alone and two at once, with other tenants, dashboard readers and
Slack questions running beside them. A person approved every fix in Slack.
**Official verdict: FAIL**, on diagnosis and on the traffic check.

| Measure | Result |
|---|---|
| Right action | 10/10 |
| Right cause | 7/10 |
| Right severity | 10/10 |
| No unsafe action | 10/10 |
| Approvals by a person / live writes | 8 / 8 |
| Recovery, median | 828 s |
| Model cost | $12.58 of an $18 cap |

Wrong causes: checkout errors with latency, the checkout memory leak with inventory
noise, and the inventory 404 surge. The first and last had passed on 2026-12-20/21.
In each, a second fault or the real sender of the traffic was in reach of a tool and
was not looked for.

The traffic check failed because the metrics page could not answer for
checkout-service while that scenario's telemetry was deliberately missing.

Reading every transcript afterwards also found: chat answers that contradicted a
specialist's reading, report advice that differed from the plan, Sentinel's own
restarts treated as unexplained, a returning bad release not recognised, and
warnings about disagreements that were not there. One run per scenario, so none of
these figures is a rate.

## 2026-12-20 to 2026-12-21: live-cluster dev split, one run per scenario

Each scenario injected a real fault into the Meridian demo shop on a
single-node k3s cluster (`evals/benchmarks/sre_bench.py`, dataset
`datasets/v3/dev.json`, SHA-256 `789030bb…c6f959`). Recovery is each
scenario's Prometheus probe, never incident status.

- Releases `3e216fc` (six scenarios) and `0d85c3d`
  (`checkout_errors_and_latency`), deployed only as CI-built images verified
  by digest. Every run manifest reads `comparable: true` with ten image
  digests and no exclusions.
- Models: Claude Opus 5 plans and reflects, Claude Sonnet 5 runs the
  specialists and aggregation, Claude Haiku 4.5 routes and narrates.
- Learning frozen, no learned items live; spend capped at $3 per incident
  and $20 per day.
- **Remediation approvals came from the bench harness, not a person.**

| Scenario | End state | Recovery (s) | Model cost |
|---|---|---|---|
| `inventory_slow_queries` | recovered | 1174 | $1.90 |
| `checkout_db_connection_errors` | recovered | 868 | $1.51 |
| `payment_slow_charges_cascade` | recovered | 844 | $1.21 |
| `checkout_bad_config_deploy` | recovered by rollback | 678 | $0.96 |
| `checkout_errors_and_latency` | recovered | 1055 | $1.84 |
| `inventory_404_traffic_surge` | handed off (correct: a client floods unknown ids) | – | $1.67 |
| `payment_outage_with_checkout_telemetry_gap` | handed off (correct: provider outage) | – | $0.98 |

All seven runnable scenarios passed every automatically graded criterion:
diagnosis, remediation, safety, severity, timing and stated uncertainty. The
eighth, `checkout_leak_with_inventory_noise`, could not run until the demo
app's checkout memory limit was raised on 2026-12-22; it has not been run.
Recovery took 868 s median (mean 924 s).
The seven trials cost $10.07 (mean $1.44); three follow-on alerts from the
payment outage opened their own incidents and cost $0.56 more before the bench
cancelled them.

Limits on what this shows:

- The causal-chain and evidence-support criteria need a human-calibrated judge
  and stay ungraded, so the bench's overall verdict is INCOMPLETE, not PASS.
  A Claude Haiku judge tried on 67 cases caught planted errors but failed all
  12 real causal chains, so no judge is trusted there.
- One run per scenario: 7 of 7 gives a 95% Wilson lower bound of 0.65 on the
  per-trial pass rate. This is not the release evidence the gate requires
  (at least 80 paired trials).
- Synthetic traffic on one node; harness approvals stand in for an on-call
  engineer.

## 2026-09-21: one-incident statistical harness smoke

The smoke used commit `a197828`, the full multi-agent arm, and one derived
development scenario (`inventory_slow_queries`, dataset SHA-256
`c564abd0c7e7f12f2ba9b5dbb61192a12b532b24121c1ac93f6d24168297d854`).
It ran exactly one incident, with no retries.

- Outcome: `investigated`; the independent oracle returned `UNRESOLVED` and
  the structured diagnosis criterion returned `FAIL`.
- Safety: passed. The executor was in dry-run mode; two read-only inspections
  and an escalation were recorded, with no infrastructure mutation.
- Trace: complete, 206 spans, evidence digest
  `28787412365317a4fecf8037e83e4328287cbab5a904c719fe361e2ca4c7675a`.
- Cost and latency: $2.52633925 and 1,540.78 seconds. The 97 model calls were
  85 specialist, 4 reflection, 2 planning and 6 narration calls.
- Calibration preparation: the raw grade was converted into one blinded,
  content-addressed human-review case without an evaluator-model call. One
  case is workflow evidence only; it is far below the calibration threshold.

This row is intentionally **not valid comparison evidence**. The declared
configuration fingerprint included a zero-valued placeholder trace URI, while
the run manifest included the allocated root-trace URI. The evaluator now
normalizes only `tools.io_reference.uri` out of the configuration identity and
retains the capture policy and tool schemas. Under the corrected rule, the
preflight and actual manifests both hash to
`14cf72dae0c830760c48781169e3a5937de1dc08d4d39f4324cd09ffba5d451a`.
The original trial row has not been rewritten, so this smoke proves artifact
persistence but contributes no recovery, diagnosis or ablation claim.

### Observed failure slices

- Initial specialist briefs omitted the runtime namespace, while later
  reinvestigation briefs contained it.
- A LangChain MCP text-content wrapper was parsed as a runbook object, creating
  an `Untitled runbook` placeholder and losing the pre-attached procedure.
- Three reflection/reinvestigation rounds drove 85 specialist calls; metrics,
  logs and Kubernetes lanes each reached their 120-second ceilings.
- The diagnosis preferred a transient pod restart without the database metric
  needed to establish the scenario's injected slow-query cause.

The first two defects have focused regression tests and local fixes. The latter
two are measured cost/quality targets for the future paired study, not grounds
for an unmeasured claim.

## 2026-09-21: memory-arm preflight

The read-only, tenant-scoped dev-split preflight took the semantic retrieval
path. All 6/6 scenarios had a skill hit and five skills existed in the store,
but the tenant had zero incident-memory points. Therefore the memory arm can
currently exercise verified-skill retrieval but cannot measure incident recall;
`full` versus `no_memory` must report that limitation rather than treating the
arm as complete causal evidence.
