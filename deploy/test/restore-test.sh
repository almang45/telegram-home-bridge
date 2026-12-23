#!/usr/bin/env bash
# Restore test (#28): back up the DBs, restore the snapshot into a temporary data dir, and check
# that every calorie group's /today is identical (compared as hashes, so no meal data is shown).
#   deploy/test/restore-test.sh [IMAGE] [DATA_DIR] [GROUPS_YAML] [DAY]
# Defaults are the SteamOS install (docs/deploy-steamos.md) and yesterday (a finished day, so no
# meal lands between the two digests). Safe while the bridge runs: the digests mount the live data
# read-only and never migrate or create a DB. Fails on a day without meals, which proves nothing.
# Works off-box too: any rootless Podman host with a data dir and a groups.yaml.
set -euo pipefail

image=${1:-localhost/tg-bridge:latest}
data=${2:-$HOME/.local/share/tg-bridge/data}
config=${3:-$HOME/.config/tg-bridge/groups.yaml}
day=${4:-$(date -d yesterday +%F)}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/backup"

bridge_backup() {
  local data_mount=$1
  shift
  podman run --rm --no-healthcheck --read-only --cap-drop=ALL --security-opt=no-new-privileges --network=none \
    --userns=keep-id:uid=10001,gid=10001 --tz=local \
    -v "$data_mount" -v "$work/backup:/backup:z" -v "$config:/config/groups.yaml:ro,z" \
    -e BRIDGE_CONFIG_FILE=/config/groups.yaml \
    --entrypoint bridge-backup "$image" "$@"
}

digest() {
  local out
  if ! out=$(bridge_backup "$1:/data:ro,z" today-digest "$day"); then
    echo "FAIL: today-digest failed on $1" >&2
    return 1
  fi
  # Log lines go to stdout as well; keep the command's own output only.
  if ! grep '"today_sha256"' <<<"$out"; then
    echo "FAIL: no calorie group found in $config" >&2
    return 1
  fi
}

before=$(digest "$data")
if ! grep -qv '"meals": 0,' <<<"$before"; then
  echo "FAIL: no meals on $day in any group, nothing to compare: pass a DAY with meals" >&2
  exit 1
fi
bridge_backup "$data:/data:z" run >/dev/null
snapshot=$(find "$work/backup/daily" -mindepth 1 -maxdepth 1 -name '2*' | sort | tail -n 1)
cp -a "$snapshot" "$work/restored"
after=$(digest "$work/restored")

if [[ $before != "$after" ]]; then
  # A meal logged between the two digests also changes it: run again before suspecting the backup.
  printf 'FAIL: /today differs after restore\nbefore:\n%s\nafter:\n%s\n' "$before" "$after" >&2
  exit 1
fi
printf '%s\n' "$before"
echo "PASS: /today for $day identical after restoring $(basename "$snapshot")"
