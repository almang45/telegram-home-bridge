# Backup and restore

The SQLite databases in `$BRIDGE_DATA_DIR`: `~/.local/share/tg-bridge/data` on the SteamOS host
([deploy-steamos.md](deploy-steamos.md)), `./data` under `make run`.

| File | Holds | Restore needed |
|---|---|---|
| `<group>.db` (e.g. `calorie.db`) | meals, presets, targets, recaps of one group | yes, this is the data that matters |
| `core.db` | Telegram offset, inbox, processed update ids | no: deleted, it is recreated and Telegram redelivers what is still pending |
| `claude/` | Claude Code CLI config and cache | no |

## Automatic backup on the deploy host

`tg-bridge-backup.timer` runs `tg-bridge-backup.service` daily at 03:00 (`Persistent=true`: a
run missed while the device was off happens at the next boot). It needs nothing on the host
but Podman:

1. `bridge-backup run` in a container from the local image (no network) copies every `*.db`
   under the data dir with SQLite's online backup API, consistent and WAL-safe while the bridge
   runs, checks each copy with `PRAGMA integrity_check`, and writes them to
   `~/.local/share/tg-bridge/backups/daily/<UTC date>/`. The first snapshot of each ISO week is
   also kept as `weekly/<year>-W<week>/`. Retention: 7 daily, 4 weekly; older ones are deleted.
   A failed run leaves the earlier snapshots alone.
2. `tg-bridge-offsite` (retries `restic backup` 10 times, 30 s apart, for a boot before the
   network is up) sends the backups directory to an encrypted off-machine
   [restic](https://restic.net) repository, from a pinned `restic/restic` image, with the same
   retention (`forget --keep-daily 7 --keep-weekly 4 --prune`).

Any failure (including an off-site copy that is not configured yet) fails the unit, and
`OnFailure=` sends one message to the admin chat (#29). Status:
`systemctl --user list-timers tg-bridge-backup.timer`, logs:
`journalctl --user -u tg-bridge-backup`.

### Install

```sh
install -D -m 0644 -t ~/.config/systemd/user deploy/systemd/tg-bridge-backup.service deploy/systemd/tg-bridge-backup.timer
install -D -m 0755 deploy/bin/tg-bridge-offsite ~/.local/bin/tg-bridge-offsite
systemctl --user daemon-reload
systemctl --user enable --now tg-bridge-backup.timer
```

### Off-site copy (owner's choice)

The destination is yours to pick; restic encrypts everything client-side (AES-256, key derived
from the repository password), so the storage provider never sees meal data. Any restic
backend works, for example a NAS running `rest-server`, S3-compatible storage (Backblaze B2,
Cloudflare R2, MinIO) or B2 directly. The script does not mount SSH keys, so `sftp:` needs an
extra `-v ~/.ssh:/root/.ssh:ro` in `tg-bridge-offsite`.

1. The repository password: a podman secret, never a file in the repo. Keep a copy in your
   password manager: without it the off-site backups cannot be read.
   ```sh
   (read -rsp 'restic password: ' t && printf '%s' "$t" | podman secret create tg-bridge-restic-password -)
   ```
2. Where to: `~/.config/tg-bridge/offsite.env`, mode 0600 (the script refuses anything else),
   one `KEY=value` per line, no quotes. For example, S3-compatible:
   ```sh
   install -m 0600 /dev/null ~/.config/tg-bridge/offsite.env
   cat > ~/.config/tg-bridge/offsite.env <<'ENV'
   RESTIC_REPOSITORY=s3:https://s3.example.com/my-bucket/tg-bridge
   AWS_ACCESS_KEY_ID=...
   AWS_SECRET_ACCESS_KEY=...
   ENV
   ```
   or `RESTIC_REPOSITORY=rest:https://user:pass@nas.lan:8000/tg-bridge` for `rest-server`.
   To keep local snapshots only, put the single line `TG_BRIDGE_OFFSITE=off` in the file.
   Until this file exists, `tg-bridge-backup.service` fails every day after taking the local
   snapshot, so the admin chat gets one alert a day: a forgotten off-site copy must not pass
   quietly.
   The values are passed with `--env-file`, so while restic runs (a few seconds a day)
   `podman inspect` of its container shows them to anyone who can run podman as `deck`. On this
   single-user host that is the same person who can read the file; give the key write access to
   that one bucket or path only.
3. Create the repository once, then run a backup:
   ```sh
   podman run --rm --env-file ~/.config/tg-bridge/offsite.env \
     --secret tg-bridge-restic-password,type=mount,target=restic-password \
     -e RESTIC_PASSWORD_FILE=/run/secrets/restic-password \
     docker.io/restic/restic:0.20.0@sha256:93999df80d4ac6cb148e82d2ef1fe6a81996f17ff535e772723538211b31555a init
   systemctl --user start tg-bridge-backup.service
   ```

Local snapshots alone do not survive a dead disk; the off-site copy does.

### Restore test (acceptance of #28)

```sh
deploy/test/restore-test.sh                 # on the host; defaults: local image, live data, today
```

It backs up the live DBs, restores the newest snapshot into a temporary directory, and
compares the `/today` output of every user of every calorie group before and after, as one
SHA-256 per group (so no meal data is printed). `PASS` means a restore from the latest backup
gives the same `/today`. Off-box it runs against any data dir and config:
`deploy/test/restore-test.sh IMAGE DATA_DIR GROUPS_YAML DAY`; `tests/test_backup.py` does the
same in-process in CI, with the source DB still open in WAL mode.

## Manual backup (`make run`)

Safe while the bot is running.

```sh
dest=~/Backups/si-embak/$(date +%F)
mkdir -p "$dest"
for f in data/*.db; do sqlite3 "$f" ".backup '$dest/$(basename "$f")'"; done
for f in "$dest"/*.db; do echo "$f: $(sqlite3 "$f" 'PRAGMA integrity_check;')"; done   # every line must end in "ok"
```

Never `cp data/*.db`: the databases run in WAL mode, so recent writes can still sit in the `-wal`
file and a plain copy misses them or is torn. `.backup` takes a consistent snapshot.

Keep backups outside the repo. `*.db` is git-ignored, but a directory outside the working tree
cannot leak meal data into a commit at all.

## Restore on the deploy host

1. `systemctl --user stop tg-bridge`
2. Pick a snapshot: `ls ~/.local/share/tg-bridge/backups/daily ~/.local/share/tg-bridge/backups/weekly`.
   From off-site instead (disk lost): restore into a fresh directory, then use that as the
   snapshot:
   ```sh
   mkdir -p ~/restore && podman run --rm --env-file ~/.config/tg-bridge/offsite.env \
     --secret tg-bridge-restic-password,type=mount,target=restic-password \
     -e RESTIC_PASSWORD_FILE=/run/secrets/restic-password -v ~/restore:/restore:z \
     docker.io/restic/restic:0.20.0@sha256:93999df80d4ac6cb148e82d2ef1fe6a81996f17ff535e772723538211b31555a restore latest --host tg-bridge --target /restore
   ```
   (the files are then under `~/restore/backups/daily/<date>/`).
3. Move the current files aside, each `.db` together with its `-wal` and `-shm`: after an unclean
   stop the `-wal` holds committed writes, so deleting it loses them, and left behind it would be
   replayed onto the restored file:
   ```sh
   cd ~/.local/share/tg-bridge/data
   mkdir -p ../broken && for f in ./*.db ./*.db-wal ./*.db-shm; do [ -e "$f" ] && mv "$f" ../broken/; done
   cp ~/.local/share/tg-bridge/backups/daily/2026-12-21/*.db .
   ```
4. `systemctl --user start tg-bridge`; send `/today` in the group. Every snapshot was
   integrity-checked when it was taken. Once the bot works, delete `../broken`.

Rollback of a failed restore: stop the bot, delete the restored `.db` files, move all files from
`../broken` back (with their `-wal`, which SQLite replays on open), start again.

## Restore (`make run`)

The bot must be stopped: a running process keeps writing to the old file.

1. Stop the bot (Ctrl-C in the `make run` terminal).
2. Move the current database aside together with its `-wal` and `-shm`: after an unclean stop the
   `-wal` holds committed writes (deleting it loses them), and left behind it would be replayed onto
   the restored file and corrupt it:
   ```sh
   mkdir -p data.broken
   for f in data/calorie.db data/calorie.db-wal data/calorie.db-shm; do [ -e "$f" ] && mv "$f" data.broken/; done
   ```
3. Copy the backup in and check it:
   ```sh
   cp ~/Backups/si-embak/2026-12-21/calorie.db data/calorie.db
   sqlite3 data/calorie.db 'PRAGMA integrity_check;'
   ```
4. Start the bot (`make run`). A backup from an older release is migrated forward on start.
   Restore only backups taken by the same or an older release: a newer schema is not detected
   and the older code would run against tables it does not know.
5. Once the bot works, delete `data.broken`.

Rollback of a failed restore: stop the bot, delete `data/calorie.db`, move the files from
`data.broken/` back into `data/` (with their `-wal`, which SQLite replays on open) and start again.
