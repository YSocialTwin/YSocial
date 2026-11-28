#!/usr/bin/env bash
# Clean-install check BEFORE the core is merged: the core stays on decouple-zero, every other repository is on main
# (the state after phases A, B, C and E). Long: it clones everything into an empty folder and installs from scratch.
#
#   scripts/release/fresh_before_core.sh                 # WORK defaults to /tmp/ysocial_fresh_precore
#   WORK=/tmp/x RESUME=1 scripts/release/fresh_before_core.sh   # resume a run that was interrupted
#
# Nothing is pushed and no existing checkout is changed. After the core is on main use post_check.sh --fresh.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
CORE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
mkdir -p "$STATE_DIR"
# sed -E (not \| in a basic expression): the same on macOS and Linux
sed -E -e '/^YSocial:/!s/:(pre-merge-[a-z0-9]+|decouple-zero|platform-decoupling)/:main/' \
    -e '/^YSocial:/s/:.*$/:decouple-zero/' \
    -e "s#^HERE=.*#HERE=$CORE#" "$CORE/scripts/dev/fresh_install_check.sh" > "$STATE_DIR/fresh_precore.sh"
grep -E "^(YSocial|YServer|YCreator):" "$STATE_DIR/fresh_precore.sh"
WITH_YCREATOR=1 WORK="${WORK:-/tmp/ysocial_fresh_precore}" bash "$STATE_DIR/fresh_precore.sh"
