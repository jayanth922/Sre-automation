# Executor MCP Server

The **write** counterpart to the read-only `k8s_real` server. This is where the
agent's ACT phase becomes real cluster operations. It exposes a narrow,
allow-listed set of remediation tools over MCP (SSE), published on host port
**4005**.

## Tools

| Tool | Effect | `kubectl` equivalent |
| --- | --- | --- |
| `executor_health` | Connectivity + safety envelope; given `namespace`, also its allow-list status and a SelfSubjectAccessReview for each write call there (writes nothing) | — |
| `restart_deployment` | Rolling restart, only on `expected_template_hash` | `kubectl rollout restart deployment/<n>` |
| `scale_deployment` | Scale from `expected_replicas` to N (≥ floor) | `kubectl scale deployment/<n> --current-replicas=M --replicas=N` |
| `patch_resource_limits` | Set container mem/cpu limits, only on `expected_template_hash` | `kubectl set resources ...` |
| `get_deployment_config` | Read-only: replicas, env, limits per container | `kubectl get deployment/<n> -o yaml` |
| `patch_deployment_env` | Upsert literal env vars, only on `expected_template_hash` | `kubectl set env ...` |
| `get_rollout_state` | Read-only: revision history by pod-template-hash | `kubectl rollout history deployment/<n>` |
| `rollback_deployment` | Restore the ReplicaSet named by `to_template_hash`, only if the deployment is still on `expected_template_hash` | none (`rollout undo --to-revision` without its renumbering, plus a precondition) |
| `get_pod_state` | Read-only: a pod's UID, phase, owner, readiness | `kubectl get pod/<n> -o yaml` |
| `recreate_pod` | Delete the pod with `expected_uid`; controller recreates it | `kubectl delete pod/<n>` |

## Safety model (defense in depth)

The agent-side Policy Gate already decides whether an action may run
autonomously (severity × reversibility). This server enforces a **second,
independent** envelope that the LLM cannot widen:

- **Dry-run by default.** Every tool takes `dry_run` (default `true`). Dry-run
  maps to the Kubernetes API server-side dry-run (`dryRun=All`) — the apiserver
  validates but persists nothing.
- **Guardrails** (`guardrails.py`, operator-owned env vars):
  - Only the namespace saved for the cluster; with none saved, every write is
    refused.
  - `EXECUTOR_MIN_REPLICAS` (default `1`) — refuse scale below the floor
    (scale-to-0 / outage guard).
  - Action allow-list: `restart`, `scale`, `rollback`, `patch_resource_limits`,
    `patch_deployment_env`, `recreate_pod`, and the three reads.
  - Every write names the state it was approved against, or is refused:
    restart and both patches a pod-template-hash, scale the replica count it
    scales from, recreate_pod the pod's UID.
  - A rollback must name both template hashes; a relative "undo to the
    previous revision" is refused. At write time the server re-reads the
    deployment: already on the target → no write; on the expected template →
    JSON patch with a `test` on `resourceVersion`; anything else →
    `STATE_DRIFT`, nothing written (`rollout.py`).
  - The other writes follow the same re-read/decide/compare-and-swap loop
    (`preconditions.py`): restart and the patches test `resourceVersion`
    after checking the template; scale tests `/spec/replicas` itself; the
    pod delete sends the UID as its own precondition. A write whose end
    state already holds returns `ALREADY_AT_TARGET` without writing.
- **Least-privilege RBAC.** The token saved for a cluster needs only `patch`/`get` on
  `deployments` (scale is a guarded patch, so no `deployments/scale`), `list`
  on `replicasets` (rollout history), and `delete`/`get` on `pods`, in the
  workload namespace. Do not give it cluster-admin.

## Configuration

- `HOST` / `HTTP_PORT` — bind address / port (container listens on 3000).
- The Kubernetes API server, token, CA certificate and namespace are saved for the cluster in the dashboard and sent with each call.
  This server has no Kubernetes access of its own.
- `EXECUTOR_MIN_REPLICAS` — scale floor.

## Run

Built as the `mcp-executor` service by [`../../docker-compose.yaml`](../../docker-compose.yaml):

```bash
cd services/edge_mcp_servers
docker compose up -d --build mcp-executor
```

The agent discovers it via `MCP_EXECUTOR_URI` (e.g. `http://localhost:4005/sse`).
