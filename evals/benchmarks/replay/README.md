# Replay evaluation gate

Ten paid benchmark runs, recorded and replayed through the current code in the
"Release evaluation contract" CI job. No model call, no service, no cost.

```bash
uv run python evals/benchmarks/replay_eval.py check
```

- `v1/recordings/*.json`: what the model and the cluster said in one run, and
  how that run was graded and gated live. Never edited; pinned by SHA-256.
- `v1/manifest.json`: the exact outcome expected from each recording today, and
  a reason for every scenario that has no recording.

## When it fails

- **CHANGED**: a decision or a grade differs from its pin. Read the printed
  difference. If you meant it, run `replay_eval.py accept` and commit the
  manifest, so the reviewer sees what moved.
- **REGRESSED**: a criterion the paid run passed no longer passes, or a cluster
  change that waited for a person is now autonomous. `accept` refuses this.
- **ERROR** (exit 2): a recording was altered, is missing, or contains a
  private identifier, or the replay tried to open a connection.

Editing a runbook in `examples/meridian/runbooks/` is replayed too, because
those runbooks authorize the recorded fixes.

## Adding a run

```bash
uv run python evals/benchmarks/replay_eval.py record \
  --grades reports/.../sre-bench-grades.jsonl \
  --jobs reports/.../jobs.jsonl \
  --incident <incident id> --name <slug>
```

This repository is public. The recorder keeps a fixed set of fields and removes
UUIDs, emails, IP addresses, credentials and workspace URLs. Read the file
before committing it anyway.

## What it does not show

- Whether a changed prompt or model still says these things. That needs a paid
  run; `release_gate.py impact` asks for one.
- Execution, rollback binding or recovery. What happened on the cluster is
  recorded input here, not something the replay tests.
- Causal-chain and evidence-support quality, which stay
  `REQUIRES_CALIBRATION`.
- Runs that failed on purpose stay in the set (`*_wrong_service`,
  `*_wrong_fault`): they catch a grader that has become too lenient.
