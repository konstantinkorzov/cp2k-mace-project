#!/usr/bin/env bash
# Switch the checkout to a SIGNED release tag and restart the panel - started
# DETACHED by the panel's "New version" button.
#
# Why a separate script: the panel is one of the processes that must die (its
# code changed), so it cannot do this itself. The order below is deliberate:
#
#   1. fetch tags and CHECK the tag: it must be signed by a key pinned in
#      allowed_signers, and it must not be older than the running one. This
#      happens BEFORE any new code can run and BEFORE anything is stopped;
#   2. switch the checkout to the tag (detached HEAD). A dirty tree is a
#      refusal and NOTHING is stopped: a failed update must leave a working
#      panel and working roles;
#   3. every role (masters, workers, MACE), by process GROUP: the panel starts
#      them detached, so pgid == pid, and CP2K children go with their group;
#   4. the panel itself, then a fresh one with the same environment.
#
# With UPDATE_REQUIRE_SIGNED=1 (the default) the script verifies even when it
# is started by hand. UPDATE_TAG picks an explicit tag; without it the newest
# `v*` tag is used. UPDATE_ALLOWED_SIGNERS is the trust file - it is mounted
# read-only from the host and never comes from the repository.
#
# The panel runs as root in the container while the repository belongs to the
# operator: git runs AS THE OWNER (setpriv), otherwise every new file would
# become root-owned and the operator could not edit it.
#
# Log: logs/update.log (the panel's log is logs/panel.log).
set -uo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
PANEL="src/webserver/index.js"
ROLES=("src/master/main.py" "src/worker/template_worker.py" "mace_pipeline/run_mace.py")
LOG="${REPO}/logs/update.log"
TRUST="${UPDATE_ALLOWED_SIGNERS:-/etc/cp2k/allowed_signers}"
REQUIRE="${UPDATE_REQUIRE_SIGNED:-1}"
TAG="${UPDATE_TAG:-}"
# Read-only git: safe.directory because the panel is root and the checkout
# belongs to the operator. Verification writes nothing, so it runs as root -
# ssh-keygen fails under setpriv when the image has no passwd entry for the
# checkout's uid ("No user exists for uid 1000").
SAFE=(git -C "$REPO" -c "safe.directory=$REPO")

cd "$REPO" || exit 1
mkdir -p "$REPO/logs"
exec >>"$LOG" 2>&1

echo "=== $(date -Is) update: HEAD $(${SAFE[@]} rev-parse --short HEAD 2>/dev/null || echo '?')" \
     "require-signed=$REQUIRE tag=${TAG:-<newest>}"

RUNAS=()
if [ "$(id -u)" = "0" ]; then
    OWNER_UID=$(stat -c '%u' "$REPO" 2>/dev/null || echo "")
    OWNER_GID=$(stat -c '%g' "$REPO" 2>/dev/null || echo "")
    if [ -n "$OWNER_UID" ] && [ "$OWNER_UID" != "0" ] \
            && command -v setpriv >/dev/null 2>&1; then
        RUNAS=(setpriv --reuid="$OWNER_UID" --regid="$OWNER_GID" --clear-groups)
        echo "git as uid $OWNER_UID (the repository owner)"
    fi
fi

# 1a. Fetch tags: this changes no file in the tree.
if ! "${RUNAS[@]}" "${SAFE[@]}" fetch --quiet --tags --prune origin; then
    echo "FAIL git fetch --tags (network or remote?) - nothing was stopped"
    exit 1
fi

# 1b. Pick the release: an explicit tag from the panel, else the newest v*.
if [ -z "$TAG" ]; then
    TAG=$("${SAFE[@]}" tag --list 'v*' --sort=-v:refname | head -n 1)
fi
if [ -z "$TAG" ]; then
    echo "FAIL no release tag v* - nothing was stopped"
    exit 1
fi
echo "target tag: $TAG"

# 1c. Verify the signature BEFORE any new code can run.
if [ "$REQUIRE" = "1" ]; then
    if [ ! -f "$TRUST" ]; then
        echo "FAIL no allowed_signers at $TRUST - nothing was stopped"
        exit 1
    fi
    if ! "${SAFE[@]}" -c "gpg.ssh.allowedSignersFile=$TRUST" \
            verify-tag "$TAG"; then
        echo "FAIL $TAG is not signed by a pinned key - nothing was stopped"
        exit 1
    fi
    echo "signature OK: $TAG"
fi

# 1d. Never move backwards: an old signed tag is a rollback to old code.
CUR=$("${SAFE[@]}" describe --tags --abbrev=0 2>/dev/null || true)
if [ -n "$CUR" ] && [ "$CUR" != "$TAG" ]; then
    FIRST=$(printf '%s\n%s\n' "$CUR" "$TAG" | sort -V | head -n 1)
    if [ "$FIRST" = "$TAG" ]; then
        echo "FAIL $TAG is older than $CUR - refusing a rollback"
        exit 1
    fi
fi

# 1e. The tag must be ahead of HEAD. A tag that is already behind (the
#     checkout has commits the release does not) would roll the code back even
#     though its version string is the running one.
AHEAD=$("${SAFE[@]}" rev-list --count "HEAD..$TAG" 2>/dev/null || echo 0)
if [ "$AHEAD" = "0" ] \
        && [ "$("${SAFE[@]}" rev-parse HEAD)" \
             != "$("${SAFE[@]}" rev-parse "$TAG^{commit}")" ]; then
    echo "FAIL $TAG is already behind HEAD - refusing a rollback"
    exit 1
fi

# 1f. Local settings live in tracked files (src/config.json, src/worker.json):
#     the panel saves them in place, so any changed setting makes the tree
#     dirty. They must not block an update: save them aside, clean the files
#     for the checkout, and overlay the saved settings on the new release
#     below. Any OTHER dirty tracked file (local code changes) is still a
#     refusal, and nothing is stopped.
SETTINGS_FILES=("src/config.json" "src/worker.json")
SAVE_DIR=""
FOREIGN=""
while IFS= read -r f; do
    [ -z "$f" ] && continue
    keep=0
    for a in "${SETTINGS_FILES[@]}"; do
        [ "$f" = "$a" ] && keep=1
    done
    if [ "$keep" = "1" ] && [ -f "$REPO/$f" ]; then
        [ -z "$SAVE_DIR" ] && SAVE_DIR=$(mktemp -d)
        mkdir -p "$SAVE_DIR/$(dirname "$f")"
        cp -p "$REPO/$f" "$SAVE_DIR/$f"
    else
        FOREIGN="$FOREIGN $f"
    fi
done < <("${RUNAS[@]}" "${SAFE[@]}" diff --name-only 2>/dev/null || true)
if [ -n "$FOREIGN" ]; then
    echo "FAIL dirty tree ($FOREIGN) - commit or stash local code changes; nothing was stopped"
    exit 1
fi
if [ -n "$SAVE_DIR" ]; then
    echo "local settings saved for merge: src/config.json / src/worker.json"
    # The previous release versions: only the keys that differ between the
    # saved local file and THIS old release become the results overlay; new
    # release defaults apply everywhere else.
    "${SAFE[@]}" show HEAD:src/config.json > "$SAVE_DIR/base_config.json" 2>/dev/null || true
    "${SAFE[@]}" show HEAD:src/worker.json > "$SAVE_DIR/base_worker.json" 2>/dev/null || true
    [ -s "$SAVE_DIR/base_config.json" ] || rm -f "$SAVE_DIR/base_config.json"
    [ -s "$SAVE_DIR/base_worker.json" ] || rm -f "$SAVE_DIR/base_worker.json"
    "${RUNAS[@]}" "${SAFE[@]}" checkout -- "${SETTINGS_FILES[@]}" 2>/dev/null || true
fi

merge_saved_settings() {
    [ -n "$SAVE_DIR" ] || return 0
    local extra=()
    [ -f "$SAVE_DIR/base_config.json" ] && extra+=(--base-config "$SAVE_DIR/base_config.json")
    [ -f "$SAVE_DIR/base_worker.json" ] && extra+=(--base-worker "$SAVE_DIR/base_worker.json")
    if ! PYTHONPATH="$REPO/src" python3 "$REPO/scripts/merge_local_settings.py" \
            --release-root "$REPO" \
            --local-config "$SAVE_DIR/src/config.json" \
            --local-worker "$SAVE_DIR/src/worker.json" "${extra[@]}"; then
        echo "FAIL merging local settings (saved copy: $SAVE_DIR) - nothing was stopped"
        return 1
    fi
    if [ "$(id -u)" = "0" ] && [ -n "${OWNER_UID:-}" ] && [ "$OWNER_UID" != "0" ]; then
        chown "$OWNER_UID:$OWNER_GID" \
            "$REPO/src/config.json" "$REPO/src/worker.json" 2>/dev/null || true
    fi
    return 0
}

# 2. Switch the tree. The tag is what was verified; a branch is used only when
#    signatures are explicitly not required and no tag was named.
if [ "$REQUIRE" = "1" ] || [ -n "${UPDATE_TAG:-}" ]; then
    if ! "${RUNAS[@]}" "${SAFE[@]}" checkout --quiet --detach "$TAG"; then
        echo "FAIL git checkout $TAG (dirty tree?) - nothing was stopped"
        exit 1
    fi
    echo "now at $(${SAFE[@]} rev-parse --short HEAD) ($TAG)"
else
    if ! "${RUNAS[@]}" "${SAFE[@]}" pull --ff-only --quiet; then
        echo "FAIL git pull --ff-only (dirty or diverged tree) - nothing was stopped"
        exit 1
    fi
    echo "now at $(${SAFE[@]} rev-parse --short HEAD)"
fi
if ! merge_saved_settings; then
    exit 1
fi
# The overlay is written; the temporary copy of the old settings is no longer
# needed (a failed merge above keeps it for manual recovery and says where).
if [ -n "$SAVE_DIR" ]; then
    rm -rf "$SAVE_DIR"
    SAVE_DIR=""
fi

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
