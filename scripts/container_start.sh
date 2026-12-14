#!/usr/bin/env bash
# Container entry used by run.sh: wallet bootstrap, panel, master, worker.
#
# Everything is driven by the environment, so the same image can be a master
# node, a worker node or both:
#   MASTER_REWARD_ADDRESS             start the master, paying to this address (no wallet)
#   WORKER_REWARD_ADDRESS            start a worker, paying to this address (no wallet)
#   MASTER_WALLET / MASTER_PASSWORD   legacy: start the master with a wallet
#   WORKER_WALLET / WORKER_PASSWORD   legacy: start a worker with a wallet
#   WORKER_MASTERS                    comma-separated master URLs
#   RESULTS_DIR                       results root (default /workspace/results)
#   MASTER_PORT / MASTER_BIND         master API (default 8000 / 0.0.0.0)
#   START_PANEL=0                     do not start the web panel
#
# The panel is started whenever its Node dependencies are present (they are
# baked into the image at /opt/panel, NODE_PATH points there). A wallet is
# created only when the name is missing; an existing wallet is opened with the
# given password, and a wrong password is reported by the process itself.
set -u
# The worker prints to stdout; without this a stopped process loses the buffered
# tail of its log.
export PYTHONUNBUFFERED=1

cd /workspace || exit 1
mkdir -p logs results

RESULTS_DIR="${RESULTS_DIR:-/workspace/results}"
MASTER_PORT="${MASTER_PORT:-8000}"
MASTER_BIND="${MASTER_BIND:-0.0.0.0}"
WORKER_NAME="${WORKER_NAME:-worker1}"
START_PANEL="${START_PANEL:-1}"

log() { printf '[start] %s\n' "$*"; }

wallet_cli() {
    python3 src/wallet/wallet.py --db "$RESULTS_DIR/keys.db" "$@"
}

wallet_exists() {
    wallet_cli --list 2>/dev/null | awk '{print $1}' | grep -qx "$1"
}

ensure_wallet() {
    local name="$1" password="$2"
    if [ -z "$name" ] || [ -z "$password" ]; then
        log "wallet '$name': name and password are required"
        return 1
    fi
    if wallet_exists "$name"; then
        log "wallet '$name' exists"
        return 0
    fi
    log "wallet '$name': creating"
    if ! printf '%s\n%s\n' "$password" "$password" | wallet_cli --create "$name" --password-stdin; then
        log "wallet '$name': creation failed (password at least 12 characters?)"
        return 1
    fi
}

start_panel() {
    if [ "$START_PANEL" != "1" ]; then
        return 0
    fi
    if ! node -e "require.resolve('express'); require.resolve('ejs')" >/dev/null 2>&1; then
        log "panel: express/ejs are not resolvable (NODE_PATH), trying npm install"
        if ! npm install --no-audit --no-fund >>logs/panel.log 2>&1; then
            log "panel: npm install failed; the panel is not started (see logs/panel.log)"
            return 0
        fi
    fi
    log "panel: https://0.0.0.0:8443 (log: logs/panel.log)"
    nohup node src/webserver/index.js >>logs/panel.log 2>&1 &
    PANEL_PID=$!
}

start_master() {
    # Pool style: an address is enough, no wallet and no password.
    if [ -n "${MASTER_REWARD_ADDRESS:-}" ]; then
        log "master: reward ${MASTER_REWARD_ADDRESS}, port $MASTER_PORT (log: logs/master.log)"
        nohup python3 src/master/main.py \
            --port "$MASTER_PORT" --results-dir "$RESULTS_DIR" \
            --reward-address "$MASTER_REWARD_ADDRESS" >>logs/master.stdout.log 2>&1 &
        MASTER_PID=$!
        return 0
    fi
    if [ -z "${MASTER_PASSWORD:-}" ]; then
        return 0
    fi
    ensure_wallet "${MASTER_WALLET:-master}" "$MASTER_PASSWORD" || return 0
    log "master: wallet '${MASTER_WALLET:-master}' (legacy), port $MASTER_PORT (log: logs/master.log)"
    # The master tees its own logs/master.log; stdout goes elsewhere so two
    # writers never share one file.
    MASTER_PASSWORD="$MASTER_PASSWORD" nohup python3 src/master/main.py \
        --port "$MASTER_PORT" --results-dir "$RESULTS_DIR" \
        --wallet "${MASTER_WALLET:-master}" >>logs/master.stdout.log 2>&1 &
    MASTER_PID=$!
}

start_worker() {
    local masters="${WORKER_MASTERS:-http://127.0.0.1:$MASTER_PORT}"
    local args=()
    local IFS=','
    for url in $masters; do
        [ -n "$url" ] && args+=(--master "$url")
    done
    unset IFS
    if [ -n "${WORKER_REWARD_ADDRESS:-}" ]; then
        log "worker '$WORKER_NAME': reward ${WORKER_REWARD_ADDRESS} -> $masters (log: logs/worker.log)"
        WORKER_MASTERS="$masters" WORKER_RESULTS_DIR="$RESULTS_DIR" \
            nohup python3 src/worker/template_worker.py \
            --name "$WORKER_NAME" --reward-address "$WORKER_REWARD_ADDRESS" \
            "${args[@]}" >>logs/worker.log 2>&1 &
        WORKER_PID=$!
        return 0
    fi
    if [ -z "${WORKER_PASSWORD:-}" ]; then
        return 0
    fi
    ensure_wallet "${WORKER_WALLET:-worker}" "$WORKER_PASSWORD" || return 0
    log "worker '$WORKER_NAME': wallet '${WORKER_WALLET:-worker}' (legacy) -> $masters (log: logs/worker.log)"
    WORKER_PASSWORD="$WORKER_PASSWORD" WORKER_MASTERS="$masters" \
        WORKER_RESULTS_DIR="$RESULTS_DIR" nohup python3 src/worker/template_worker.py \
        --name "$WORKER_NAME" --wallet "${WORKER_WALLET:-worker}" \
        "${args[@]}" >>logs/worker.log 2>&1 &
    WORKER_PID=$!
}

PANEL_PID=""
MASTER_PID=""
WORKER_PID=""

trap 'log "stopping"; for pid in "$PANEL_PID" "$MASTER_PID" "$WORKER_PID"; do
        [ -n "$pid" ] && kill "$pid" 2>/dev/null
      done; wait 2>/dev/null; exit 0' TERM INT

start_panel
start_master
start_worker

if [ -z "$PANEL_PID$MASTER_PID$WORKER_PID" ]; then
    log "nothing to start: set MASTER_REWARD_ADDRESS and/or WORKER_REWARD_ADDRESS"
    log "(legacy: MASTER_PASSWORD / WORKER_PASSWORD with a wallet)"
    log "the container stays alive: docker exec -it <name> bash"
fi

# Keep the container alive regardless of any single child: `panel.sh stop` and
# `panel.sh restart` stop or restart the panel only. They must not take the
# container down - a master started from the panel has to survive a panel
# restart (with `wait` above, the panel was the only child, so its exit ended
# the container and killed the master). sleep(5) bounds the delay before the
# TERM trap runs, well inside docker's 10 s stop timeout.
while true; do sleep 5; done
