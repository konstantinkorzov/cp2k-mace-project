#!/usr/bin/env bash
# Update node(s) to the newest signed release tag in one command.
#
#   make update                                # this node/container, local, no SSH
#   make update UPDATE_TAG=v31.0.0             # explicit signed tag
#   make update SERVERS="root@213.189.217.111 root@94.249.197.247"  # remote SSH
#   make update SSH_KEY=/mnt/c/Users/papa/.ssh/chatbox_vps
#
# On every server the script runs `docker exec ... bash scripts/panel_update.sh`
# inside the cp2k-mace-cpu container: the signed tag is verified BEFORE anything
# is stopped, local config.json/worker.json settings are preserved and merged,
# the roles and the panel are restarted. Roles that were running before the
# update (master, worker) are started again with their previous command line if
# the fresh panel did not bring them back. A key on /mnt/c (drvfs) is copied to
# a 0600 temporary file first: ssh refuses keys readable by others.
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1

SERVERS="${SERVERS:-root@213.189.217.111}"
CONTAINER="${CONTAINER:-cp2k-mace-cpu}"
TAG="${UPDATE_TAG:-}"
KEY="${SSH_KEY:-}"
DRY="${DRY:-0}"

usage() {
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
}

for arg in "$@"; do
    case "$arg" in
        --dry-run|-n) DRY=1 ;;
        -h|--help) usage; exit 0 ;;
        -*) echo "FAIL unknown option: $arg"; exit 2 ;;
        *) SERVERS="$arg" ;;
    esac
done

ALL_LOCAL=1
for server in $SERVERS; do
    [ "$server" = "local" ] || ALL_LOCAL=0
done
KEY_TMP=""
if [ "$ALL_LOCAL" = 0 ]; then
    if [ -z "$KEY" ]; then
        for candidate in \
            "$HOME/.ssh/chatbox_vps" \
            "/mnt/c/Users/$USER/.ssh/chatbox_vps" \
            "/mnt/c/Users/${USER^}/.ssh/chatbox_vps" \
            "$HOME/.ssh/id_ed25519"; do
            if [ -f "$candidate" ]; then
                KEY="$candidate"
                break
            fi
        done
    fi
    if [ -z "$KEY" ] || [ ! -f "$KEY" ]; then
        echo "FAIL SSH key not found; pass SSH_KEY=/path/to/key or 'make update SSH_KEY=...'"
        echo "(on the node itself use: make update SERVERS=local)"
        exit 2
    fi
    KEY_TMP="$(mktemp)"
    trap 'rm -f "$KEY_TMP"' EXIT
    cp "$KEY" "$KEY_TMP"
    chmod 600 "$KEY_TMP"
fi

run_local() {
    echo "=== local (this container/repo)"
    # Inside the runtime container the repo is /workspace and panel_update.sh
    # runs directly. From the host checkout of a node (SERVERS=local) the
    # same script must run INSIDE the container: docker exec -w /workspace.
    if [ -f /.dockerenv ] || [ "$ROOT" = "/workspace" ]; then
        if [ "$DRY" = 1 ]; then
            echo "UPDATE_TAG='$TAG' bash scripts/panel_update.sh"
        elif [ -n "$TAG" ]; then
            UPDATE_TAG="$TAG" bash scripts/panel_update.sh
        else
            bash scripts/panel_update.sh
        fi
        return
    fi
    if command -v docker >/dev/null 2>&1 \
            && docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$CONTAINER"; then
        if [ "$DRY" = 1 ]; then
            echo "docker exec -w /workspace $CONTAINER env UPDATE_TAG='$TAG' bash scripts/panel_update.sh"
        elif [ -n "$TAG" ]; then
            docker exec -w /workspace "$CONTAINER" env UPDATE_TAG="$TAG" bash scripts/panel_update.sh
        else
            docker exec -w /workspace "$CONTAINER" bash scripts/panel_update.sh
        fi
        return
    fi
    echo "FAIL local update: not inside the container and no running $CONTAINER"
    echo "  run inside the container (/workspace) or pass SERVERS=root@host"
    return 1
}

rc_all=0
for server in $SERVERS; do
    if [ "$server" = "local" ]; then
        run_local
        rc=$?
    elif [ "$DRY" = 1 ]; then
        echo "=== $server (dry-run)"
        if [ -n "$TAG" ]; then
            echo "docker exec -w /workspace $CONTAINER env UPDATE_TAG=$TAG bash scripts/panel_update.sh"
        else
            echo "docker exec -w /workspace $CONTAINER bash scripts/panel_update.sh"
        fi
        rc=0
    else
        echo "=== $server"
        ssh -i "$KEY_TMP" -o BatchMode=yes -o ConnectTimeout=15 \
            -o StrictHostKeyChecking=accept-new "$server" \
            "CONTAINER=$(printf '%q' "$CONTAINER") UPDATE_TAG=$(printf '%q' "$TAG") bash -s" <<'REMOTE'
set -uo pipefail
# Remember the roles that run now: panel_update.sh stops every role and starts
# the panel, but a role that was started by hand (or adopted, not registered)
# would stay down. Restore it with the same argv afterwards.
docker exec -w /workspace "$CONTAINER" bash -c '
    : > /tmp/cp2k_update_roles.txt
    for pat in "^python3 src/master/main.py" "^python3 src/worker/template_worker.py"; do
        for pid in $(pgrep -f "$pat" 2>/dev/null || true); do
            tr "\0" " " < "/proc/$pid/cmdline" >> /tmp/cp2k_update_roles.txt || true
            echo >> /tmp/cp2k_update_roles.txt
        done
    done
'
if [ -n "${UPDATE_TAG:-}" ]; then
    docker exec -w /workspace "$CONTAINER" env UPDATE_TAG="$UPDATE_TAG" bash scripts/panel_update.sh
else
    docker exec -w /workspace "$CONTAINER" bash scripts/panel_update.sh
fi
rc=$?
if [ "$rc" -eq 0 ]; then
    sleep 4
    docker exec -w /workspace "$CONTAINER" bash -c '
        while IFS= read -r line; do
            [ -z "$line" ] && continue
            case "$line" in
                *src/master/main.py*)
                    pat="^python3 src/master/main.py"; log="logs/master.stdout.log" ;;
                *src/worker/template_worker.py*)
                    pat="^python3 src/worker/template_worker.py"; log="logs/worker.log" ;;
                *) continue ;;
            esac
            # Restore every saved role whose exact argv is not running: a
            # second worker on the same node must not be skipped just because
            # the panel already restored the first one of the same kind.
            found=0
            for pid in $(pgrep -f "$pat" 2>/dev/null || true); do
                cur=$(tr "\0" " " < "/proc/$pid/cmdline" 2>/dev/null || true)
                if [ "$cur" = "$line" ]; then found=1; break; fi
            done
            if [ "$found" = 1 ]; then
                echo "role running: $pat"
                continue
            fi
            cd /workspace || continue
            read -r -a argv <<< "$line"
            setsid nohup "${argv[@]}" >>"$log" 2>&1 < /dev/null &
            sleep 1
            echo "role restored: $pat"
        done < /tmp/cp2k_update_roles.txt
    '
fi
echo "--- update log (tail):"
docker exec -w /workspace "$CONTAINER" bash -c 'tail -15 logs/update.log 2>/dev/null || true'
echo "--- version and roles:"
docker exec -w /workspace "$CONTAINER" bash -c '
    echo "version: $(git describe --tags --always 2>/dev/null || echo '?')"
    echo "commit:  $(git rev-parse --short HEAD 2>/dev/null || echo '?')"
    ps -eo pid,etime,args | grep -E "src/master/main.py|src/worker/template_worker.py|src/webserver/index.js" | grep -v grep || true
'
exit $rc
REMOTE
        rc=$?
    fi
    if [ "$rc" -ne 0 ]; then
        echo "FAIL $server (exit $rc)"
        rc_all=1
    else
        echo "OK $server"
    fi
done
exit "$rc_all"
