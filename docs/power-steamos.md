# Idle power on the SteamOS host (#30, optional)

Goal: know what running the bridge 24/7 costs in electricity, and lower the idle draw. Every
number below has to be measured on the box; nothing here was measured yet.

## 1. Read power from the HX850i (`corsair-psu`)

The PSU reports its power over its internal USB header (the `corsair-psu` hwmon driver, in the
mainline kernel since 5.11; [kernel docs](https://docs.kernel.org/hwmon/corsair-psu.html)).
`power1_input` is the total power usage in microwatts.

```sh
modinfo corsair-psu >/dev/null && echo "driver available"
grep -l corsairpsu /sys/class/hwmon/hwmon*/name        # the PSU's hwmon dir, if detected
```

No hwmon dir: check that the PSU's USB cable goes to a motherboard USB 2.0 header. If the
SteamOS kernel lacks the module, it cannot be added (read-only rootfs): use a wall plug meter
for every row below instead, and note that in the table.

Measure with [`deploy/power/power-sample`](../deploy/power/power-sample) (read-only, as `deck`):

```sh
install -D -m 0755 deploy/power/power-sample ~/.local/bin/power-sample
power-sample 300        # 5-minute average
```

It prints `samples=` and `misses=`: a failed read of the PSU's USB sensor is skipped and counted,
not fatal. Redo a measurement with more than a few misses.

Measuring rules, so rows compare: bridge running and idle (no messages), Game Mode, nothing
else running, display off (step 4), 10 minutes after boot, 5-minute average. The PSU reading is
its own estimate; if you have a wall meter, note both once to see the offset.

## 2. BIOS: package C-states and ASPM

In the BIOS (exact names depend on the board):

- Global C-state control: Enabled. For AMD also "Power Supply Idle Control: Low Current Idle";
  for Intel "Package C State Limit: C10" (or Auto) and C1E Enabled.
- PCIe ASPM: Enabled / L1 for every slot and the chipset ("Native ASPM: Enabled" lets the OS
  pick the policy, step 3).
- Unused devices off (onboard audio, extra SATA/USB controllers, RGB) if you do not need them.

Check after boot: `cat /sys/module/pcie_aspm/parameters/policy` (the active policy is in
brackets) and `cat /sys/devices/system/cpu/cpuidle/current_driver`. Measure again.

## 3. CPU governor, EPP and ASPM policy, persisted

sysfs tunables are root-only, so a user unit cannot set them; this is a small system unit.
[`deploy/power/power-tune`](../deploy/power/power-tune) sets governor `powersave`, EPP `power`
and ASPM policy `powersupersave`, reports every write and fails if one did not apply. It sets
governor and EPP only under the `amd-pstate-epp` or `intel_pstate` driver
(`cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver`), where the CPU still scales over its
full range under `powersave` and EPP picks the trade-off. Under `acpi-cpufreq` and others,
`powersave` pins the lowest frequency, so it prints a `skip` line instead; an explicit
`GOVERNOR=` other than `powersave` (e.g. `schedutil`) is applied under every driver. No cpufreq at
all fails the unit.

```sh
sudo install -D -m 0755 -o root -g root deploy/power/power-tune /var/lib/tg-bridge/power-tune
sudo install -m 0644 deploy/power/tg-bridge-power.service /etc/systemd/system/tg-bridge-power.service
sudo systemctl daemon-reload
sudo systemctl enable --now tg-bridge-power.service
systemctl status tg-bridge-power.service                # "set ..." lines, no FAILED
```

The script lives under `/var` (persistent) and root-owned, so `deck` cannot change what root
runs. SteamOS keeps `/etc` changes in an overlay under `/var`, so the unit survives OS updates;
after each update check `systemctl is-enabled tg-bridge-power.service`. Different values:
`/var/lib/tg-bridge/power.env` with e.g. `EPP=balance_power`, `ASPM=powersave` or `ASPM=skip`
(leave the policy to the kernel, e.g. when the BIOS keeps ASPM control), one
`KEY=value` per line (`GOVERNOR`, `EPP`, `ASPM` only, lowercase values; `#` comments). The file is
parsed, not sourced: any other line fails the unit, so it cannot make root run anything. Undo:
`sudo systemctl disable --now tg-bridge-power.service` and reboot.

Steam (Game Mode) can change the governor or TDP on its own (performance overlay, per-game
profiles); keep those off and re-read `scaling_governor` after a while in Game Mode.

## 4. Display off when unused (DPMS)

- Game Mode: Settings > Display > "Dim display after" / "Turn off display after" (shortest
  that is still practical).
- Desktop Mode: System Settings > Power Management > "Turn off screen" after N minutes.
- Or simply switch the monitor off: a powered-down monitor draws nothing from this PSU, but the
  GPU may still keep its link up; measure both.

## 5. Results

Fill in after each step (5-minute averages, same conditions). The step with the largest drop
answers the acceptance criterion.

| Step | Setting | Avg W | Min W | Max W | Delta vs baseline | Date |
|---|---|---|---|---|---|---|
| 0 | baseline: defaults, display on | | | | – | |
| 1 | display off (DPMS) | | | | | |
| 2 | BIOS C-states | | | | | |
| 3 | BIOS ASPM + `powersupersave` | | | | | |
| 4 | governor `powersave` + EPP `power` | | | | | |
| – | wall meter (optional) at step 0 / last step | | | | | |

Yearly cost estimate: `avg W x 8.76` kWh per year, times your tariff.
