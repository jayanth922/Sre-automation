# =============================================================================
# Platform API Server — SRE Agent Control Plane + AI Brain
# =============================================================================
# Runs the FastAPI server, LangGraph agent, and Alembic migrations.
# All AI reasoning (LLM calls, OODA loop) happens in this container.
#
# Build context: project root (../..)
#   docker build -f infra/local/Dockerfile -t sre-platform-api .
# =============================================================================

FROM python:3.12-slim-bookworm@sha256:782412e85d0f0984994c290652577d4018aff08145c85b262bb63dc0c7522254

# Release builders pass the source revision. An omitted/unknown value is kept
# explicit so run manifests become non-comparable instead of inventing a SHA.
ARG SENTINEL_CODE_SHA=unknown

WORKDIR /app

# Install system deps (wget for healthcheck, git for pip installs)
RUN apt-get update && apt-get install -y --no-install-recommends wget git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "uv==0.6.14"

# Copy dependency manifest and install
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra temporal --extra anthropic

# The spend guard and the context budget count tokens with tiktoken's
# cl100k_base. tiktoken downloads it on first use, unless importing LiteLLM has
# already pointed it at LiteLLM's bundled copy, so which happens depends on
# import order. Bake it in so a pod needs no egress to price a call, and never
# prices one with the character fallback because blob storage was unreachable.
ENV TIKTOKEN_CACHE_DIR=/app/.cache/tiktoken
RUN /app/.venv/bin/python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

# The Temporal client/worker SDK comes from the locked `temporal` extra above.
# This image doubles as the sandbox workflow worker (see
# infra/helm/sentinel/templates/temporal-worker.yaml), so both entrypoints use
# exactly the same SDK build.

# Copy application code — only platform-relevant modules.
# PYTHONPATH must be set *before* the preflight below, not with the runtime
# environment further down: the PR #56 move to `src/` left the import root
# declared after the two RUN steps that import from it, so every rebuild of
# this image died at `No module named 'sre_agent'`. Nothing caught it because
# the running containers predate the refactor -- an image that is never
# rebuilt cannot fail to build.
ENV PYTHONPATH="/app/src"

COPY src/sre_agent/ ./src/sre_agent/
COPY src/backend/   ./src/backend/
COPY alembic.ini ./

# Freeze the exact Python runtime copied into this image, then prove the
# shared API/Temporal-worker imports are complete while the image is built.
# Both entrypoints re-run the same check before accepting work.
RUN SENTINEL_CODE_SHA="${SENTINEL_CODE_SHA}" \
    /app/.venv/bin/python -m sre_agent.runtime_preflight \
    --write-manifest /app/.sentinel-runtime.json
RUN SENTINEL_CODE_SHA="${SENTINEL_CODE_SHA}" \
    SENTINEL_RUNTIME_MANIFEST=/app/.sentinel-runtime.json \
    /app/.venv/bin/python -m sre_agent.runtime_preflight --role worker

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SENTINEL_CODE_SHA=${SENTINEL_CODE_SHA} \
    SENTINEL_RUNTIME_MANIFEST=/app/.sentinel-runtime.json

LABEL org.opencontainers.image.revision=${SENTINEL_CODE_SHA}

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD wget --quiet --tries=1 --spider http://localhost:8080/ping || exit 1

CMD ["uv", "run", "uvicorn", "sre_agent.agent_runtime:app", "--host", "0.0.0.0", "--port", "8080"]
