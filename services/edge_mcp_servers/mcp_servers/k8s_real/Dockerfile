# Customer MCP Tool Server — Kubernetes (cluster queries)
FROM python:3.12-slim

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements
COPY mcp_servers/k8s_real/requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy server code
COPY mcp_servers/k8s_real/spec_view.py .
COPY mcp_servers/k8s_real/server.py .
COPY mcp_auth.py .
COPY mcp_runtime.py .
COPY relay_credentials.py .
COPY tenant_url.py .
COPY telemetry_target.py .
COPY k8s_target.py .

# Expose port
# Not root. The home folder is /tmp because this user can write nowhere else.
RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin sentinel
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1
USER 1000:1000

EXPOSE 3000

# Health check
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD curl -I http://127.0.0.1:3000 || exit 1

# Run server
CMD ["python", "server.py"]
