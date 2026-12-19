# Meridian reference-client overlay
#
# Meridian is an **optional example client**, not part of the generic Sentinel
# platform. Base installs (`infra/k8s`, Helm `values.yaml`, edge Compose) must
# run without Meridian. Apply this overlay only when the Meridian shop/workload
# namespace and signals MCP are actually deployed.

## Contract

| Concern | Value |
| --- | --- |
| Workload namespace | `meridian` |
| Signals MCP | `http://meridian-signals.meridian.svc.cluster.local:3000/sse` |
| Executor allowlist | `meridian` only |
| RBAC Role scope | Role/RoleBinding in namespace `meridian` |
| Platform namespace | unchanged (`sentinel`) |

Prerequisites (outside this repo):

1. Meridian workloads running in namespace `meridian`.
2. `meridian-signals` Service exposing the client signals MCP on port 3000.
3. Sentinel already installed (Helm or `infra/k8s`).

## Helm

```bash
helm upgrade --install sentinel infra/helm/sentinel -n sentinel \
  -f examples/meridian/deployment/helm-values.yaml \
  --set secrets.create=false \
  --set secrets.existingSecret=sentinel-secrets
```

## Kustomize

```bash
kubectl apply -k examples/meridian/deployment
```

This patches the base ConfigMap + RBAC only; it does not reinstall datastores.

## Edge Compose (local Docker topology)

In `services/edge_mcp_servers/.env`:

```bash
EXECUTOR_ALLOWED_NAMESPACES=meridian
```

Register the signals MCP via platform `MCP_SERVERS_JSON` (or Helm
`mcp.extraServersJson`) using the URL in the contract table — Compose does not
start Meridian itself.

## Cluster settings the agent needs

Two per-cluster settings are not part of any install manifest and must be set
on the Meridian cluster record (Settings, or `PATCH /api/v1/clusters/{id}`)
before a bench trial can resolve:

- **Metrics profile.** `metrics-config.json` here is Meridian's profile, built
  from the series its Prometheus actually exports (no cAdvisor, so CPU and
  memory come from the process collectors). Without a profile the severity
  engine measures nothing, every incident is graded `UNKNOWN`, and every plan
  waits for a human. Send it as the cluster's `metrics_config` object.
- **Runbook source.** The Notion integration key and runbook database id
  (`notion_api_key`, `notion_database_id`), or the static `NOTION_API_KEY` /
  `NOTION_DATABASE_ID` in the edge `.env`. Without them the runbook search
  reports `source_unavailable`, and remediation escalates as "could not check
  the runbooks" rather than running a prescribed fix.
