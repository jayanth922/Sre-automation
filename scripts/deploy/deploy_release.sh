#!/usr/bin/env bash
# Deploy one commit's CI-built images, pinned by verified digest.
#
#   scripts/deploy/deploy_release.sh <commit-or-ref>
#
# Nothing is built or copied here. release.py resolves every image the Images
# workflow published for the commit and refuses any digest whose signed
# provenance does not name that workflow and that commit. Both stacks are then
# recreated from those digests, and the release counts only once every
# container runs its pinned image and the API and worker agree on the commit.
# Only then is it recorded in .sentinel-release.env, which the Codespace boot
# script restarts. A failed deploy leaves the last verified release recorded.
#
# Needs docker and an authenticated gh. Private packages also need GHCR_TOKEN
# (read:packages); public ones pull anonymously.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
RECORD="$ROOT/.sentinel-release.env"

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <commit-or-ref>" >&2
  exit 2
fi

if ! COMMIT="$(git -C "$ROOT" rev-parse --verify --quiet "$1^{commit}")"; then
  if [[ "$1" =~ ^[0-9a-f]{40}$ ]]; then
    COMMIT="$1"
  else
    echo "unknown ref $1: git fetch, or pass the full commit SHA" >&2
    exit 2
  fi
fi

previous=""
if [ -f "$RECORD" ]; then
  previous="$(sed -n 's/^SENTINEL_CODE_SHA=//p' "$RECORD")"
fi

on_failure() {
  echo "release $COMMIT failed; nothing new was recorded" >&2
  if [ -n "$previous" ]; then
    echo "last verified release: $previous; to restore it:" >&2
    echo "  $0 $previous" >&2
  fi
}
trap on_failure ERR

staged="$(mktemp "${TMPDIR:-/tmp}/sentinel-release.XXXXXX")"
trap 'rm -f "$staged"' EXIT
python3 "$ROOT/scripts/deploy/release.py" resolve "$COMMIT" --out "$staged"

set -a
# shellcheck disable=SC1090
. "$staged"
set +a

if [ -n "${GHCR_TOKEN:-}" ]; then
  printf '%s' "$GHCR_TOKEN" |
    docker login ghcr.io -u "${GHCR_USER:-${GITHUB_USER:-sentinel}}" --password-stdin
fi

# The release's exported SENTINEL_*_IMAGE values override every .env file.
platform=(docker compose -f "$ROOT/infra/local/docker-compose.yaml")
if [ -f "$ROOT/.env" ]; then
  platform+=(--env-file "$ROOT/.env")
fi
edge=(docker compose -f "$ROOT/services/edge_mcp_servers/docker-compose.yaml")

platform_services=(sre-agent-api dashboard)
worker=false
if "${platform[@]}" config --services | grep -qx temporal-worker; then
  platform_services+=(temporal-worker)
  worker=true
fi
edge_services=(
  mcp-executor mcp-github-exec mcp-github mcp-k8s
  mcp-loki mcp-prometheus mcp-runbooks mcp-sandbox
)

# Both stacks join this network as external; neither creates it.
docker network inspect sre-shared-network > /dev/null 2>&1 ||
  docker network create sre-shared-network > /dev/null
"${platform[@]}" pull "${platform_services[@]}"
# Each tool server's own token; compose will not start one without it.
python3 "$ROOT/src/sre_agent/mcp_server_tokens.py" write \
  "$ROOT/.env" "$ROOT/services/edge_mcp_servers/.env"
"${edge[@]}" pull "${edge_services[@]}"
# Fresh containers, so nothing patched into an old one survives the deploy.
"${edge[@]}" up -d --no-build --force-recreate "${edge_services[@]}"
"${platform[@]}" up -d --no-build --force-recreate "${platform_services[@]}"

for attempt in $(seq 1 30); do
  if python3 "$ROOT/scripts/deploy/release.py" verify-running "$staged" &&
    { [ "$worker" = false ] ||
      python3 "$ROOT/scripts/ci/check_runtime_parity.py" --expect-code-sha "$COMMIT"; }; then
    mv "$staged" "$RECORD"
    trap - ERR
    echo "release $COMMIT deployed and verified; recorded in $RECORD"
    exit 0
  fi
  if [ "$attempt" -eq 30 ]; then
    echo "release $COMMIT did not become healthy after 60 seconds" >&2
    on_failure
    exit 1
  fi
  sleep 2
done
