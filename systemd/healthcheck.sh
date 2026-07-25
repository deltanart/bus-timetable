#!/usr/bin/env bash
#
# Cron-invoked watchdog. systemd already restarts the service if it *exits*; this
# catches the case it cannot see — a process that is still alive but wedged (hung
# SPI transfer, stuck socket) and therefore no longer refreshing the panel.
#
# Install:
#   sudo install -m 755 healthcheck.sh /usr/local/bin/timetable-eink-healthcheck
#   sudo crontab -e
#   */5 * * * * /usr/local/bin/timetable-eink-healthcheck
#
set -euo pipefail

HEARTBEAT_FILE="${HEARTBEAT_FILE:-/tmp/timetable-eink.heartbeat}"
UNIT="${UNIT:-timetable-eink.service}"
# Generous relative to the render cadence: the app touches the heartbeat at least
# once a minute when the clock rolls over.
MAX_AGE="${MAX_AGE:-300}"

log() { logger -t timetable-eink-healthcheck "$1"; }

if ! systemctl is-active --quiet "$UNIT"; then
    log "unit $UNIT is not active, starting it"
    systemctl start "$UNIT"
    exit 0
fi

if [[ ! -f "$HEARTBEAT_FILE" ]]; then
    log "heartbeat $HEARTBEAT_FILE missing while unit is active, restarting"
    systemctl restart "$UNIT"
    exit 0
fi

now=$(date +%s)
mtime=$(stat -c %Y "$HEARTBEAT_FILE")
age=$(( now - mtime ))

if (( age > MAX_AGE )); then
    log "heartbeat is ${age}s old (max ${MAX_AGE}s), restarting $UNIT"
    systemctl restart "$UNIT"
else
    log "ok, heartbeat ${age}s old"
fi
