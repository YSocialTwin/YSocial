#!/usr/bin/env bash
# Hotfix 4.1.1: pip constraint path with spaces + YCreator private in the built-in catalogue.
#
#   scripts/release/hotfix_4_1_1.sh              # dry run: checks and prints what it would do
#   scripts/release/hotfix_4_1_1.sh --execute    # merge, bump, commit, tag (local only)
#   scripts/release/hotfix_4_1_1.sh --execute --push   # ... and push main of both repos and the tag
#
# Order matters: the registry goes first (the core's copy of the catalogue is checked against it),
# the tag last (it starts the packaging workflow). Never force-pushes. Resumable: finished steps are skipped.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
EXEC=0; PUSH=0; VER=4.1.1; TAG=v4.1.1
for a in "$@"; do case "$a" in --execute) EXEC=1 ;; --push) PUSH=1 ;; *) echo "unknown option $a"; exit 2 ;; esac; done
[ $PUSH = 1 ] && [ $EXEC = 0 ] && { echo "--push needs --execute"; exit 2; }
REG="$CORE/plugin-registry"; FIXB=fix-constraints-path-spaces; REGB=creator-private
export GIT_AUTHOR_NAME="Giulio Rossetti" GIT_AUTHOR_EMAIL="" GIT_COMMITTER_NAME="Giulio Rossetti" GIT_COMMITTER_EMAIL=""
TRAILERS='Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>
Claude-Session: https://claude.ai/code/session_01Gr2XS4TNFgny4x3U8ubQWw'
run() { if [ $EXEC = 1 ]; then echo "  >> $*"; "$@" || { echo "  STOP: command failed"; exit 1; }; else echo "  DRY $*"; fi; }
clean() { [ -z "$(git_in "$1" status --porcelain --untracked-files=no)" ]; }
merged() { git_in "$1" merge-base --is-ancestor "$2" "$3" 2>/dev/null; }

echo "== 0. Checks"
for d in "$CORE" "$REG"; do clean "$d" && ok "clean: $(basename "$d")" || bad "uncommitted changes in $d"; done
git_in "$REG" rev-parse --verify -q "$REGB" >/dev/null || git_in "$REG" rev-parse --verify -q main >/dev/null || bad "registry branch $REGB missing"
git_in "$CORE" rev-parse --verify -q "$FIXB" >/dev/null || git_in "$CORE" rev-parse --verify -q main >/dev/null || bad "core branch $FIXB missing"
for d in "$CORE" "$REG"; do git_in "$d" fetch -q origin 2>/dev/null || warn "fetch failed in $(basename "$d") (offline?)"; done
git_in "$CORE" rev-parse -q --verify "refs/tags/$TAG" >/dev/null && warn "tag $TAG already exists locally"
[ -n "$(git_in "$CORE" ls-remote --tags origin "$TAG" 2>/dev/null)" ] && bad "tag $TAG already on origin: nothing to do"
if ! merged "$REG" "$REGB" main; then
  merged "$REG" origin/main main || bad "registry main is behind origin/main: pull first"
  git_in "$REG" merge-base --is-ancestor main "$REGB" && ok "registry: $REGB fast-forwards main" || bad "registry: $REGB does not descend from main"
fi
[ $FAILED -gt 0 ] && { echo "$FAILED problem(s): stopping."; exit 1; }

echo "== 1. Quality gates on the fix branch"
if git_in "$CORE" rev-parse --verify -q "$FIXB" >/dev/null && ! merged "$CORE" "$FIXB" main; then
  run git_in "$CORE" checkout -q "$FIXB"
  CHECK_FILES="y_web/src/external_runtime/manager.py y_web/tests/test_managed_python.py"
  if command -v black >/dev/null; then ( cd "$CORE" && black --check -q $CHECK_FILES ) && ok "black" || { bad "black: run 'black $CHECK_FILES'"; exit 1; }; else warn "black not installed: skipped"; fi
  if command -v isort >/dev/null; then ( cd "$CORE" && isort --check -q $CHECK_FILES ) && ok "isort" || { bad "isort: run 'isort $CHECK_FILES'"; exit 1; }; else warn "isort not installed: skipped"; fi
  ( cd "$CORE" && $PY -m pytest -q y_web/tests/test_managed_python.py ) && ok "pytest test_managed_python" || { bad "tests failed"; exit 1; }
  ( cd "$CORE" && $PY scripts/packaging/sync_builtin_plugins.py --verify ) >/dev/null && ok "builtin_plugins.json matches its hash" || { bad "sync --verify failed"; exit 1; }
else ok "fix branch already merged (or missing): skipped"; fi

echo "== 2. Plugin registry: fast-forward main, push"
if ! merged "$REG" "$REGB" main; then
  run git_in "$REG" checkout -q main
  run git_in "$REG" merge --ff-only "$REGB"
fi
[ $PUSH = 1 ] && run git_in "$REG" push origin main || echo "  (push of the registry skipped: use --push)"

echo "== 3. Core: merge the fix branch into main"
run git_in "$CORE" checkout -q main
if git_in "$CORE" rev-parse --verify -q "$FIXB" >/dev/null && ! merged "$CORE" "$FIXB" main; then
  run git_in "$CORE" merge --no-ff "$FIXB" -m "Merge $FIXB into main

$TRAILERS"
else ok "already merged"; fi
if [ $EXEC = 1 ]; then ( cd "$CORE" && $PY scripts/packaging/sync_builtin_plugins.py --check-latest ) && ok "catalogue == registry main" || { [ $PUSH = 0 ] && warn "registry not pushed yet: the check compares with GitHub" || { bad "catalogue differs from registry main"; exit 1; }; }; fi

echo "== 4. Version $VER (VERSION, tauri.conf.json, Cargo.toml) and CHANGELOG"
if [ "$(cat "$CORE/VERSION")" != "$VER" ]; then
  if [ $EXEC = 1 ]; then
    ( cd "$CORE" && printf '%s\n' "$VER" > VERSION \
      && sed -i.bak -E '1,10s/^(  "version": ")[^"]+(",)/\1'"$VER"'\2/' installer/src-tauri/tauri.conf.json \
      && sed -i.bak -E '1,10s/^(version = ")[^"]+(")/\1'"$VER"'\2/' installer/src-tauri/Cargo.toml \
      && rm -f installer/src-tauri/*.bak \
      && $PY - "$VER" <<'PYEOF'
import re, subprocess, sys
ver = sys.argv[1]
date = subprocess.run(["git", "log", "-1", "--format=%cs", "v4.1.0"], capture_output=True, text=True).stdout.strip()
text = open("CHANGELOG.md", encoding="utf-8").read()
if f"## [{ver}]" not in text:
    text = text.replace("## [Unreleased]", f"## [Unreleased]\n\n## [{ver}] - {{today}}\n\n### Fixed\n\n"
        "- Installing a plugin failed on macOS (and wherever the data folder has a space in its path) with \"Could not open constraint file\": pip splits `PIP_CONSTRAINT` on white space, so the constraint file is now passed with `-c`.\n"
        "- YCreator is listed as a private built-in plugin until its repository is public; it was offered to every administrator although it could not be installed.\n\n"
        f"## [4.1.0] - {date}", 1)
    import datetime
    text = text.replace("{today}", datetime.date.today().isoformat())
open("CHANGELOG.md", "w", encoding="utf-8").write(text)
PYEOF
    ) || { echo "  STOP: version bump failed"; exit 1; }
    git_in "$CORE" --no-pager diff --stat | tail -6
    run git_in "$CORE" add VERSION installer/src-tauri/tauri.conf.json installer/src-tauri/Cargo.toml CHANGELOG.md
    run git_in "$CORE" commit -q -m "Release: version $VER

$TRAILERS"
  else echo "  DRY bump VERSION/tauri.conf.json/Cargo.toml to $VER, changelog: [Unreleased] -> [4.1.0] + new [$VER]"; fi
else ok "version already $VER"; fi

echo "== 5. Tag $TAG and push"
git_in "$CORE" rev-parse -q --verify "refs/tags/$TAG" >/dev/null || run git_in "$CORE" tag -a "$TAG" -m "YSocial $VER"
if [ $PUSH = 1 ]; then run git_in "$CORE" push origin main; run git_in "$CORE" push origin "$TAG"
else echo "  (push skipped: run 'git push origin main && git push origin $TAG' or rerun with --push)"; fi

echo; [ $EXEC = 1 ] && echo "Done. The tag push starts the packaging workflow (draft release $TAG)." || echo "Dry run complete: nothing changed."
echo "After the draft is built: check assets and SHA256SUMS, publish, then scripts/release/post_check.sh --remote"
