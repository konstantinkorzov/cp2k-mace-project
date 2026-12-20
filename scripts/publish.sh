#!/usr/bin/env bash
# Publish a release in one command: create a SIGNED tag and push the branch
# and the tag together (one atomic push).
#
#   scripts/publish.sh              next patch tag in the protocol series
#                                   (v31.0.0, v31.0.1, ...)
#   scripts/publish.sh v31.0.2      an explicit tag (the v prefix is optional)
#   scripts/publish.sh --dry-run    show what would be created and pushed
#   RELEASE_SERIES=v31.0 scripts/publish.sh  override the series
#
# The nodes accept an update only when the tag verifies against their
# allowed_signers (doc/en|ru/PUBLISHING.md, section 5), so this script refuses
# to publish without SSH signing configured.
set -uo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO" || exit 1
REMOTE="${PUBLISH_REMOTE:-origin}"
DRY=0
TAG=""

usage() {
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
}

for arg in "$@"; do
    case "$arg" in
        --dry-run|-n) DRY=1 ;;
        -h|--help) usage; exit 0 ;;
        -*) echo "FAIL unknown option: $arg"; exit 2 ;;
        *) TAG="$arg" ;;
    esac
done

next_patch() {
    local t="${1#v}" major minor patch
    IFS=. read -r major minor patch <<< "$t"
    case "${major}${minor}${patch}" in
        ''|*[!0-9]*) return 1 ;;
    esac
    printf 'v%s.%s.%s\n' "$major" "$minor" "$((patch + 1))"
}

protocol_series() {
    local pv
    pv=$(sed -n 's/^PROTOCOL_VERSION = "v\([0-9][0-9.]*\)".*/\1/p' \
        src/dftnet/protocol/consensus.py | head -n 1)
    [ -n "$pv" ] || return 1
    case "$pv" in
        *.*) printf 'v%s\n' "$pv" ;;
        *) printf 'v%s.0\n' "$pv" ;;
    esac
}
SERIES="${RELEASE_SERIES:-$(protocol_series || true)}"
if [ -z "$SERIES" ]; then
    echo "FAIL cannot read PROTOCOL_VERSION from src/dftnet/protocol/consensus.py"
    exit 1
fi

# 1. Clean tree, on a branch: what is pushed must be exactly a commit.
if [ -n "$(git status --porcelain)" ]; then
    echo "FAIL the working tree is dirty - commit or stash first:"
    git status --short
    exit 1
fi
BRANCH=$(git rev-parse --abbrev-ref HEAD)
if [ "$BRANCH" = "HEAD" ]; then
    echo "FAIL detached HEAD - check out the branch to publish first"
    exit 1
fi

# 2. The tag must be signed (that is what the nodes verify).
FORMAT=$(git config --get gpg.format || true)
SIGNKEY=$(git config --get user.signingkey || true)
if [ "$FORMAT" != "ssh" ] || [ -z "$SIGNKEY" ]; then
    echo "FAIL signed tags are required; configure SSH signing:"
    echo "  git config gpg.format ssh"
    echo "  git config user.signingkey ~/.ssh/release_ed25519.pub"
    exit 1
fi
KEY_PATH="${SIGNKEY/#\~/$HOME}"
if [ ! -f "$KEY_PATH" ] && [ ! -f "$KEY_PATH.pub" ]; then
    echo "FAIL signing key not found: $SIGNKEY"
    exit 1
fi

# 3. Refresh the tags BEFORE choosing the next number: a stale local tag
#    list must not make publish reuse an old number or reset the series.
if ! git fetch --quiet --tags "$REMOTE"; then
    echo "FAIL git fetch $REMOTE (network or credentials) - nothing was published"
    exit 1
fi

# 3b. Pick the tag: explicit, or the next patch in the protocol series.
if [ -z "$TAG" ]; then
    LATEST=$(git tag --list "${SERIES}.*" --sort=-v:refname | head -n 1)
    if [ -z "$LATEST" ]; then
        TAG="${SERIES}.0"
    else
        TAG=$(next_patch "$LATEST") || {
            echo "FAIL cannot bump '$LATEST' - pass the tag explicitly"
            exit 1
        }
    fi
fi
case "$TAG" in
    v*) ;;
    *) TAG="v$TAG" ;;
esac
HEAD_SHA=$(git rev-parse HEAD)
REUSED=0
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
    if [ "$(git rev-parse "$TAG^{commit}")" != "$HEAD_SHA" ]; then
        echo "FAIL tag $TAG already exists and does not point at HEAD ($(git rev-parse --short HEAD))"
        exit 1
    fi
    REUSED=1        # a previous run created the tag but the push failed
fi

# 4. In sync with the remote branch: never publish on top of a missing commit.
REMOTE_HEAD=$(git rev-parse -q --verify "refs/remotes/$REMOTE/$BRANCH" || true)
if [ -n "$REMOTE_HEAD" ] && ! git merge-base --is-ancestor "$REMOTE_HEAD" HEAD; then
    echo "FAIL $REMOTE/$BRANCH has commits you do not have - pull/rebase first"
    exit 1
fi

# 4b. Already on the remote: finish without touching anything; a tag that
#     points somewhere else is a mistake, not a no-op.
REMOTE_TAG=$(git ls-remote "$REMOTE" "refs/tags/$TAG^{}" 2>/dev/null | awk '{print $1}')
if [ -n "$REMOTE_TAG" ]; then
    if [ "$REMOTE_TAG" = "$HEAD_SHA" ]; then
        echo "$TAG is already on $REMOTE at $(git rev-parse --short HEAD) - branch refs only"
        REUSED=2
    else
        echo "FAIL remote tag $TAG points to $REMOTE_TAG, HEAD is $HEAD_SHA"
        exit 1
    fi
fi

# 5. Create the signed tag (unless it is the reused one).
if [ "$REUSED" = "0" ]; then
    if [ "$DRY" = "1" ]; then
        echo "would sign tag $TAG at $(git rev-parse --short HEAD) on $BRANCH"
    elif ! git tag -s -m "$TAG" "$TAG"; then
        echo "FAIL could not create the signed tag $TAG (ssh-keygen or passphrase?)"
        exit 1
    fi
fi

REFS=("HEAD:refs/heads/$BRANCH" "refs/tags/$TAG")
# A fresh clone gets the default branch: fast-forward `main` as well when the
# current branch is not main and the remote main is an ancestor of HEAD (a
# diverged main is never overwritten - that is another line of work).
if [ "$BRANCH" != "main" ]; then
    REMOTE_MAIN=$(git rev-parse -q --verify "refs/remotes/$REMOTE/main" || true)
    if [ -z "$REMOTE_MAIN" ] || git merge-base --is-ancestor "$REMOTE_MAIN" HEAD; then
        REFS+=("HEAD:refs/heads/main")
    else
        echo "note: $REMOTE/main is not an ancestor of HEAD - main is left untouched"
    fi
fi

if [ "$DRY" = "1" ]; then
    echo "dry-run: would push ${REFS[*]} to $REMOTE"
    exit 0
fi

# 6. One atomic push: the branch, main and the tag arrive together or not at all.
if ! git push --atomic "$REMOTE" "${REFS[@]}"; then
    echo "FAIL git push $REMOTE (credentials or network?)"
    echo "  hint: an https remote needs a token:"
    echo "    git config --global credential.helper store   # then push once with a PAT"
    if [ "$REUSED" = "0" ]; then
        git tag -d "$TAG" >/dev/null && echo "local tag $TAG removed - fix and rerun"
    fi
    exit 1
fi

# 7. Check the remote: the tag must dereference to the commit we pushed.
PEELED=$(git ls-remote "$REMOTE" "refs/tags/$TAG^{}" 2>/dev/null | awk '{print $1}')
if [ -n "$PEELED" ] && [ "$PEELED" != "$HEAD_SHA" ]; then
    echo "FAIL remote $TAG points to $PEELED, HEAD is $HEAD_SHA"
    exit 1
fi
echo "published $TAG -> $(git rev-parse --short HEAD) on $BRANCH"
echo "nodes: the panel offers the update when a signed tag is ahead of them;"
echo "       it verifies the tag against /etc/cp2k/allowed_signers before checkout."
