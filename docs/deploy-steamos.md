# Deploy on SteamOS

Runs the bridge as a rootless Podman Quadlet container under the `deck` user, started at boot
without a login, in Game Mode and Desktop Mode.

SteamOS replaces its read-only root filesystem on every OS update; only `/home` and `/var`
survive. So everything here lives under `~`, nothing is installed with `pacman`, and the host
needs only Podman, systemd and `tar`, which SteamOS ships.

| Path on the host | What |
|---|---|
| `~/.config/containers/systemd/tg-bridge.container` | Quadlet unit ([`deploy/quadlet/tg-bridge.container`](../deploy/quadlet/tg-bridge.container)) |
| `~/.config/tg-bridge/groups.yaml` | routing config, mounted read-only at `/config/groups.yaml` |
| `~/.local/share/tg-bridge/data/` | `/data`: SQLite databases, Claude Code CLI config |
| `~/.local/share/tg-bridge/build/Containerfile` | recipe of the local image ([`deploy/bundled/Containerfile`](../deploy/bundled/Containerfile)) |
| `~/.local/bin/tg-bridge-build` | builds the local image ([`deploy/bin/tg-bridge-build`](../deploy/bin/tg-bridge-build)) |
| `~/.local/bin/tg-bridge-update`, `~/.config/systemd/user/tg-bridge-update.{service,timer}` | daily update with rollback ([`deploy/bin/tg-bridge-update`](../deploy/bin/tg-bridge-update), [`deploy/systemd/`](../deploy/systemd)) |
| podman secrets `tg-bridge-telegram-token`, `tg-bridge-claude-token` | the two tokens, in `~/.local/share/containers/storage/secrets` |

## Why the host builds its own image

The images on GHCR are the `runtime` target and never contain the Claude Code CLI: it is
Anthropic's proprietary software and must not be redistributed (README, "Model backend"). The
host pulls a released runtime image and builds `localhost/tg-bridge:latest` on top of it with
`tg-bridge-build`, which downloads the pinned CLI version and checks its SHA-256 with the same
script as the Dockerfile's `bundled` target (`scripts/install_claude.py`, shipped inside the
runtime image). The unit runs that local image only (`Pull=never`).

## 1. Check Podman

All commands as `deck` in a Konsole (Desktop Mode) or over SSH.

```sh
podman --version                                      # needs 5.0 or newer, see below
podman info --format '{{.Host.CgroupsVersion}}'       # must print v2
ls /usr/lib/systemd/user-generators/podman-user-generator   # Quadlet's generator
```

| Podman | What works |
|---|---|
| >= 5.0 | everything here |
| 4.6 - 4.9 | Quadlet, but no `Notify=healthy`: delete that line; the unit is then active as soon as the container runs, so auto-update (#27) only rolls back images that exit on start |
| 4.4 - 4.5 | as above, and also delete `HealthOnFailure=kill`: a stalled poller stays up as `unhealthy` |
| < 4.4 or no generator | no Quadlet: on any machine with Podman >= 5 run `/usr/libexec/podman/quadlet -dryrun -user` with the unit in `~/.config/containers/systemd/`, save the `tg-bridge.service` it prints as `~/.config/systemd/user/tg-bridge.service` on the host, and run `systemctl --user enable tg-bridge` in step 6 |

Repeat this check after each SteamOS update: the update can change the Podman version.

## 2. Copy the deploy files

On the host, download the release's source archive (GitHub release page, "Source code
(tar.gz)", or `scp` it from another machine), then:

```sh
version=0.4.0                                         # the release to run
tar -xzf telegram-home-bridge-$version.tar.gz
cd telegram-home-bridge-$version
install -D -m 0644 deploy/quadlet/tg-bridge.container ~/.config/containers/systemd/tg-bridge.container
install -D -m 0644 deploy/bundled/Containerfile ~/.local/share/tg-bridge/build/Containerfile
install -D -m 0755 deploy/bin/tg-bridge-build ~/.local/bin/tg-bridge-build
install -D -m 0755 deploy/bin/tg-bridge-update ~/.local/bin/tg-bridge-update
install -D -m 0644 -t ~/.config/systemd/user deploy/systemd/tg-bridge-update.service deploy/systemd/tg-bridge-update.timer
install -d -m 0700 ~/.config/tg-bridge ~/.local/share/tg-bridge/data
```

`~/.local/bin` is on `deck`'s `PATH` in a login shell; otherwise call it by its full path.

## 3. Create the secrets

`read -rs` keeps the tokens out of the shell history and off the screen; `printf` without a
newline stores the exact value.

```sh
read -rsp 'Telegram bot token: ' t && printf '%s' "$t" | podman secret create tg-bridge-telegram-token - && unset t
read -rsp 'Claude Code OAuth token: ' t && printf '%s' "$t" | podman secret create tg-bridge-claude-token - && unset t
podman secret ls
```

The Claude token comes from `claude setup-token` on a machine where you are logged in to Claude
Code (README). Rotate a token: `podman secret rm <name>`, create it again, then
`systemctl --user restart tg-bridge`.

## 4. Config and data

```sh
install -m 0600 /path/to/groups.yaml ~/.config/tg-bridge/groups.yaml
```

Moving from `make run` on another machine: stop the bot there, take a backup of its `data/*.db`
with [backup-restore.md](backup-restore.md), and copy the `.db` files (not `-wal`/`-shm`, not
`claude/`) into `~/.local/share/tg-bridge/data/` before the first start. Only one bot may poll
a token at a time: never start the host while the other one still runs.

## 5. Build the local image

```sh
tg-bridge-build ghcr.io/almang45/telegram-home-bridge:$version
podman image inspect --format '{{index .Config.Labels "io.github.almang45.tg-bridge.base"}}' localhost/tg-bridge:latest
```

The second command prints the registry digest the local image was built from.

## 6. Start, and start at boot without a login

```sh
systemctl --user daemon-reload                        # Quadlet generates tg-bridge.service
systemctl --user start tg-bridge                      # returns once the healthcheck passes
systemctl --user status tg-bridge
journalctl --user -u tg-bridge -f                     # JSON log lines
sudo loginctl enable-linger deck                      # user services run from boot, no login
loginctl show-user deck --property=Linger             # Linger=yes
```

`sudo` needs a password for `deck` (`passwd` once, if none is set). Linger is stored in
`/var/lib/systemd/linger` and survives OS updates. A Quadlet unit cannot be `enable`d: its
`[Install] WantedBy=default.target` is applied by the generator on every boot.

What the unit enforces (see the unit file for the values): read-only root filesystem with tmpfs
`/tmp`, `no-new-privileges`, all capabilities dropped, the image's user 10001 mapped onto `deck`
so `data/` stays owned by `deck`, `Restart=on-failure` except for exit 78 (bad config or a
rejected token: a restart cannot fix it), at most 5 starts in 15 minutes, `MemoryMax=1G`,
`CPUQuota=200%`, a healthcheck every 30 s that kills the container once the poll loop stalls,
and 300 s for a clean stop so an in-flight model call can finish.

Change a limit without editing the unit, e.g. more memory:

```sh
mkdir -p ~/.config/containers/systemd/tg-bridge.container.d
printf '[Service]\nMemoryMax=2G\n' > ~/.config/containers/systemd/tg-bridge.container.d/memory.conf
systemctl --user daemon-reload && systemctl --user restart tg-bridge
```

## 7. Verify on the box (acceptance of #26)

1. Boot test: `sudo reboot`. Let it boot into Game Mode and do not touch the device. From your
   phone, send `/today` in a configured group: the bot answers. Then over SSH, or after
   switching to Desktop Mode, `systemctl --user status tg-bridge` shows `active (running)` with
   an uptime close to the boot time (`uptime -s`).
2. Mode switch: note the `Active: ... since` time, switch Game Mode -> Desktop Mode -> Game
   Mode, run `systemctl --user status tg-bridge` again: the same `since` time (the service did
   not restart with the session).
3. Secrets: for each of `tg-bridge-telegram-token` and `tg-bridge-claude-token`,
   `podman inspect tg-bridge | grep -cF -f <(podman secret inspect --showsecret --format '{{.SecretData}}' <name>)`
   prints `0` (the value goes through a pipe, never onto a command line). `podman inspect` lists the secrets
   by name under `Secrets` only.

Off-box, `deploy/test/quadlet-smoke.sh localhost/tg-bridge:latest` checks the same unit on any
Linux host with rootless Podman >= 5 and a systemd user session (e.g. inside `podman machine
ssh`): the generated service, healthy start via `Notify=healthy`, secrets present in the
container but in neither `podman inspect` nor the unit files, read-only root, no capabilities,
`deck`-owned data, and exit 78 failing the unit without restarts. It refuses to run where a
real install exists.

## Updates and rollback (#27)

```
v* tag -> CI lint, test, build, scan -> push ghcr.io/almang45/telegram-home-bridge:{x.y.z, x.y, sha-...}
                                        and moves :stable (final releases only, not v1.2.0-rc1)
04:00 tg-bridge-update.timer -> tg-bridge-build :stable   pull; no-op if already built from it;
                                                          else :latest -> :previous, build new :latest
                             -> podman auto-update        AutoUpdate=local: restart tg-bridge on the
                                                          new :latest; it must become healthy within
                                                          TimeoutStartSec, else podman re-tags the old
                                                          image and restarts on it (rollback)
```

CI never builds the bundled target, so the Claude Code CLI only ever exists on this host.
`Persistent=true` runs a missed update at the next boot. A rollback fails
`tg-bridge-update.service` (see `systemctl --user status tg-bridge-update`) while the bridge
keeps running on the old image; the next run tries again only once `:stable` moves to a new
release (the broken one is already built, so its build is a no-op, and auto-update sees no
change). `podman auto-update` also updates other containers of `deck` that carry an
`AutoUpdate` label, if any.

Enable it:

```sh
systemctl --user daemon-reload
systemctl --user enable --now tg-bridge-update.timer
systemctl --user list-timers tg-bridge-update.timer
systemctl --user start tg-bridge-update.service     # run once now; journalctl --user -u tg-bridge-update
```

Schema safety: release N runs on release N+1's database (README, "Rolling back to an older
image"), so a rollback by one release never needs a restore.

### Manual rollback

To the image before the last update:

```sh
podman tag localhost/tg-bridge:previous localhost/tg-bridge:latest
systemctl --user restart tg-bridge
```

To a specific release, pinned so the timer does not move it forward again (the digest is on the
release's CI run summary, "Pushed `ghcr.io/...@sha256:...`", or
`podman image inspect --format '{{index .Config.Labels "io.github.almang45.tg-bridge.base"}}' localhost/tg-bridge:previous`):

```sh
systemctl --user edit tg-bridge-update.service
#   [Service]
#   Environment=TG_BRIDGE_IMAGE=ghcr.io/almang45/telegram-home-bridge@sha256:<digest>
systemctl --user start tg-bridge-update.service      # builds that release and switches to it
```

Unpin: `systemctl --user revert tg-bridge-update.service`, then start it again. More than one
release back: read the migrations in between first (README).

Old images are not deleted automatically; once in a while `podman image prune` removes the
untagged ones.

### Verify on the box (acceptance of #27)

Off-box, phase 3 of `deploy/test/quadlet-smoke.sh` runs the real `tg-bridge-update` against an
image that never becomes healthy and checks that tg-bridge is back on the previous image.
On the box, with the bridge running and healthy:

```sh
good=$(podman inspect --format '{{.Image}}' tg-bridge)
printf 'FROM localhost/tg-bridge:latest\nENV BRIDGE_HEARTBEAT_FILE=/nonexistent/heartbeat\n' \
  | podman build --format docker -t localhost/tg-bridge:latest -f - ~/.local/share/tg-bridge/build
podman auto-update                                   # tg-bridge.service ... rolled back (after ~2 min)
[ "$(podman inspect --format '{{.Image}}' tg-bridge)" = "$good" ] && echo rolled back to the good image
```

The broken image cannot write its heartbeat, so its healthcheck never passes; it still polls
for those two minutes. The rollback moves `:latest` back by itself.

## Operate

| Task | Command |
|---|---|
| logs | `journalctl --user -u tg-bridge --since today` |
| health | `podman healthcheck run tg-bridge && echo healthy` |
| restart | `systemctl --user restart tg-bridge` (waits for in-flight messages, up to 300 s) |
| stop | `systemctl --user stop tg-bridge` |
| after a config change | `systemctl --user restart tg-bridge` |
| after a unit change | `systemctl --user daemon-reload && systemctl --user restart tg-bridge` |
| after `failed` | fix the cause from the log, then `systemctl --user reset-failed tg-bridge && systemctl --user start tg-bridge` |
