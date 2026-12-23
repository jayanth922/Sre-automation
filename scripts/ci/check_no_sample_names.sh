#!/usr/bin/env bash
# The product must fit any cluster, so no name from the sample target (its
# services, alerts, metrics or namespace) may appear in what ships: code, agent
# instructions, dashboard text, charts, manifests, scripts or workflows. The
# sample itself lives under examples/ and evals/; tests may use its names.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"

shipped=(src services infra scripts .github .devcontainer .env.example README.md Makefile
  pyproject.toml apps/dashboard)
names='meridian|payment|checkout[-_ ](service|errors?|latency|memory)|checkout'"'"'s'
names+='|inventory[-_ ](service|slow)|(api|catalog|product|web)[-_](gateway|catalog|service)'
names+='|storefront|(Checkout|Inventory)[A-Z]|clean_run_v2'

hits="$(git grep -nIiE "$names" -- "${shipped[@]}" \
  ':!*.test.ts' ':!apps/dashboard/package-lock.json' ':!scripts/ci/check_no_sample_names.sh' || true)"
if [[ -n "$hits" ]]; then
  echo "Names from the sample target found in the product:" >&2
  echo "$hits" | cut -c1-200 >&2
  exit 1
fi

# The check above is only worth something while the sample still has its names.
if ! git grep -qi 'meridian' -- examples/meridian/deployment; then
  echo "examples/meridian/deployment no longer holds the sample's names" >&2
  exit 1
fi
echo "No sample names in the product"
