# Agent engineering: what is used, what is skipped, and why

Checked against published work and specs up to December 2026. A technique is here
because it changes what the agent gets right, spends or is allowed to do, and each
row names the code that does it. Nothing below is a benchmark result: those are in
[AI results](../ai/AI_RESULTS.md).

## In use

| Practice | How Sentinel does it | Where |
| --- | --- | --- |
| Tools over MCP | Streamable HTTP without sessions, every tool labelled read or write, failures returned as MCP errors, one token per server | `services/edge_mcp_servers/mcp_servers/mcp_runtime.py` |
| Agents asking agents | A2A 1.0 server with a public agent card and signed-in requests: a peer can ask for an investigation and follow it, never approve or steer it | `src/sre_agent/a2a_server.py` |
| Supervisor and specialists | Five specialists, each with only its own read-only tools, run side by side; only the supervisor compares them | `config/agent_config.yaml`, `supervisor.py` |
| Grounded answers | Each source a diagnosis cites is looked up in the recorded tool calls. Each one not found is marked on the incident page; if none is found, a live change waits for a person | `evidence_grounding.py`, `act_phase.py` |
| Untrusted input | Alerts, logs, runbooks and tool results are wrapped as evidence and never read as instructions | `prompt_guard.py` |
| Control outside the model | Fixed code decides whether a change may run, binds it to the state it was approved for, and records it | `policy_gate.py`, `mutation_gateway.py`, `write_preconditions.py` |
| Overlapping incidents | Two open incidents cannot change the same workload within 15 minutes | `mutation_gateway.py` |
| Context kept small | Tool output is stripped before it is cut, model turns are capped, prompts are cached | `investigation_limits.py`, `model_router.py` |
| Durable runs | Checkpoints and human interrupts in LangGraph, long work in Temporal | `graph_builder.py`, `incident_remediation_workflow.py` |
| Bounded spend | The worst case is reserved before each call, per incident and per day | `spend_guard.py` |
| Tracing | OpenTelemetry `gen_ai` spans for the workflow, each agent, each model call and each tool | `tracing.py`, `trace_evidence.py` |
| Evaluation | Recorded runs replayed in CI, seeded faults judged by Prometheus, a single-agent arm to test whether many agents help, two faults at once | `evals/benchmarks/` |

## Skipped on purpose

| Technique | Why not |
| --- | --- |
| Tool search (load tools on demand) | It pays off with dozens of tools in one context. The most any specialist holds is nine |
| Programmatic tool calling (the model writes code that calls tools) | It needs a sandbox running model-written code. Calls here are few, and each must stay a separate, checkable record |
| Asking other agents over A2A | Their cards and answers are text an attacker can write, and no peer exists that knows something Sentinel cannot read itself |
| A2A push notifications and signed cards | Peers can stream or poll. Push would make Sentinel call addresses a peer chose |
| MCP SDK 2.x | `langchain-mcp-adapters` still requires 1.x. The servers already keep no session, so the move is small |
| Agents talking to each other | The owner's design: specialists report, the supervisor reasons |

## OWASP Top 10 for Agentic Applications (2026)

| Risk | What limits it here | What is left |
| --- | --- | --- |
| ASI01 Goal hijack | Evidence wrapping; approval state never comes from text | Pattern matching misses new wording. The policy gate is the real limit |
| ASI02 Tool misuse | Investigators have no write tools, and a tool labelled as a write is refused during an investigation; fixes come only from runbooks | A read can still be wasteful, up to the turn cap |
| ASI03 Identity and privilege | A token per tool server, a token per cluster for peers, only admins approve | Tokens are long-lived; there are no per-run credentials |
| ASI04 Supply chain | Locked dependencies, images built in CI with an SBOM and signed provenance, deployed by verified digest | The model provider is trusted |
| ASI05 Code execution | The model's output is never run as code | GitHub changes run `git` and `gh` with fixed arguments |
| ASI06 Memory poisoning | Only a fix that ran and was verified is remembered as a success; memory is per tenant and read as untrusted | A wrong lesson from a real recovery can persist until someone clears the store |
| ASI07 Communication between agents | Peers sign in, their text is cleaned, they reach only their own requests | Cards are not signed; trust rests on TLS |
| ASI08 Cascading failures | Spend limits, a kill switch, one incident at a time per workload | Two incidents on different workloads can still affect each other |
| ASI09 Misplaced human trust | The approval shows evidence, sources not found in the record and the exact change | A person can still approve without reading |
| ASI10 Rogue agent | Fixed code around every write, a full audit trail, an emergency lock | The audit trail is ordinary database rows, so a database admin could change it |

## Sources

- [OWASP Top 10 for Agentic Applications 2026](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/)
- [OpenTelemetry agent spans](https://opentelemetry.io/docs/specs/semconv/gen-ai/gen-ai-agent-spans/)
- [Free to Look, Free to Reason](https://arxiv.org/abs/2610.35767): single agent against many
- [SRE-Marathon](https://arxiv.org/abs/2609.33023): overlapping faults
- [Study of agent trajectories](https://arxiv.org/abs/2608.21310): claims the record does not support
- [Attacks through A2A cards](https://arxiv.org/abs/2611.18887)
- [Google SRE on AI in operations](https://sre.google/resources/practices-and-processes/ai-engineering-reliable-operations/)
