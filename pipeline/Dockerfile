# Batch-job image, not a long-running service (ADR-0001: ingestion is
# offline/scheduled, never a network service the backend calls). Meant
# to be invoked via `docker compose run pipeline <command>`, not `up`.
# Python 3.10 matches pipeline/.python-version and CI; uv uses this image's
# interpreter and never downloads a second one (UV_PYTHON_DOWNLOADS=never).
FROM python:3.10-slim

# Pinned (same version as the local toolchain) so image builds do not drift
# with new uv releases.
RUN pip install --no-cache-dir uv==0.12.1

# The environment lives outside /app on purpose: docker-compose.yml
# bind-mounts the host's pipeline/ over /app (source edits apply without a
# rebuild), so a venv at /app/.venv would be hidden by -- and then
# overwrite -- the host's own macOS pipeline/.venv. UV_LOCKED makes every
# sync/run (build time and `uv run` at runtime) install exactly uv.lock and
# fail rather than re-resolve or rewrite the host's lockfile.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LOCKED=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-install-project

COPY . .
RUN uv sync --locked

CMD ["uv", "run", "python", "-m", "pitwall_pipeline.smoke"]
