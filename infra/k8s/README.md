# Kubernetes manifests

The base manifests deploy Sentinel into the `sentinel` namespace without a
bundled target workload or Meridian-specific defaults. They include the API,
worker, console, Postgres, Redis, Qdrant, MCP services, network policy, and
separate observer/actuator RBAC.

For a local cluster:

```bash
bash infra/k8s/install.sh
kubectl -n sentinel get pods -w
kubectl -n sentinel port-forward svc/sentinel-web 3002:3000
```

The console forwards `/api`, `/auth` and `/ws` to the API in-cluster, so the
console's port-forward is all the browser needs.

`install.sh` generates the ignored `infra/k8s/secret.yaml` when it is missing.
Back it up with the database. Anthropic is the
only supported model provider.

The tool servers have no Kubernetes identity of their own; each call uses the API
server, token and CA certificate saved for its cluster in the dashboard. To
connect the cluster Sentinel runs in, create a token for `sentinel-observer`
(read only) or `sentinel-actuator` (read and change, in one namespace):

```bash
kubectl -n sentinel create token sentinel-actuator --duration=8760h
```

For remote clusters, publish the images to a reachable registry and update the
manifest image references. Remove the installation with:

```bash
bash infra/k8s/install.sh --down
```

Validate the base manifests with
`bash scripts/ci/check_no_meridian_defaults.sh` and
`bash scripts/ci/check_kustomize.sh`.
