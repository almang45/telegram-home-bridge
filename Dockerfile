# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:0.12.18@sha256:3adc3706091ce7c2fe595e669628caedd6d951551b92b258b7e7dbe06d9440bc AS uv

FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# Claude Code native binary for the local `bundled` image only; version and SHA-256 are pinned in
# the script, which the deploy host reuses on top of the published runtime image.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS claude
COPY scripts/install_claude.py /install_claude.py
RUN python /install_claude.py /claude

FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS runtime
ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=unknown
LABEL org.opencontainers.image.title="telegram-home-bridge" \
      org.opencontainers.image.description="Telegram bot bridge routing household chats to handlers" \
      org.opencontainers.image.source="https://github.com/almang45/telegram-home-bridge" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

# Fixed UID/GID so Quadlet volume ownership is predictable across hosts.
RUN groupadd --gid 10001 bridge \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin bridge \
 && install -d -o 10001 -g 10001 -m 0750 /data

COPY --from=builder /app/.venv /app/.venv
# Installer only, no binary: deploy/bundled/Containerfile runs it to build `bundled` on the host.
COPY scripts/install_claude.py /usr/local/libexec/tg-bridge/install_claude.py
WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PTB_TIMEDELTA=1 \
    BRIDGE_DATA_DIR=/data

USER 10001:10001
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD ["bridge-healthcheck"]
ENTRYPOINT ["bridge"]

# Local image only (`make build`): the Claude Code binary is Anthropic's proprietary software and
# must not be redistributed, so CI builds, scans and publishes `--target runtime`, which never
# builds the `claude` stage.
FROM runtime AS bundled
COPY --from=claude /claude /usr/local/bin/claude
