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

# Claude Code native binary for the local `bundled` image only, pinned. Checksums are copied from the release's manifest.json after
# verifying manifest.json.sig against Anthropic's release key 31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS claude
ARG TARGETARCH
ARG CLAUDE_CODE_VERSION=2.1.353
ARG CLAUDE_CODE_SHA256_AMD64=6c8bbf41f69362e84ab62bfc261cd6d191de8c8c004fe4c4a93774e4c08df399
ARG CLAUDE_CODE_SHA256_ARM64=c0a351036fc325af165946ea617f801764388bfa24adf211f778fcbcefb5b75c
RUN python - <<'PY'
import hashlib, os, sys, urllib.request
arch = os.environ["TARGETARCH"]
platform, want = {
    "amd64": ("linux-x64", os.environ["CLAUDE_CODE_SHA256_AMD64"]),
    "arm64": ("linux-arm64", os.environ["CLAUDE_CODE_SHA256_ARM64"]),
}[arch]
version = os.environ["CLAUDE_CODE_VERSION"]
url = f"https://downloads.claude.ai/claude-code-releases/{version}/{platform}/claude"
digest = hashlib.sha256()
with urllib.request.urlopen(url, timeout=120) as resp, open("/claude", "wb") as out:
    while chunk := resp.read(1 << 20):
        digest.update(chunk)
        out.write(chunk)
if digest.hexdigest() != want:
    sys.exit(f"claude {version} {platform}: sha256 {digest.hexdigest()} != {want}")
os.chmod("/claude", 0o755)
PY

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
