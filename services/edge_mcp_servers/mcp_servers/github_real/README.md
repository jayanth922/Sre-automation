# GitHub MCP Server

This service exposes repository intelligence over MCP using the PyGithub client. It lets the agent inspect commits and pull requests and correlate code changes with incidents.

## Responsibilities

- Read the repository saved for the cluster, with the cluster's own token.
- Serve commit and pull-request tools through FastMCP.
- Provide code-change context when the investigation points toward a deploy or regression.

## Why It Exists

The incident workflow needs code-change context when a regression is suspected. This server gives the agent a direct way to inspect recent code history without hard-coding GitHub calls into the platform runtime.

It is especially useful when the supervisor decides that an incident may be caused by a recent release, because the GitHub evidence can be correlated with metrics and logs in the same turn.

## Configuration

- The repository (`owner/repo`) and token are saved for the cluster in the dashboard and sent with each call.
- `HTTP_PORT` defaults to `3000`.
- `HOST` defaults to `0.0.0.0`.

## Operational Notes

- With no repository or token saved for the cluster, the tools say so and read nothing.
- The tools exposed here are meant to support incident correlation, not full repository management.

## Related Docs

- [../README.md](../README.md)
- [../../README.md](../../README.md)