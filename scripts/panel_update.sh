#!/usr/bin/env bash
# Pull the new code and restart the panel - started DETACHED by the panel's
# "New version" button.
#
# Why a separate script: the panel is one of the processes that must die (its
# code changed), so it cannot do this itself. The order below is deliberate:
#
#   1. the code first - a dirty or diverged tree is a refusal and NOTHING is
#      stopped: a failed update must leave a working panel and working roles;
#   2. every role (masters, workers, MACE), by process GROUP: the panel starts
#      them detached, so pgid == pid, and CP2K children go with their group;
#   3. the panel itself, then a fresh one with the same environment.
#
# The panel runs as root in the container while the repository belongs to the
# operator: the pull is done AS THE OWNER (setpriv), otherwise every new file
# would become root-owned and the operator could not edit it.
#
# Log: logs/update.log (the panel's log is logs/panel.log).
set -uo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
PANEL="src/webserver/index.js"
ROLES=("src/master/main.py" "src/worker/worker.py" "mace_pipeline/run_mace.py")
LOG="${REPO}/logs/update.log"

cd "$REPO" || exit 1
mkdir -p "$REPO/logs"
exec >>"$LOG" 2>&1

echo "=== $(date -Is) update: HEAD $(git rev-parse --short HEAD 2>/dev/null || echo '?')"

RUNAS=()
if [ "$(id -u)" = "0" ]; then
    OWNER_UID=$(stat -c '%u' "$REPO" 2>/dev/null || echo "")
    OWNER_GID=$(stat -c '%g' "$REPO" 2>/dev/null || echo "")
    if [ -n "$OWNER_UID" ] && [ "$OWNER_UID" != "0" ] \
            && command -v setpriv >/dev/null 2>&1; then
        RUNAS=(setpriv --reuid="$OWNER_UID" --regid="$OWNER_GID" --clear-groups)
        echo "pull as uid $OWNER_UID (the repository owner)"
    fi
fi

if ! "${RUNAS[@]}" git -C "$REPO" pull --ff-only --quiet; then
    echo "FAIL git pull --ff-only (dirty or diverged tree) - nothing was stopped"
    exit 1
fi
echo "now at $(git rev-parse --short HEAD)"

# Signal the whole group of every role; the fallback covers a role that is not a
# group leader (started by hand from a shell).
stop_group() {
    local pattern="$1" pids pid
    pids=$(pgrep -f "$pattern" 2>/dev/null || true)
    [ -z "$pids" ] && return 0
    for pid in $pids; do
        kill -TERM "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    done
    sleep 2
    for pid in $pids; do
        kill -KILL "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
    done
    echo "stopped: $pattern"
}

for pattern in "${ROLES[@]}"; do stop_group "$pattern"; done
stop_group "$PANEL"
sleep 1

# A fresh panel in its own session: it must survive this script's exit.
cd "$REPO" || exit 1
NOHUP_LOG="${REPO}/logs/panel.log"
nohup setsid node "$PANEL" >>"$NOHUP_LOG" 2>&1 </dev/null &
sleep 2
if pgrep -f "$PANEL" >/dev/null 2>&1; then
    echo "panel started: pid $(pgrep -f "$PANEL" | head -1)"
else
    echo "FAIL the panel did not start - see logs/panel.log"
    exit 1
fi
echo "=== $(date -Is) update done"
