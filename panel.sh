#!/usr/bin/env bash
# Start, stop, restart and inspect the web panel inside the runtime container.
#
#   ./panel.sh start
#   ./panel.sh stop
#   ./panel.sh restart
#   ./panel.sh status
#   ./panel.sh logs [N]
#
# The container is cp2k-mace-cpu by default; another one:
#   CONTAINER=cp2k-mace-cpu-312 ./panel.sh restart
#
# This stops ONLY the panel (node src/webserver/index.js). Masters and workers
# started by the panel are separate processes: stop them in the panel or with
# docker restart <container> if you really want to stop everything.
set -euo pipefail

CONTAINER="${CONTAINER:-cp2k-mace-cpu}"
PATTERN="src/webserver/index.js"
LOG="/workspace/results/panel.log"

usage() {
    cat <<EOF
Usage: $0 {start|stop|restart|status|logs [N]}

  start    start the panel detached (log: results/panel.log)
  stop     stop only the panel process
  restart  stop, wait, start
  status   show the panel PID(s)
  logs N   last N lines of results/panel.log (default 80)

Container: $CONTAINER (override with CONTAINER=name)
EOF
}

running() {
    docker exec "$CONTAINER" pgrep -f "$PATTERN" >/dev/null 2>&1
}

start_panel() {
    if running; then
        echo "panel is already running in $CONTAINER:"
        docker exec "$CONTAINER" pgrep -af "$PATTERN"
        return 0
    fi
    docker exec "$CONTAINER" bash -c \
        "cd /workspace && mkdir -p results && (nohup node $PATTERN >> results/panel.log 2>&1 &)"
    sleep 1
    if ! running; then
        echo "panel did not start; last log lines:" >&2
        docker exec "$CONTAINER" tail -n 40 "$LOG" >&2 || true
        return 1
    fi
    echo "panel started in $CONTAINER: https://127.0.0.1:8443"
    echo "log: docker exec $CONTAINER tail -f $LOG"
}

stop_panel() {
    if ! running; then
        echo "panel is not running in $CONTAINER"
        return 0
    fi
    docker exec "$CONTAINER" pkill -TERM -f "$PATTERN" || true
    sleep 1
    if running; then
        docker exec "$CONTAINER" pkill -KILL -f "$PATTERN" || true
        sleep 1
    fi
    echo "panel stopped"
}

case "${1:-}" in
    start) start_panel ;;
    stop) stop_panel ;;
    restart) stop_panel; start_panel ;;
    status)
        if running; then
            docker exec "$CONTAINER" pgrep -af "$PATTERN"
        else
            echo "panel is not running in $CONTAINER"
        fi
        ;;
    logs)
        docker exec "$CONTAINER" tail -n "${2:-80}" "$LOG" || true
        ;;
    -h|--help|help|"") usage ;;
    *) echo "unknown command: $1" >&2; usage; exit 2 ;;
esac
