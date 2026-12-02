# API image: python:3.12-slim + uv. Built from the repo root (see compose.yaml). No secrets are copied: fixtures and
# config are mounted read-only at runtime. The container always runs in offline mode (no Claude CLI inside).
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app/api
COPY api/pyproject.toml api/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY api/src ./src
RUN uv sync --frozen --no-dev

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data /app/fixtures /app/config \
    && chown app:app /data

ENV PATH=/opt/venv/bin:$PATH \
    LEAD_AGENT_MODE=offline \
    LEAD_AGENT_FIXTURES_DIR=/app/fixtures \
    LEAD_AGENT_SCORING_FILE=/app/config/scoring.yaml \
    LEAD_AGENT_DATA_DIR=/data

USER app
EXPOSE 8004
CMD ["uvicorn", "lead_agent.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8004"]
