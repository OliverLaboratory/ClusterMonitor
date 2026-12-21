#!/usr/bin/env bash
# Cron watchdog: (re)start the local dashboard + outbound pusher if down.
# Reverse SSH tunnels have been removed in favor of outbound-only HTTPS push
# to compute.oliverlaboratory.com.

set -u
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
HOST="$(hostname -s)"
LOG="$HOME/compute_monitor/watchdog.log"

# Only augustine runs the primary local dashboard + outbound HTTPS pusher
if [ "$HOST" != "augustine" ]; then
    exit 0
fi

UNITS="compute-monitor compute-monitor-pusher"

for u in $UNITS; do
    if [ "$(systemctl --user show -p LoadState --value "$u")" != loaded ]; then
        systemctl --user daemon-reload
        break
    fi
done

for u in $UNITS; do
    if ! systemctl --user is-active --quiet "$u"; then
        echo "[$(date -Iseconds)] [$HOST] $u inactive, starting" >> "$LOG"
        systemctl --user start "$u" >> "$LOG" 2>&1
    fi
done
