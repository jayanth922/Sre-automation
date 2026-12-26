# Edge MCP services

These services expose infrastructure evidence and tightly controlled mutation
tools through the Model Context Protocol. They do not contain the reasoning
loop; `src/sre_agent` selects and calls them.

The local stack includes Kubernetes, Prometheus, Loki, GitHub read, Notion
runbooks, Kubernetes executor, GitHub execution, and sandbox services. Each
server has an independent Dockerfile under [`mcp_servers/`](mcp_servers/).

## Local use

```bash
cp services/edge_mcp_servers/.env.example services/edge_mcp_servers/.env
bash services/edge_mcp_servers/start.sh
```

The main `scripts/dev/start.sh` helper performs this setup automatically.

The servers speak MCP over Streamable HTTP at `/mcp`, without sessions: each
request stands alone and carries the credentials of the cluster it is for. Every
request also needs that server's own bearer token. The start scripts derive one
per server from the platform's `MCP_SERVICE_TOKEN`, so a token taken from one
server opens no other. Published local ports bind to loopback, and the
containers run without root or Linux capabilities.

Each tool is labelled read-only or able to change things, and a server does not
start with an unlabelled tool. A tool that fails answers with `isError`.
`mcp_runtime.py` holds these rules for all eight servers. Cluster credentials, GitHub credentials, and Notion
credentials can be relayed per tenant and cluster; process-level values are
single-tenant fallbacks.

Read operations and mutations are separated. Executor and GitHub-write tools
validate their own allowlists and guardrails, while the control plane's
mutation gateway remains the authoritative final authorization boundary.

Stop the services with `bash services/edge_mcp_servers/stop.sh`. An opt-in live
connectivity check is available at `scripts/smoke/mcp_servers.py`; it may make
paid model calls and is not part of default verification.

A sample target cluster lives under [`examples`](../../examples/).
