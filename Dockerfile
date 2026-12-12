# syntax=docker/dockerfile:1.7
# The RCA agent: one image for the API (default command) and the worker (`arq rca.worker.WorkerSettings`).
# Build: docker build -t rca-agent:dev .   Run as uid 10001 with a read-only root filesystem; writable
# paths are /data (repo checkouts, parser data), /app/logs and /tmp, mounted as volumes.

ARG PYTHON=python:3.12-slim-bookworm

# --- build: dependencies, then the project, into /app/.venv ----------------------------------
FROM ${PYTHON} AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.18 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
# Dependencies first: this layer is rebuilt only when the lock file changes.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-project
COPY pyproject.toml uv.lock alembic.ini ./
COPY migrations ./migrations
COPY src ./src
# Installed in place (as in development), so the package finds its templates, static files and
# migrations under /app, and the project root (rca.config.PROJECT_ROOT) is /app.
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev
# The code parser (settings.parser_bin), in its own environment so its dependencies can't clash.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv /opt/parser && VIRTUAL_ENV=/opt/parser uv pip install "code-review-graph==2.4.0"

# --- runtime: no compilers, no uv, no root ----------------------------------------------------
FROM ${PYTHON}
# git: repo sync and the history tools; tini: forwards signals so shutdowns are graceful.
RUN apt-get update && apt-get install -y --no-install-recommends git tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin rca \
    && mkdir -p /data /app/logs && chown rca:rca /data /app/logs
COPY --from=build /opt/parser /opt/parser
COPY --from=build /app /app
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    ENV=prod \
    PARSER_BIN=/opt/parser/bin/code-review-graph \
    REPO_CACHE_DIR=/data/repos \
    GRAPH_CACHE_DIR=/data/graphs \
    HF_HOME=/data/models
WORKDIR /app
USER 10001:10001
EXPOSE 8000
LABEL org.opencontainers.image.title="rca-agent" org.opencontainers.image.source="https://github.com/harshPareek-git/log-rca-agent"
ENTRYPOINT ["tini", "--"]
CMD ["uvicorn", "rca.api.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--proxy-headers"]
