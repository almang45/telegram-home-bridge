#!/usr/bin/env bash
# Off-box check of the Quadlet unit on any Linux host with rootless Podman >= 5 and a systemd user
# session (e.g. `podman machine ssh`), never on a host running the real bridge.
#   deploy/test/quadlet-smoke.sh IMAGE     IMAGE: a bundled image, e.g. localhost/tg-bridge:latest
# Proves: generated unit, secrets reach the container but not `podman inspect` or the journal,
# Notify=healthy, read-only rootfs, dropped capabilities, cgroup limits, and exit 78 failing the
# unit without restarts.
set -euo pipefail

image=${1:?usage: quadlet-smoke.sh IMAGE}
here=$(cd "$(dirname "$0")/.." && pwd)
units=$HOME/.config/containers/systemd
unit=$units/tg-bridge.container
config=$HOME/.config/tg-bridge
data=$HOME/.local/share/tg-bridge/data
notify_unit=$HOME/.config/systemd/user/tg-bridge-notify@.service

for path in "$unit" "$config" "$data" "$notify_unit"; do
  if [[ -e $path ]]; then
    echo "refusing to run: $path exists (a real install?)" >&2
    exit 2
  fi
done
for name in tg-bridge-telegram-token tg-bridge-claude-token; do
  if podman secret exists "$name"; then
    echo "refusing to run: podman secret $name exists" >&2
    exit 2
  fi
done

cleanup() {
  systemctl --user stop tg-bridge.service 2>/dev/null || true
  systemctl --user reset-failed tg-bridge.service 2>/dev/null || true
  rm -rf "$unit" "$unit.d" "$config" "$notify_unit"
  podman unshare rm -rf "$HOME/.local/share/tg-bridge/data"
  podman secret rm tg-bridge-telegram-token tg-bridge-claude-token >/dev/null 2>&1 || true
  podman rmi localhost/tg-bridge:smoke >/dev/null 2>&1 || true
  systemctl --user daemon-reload
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# Random values: a leak check needs a needle that cannot occur by chance.
telegram_token="smoke-$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
claude_token="smoke-$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
printf '%s' "$telegram_token" | podman secret create tg-bridge-telegram-token - >/dev/null
printf '%s' "$claude_token" | podman secret create tg-bridge-claude-token - >/dev/null

mkdir -p "$units" "$config" "$data"
cp "$here/../config/groups.example.yaml" "$config/groups.yaml"
podman tag "$image" localhost/tg-bridge:smoke
sed 's|^Image=.*|Image=localhost/tg-bridge:smoke|' "$here/quadlet/tg-bridge.container" > "$unit"
mkdir -p "$(dirname "$notify_unit")"
sed 's|localhost/tg-bridge:latest|localhost/tg-bridge:smoke|' "$here/systemd/tg-bridge-notify@.service" > "$notify_unit"

# Phase 1: a stand-in process that beats like the poller, so the unit can become healthy.
mkdir -p "$unit.d"
cat > "$unit.d/smoke.conf" <<'CONF'
[Container]
Entrypoint=/app/.venv/bin/python
Exec=-c "import pathlib, signal, sys, time; signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); [(pathlib.Path('/tmp/bridge-heartbeat').touch(), time.sleep(5)) for _ in iter(int, 1)]"
CONF
systemctl --user daemon-reload
systemctl --user start tg-bridge.service || fail "unit did not become healthy"
[[ $(podman inspect --format '{{.State.Health.Status}}' tg-bridge) == healthy ]] || fail "not healthy"

# shellcheck disable=SC2016  # expanded inside the container
podman exec tg-bridge sh -c 'test -n "$TELEGRAM_BOT_TOKEN" && test -n "$CLAUDE_CODE_OAUTH_TOKEN"' \
  || fail "secrets not in the container environment"
inspect=$(podman inspect tg-bridge)
journal=$(journalctl --user -u tg-bridge.service --no-pager -o cat)
for needle in "$telegram_token" "$claude_token"; do
  if grep -qF "$needle" <<<"$inspect"; then fail "secret value in podman inspect"; fi
  if grep -qF "$needle" <<<"$journal"; then fail "secret value in the journal"; fi
  if grep -rqF "$needle" "$unit" "$unit.d" "$(systemctl --user show -p FragmentPath --value tg-bridge.service)"; then
    fail "secret value in a unit file"
  fi
done
podman exec tg-bridge sh -c 'touch /app/x' 2>/dev/null && fail "rootfs is writable"
[[ $(podman inspect --format '{{.EffectiveCaps}}' tg-bridge) == "[]" ]] || fail "capabilities not dropped"
podman exec tg-bridge sh -c 'touch /data/probe && rm /data/probe' || fail "/data not writable"
[[ $(stat -c %u "$data") == "$(id -u)" ]] || fail "data dir not owned by the host user"
cgroup=/sys/fs/cgroup$(systemctl --user show -p ControlGroup --value tg-bridge.service)
[[ $(cat "$cgroup/memory.max") == 1073741824 && $(cat "$cgroup/cpu.max") == "200000 100000" ]] \
  || fail "MemoryMax/CPUQuota not applied: cpu and memory not delegated to the user manager?"
echo "ok: healthy, secrets hidden, read-only, no capabilities, limits applied"

# Phase 2: the real entrypoint with a fake token exits 78; the unit must fail, not restart.
systemctl --user stop tg-bridge.service
rm -rf "$unit.d"
systemctl --user daemon-reload
if systemctl --user start tg-bridge.service; then fail "started with a fake token"; fi
sleep 15  # longer than RestartSec, so a wrong restart would show up in NRestarts
restarts=$(systemctl --user show -p NRestarts --value tg-bridge.service)
status=$(systemctl --user show -p ExecMainStatus --value tg-bridge.service)
state=$(systemctl --user is-failed tg-bridge.service || true)
[[ $status == 78 && $restarts == 0 && $state == failed ]] \
  || fail "fake token: status=$status state=$state restarts=$restarts"
echo "ok: bad config fails the unit without restarts"
# OnFailure= ran bridge-notify in a fresh container; the example config has no admin chat.
notifier=tg-bridge-notify@tg-bridge.service.service
notified() {
  grep -q '"alerts.disabled"' < <(journalctl --user -u "$notifier" --since "-2min" -o cat)
}
for _ in $(seq 30); do
  if notified; then break; fi
  sleep 1
done
notified || fail "OnFailure did not run bridge-notify"
echo "ok: OnFailure ran the notifier"
echo "PASS"
