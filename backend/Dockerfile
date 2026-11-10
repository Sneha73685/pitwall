# Development image: hot-reload via uvicorn, source mounted as a volume
# by docker-compose.yml. Not a production image (see docs/architecture.md
# open item on deployment storage; production packaging is M7 work).
# Python 3.10 matches backend/.python-version and CI; uv uses this image's
# interpreter and never downloads a second one (UV_PYTHON_DOWNLOADS=never).
FROM python:3.10-slim

# Pinned (same version as the local toolchain) so image builds do not drift
# with new uv releases.
RUN pip install --no-cache-dir uv==0.12.1

# The environment lives outside /app on purpose: docker-compose.yml
# bind-mounts the host's backend/ over /app (hot reload), so a venv at
# /app/.venv would be hidden by -- and then overwrite -- the host's own
# macOS backend/.venv. UV_LOCKED makes every sync/run (build time and
# `uv run` at runtime) install exactly uv.lock and fail rather than
# re-resolve or rewrite the host's lockfile.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LOCKED=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-install-project

COPY . .
RUN uv sync --locked

EXPOSE 8000

CMD ["uv", "run", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
