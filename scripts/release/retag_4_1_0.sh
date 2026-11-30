#!/usr/bin/env bash
# Moves the tag v4.1.0 (and its release) onto the commit that contains the pip-constraint fix and
# "YCreator private". Only meant for a release nobody has installed yet.
#
#   scripts/release/retag_4_1_0.sh                      # dry run: checks, prints every step
#   scripts/release/retag_4_1_0.sh --execute            # fixes + merge + changelog + local tag (nothing leaves the machine)
#   scripts/release/retag_4_1_0.sh --execute --push     # + push registry/core main, DELETE release+tag on GitHub, push the new tag
#
# --push asks you to type a confirmation word before it deletes the published release.
# The notes and the title of the published release are saved first (release-state/notes/YSocial_v4.1.0.*)
# and restored by "scripts/release/retag_4_1_0.sh --restore" once the workflow has recreated the draft.
set -u
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
EXEC=0; PUSH=0; RESTORE=0; TAG=v4.1.0
for a in "$@"; do case "$a" in --execute) EXEC=1 ;; --push) PUSH=1 ;; --restore) RESTORE=1 ;; *) echo "unknown option $a"; exit 2 ;; esac; done
[ $PUSH = 1 ] && [ $EXEC = 0 ] && { echo "--push needs --execute"; exit 2; }
REPO=YSocialTwin/YSocial; REG="$CORE/plugin-registry"; FIXB=fix-constraints-path-spaces; REGB=creator-private
NOTES="$STATE_DIR/notes"; mkdir -p "$NOTES"
export GIT_AUTHOR_NAME="Giulio Rossetti" GIT_AUTHOR_EMAIL="" GIT_COMMITTER_NAME="Giulio Rossetti" GIT_COMMITTER_EMAIL=""
TRAILERS='Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>
Claude-Session: https://claude.ai/code/session_01Gr2XS4TNFgny4x3U8ubQWw'
run() { if [ $EXEC = 1 ]; then echo "  >> $*"; "$@" || { echo "  STOP: command failed"; exit 1; }; else echo "  DRY $*"; fi; }
clean() { [ -z "$(git_in "$1" status --porcelain --untracked-files=no)" ]; }
merged() { git_in "$1" merge-base --is-ancestor "$2" "$3" 2>/dev/null; }

if [ $RESTORE = 1 ]; then
  echo "== Restore title and notes on the new draft"
  [ -s "$NOTES/YSocial_v4.1.0.title" ] && [ -s "$NOTES/YSocial_v4.1.0.body.md" ] || { echo "saved title/notes missing in $NOTES"; exit 1; }
  gh release view "$TAG" -R $REPO --json isDraft -q .isDraft | grep -q true || { echo "the release $TAG is not a draft yet: wait for the workflow"; exit 1; }
  gh release edit "$TAG" -R $REPO --title "$(cat "$NOTES/YSocial_v4.1.0.title")" --notes-file "$NOTES/YSocial_v4.1.0.body.md" && echo "ok: title and notes restored (still a draft)"
  exit 0
fi

echo "== 0. Checks"
for d in "$CORE" "$REG"; do clean "$d" && ok "clean: $(basename "$d")" || bad "uncommitted changes in $d"; done
for d in "$CORE" "$REG"; do git_in "$d" fetch -q origin 2>/dev/null || warn "fetch failed in $(basename "$d") (offline?)"; done
[ "$(cat "$CORE/VERSION")" = "4.1.0" ] || bad "VERSION is not 4.1.0"
if [ $PUSH = 1 ]; then command -v gh >/dev/null && gh auth status >/dev/null 2>&1 && ok "gh authenticated" || bad "gh missing or not authenticated"; fi
merged "$REG" origin/main main || bad "registry main is behind origin/main: pull first"
merged "$REG" "$REGB" main || { git_in "$REG" merge-base --is-ancestor main "$REGB" && ok "registry: $REGB fast-forwards main" || bad "registry: $REGB does not descend from main"; }
[ $FAILED -gt 0 ] && { echo "$FAILED problem(s): stopping."; exit 1; }

echo "== 1. Quality gates on the fix branch"
if ! merged "$CORE" "$FIXB" main; then
  run git_in "$CORE" checkout -q "$FIXB"
  F="y_web/src/external_runtime/manager.py y_web/tests/test_managed_python.py"
  if command -v black >/dev/null; then ( cd "$CORE" && black --check -q $F ) && ok black || { echo "  STOP: run black $F"; exit 1; }; else warn "black not installed: skipped"; fi
  if command -v isort >/dev/null; then ( cd "$CORE" && isort --check -q $F ) && ok isort || { echo "  STOP: run isort $F"; exit 1; }; else warn "isort not installed: skipped"; fi
  ( cd "$CORE" && $PY -m pytest -q y_web/tests/test_managed_python.py ) && ok pytest || { echo "  STOP: tests failed"; exit 1; }
  ( cd "$CORE" && $PY scripts/packaging/sync_builtin_plugins.py --verify ) >/dev/null && ok "catalogue hash" || { echo "  STOP: sync --verify failed"; exit 1; }
else ok "fix branch already merged: skipped"; fi

echo "== 2. Plugin registry: fast-forward main (+ push)"
if ! merged "$REG" "$REGB" main; then run git_in "$REG" checkout -q main; run git_in "$REG" merge --ff-only "$REGB"; fi
[ $PUSH = 1 ] && run git_in "$REG" push origin main || echo "  (registry push skipped)"

echo "== 3. Core: merge the fix branch into main, changelog"
run git_in "$CORE" checkout -q main
merged "$CORE" "$FIXB" main || run git_in "$CORE" merge --no-ff "$FIXB" -m "Merge $FIXB into main

$TRAILERS"
if [ $EXEC = 1 ]; then
  ( cd "$CORE" && $PY - <<'PYEOF'
import subprocess
text = open("CHANGELOG.md", encoding="utf-8").read()
if "Could not open constraint file" not in text and "## [Unreleased]" in text:
    date = subprocess.run(["git", "log", "-1", "--format=%cs", "v4.1.0"], capture_output=True, text=True).stdout.strip()
    head, rest = text.split("## [Unreleased]", 1)
    i = rest.index("### Fixed\n\n") + len("### Fixed\n\n")
    rest = rest[:i] + (
        "- Installing a plugin failed on macOS (and wherever the data folder has a space in its path) with "
        "\"Could not open constraint file\": pip splits `PIP_CONSTRAINT` on white space, so the constraint file is now passed with `-c`.\n"
        "- YCreator is listed as a private built-in plugin until its repository is public.\n") + rest[i:]
    open("CHANGELOG.md", "w", encoding="utf-8").write(f"{head}## [Unreleased]\n\n## [4.1.0] - {date}" + rest)
PYEOF
  ) || { echo "  STOP: changelog edit failed"; exit 1; }
  if [ -n "$(git_in "$CORE" status --porcelain --untracked-files=no)" ]; then
    run git_in "$CORE" add CHANGELOG.md
    run git_in "$CORE" commit -q -m "Changelog: 4.1.0 released, pip constraint and YCreator fixes

$TRAILERS"
  fi
  ( cd "$CORE" && $PY scripts/packaging/sync_builtin_plugins.py --check-latest ) && ok "catalogue == registry main" || { [ $PUSH = 0 ] && warn "registry not pushed yet" || { echo "  STOP: catalogue differs from registry main"; exit 1; }; }
else echo "  DRY changelog: [Unreleased] -> [4.1.0] plus the two fixes"; fi
[ $PUSH = 1 ] && run git_in "$CORE" push origin main || echo "  (core push skipped)"

echo "== 4. Save the notes of the published release, delete it, move the tag"
if [ $PUSH = 1 ]; then
  gh release view "$TAG" -R $REPO --json name -q .name > "$NOTES/YSocial_v4.1.0.title" 2>/dev/null
  gh release view "$TAG" -R $REPO --json body -q .body > "$NOTES/YSocial_v4.1.0.body.md" 2>/dev/null
  [ -s "$NOTES/YSocial_v4.1.0.body.md" ] && [ -s "$NOTES/YSocial_v4.1.0.title" ] && ok "notes saved in $NOTES" || { echo "  STOP: could not save title/notes: nothing deleted"; exit 1; }
  printf '  This DELETES the published release %s and its tag on GitHub, then recreates the tag on %s.\n  Type "retag-4.1.0" to continue: ' "$TAG" "$(git_in "$CORE" rev-parse --short HEAD)"
  read -r answer; [ "$answer" = "retag-4.1.0" ] || { echo "  aborted: nothing deleted"; exit 1; }
  run gh release delete "$TAG" -R $REPO --cleanup-tag --yes
  run git_in "$CORE" tag -d "$TAG"
  run git_in "$CORE" tag -a "$TAG" -m "YSocial 4.1.0"
  run git_in "$CORE" push origin "$TAG"
else
  echo "  (skipped without --push) steps: save title/notes, gh release delete $TAG --cleanup-tag --yes, git tag -d/-a $TAG, git push origin $TAG"
  [ $EXEC = 1 ] && { git_in "$CORE" tag -f -a "$TAG" -m "YSocial 4.1.0" >/dev/null && echo "  local tag $TAG moved to $(git_in "$CORE" rev-parse --short HEAD) (not pushed)"; }
fi
echo
[ $PUSH = 1 ] && cat <<'EOT'
Done. The tag push restarted the packaging workflow (wheel, installers, Docker; it recreates the DRAFT release).
When the draft exists:
  1. scripts/release/retag_4_1_0.sh --restore      # puts back title and notes
  2. check assets: gh release view v4.1.0 -R YSocialTwin/YSocial --json assets
  3. gh release download v4.1.0 + shasum -a 256 -c SHA256SUMS.txt + gpg --verify (as before)
  4. publish, then scripts/release/post_check.sh --remote
EOT
