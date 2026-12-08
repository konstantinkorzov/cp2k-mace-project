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
LOG="/workspace/logs/panel.log"

usage() {
    cat <<EOF
Usage: $0 {start|stop|restart|status|logs [N]}

  start    start the panel detached (log: logs/panel.log)
  stop     stop only the panel process
  restart  stop, wait, start
  status   show the panel PID(s)
  logs N   last N lines of logs/panel.log (default 80)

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
        "cd /workspace && mkdir -p results logs && (nohup node $PATTERN >> logs/panel.log 2>&1 &)"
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
        # Only a process's parent can reap it. With PID 1 = `sleep infinity`
        # (the container was created without --init) every orphan left by a
        # hard kill or a panel restart stays as [name] <defunct> for ever.
        docker exec "$CONTAINER" sh -c '
            z=$(ps -eo stat= | grep -c "^Z")
            init=$(cat /proc/1/comm 2>/dev/null || echo "?")
            if [ "$z" -gt 0 ]; then
                printf "zombies: %s (PID 1 is %s%s)\n" "$z" "$init" \
                    "$([ "$init" = tini ] && echo "" || echo "; the container was created without --init, see run.sh")"
            else
                echo "zombies: 0"
            fi' 2>/dev/null || true
        ;;
    logs)
        docker exec "$CONTAINER" tail -n "${2:-80}" "$LOG" || true
        ;;
    -h|--help|help|"") usage ;;
    *) echo "unknown command: $1" >&2; usage; exit 2 ;;
esac
