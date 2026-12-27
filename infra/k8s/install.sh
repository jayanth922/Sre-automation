#!/usr/bin/env bash
# =============================================================================
# One-command install for the Sentinel platform on Kubernetes.
#
#   ./infra/k8s/install.sh            build images + apply
#   ./infra/k8s/install.sh --apply    apply only (skip image build)
#   ./infra/k8s/install.sh --down     tear everything down
#
# Local clusters (OrbStack, Docker Desktop, kind) can use locally-built images
# directly (imagePullPolicy: IfNotPresent). For a remote cluster, push the
# sentinel/* images to a registry the cluster can pull from and adjust the image
# names in the manifests.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$ROOT"

if [[ "${1:-}" == "--down" ]]; then
  echo "▶ Deleting the sentinel namespace and all resources..."
  kubectl delete -k infra/k8s --ignore-not-found
  exit 0
fi

build_images() {
  echo "▶ Building images..."
  docker build -f infra/local/Dockerfile           -t sentinel/api:latest  .
  docker build -f infra/local/Dockerfile.dashboard -t sentinel/web:latest  apps/dashboard
  # The tool servers share files, so all of them build from the parent folder.
  local edge=services/edge_mcp_servers pair
  for pair in k8s:k8s_real executor:executor_real prometheus:prometheus_real \
    loki:loki_real github:github_real github-exec:github_exec runbooks:runbooks_notion; do
    docker build -f "$edge/mcp_servers/${pair#*:}/Dockerfile" -t "sentinel/mcp-${pair%%:*}:latest" "$edge"
  done
}

if [[ "${1:-}" != "--apply" ]]; then
  build_images
fi

if [[ ! -f infra/k8s/secret.yaml ]]; then
  echo "▶ Generating infra/k8s/secret.yaml..."
  (
    umask 077
    service_token="$(openssl rand -hex 32)"
    server_tokens=()
    for server in k8s executor metrics logs github github_exec runbooks; do
      token="$(printf 'sentinel-mcp:%s:%s' "$server" "$service_token" | openssl dgst -sha256 | sed 's/.* //')"
      server_tokens+=(-e "s|change-me-$server-token|$token|")
    done
    sed "${server_tokens[@]}" -e "s|change-me-secret-key|$(openssl rand -hex 32)|" \
      -e "s|change-me-postgres-password|$(openssl rand -hex 16)|" \
      -e "s|change-me-encryption-key|$(openssl rand -base64 32 | tr '+/' '-_')|" \
      -e "s|change-me-service-token|$service_token|" \
      infra/k8s/secret.example.yaml >infra/k8s/secret.yaml.tmp
    mv infra/k8s/secret.yaml.tmp infra/k8s/secret.yaml
  )
fi

echo "▶ Applying manifests..."
kubectl apply -k infra/k8s

echo ""
echo "✅ Applied. Watch it come up:  kubectl -n sentinel get pods -w"
echo ""
echo "Then port-forward the console (it forwards /api, /auth and /ws to the API):"
echo "   kubectl -n sentinel port-forward svc/sentinel-web 3002:3000"
echo ""
echo "Open http://localhost:3002 and register — the first sign-up creates the org and becomes admin."
