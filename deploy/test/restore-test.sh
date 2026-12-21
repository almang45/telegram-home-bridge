#!/usr/bin/env bash
# Restore test (#28): back up the DBs, restore the snapshot into a temporary data dir, and check
# that every calorie group's /today is identical (compared as hashes, so no meal data is shown).
#   deploy/test/restore-test.sh [IMAGE] [DATA_DIR] [GROUPS_YAML] [DAY]
# Defaults are the SteamOS install (docs/deploy-steamos.md) and today; safe while the bridge runs.
# Works off-box too: any rootless Podman host with a data dir and a groups.yaml.
set -euo pipefail

image=${1:-localhost/tg-bridge:latest}
data=${2:-$HOME/.local/share/tg-bridge/data}
config=${3:-$HOME/.config/tg-bridge/groups.yaml}
day=${4:-$(date +%F)}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/backup"

bridge_backup() {
  local dir=$1
  shift
  podman run --rm --no-healthcheck --read-only --cap-drop=ALL --security-opt=no-new-privileges --network=none \
    --userns=keep-id:uid=10001,gid=10001 \
    -v "$dir:/data:z" -v "$work/backup:/backup:z" -v "$config:/config/groups.yaml:ro,z" \
    -e BRIDGE_CONFIG_FILE=/config/groups.yaml \
    --entrypoint bridge-backup "$image" "$@"
}

digest() {
  # Log lines go to stdout as well; keep the command's own output only.
  bridge_backup "$1" today-digest "$day" | grep '"today_sha256"' || true
}

before=$(digest "$data")
bridge_backup "$data" run >/dev/null
snapshot=$(find "$work/backup/daily" -mindepth 1 -maxdepth 1 -name '2*' | sort | tail -n 1)
cp -a "$snapshot" "$work/restored"
after=$(digest "$work/restored")

if [[ -z $before ]]; then
  echo "FAIL: no calorie group found in $config" >&2
  exit 1
fi
if [[ $before != "$after" ]]; then
  # A meal logged between the two digests also changes it: run again before suspecting the backup.
  printf 'FAIL: /today differs after restore\nbefore:\n%s\nafter:\n%s\n' "$before" "$after" >&2
  exit 1
fi
printf '%s\n' "$before"
echo "PASS: /today for $day identical after restoring $(basename "$snapshot")"
