#!/usr/bin/env bash
# P04: Kustomize build validation for infra/k8s.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
k8s_path="${1:-$root/infra/k8s}"
render="$(mktemp)"
trap 'rm -f "$render"' EXIT

# Prefer kubectl kustomize (no separate kustomize binary required).
if command -v kubectl >/dev/null 2>&1; then
  # secret.yaml is gitignored; synthesize a stub so the build can validate structure.
  stub_secret=0
  if [[ ! -f "$k8s_path/secret.yaml" ]]; then
    stub_secret=1
    cat >"$k8s_path/secret.yaml" <<'EOF'
apiVersion: v1
kind: Secret
metadata:
  name: sentinel-secrets
  namespace: sentinel
type: Opaque
stringData:
  SECRET_KEY: "ci-validation-only"
  POSTGRES_PASSWORD: "ci-validation-only"
  CREDENTIAL_ENCRYPTION_KEY: "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
  MCP_SERVICE_TOKEN: "ci-validation-only"
EOF
  fi
  cleanup() {
    rm -f "$render"
    if [[ "$stub_secret" -eq 1 ]]; then
      rm -f "$k8s_path/secret.yaml"
    fi
  }
  trap cleanup EXIT

  kubectl kustomize "$k8s_path" >"$render"
elif command -v kustomize >/dev/null 2>&1; then
  kustomize build "$k8s_path" >"$render"
else
  echo "kubectl or kustomize is required" >&2
  exit 1
fi

grep -Eq '^kind: NetworkPolicy[[:space:]]*$' "$render"
grep -Eq '^kind: PodDisruptionBudget[[:space:]]*$' "$render"
grep -Eq 'name: redis-data' "$render"
grep -Eq 'LIVE_BUS_BACKEND: redis' "$render" || grep -Eq 'LIVE_BUS_BACKEND: "redis"' "$render"
grep -Eq 'replicas: 2' "$render"

# A tool server without its own token exits at start, and no two share one.
servers="$(grep -Ec '^        image: sentinel/mcp-' "$render")"
tokens="$(grep -Eo 'key: MCP_SERVER_TOKEN_[A-Z0-9_]+' "$render" | sort -u | grep -c .)"
[[ "$servers" -gt 0 && "$tokens" -eq "$servers" ]] ||
  { echo "$servers tool servers, $tokens with their own token" >&2; exit 1; }
# Every image the manifests name is one install.sh builds from an existing file.
for name in $(grep -Eo 'image: sentinel/mcp-[a-z0-9-]+' "$render" | sed 's|.*/mcp-||' | sort -u); do
  dir="$(grep -Eo "(^|[ (])$name:[a-z0-9_]+" "$root/infra/k8s/install.sh" | sed 's/.*://')"
  [[ -n "$dir" && -f "$root/services/edge_mcp_servers/mcp_servers/$dir/Dockerfile" ]] ||
    { echo "install.sh does not build sentinel/mcp-$name" >&2; exit 1; }
done

echo "Kustomize validation checks passed"
