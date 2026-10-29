#!/usr/bin/env bash
# Cron watchdog: (re)start the dashboard user units if they're down.
#
# With Linger=yes the systemd user manager starts at boot, but before the
# NFS home is mounted, so ~/.config/systemd/user isn't visible and the units
# never start. Run from the per-host crontab (local, not on NFS):
#   @reboot   sleep 60 && ~/compute_monitor/deploy/watchdog.sh
#   */5 * * * *          ~/compute_monitor/deploy/watchdog.sh

set -u
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
UNITS="compute-monitor cluster-monitor-tunnel"
LOG="$HOME/compute_monitor/watchdog.log"

for u in $UNITS; do
    if [ "$(systemctl --user show -p LoadState --value "$u")" != loaded ]; then
        systemctl --user daemon-reload
        break
    fi
done

for u in $UNITS; do
    if ! systemctl --user is-active --quiet "$u"; then
        echo "[$(date -Iseconds)] [$(hostname -s)] $u inactive, starting" >> "$LOG"
        systemctl --user start "$u" >> "$LOG" 2>&1
    fi
done
