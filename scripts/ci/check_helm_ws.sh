#!/usr/bin/env bash
# The console reaches the API through its own origin. Its server forwards
# /api, /auth and /ws to API_URL, read at startup, and the ingress (when
# enabled) routes /ws to the API directly. No browser-facing API origin may be
# configured anywhere: a NEXT_PUBLIC_* value is frozen into the bundle at build
# time, so a deploy-time env var for it silently does nothing.
set -euo pipefail

chart_path="${1:-infra/helm/sentinel}"
manifest_path="${2:-infra/k8s/web.yaml}"
ingress_render="$(mktemp)"
port_forward_render="$(mktemp)"
trap 'rm -f "$ingress_render" "$port_forward_render"' EXIT

helm template sentinel "$chart_path" \
  --namespace sentinel \
  --set secrets.create=false \
  --set secrets.existingSecret=sentinel-ci-secrets \
  --set ingress.enabled=true >"$ingress_render"

helm template sentinel "$chart_path" \
  --namespace sentinel \
  --set secrets.create=false \
  --set secrets.existingSecret=sentinel-ci-secrets >"$port_forward_render"

for render in "$ingress_render" "$port_forward_render" "$manifest_path"; do
  if grep -q "NEXT_PUBLIC_WS_BASE" "$render"; then
    echo "a browser-facing WebSocket origin is configured; the console must use its own origin" >&2
    exit 1
  fi
  awk '
    /name: API_URL$/ { api_url = 1; next }
    api_url && /value: "http:\/\/sentinel-api:8080"/ { api_url_ok = 1 }
    { api_url = 0 }
    /name: HOSTNAME$/ { hostname = 1; next }
    hostname && /value: "0\.0\.0\.0"/ { hostname_ok = 1 }
    { hostname = 0 }
    END { exit !(api_url_ok && hostname_ok) }
  ' "$render" || {
    echo "the web Deployment must set API_URL and HOSTNAME=0.0.0.0 ($render)" >&2
    exit 1
  }
done

awk '
  /- path: \/ws$/ { websocket_path = 1; next }
  websocket_path && /name: sentinel-api$/ { websocket_api = 1 }
  /- path: \/$/ { root_path = 1; next }
  root_path && /name: sentinel-web$/ { root_web = 1 }
  END { exit !(websocket_path && websocket_api && root_path && root_web) }
' "$ingress_render" || {
  echo "the ingress must route /ws to sentinel-api and / to sentinel-web" >&2
  exit 1
}

echo "Helm WebSocket routing checks passed"
