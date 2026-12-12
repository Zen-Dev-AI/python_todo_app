# syntax=docker/dockerfile:1.10
#
# One Dockerfile, two images:
#   docker build --target api    -t todo-api .     (~250 MB: no Docling)
#   docker build --target worker -t todo-worker .  (several GB: Docling, torch, models)
#
# Each image is built in a "build" stage that has uv, then copied into a slim
# runtime stage with only the virtualenv and the files needed at runtime.

ARG PYTHON_IMAGE=python:3.14-slim-trixie

FROM ghcr.io/astral-sh/uv:0.13 AS uv

# --- shared build settings ---------------------------------------------------
FROM ${PYTHON_IMAGE} AS build-base
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app

# --- API build: no `parsing` extra --------------------------------------------
FROM build-base AS build-api
# Dependencies first, in their own layer: it's rebuilt only when the lockfile
# changes, not on every code change.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=packages/action_items/pyproject.toml,target=packages/action_items/pyproject.toml \
    uv sync --frozen --no-dev --no-install-workspace
COPY . /src
RUN --mount=type=cache,target=/root/.cache/uv \
    cd /src && uv sync --frozen --no-dev --no-editable

# --- Worker build: with Docling and CPU-only torch -----------------------------
FROM build-base AS build-worker
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=packages/action_items/pyproject.toml,target=packages/action_items/pyproject.toml \
    uv sync --frozen --no-dev --no-install-workspace --extra parsing
COPY . /src
RUN --mount=type=cache,target=/root/.cache/uv \
    cd /src && uv sync --frozen --no-dev --no-editable --extra parsing

# --- runtime base ---------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TODO_APP_ROOT=/app \
    TODO_STORAGE_DIR=/data/uploads
# A fixed, unprivileged user. The uploads directory exists in the image so a
# fresh named volume inherits its ownership.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
 && mkdir -p /data/uploads && chown -R app:app /data
WORKDIR /app
COPY alembic.ini ./
COPY migrations ./migrations

# --- API image ------------------------------------------------------------------
FROM runtime AS api
COPY --from=build-api /app/.venv /app/.venv
USER app
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status != 200)"]
CMD ["uvicorn", "--factory", "todo_app.entrypoints.api.app:create_app", \
     "--host", "0.0.0.0", "--port", "8000", "--workers", "4", \
     "--no-access-log", "--proxy-headers", "--timeout-graceful-shutdown", "20"]

# --- Worker image ---------------------------------------------------------------
FROM runtime AS worker
# Docling's layout and table models come from Hugging Face. Download them at
# build time, into a fixed path, and forbid downloads at runtime: workers start
# without network access to Hugging Face and always run the same model files.
ENV HF_HOME=/opt/hf
COPY --from=build-worker /app/.venv /app/.venv
COPY docker/warm_docling.py /tmp/warm_docling.py
RUN python /tmp/warm_docling.py && rm /tmp/warm_docling.py && chmod -R a+rX /opt/hf
ENV HF_HUB_OFFLINE=1
USER app
CMD ["celery", "-A", "todo_app.entrypoints.worker", "worker", "-Q", "parse", \
     "--concurrency", "2", "--max-tasks-per-child", "50", "--loglevel", "INFO"]
