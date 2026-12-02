# Alert receiver (spec.md §2, §6.5). Build context: the repository root, so
# the image installs the `alert-receiver` dependency group from the root
# uv.lock (spec.md §14). Every base image is pinned by tag and digest (S1).
# The context is limited by Dockerfile.dockerignore next to this file.

FROM ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff AS uv

FROM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /src
COPY pyproject.toml uv.lock ./
# Exact versions and hashes from uv.lock; --frozen fails instead of re-resolving.
RUN uv sync --frozen --only-group alert-receiver --python /usr/local/bin/python3

FROM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70
COPY --from=build /opt/venv /opt/venv
COPY monitoring/src /app/src
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER nobody
EXPOSE 8000
CMD ["uvicorn", "--factory", "alert_receiver.api:create_app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
