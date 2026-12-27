# Customer MCP Tool Server — Loki (Log queries)
FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y curl \
    && rm -rf /var/lib/apt/lists/*

COPY mcp_servers/loki_real/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY mcp_servers/loki_real/server.py .
COPY mcp_auth.py .
COPY mcp_runtime.py .
COPY relay_credentials.py .
COPY tenant_url.py .
COPY telemetry_target.py .

# Not root. The home folder is /tmp because this user can write nowhere else.
RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin sentinel
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1
USER 1000:1000

EXPOSE 3000

CMD ["python", "server.py"]
