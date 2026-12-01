#!/usr/bin/env bash
# Moves the v0.1.0 tag of the private repositories onto the tip of main (formatting, test fixes and, for YCreator,
# the server fix landed after the tag). Only for repositories whose v0.1.0 release is still a DRAFT.
#
#   scripts/release/retag_private_v0_1_0.sh                        # dry run: YForum YDating YCreator
#   scripts/release/retag_private_v0_1_0.sh YForum YCreator        # dry run for the repositories you name
#   scripts/release/retag_private_v0_1_0.sh --execute              # moves the tags locally
#   scripts/release/retag_private_v0_1_0.sh --execute --push       # + force-pushes ONLY the tag (asks a confirmation word)
set -u
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
EXEC=0; PUSH=0; REPOS=""; TAG=v0.1.0
for a in "$@"; do case "$a" in --execute) EXEC=1 ;; --push) PUSH=1 ;; -*) echo "unknown option $a"; exit 2 ;; *) REPOS="$REPOS $a" ;; esac; done
[ -z "$REPOS" ] && REPOS="YForum YDating YCreator"
[ $PUSH = 1 ] && [ $EXEC = 0 ] && { echo "--push needs --execute"; exit 2; }
export GIT_AUTHOR_NAME="Giulio Rossetti" GIT_AUTHOR_EMAIL="" GIT_COMMITTER_NAME="Giulio Rossetti" GIT_COMMITTER_EMAIL=""
if [ $PUSH = 1 ]; then command -v gh >/dev/null && gh auth status >/dev/null 2>&1 || { echo "gh missing or not authenticated"; exit 1; }; fi
PLAN=""
echo "== Checks"
for r in $REPOS; do
  d="$CORE/external/$r"
  [ -d "$d" ] || { bad "$r: not found"; continue; }
  [ -z "$(git_in "$d" status --porcelain --untracked-files=no)" ] || { bad "$r: uncommitted changes"; continue; }
  git_in "$d" fetch -q origin 2>/dev/null || warn "$r: fetch failed"
  [ "$(git_in "$d" rev-parse main)" = "$(git_in "$d" rev-parse origin/main 2>/dev/null)" ] || { bad "$r: main differs from origin/main (push or pull first)"; continue; }
  git_in "$d" rev-parse -q --verify "refs/tags/$TAG" >/dev/null || { bad "$r: no tag $TAG"; continue; }
  if [ "$(git_in "$d" rev-list -n1 "$TAG")" = "$(git_in "$d" rev-parse main)" ]; then ok "$r: $TAG already on main: nothing to do"; continue; fi
  n=$(git_in "$d" rev-list --count "$TAG..main")
  ok "$r: $TAG is $n commit(s) behind main"; git_in "$d" log --format='        %h %s' "$TAG..main" | cut -c1-110
  if [ $PUSH = 1 ]; then
    st=$(gh release view "$TAG" -R "YSocialTwin/$r" --json isDraft -q .isDraft 2>/dev/null)
    [ "$st" = "true" ] && ok "$r: release $TAG is a draft" || { bad "$r: release $TAG is not a draft (published or missing): its tag must not move"; continue; }
  fi
  PLAN="$PLAN $r"
done
[ $FAILED -gt 0 ] && { echo "$FAILED problem(s): stopping."; exit 1; }
[ -z "$PLAN" ] && { echo "Nothing to move."; exit 0; }
echo "== Tags to move:$PLAN"
if [ $PUSH = 1 ]; then
  printf '  This force-pushes the tag %s of:%s (branches are never touched).\n  Type "move-v0.1.0" to continue: ' "$TAG" "$PLAN"; read -r answer
  [ "$answer" = "move-v0.1.0" ] || { echo "  aborted: nothing pushed"; exit 1; }
fi
for r in $PLAN; do
  d="$CORE/external/$r"
  if [ $EXEC = 1 ]; then
    git_in "$d" tag -f -a "$TAG" -m "$r 0.1.0" main >/dev/null && echo "  $r: local $TAG -> $(git_in "$d" rev-parse --short main)"
    [ $PUSH = 1 ] && git_in "$d" push --force origin "refs/tags/$TAG" && echo "  $r: $TAG pushed"
  else echo "  DRY $r: git tag -f -a $TAG main && git push --force origin refs/tags/$TAG"; fi
done
echo "Then check: gh release view $TAG -R YSocialTwin/<repo> --json isDraft,targetCommitish"
