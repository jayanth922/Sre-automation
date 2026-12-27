# Sentinel Helm chart

Install Sentinel onto your own Kubernetes cluster. Everything is configurable in
`values.yaml` — bring your own MCP tool servers and your own Postgres/Redis if
you run them, or let the chart deploy the basics. Everything about a cluster,
including its Anthropic key, is entered in the dashboard.
Anthropic is the only model provider; every other value fails startup.

## Prerequisites

- Kubernetes + `kubectl` + `helm` 3.x
- The Sentinel images available to your cluster. For local clusters, build them
  once (they'll be used directly with `imagePullPolicy: IfNotPresent`):

  ```bash
  # from the repo root
  docker build -f infra/local/Dockerfile           -t sentinel/api:latest  .
  docker build -f infra/local/Dockerfile.dashboard -t sentinel/web:latest  apps/dashboard
  for s in k8s executor prometheus loki github github-exec runbooks; do
    case $s in
      k8s) d=k8s_real;; executor) d=executor_real;; prometheus) d=prometheus_real;;
      loki) d=loki_real;; github) d=github_real;; github-exec) d=github_exec;;
      runbooks) d=runbooks_notion;;
    esac
    docker build -t sentinel/mcp-$s:latest services/edge_mcp_servers/mcp_servers/$d
  done
  ```

  For a remote cluster, retag/push to your registry and set `image.registry`.

## Install

```bash
helm install sentinel infra/helm/sentinel \
  --namespace sentinel --create-namespace
```

The chart generates its internal secrets on the first install, keeps them on every
upgrade, and leaves them in place on uninstall. Back up `sentinel-secrets` with the
database: without it, saved credentials cannot be decrypted. Do not pipe
`helm template` into `kubectl apply` over an install: it would render new secrets.

Once it's up, open the console and register — the first sign-up creates the org and becomes its admin.

Then follow the notes printed on install (port-forward or ingress URL).

## Configure (highlights)

| Area | Keys |
|---|---|
| Model | `llm.anthropicModel` is the default model. Each cluster saves its own model key, and optionally its own model and address, in the dashboard. `llm.provider` accepts only `anthropic` |
| Tool servers | `mcp.edge.enabled`, `mcp.edge.servers` |
| Bring-your-own datastores | `postgres.deploy=false` + `postgres.external.*`; `redis.deploy=false` + `redis.external.url`; `qdrant.deploy=false` + `qdrant.external.url` |
| Existing secret | `secrets.create=false`, `secrets.existingSecret=<name>` (keys: `SECRET_KEY`, `POSTGRES_PASSWORD`, `CREDENTIAL_ENCRYPTION_KEY`, `MCP_SERVICE_TOKEN`, and one `MCP_SERVER_TOKEN_<SERVER>` per tool server, printed by `MCP_SERVICE_TOKEN=... python3 src/sre_agent/mcp_server_tokens.py write /dev/null tokens.env`) |
| Private registry | `image.registry`, `imagePullSecrets` |
| Ingress | `ingress.enabled=true`, `ingress.className`, `ingress.host`, `ingress.tls`; the ingress sends `/ws` to the API and the rest to the console; without one, the console forwards `/api`, `/auth` and `/ws` itself |
| HA / disruption | `api.replicas`, `api.pdb`, `api.autoscaling`, `api.topologySpreadConstraints` (same under `web`) |
| Durable Redis | `redis.persistence.enabled`, `redis.persistence.storage` |
| NetworkPolicy | `networkPolicy.enabled=true` |
| Production profile | `-f infra/helm/sentinel/values-production.yaml` |
| Storage | `postgres.storage`, `postgres.storageClass`, `qdrant.storage`, `qdrant.storageClass` |
| Sizing | `api.resources`, `web.resources`, `mcp.edge.resources`, `*.replicas` |
| Kubernetes RBAC | `rbac.namespaced.enabled=true`, `rbac.namespaced.namespace=<workload namespace>`; opt in to cross-namespace access with `rbac.clusterWide.enabled=true` |

Validate your overrides before applying:

```bash
helm lint infra/helm/sentinel -f my-values.yaml
helm template sentinel infra/helm/sentinel -f my-values.yaml | kubectl apply --dry-run=client -f -
```

## Upgrade / uninstall

```bash
helm upgrade sentinel infra/helm/sentinel -n sentinel -f my-values.yaml
helm uninstall sentinel -n sentinel
```

The tool servers have no Kubernetes identity of their own; each call uses the API
server, token and CA certificate saved for its cluster in the dashboard. To
connect the cluster Sentinel runs in, create a token for the chart's `observer`
(read only) or `actuator` (read, scale and restart) ServiceAccount and save it
there. Both are restricted to `rbac.namespaced.namespace` (`default` by
default; set it to your workload namespace), while their ServiceAccounts remain
in the release namespace. Delete is granted only for pods; services, nodes,
events, and namespaces cannot be deleted. Disable with `rbac.create=false` if
you manage RBAC separately.

After installing into a disposable cluster, verify the actuator's expected
allow/deny boundaries with:

```bash
bash scripts/ci/check_live_rbac.sh sentinel default default
```

For a sample overlay (an extra tool server and its allowlist), see `examples/`.
