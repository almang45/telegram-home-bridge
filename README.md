# telegram-home-bridge

Telegram bot bridge for the household. Each Telegram chat is routed by `chat_id` to a handler:
first calorie tracking from food photos (Anthropic Messages API), later inventory.

## Architecture

```
Telegram ──> bridge (router: chat_id -> handler) ──> handlers/ (calorie, inventory, ...)
                                                 └─> storage/ (SQLite under /data)
```

- `src/bridge/core/` – routing, config, logging
- `src/bridge/handlers/` – one module per feature
- `src/bridge/storage/` – persistence
- Runs as a rootless Podman Quadlet container (amd64 SteamOS, arm64 Raspberry Pi), read-only root
  filesystem, state only in `/data`.

Status: M1 in progress. The entrypoint validates config, migrates `core.db` and waits for SIGTERM;
Telegram polling and routing follow in the next PR.

## Local development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12.

```sh
uv sync --locked
uv run pre-commit install   # installs pre-commit and commit-msg hooks
make lint test
make run                    # BRIDGE_DATA_DIR=./data
make build                  # container image via podman (CONTAINER=docker to override)
```

Run the image the way production does:

```sh
podman run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  -v bridge-data:/data telegram-home-bridge:dev
```

## Configuration

Copy `config/groups.example.yaml` to `config/groups.yaml` (git-ignored) and fill in real ids.
The file is validated at start (unique `chat_id`/`thread_id`, registered handler, `db` under the
data dir, known `tz`); any error is logged with the offending field and the process exits 78.

| Variable | Default | Purpose |
|----------|---------|---------|
| `BRIDGE_DATA_DIR` | `/data` | Writable state directory (SQLite, healthcheck probe) |
| `BRIDGE_CONFIG_FILE` | `config/groups.yaml` | Routing config, relative to the working directory |
| `TELEGRAM_BOT_TOKEN` | – | Bot token from BotFather (required) |
| `ANTHROPIC_API_KEY` | – | Anthropic Messages API key (required) |

Secrets come from Podman secrets or the environment; never commit them.

## CI

`.github/workflows/ci.yaml`: lint → test → build (amd64 + arm64) → scan (Trivy, gitleaks,
SonarCloud) → push to `ghcr.io/almang45/telegram-home-bridge` on `v*` tags only.
SonarCloud runs when repo variable `SONAR_ENABLED=true` and secret `SONAR_TOKEN` is set.
