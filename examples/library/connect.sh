#!/usr/bin/env bash
# Connect the library app to a running Sentinel, the way the dashboard does it.
#
#   connect.sh <sentinel url> <url the app's pods reach Sentinel at> <email>
#
# Asks for the password. Uses kubectl's current context, or KUBE_CONTEXT. Set
# KUBE_SERVER, PROMETHEUS_URL or LOKI_URL when Sentinel reaches them at another
# address; Sentinel refuses 127.0.0.1.
set -euo pipefail
api=${1:?sentinel url} inside=${2:?url from the pods} email=${3:?email}
kube() { kubectl ${KUBE_CONTEXT:+--context "$KUBE_CONTEXT"} -n library "$@"; }
if [ -z "${PASSWORD:-}" ]; then read -rsp "Password: " PASSWORD; echo; fi
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT

token=$(curl -sf "$api/auth/token" --data-urlencode "username=$email" \
  --data-urlencode "password=$PASSWORD" | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')

server=${KUBE_SERVER:-$(kube config view --minify -o jsonpath='{.clusters[0].cluster.server}')}
kube get configmap kube-root-ca.crt -o jsonpath='{.data.ca\.crt}' > "$work/ca"
SERVER=$server SA_TOKEN=$(kube create token sentinel --duration=24h) CA=$(cat "$work/ca") \
PROM=${PROMETHEUS_URL:-http://prometheus.library.svc.cluster.local:9090} \
LOKI=${LOKI_URL:-http://loki.library.svc.cluster.local:3100} \
python3 - > "$work/cluster.json" <<'P'
import json, os
e = os.environ
print(json.dumps({
    "name": "library", "namespace": "library", "environment": "development",
    "prometheus_url": e["PROM"], "loki_url": e["LOKI"],
    "k8s_api_server": e["SERVER"], "k8s_token": e["SA_TOKEN"], "k8s_ca_cert": e["CA"],
}))
P
curl -s --fail-with-body "$api/api/v1/clusters" -H "Authorization: Bearer $token" \
  -H 'Content-Type: application/json' -d @"$work/cluster.json" > "$work/reply.json" || { cat "$work/reply.json" >&2; exit 1; }

python3 - "$work/reply.json" "$inside" > "$work/alertmanager.yml" <<'P'
import json, sys
reply = json.load(open(sys.argv[1]))
print(json.dumps({
    "route": {"receiver": "sentinel", "group_by": ["alertname", "unit"],
              "group_wait": "5s", "group_interval": "30s"},
    "receivers": [{"name": "sentinel", "webhook_configs": [{
        "url": sys.argv[2] + "/api/v1/alerts/webhook", "send_resolved": True,
        "http_config": {"authorization": {"credentials": reply["token"]}}}]}],
}))
P
kube create secret generic alertmanager --from-file="$work/alertmanager.yml" \
  --dry-run=client -o yaml | kube apply -f - >/dev/null
kube rollout restart deploy/alertmanager >/dev/null
python3 -c 'import json,sys; r=json.load(open(sys.argv[1])); print("connected:", r["id"])' "$work/reply.json"
