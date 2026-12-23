# telegram-home-bridge

Telegram bot bridge for the household. Each Telegram chat is routed by `chat_id` to a handler:
first calorie tracking from food photos (Claude via the Claude Code CLI), later inventory.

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

Status: M2 (calorie MVP). Long polling, allowlist, per-chat queues, the `echo` handler and the
`calorie` handler work; the inventory handler (M5) does not exist yet.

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
   Button presses (`callback_query`) skip the queue and are answered at once, so a press never
   waits behind a model call; they only touch the handler's own database.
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
that before SIGKILL: the Quadlet unit sets `StopTimeout=300` and `TimeoutStopSec=330`
([docs/deploy-steamos.md](docs/deploy-steamos.md)); use `podman stop -t 300` /
`podman run --stop-timeout 300` when running by hand. Podman's
default of 10 s would kill a busy bridge mid-call.

### Rolling back to an older image

Policy: **release N runs on the schema of release N+1**, so the previous image is always a safe
rollback target (automatic rollback: [docs/deploy-steamos.md](docs/deploy-steamos.md)).

- Migrations are additive only: new tables, new columns (nullable or with a `DEFAULT`), new
  indexes. Never `DROP`, `RENAME` or another `ALTER TABLE` form; removing something takes two
  releases (stop using it, then drop it once the release that still reads it is gone).
  `UNIQUE`, `CHECK`, `REFERENCES`, triggers and data rewrites (`UPDATE`, `DELETE`) can make the
  previous release's writes fail too: a new migration may use them only with a
  `-- rollback-safe: <why>` line saying why the previous release is not affected.
  `test_migrations_are_additive` fails on any other statement. Migrations shipped before this
  rule carry their reason in `_GRANDFATHERED` in `tests/test_storage.py` instead.
- A released migration is never edited: a database that ran it never runs it again.
  `test_shipped_migrations_are_never_edited` pins the sha256 of every shipped file; add new
  files to `_SHIPPED_SHA256` when they are released.
- Repository code names its columns, so extra ones are ignored. Every repository test also runs
  on a "next release" schema with a new column on each table and a new table
  (`tests/next_release.py`).
- An image that finds a `schema_version` newer than its own migrations does not fail or migrate:
  it logs `schema.newer_than_code` (WARNING, with `version` and `known`) and runs.
- Rolling back further than one release is not covered by the policy: check each migration in
  between first.

An older image starts fine on a newer `core.db`. Two existing migrations change behaviour, so
clean up first, with the bridge stopped:

- `0004_inbox_dead_letter`: an image without it replays dead-lettered rows, fails on the first
  one and crash-loops. Delete them: `sqlite3 /data/core.db "DELETE FROM inbox WHERE failed_at IS
  NOT NULL"`.
- `0005_migrated_chats`: an image without it leaves a migrated supergroup on its next message.
  Put each `new_chat_id` from `SELECT * FROM migrated_chats` into `groups.yaml` before downgrading.

## Calorie handler

A group with `handler: calorie` logs meals per person from a photo, an album or a text such as
`nasi goreng 1 piring, telur ceplok 1`.

- Exactly one model call per message or album (`claude-sonnet-5-5` unless the group sets
  `model`). The model returns structured fields only: an intent from a closed enum
  (`log_meal` or `out_of_scope`), items with grams, kcal and macros, a confidence and a
  clarifying topic. Every reply is written by code from those fields; `out_of_scope` always
  gets the same fixed text. Item names and assumptions are the only model strings shown, as
  single-line data capped at 60/120 characters, and replies are sent as plain text.
- The reply lists the items, total, macros, assumptions, today's total in the user's time zone
  and what is left of the daily target, with **Simpan / Koreksi / Batal** buttons. Only the
  person who sent the meal can press them; the message is edited afterwards so they are gone.
  Batal soft-deletes the meal; Koreksi only explains how to correct (below) and keeps it.
- **Correction:** a text reply to the bot's meal message (e.g. `nasinya cuma 100g`) re-estimates
  that meal with one model call from its stored items plus the reply as data; the photo is not
  downloaded or sent again. The same row is updated and saved, its old values are appended to
  `meals.history`, and the bot message is edited (header "Dikoreksi", new day total). Only the
  meal's owner can correct it; `out_of_scope` or a model error leave the meal unchanged with the
  usual fixed reply, and a low confidence leaves it unchanged and asks for another reply to the
  meal message. A photo reply, a reply to a cancelled meal, or a reply to any other message, is
  logged as a new meal.
  Meals nobody confirms are saved after `auto_confirm_after_min`; a meal whose reply never
  reached the chat is dropped instead, and never counts in "Hari ini" (a replay after a crash
  offers it again with fresh buttons). Auto-confirm only touches meals of the group's current chat. A button only works on
  the message it was sent with. On shutdown a running auto-confirm finishes and sends its edits.
- Below `min_confidence` (or with no recognisable food) nothing is saved; the bot asks a fixed
  question about the portion, the dish or how it was cooked.
- Photos are fetched into memory only (largest Telegram size under `photo_max_side_px`, at most
  10 MiB, JPEG/PNG/WebP, decompression-bomb check), re-encoded as JPEG without EXIF and never
  written to disk; only the Telegram `file_id` is stored. Other files get a clear rejection.
- Data lives in the group's own `db` file (required, one per group): `users` (target and time
  zone, created on the first message with `daily_target_kcal` and the group's `tz`), `meals`
  and `presets`. The handler has no access to `core.db` or other handlers' files.

### Daily recap

At `calorie.recap_at` (default `"21:00"`, the group's `tz`; `null` turns it off) the bot posts
one message to the group: per user still in `allowed_users` the day's total against their target (sisa/lebih), macros
and the number of meals; a user without meals gets a one-line reminder, and a day nobody logged
gets a short reminder instead of an empty recap. No model call. The job checks every minute
for the latest due day (today after `recap_at`, else yesterday) and records it in `recaps`
once the message reached the chat: a machine that was off at recap time sends that recap once
on its first check after start, a restart never sends it again, and a failed send is retried
on the next check. Only the latest due day is caught up. On the very first check (no recap
recorded yet) the latest due day is only marked as sent, so a fresh install never posts a recap
for a day it was not running. If the bot was removed from the group (Forbidden) the recap is
retried every minute, but the failure is logged at most once a day per chat.

### Commands

Answered from the group's database only, never with a model call. At start the bot registers
them with `setMyCommands` scoped to each calorie group's chat (a failure is logged and the bot
runs on without the menu). Any other `/command` gets the fixed out-of-scope reply; a command
addressed to another bot (`/today@other_bot`) is ignored.

| Command | Effect |
|---|---|
| `/today` | Today's meals (time, items, kcal), total, macros and what is left of the target |
| `/week` | Total per day for the last 7 days in the user's time zone; the average counts only days with a meal |
| `/target <kkal>` | Sets the sender's daily target, 1000-5000 kcal; anything else shows the current target |
| `/undo` | Deletes (soft) the sender's latest meal in this chat; never another person's |
| `/save <nama>` | As a reply to the sender's own meal (the bot's reply or the original message): stores its items as preset `nama`, overwriting one with that name |
| `/eat <nama>` | Logs the preset as a saved meal, identical every time |
| `/presets`, `/delpreset <nama>` | Lists or deletes the sender's presets |

Preset names are 1-32 characters of `a-z`, `0-9`, `-` and `_` (case is folded). Totals count
saved meals and pending ones whose reply reached the chat, as in "Hari ini".

### Accuracy evaluation

`make eval SET=eval/<set> [MODEL=...]` runs the estimate on a set of your own photos with
reference values and prints the error table; each run is saved per model and prompt version.
Offline only (real model calls), never in CI; photos and results are git-ignored. Format and
options: [eval/README.md](eval/README.md).

## Local development

Requires [uv](https://docs.astral.sh/uv/), Python 3.12 and `shellcheck` (`make lint` checks `deploy/`).

```sh
uv sync --locked
uv run pre-commit install   # installs pre-commit and commit-msg hooks
make lint test
make run                    # BRIDGE_DATA_DIR=./data
make build                  # local `bundled` image via podman (CONTAINER=docker to override)
```

Run the image the way production does (`--read-only` keeps a tmpfs on `/tmp` for the heartbeat;
`podman healthcheck run <name>` fails once polling stalls):

```sh
podman run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  -v bridge-data:/data telegram-home-bridge:dev
```

Backing up and restoring the databases: [docs/backup-restore.md](docs/backup-restore.md). On the deploy host the daily backup unit
fails, and alerts once a day, until the off-site copy is configured or turned off with
`TG_BRIDGE_OFFSITE=off`.
Production install on SteamOS (rootless Quadlet, podman secrets, start at boot):
[docs/deploy-steamos.md](docs/deploy-steamos.md).

## Configuration

Copy `config/groups.example.yaml` to `config/groups.yaml` (git-ignored) and fill in real ids.
Optional `admin_chat_id`: a chat outside `groups` that receives operator alerts
([docs/deploy-steamos.md](docs/deploy-steamos.md#alerts-to-the-admin-chat-29)).
The file is validated at start (unique `chat_id`/`thread_id`, registered handler, `db` under the
data dir, known `tz`); any error is logged with the offending field and the process exits 78.

| Variable | Default | Purpose |
|----------|---------|---------|
| `BRIDGE_DATA_DIR` | `/data` | Writable state directory (SQLite, healthcheck probe) |
| `BRIDGE_CONFIG_FILE` | `config/groups.yaml` | Routing config, relative to the working directory |
| `TELEGRAM_BOT_TOKEN` | – | Bot token from BotFather (required) |
| `CLAUDE_CODE_OAUTH_TOKEN` | – | Claude Code OAuth token from `claude setup-token` (required) |
| `BRIDGE_HEARTBEAT_FILE` | `/tmp/bridge-heartbeat` | Touched every poll cycle; read by the healthcheck |
| `BRIDGE_HEARTBEAT_MAX_AGE_S` | `90` | Healthcheck fails when the heartbeat is older |

Secrets come from Podman secrets or the environment; never commit them.

### Model backend (Claude Code CLI)

The bot calls the model through `claude -p` on the bot owner's Claude subscription; there is no
Anthropic API key. Create the token once, on a machine where you are logged in to Claude Code:

```sh
claude setup-token          # prints a one-year OAuth token; it is not saved anywhere
```

Pass it as `CLAUDE_CODE_OAUTH_TOKEN` (a Podman secret in production, M4). The token is stripped,
never logged, and redacted from log lines. Do not also set `ANTHROPIC_API_KEY` or
`ANTHROPIC_AUTH_TOKEN`: the CLI would prefer them; the bot does not pass them to the CLI anyway.

- Quota is shared with every other Claude Code use on the same account. `limits.daily_model_calls`
  stays the bot's brake; a hit usage limit becomes `ModelQuotaError` and the user sees the fixed
  "estimate failed" text.
- Each call is isolated from any personal Claude Code setup: its own config dir
  `$BRIDGE_DATA_DIR/claude` (also `HOME` and `TMPDIR` of the CLI), `--setting-sources ""`,
  `--strict-mcp-config`, `--tools ""`, `--safe-mode`, `--disable-slash-commands`,
  `--no-session-persistence` and the bot's own `--system-prompt`. The environment is built from
  scratch, so `TELEGRAM_BOT_TOKEN` never reaches the CLI. `--bare` is not used: it ignores OAuth.
- Photos go to the CLI as base64 image blocks on stdin (`--input-format stream-json`), never as
  files. The prompt goes over stdin, the token over the environment, so neither shows in `ps`.
- The structured output (`--json-schema`) is validated again with the same Pydantic model.
- One call has a hard limit of 200 s (3 API attempts x 60 s via `API_TIMEOUT_MS` and
  `CLAUDE_CODE_MAX_RETRIES=2`, plus start-up); the CLI's process group is then killed, as on
  shutdown. `message_timeout_s` must be at least 30 s (photos) + 205 s.
- Calls run one at a time (they share the CLI's config dir). The wait for a running call counts
  against the waiting message's `message_timeout_s`, which covers one call, not a queue: if
  another chat's call is still running, a message can time out and get the timeout reply, and its
  `daily_model_calls` slot is already spent.
- Two image targets. `runtime` has no Claude Code binary: CI builds, scans and publishes only
  this one (also the image on GHCR and the CI `image` artifact). `bundled` = `runtime` plus the
  Claude Code native binary at a pinned version, checked against the SHA-256 from the release's
  signed `manifest.json` (see `Dockerfile`). The repo is public and Claude Code is Anthropic's
  proprietary software ([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance):
  the binary must not be modified, and shipping it to others falls under the Commercial Terms),
  so the binary is never redistributed: build `bundled` yourself on the host that runs the bot
  (`make build`, or `podman build --format docker --target bundled -t telegram-home-bridge .`) and
  run that image. The deploy host instead builds it on top of a released GHCR image with
  `deploy/bin/tg-bridge-build`, using the same pinned installer (`scripts/install_claude.py`). The GHCR `runtime` image cannot call the model: it exits 78 with
  `claude CLI not found on PATH`.

Local run: install Claude Code (`curl -fsSL https://claude.ai/install.sh | bash`), then

```sh
export TELEGRAM_BOT_TOKEN=... CLAUDE_CODE_OAUTH_TOKEN=...
make run                    # the CLI's config lives in ./data/claude, not in ~/.claude
```

## CI

`.github/workflows/ci.yaml`: lint → test → build (amd64 + arm64) → scan (Trivy, gitleaks,
SonarCloud) → push to `ghcr.io/almang45/telegram-home-bridge` on `v*` tags only.
SonarCloud runs when repo variable `SONAR_ENABLED=true` and secret `SONAR_TOKEN` is set.
