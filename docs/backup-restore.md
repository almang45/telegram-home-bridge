# Backup and restore

Manual procedure for the SQLite databases in `$BRIDGE_DATA_DIR` (`./data` under `make run`).
Automated backups on the deploy host are tracked in #28.

| File | Holds | Restore needed |
|---|---|---|
| `<group>.db` (e.g. `calorie.db`) | meals, presets, targets, recaps of one group | yes, this is the data that matters |
| `core.db` | Telegram offset, inbox, processed update ids | no: deleted, it is recreated and Telegram redelivers what is still pending |
| `claude/` | Claude Code CLI config and cache | no |

## Backup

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

## Restore

The bot must be stopped: a running process keeps writing to the old file.

1. Stop the bot (Ctrl-C in the `make run` terminal).
2. Move the current database aside and drop its WAL files; a stale `-wal` would be replayed onto
   the restored file and corrupt it:
   ```sh
   mv data/calorie.db data/calorie.db.broken
   rm -f data/calorie.db-wal data/calorie.db-shm
   ```
3. Copy the backup in and check it:
   ```sh
   cp ~/Backups/si-embak/2026-12-21/calorie.db data/calorie.db
   sqlite3 data/calorie.db 'PRAGMA integrity_check;'
   ```
4. Start the bot (`make run`). A backup from an older release is migrated forward on start.
   Restore only backups taken by the same or an older release: a newer schema is not detected
   and the older code would run against tables it does not know.
5. Once the bot works, delete `data/calorie.db.broken`.

Rollback of a failed restore: stop the bot, put `calorie.db.broken` back under its original name
and start again.
