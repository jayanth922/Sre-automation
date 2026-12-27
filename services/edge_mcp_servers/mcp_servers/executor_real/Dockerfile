# Customer MCP Tool Server — Executor (cluster mutations: restart/scale/patch/rollback)
FROM python:3.12-slim

WORKDIR /app

# curl for the healthcheck. No kubectl: every tool, rollback included, goes
# through the Kubernetes API client.
RUN apt-get update && apt-get install -y curl \
    && rm -rf /var/lib/apt/lists/*

COPY mcp_servers/executor_real/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY mcp_servers/executor_real/guardrails.py .
COPY mcp_servers/executor_real/rollout.py .
COPY mcp_servers/executor_real/preconditions.py .
COPY mcp_servers/executor_real/server.py .
COPY mcp_auth.py .
COPY mcp_runtime.py .
COPY relay_credentials.py .
COPY tenant_url.py .
COPY telemetry_target.py .
COPY k8s_target.py .

# Not root. The home folder is /tmp because this user can write nowhere else.
RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin sentinel
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1
USER 1000:1000

EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD curl -I http://127.0.0.1:3000 || exit 1

CMD ["python", "server.py"]
