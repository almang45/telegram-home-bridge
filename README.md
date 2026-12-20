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

Status: M1 (bridge core). Long polling, allowlist, per-chat queues and the `echo` handler work;
the calorie (M2) and inventory (M5) handlers do not exist yet.

### Message flow

1. `getUpdates` long polling (no webhook, no inbound port), limited to `message` and
   `callback_query`. Edited messages are not requested: handlers have no edit semantics yet (M2),
   so an edit is neither a new message nor a correction. Each batch is written to the `core.db`
   inbox together with the next offset, so a crash never loses an update Telegram has already let
   go of.
2. Allowlist: unknown chats are dropped (the bot leaves unknown groups), unknown users and private
   chats from non-admins are dropped, all logged at WARNING without replying.
   A group upgraded to a supergroup gets a new chat id: the bot stays, logs `chat.migrated` with
   `old_chat_id`/`new_chat_id` at WARNING, and ignores the new id until `groups.yaml` lists it. The new id is stored in
   `core.db` (`migrated_chats`), so a restart before the config is updated does not make it leave.
3. Per-user token bucket for live traffic only (backlog from downtime and replayed inbox entries
   are never rate limited), then one serial queue per `(chat_id, thread_id)`; chats run in parallel.
   A full queue makes intake wait instead of dropping, so Telegram keeps holding later updates.
   An album (media group) arrives as one update per photo or file. The first part takes its
   place in the queue and later parts join it; once the worker picks the album up it waits until
   1.5 s pass without a new part (or 10 parts arrived). The window does not run out while intake
   waits for room in any chat's full queue, and starts over once intake moves again, so neither a
   full queue nor a long model call ahead of it splits it. The handler then sees one message with
   every photo and document and the first caption. All parts are completed in one transaction,
   and parts left in the inbox by a crash are merged again on replay. A part that reaches the bot
   more than 1.5 s after the previous one, with intake free, is handled as a message of its own.
   If the first part is rate limited, the album's later parts are dropped too, under the same
   window.
4. The handler runs with a timeout; a daily model-call cap per group is enforced before the API.
5. The update is marked processed *before* the reply is sent: a crash costs at most one reply,
   never a duplicate. Unfinished inbox entries are replayed in order on the next start; one that
   no longer parses is kept with `failed_at` set (dead letter), logged as `update.dead_lettered`
   with its `update_id`, and skipped.

On SIGTERM the bridge stops polling, starts no new queued message (those stay in the inbox and
replay on the next start), and gives in-flight messages `limits.shutdown_grace_s` to finish, then
closes the database. Exit codes: 0 clean stop, 78 bad config or rejected bot token, 1 runtime error.

`shutdown_grace_s` defaults to `message_timeout_s` (270 s), so a running model call completes
instead of being cancelled and billed again on replay. The service manager must wait longer than
that before SIGKILL: set `TimeoutStopSec=300` in the systemd unit (Quadlet: `[Service]` section,
M4), or `podman stop -t 300` / `podman run --stop-timeout 300` when running by hand. Podman's
default of 10 s would kill a busy bridge mid-call.

### Rolling back to an older image

Migrations only move forward, and an older image starts fine on a newer `core.db` (it ignores
columns and tables it does not know). Two of them change behaviour, so clean up first, with the
bridge stopped:

- `0004_inbox_dead_letter`: an image without it replays dead-lettered rows, fails on the first
  one and crash-loops. Delete them: `sqlite3 /data/core.db "DELETE FROM inbox WHERE failed_at IS
  NOT NULL"`.
- `0005_migrated_chats`: an image without it leaves a migrated supergroup on its next message.
  Put each `new_chat_id` from `SELECT * FROM migrated_chats` into `groups.yaml` before downgrading.

## Local development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12.

```sh
uv sync --locked
uv run pre-commit install   # installs pre-commit and commit-msg hooks
make lint test
make run                    # BRIDGE_DATA_DIR=./data
make build                  # container image via podman (CONTAINER=docker to override)
```

Run the image the way production does (`--read-only` keeps a tmpfs on `/tmp` for the heartbeat;
`podman healthcheck run <name>` fails once polling stalls):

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
| `BRIDGE_HEARTBEAT_FILE` | `/tmp/bridge-heartbeat` | Touched every poll cycle; read by the healthcheck |
| `BRIDGE_HEARTBEAT_MAX_AGE_S` | `90` | Healthcheck fails when the heartbeat is older |

Secrets come from Podman secrets or the environment; never commit them.

## CI

`.github/workflows/ci.yaml`: lint → test → build (amd64 + arm64) → scan (Trivy, gitleaks,
SonarCloud) → push to `ghcr.io/almang45/telegram-home-bridge` on `v*` tags only.
SonarCloud runs when repo variable `SONAR_ENABLED=true` and secret `SONAR_TOKEN` is set.
