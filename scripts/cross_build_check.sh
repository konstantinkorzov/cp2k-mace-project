#!/usr/bin/env bash
# Cross-build acceptance check: compute the small H2O n=3 v8 case on CP2K
# build A, verify the WFN and energy on CP2K build B (the master 3-step state
# acceptance), require |dE| <= 0.02 eV.
#
#   scripts/cross_build_check.sh [IMAGE_A] [IMAGE_B]
#
# Defaults: cp2k-mace-cpu:py312 (CP2K 2024.3 check image) and
#           cp2k-mace-cpu:cp2k2026 (CP2K 2026.2 production image).
# Env: CROSS_CP2K_A / CROSS_CP2K_B, CROSS_BUILD_DIR.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
A="${1:-${CROSS_CP2K_A:-cp2k-mace-cpu:py312}}"
B="${2:-${CROSS_CP2K_B:-cp2k-mace-cpu:cp2k2026}}"
WORK="${CROSS_BUILD_DIR:-$(mktemp -d)}"
mkdir -p "$WORK"
run_in() {
  local img="$1" mode="$2"
  echo "== $img: $mode"
  docker run --rm --entrypoint bash \
    -v "$ROOT:/workspace:ro" -v "$WORK:$WORK" -w /workspace \
    -e PYTHONPATH=/workspace/src "$img" \
    -c "python3 scripts/cross_build_check.py $mode $WORK"
}
run_in "$A" compute
run_in "$B" verify
