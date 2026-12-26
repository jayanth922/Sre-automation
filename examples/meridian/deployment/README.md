# Meridian reference-client overlay
#
# Meridian is an **optional example client**, not part of the generic Sentinel
# platform. Base installs (`infra/k8s`, Helm `values.yaml`, edge Compose) must
# run without Meridian. Apply this overlay only when the Meridian shop/workload
# namespace is actually deployed.

## Contract

| Concern | Value |
| --- | --- |
| Workload namespace | `meridian` |
| Executor allowlist | `meridian` only |
| RBAC Role scope | Role/RoleBinding in namespace `meridian` |
| Platform namespace | unchanged (`sentinel`) |

Prerequisites (outside this repo):

1. Meridian workloads running in namespace `meridian`.
2. Sentinel already installed (Helm or `infra/k8s`).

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

This patches the base RBAC only; it does not reinstall datastores.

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
  (`notion_api_key`, `notion_database_id`). Without them the runbook search
  reports `source_unavailable`, and remediation escalates as "could not check
  the runbooks" rather than running a prescribed fix.
