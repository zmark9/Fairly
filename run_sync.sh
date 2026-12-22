#!/usr/bin/env bash
# Cloud routine entry point (Linux). Run AFTER raw Fairly JSON has been saved to ./raw.
#
#   1. Check out the `exports` branch into ./exports_wt (create it on the first run)
#   2. python3 sync.py   -> ./output (compares against the previous export)
#   3. Commit + push the new CSVs to the `exports` branch
#   4. python3 notify.py -> email the summary
#
# If anything fails before step 4, the owner gets a failure alert instead (notify.py --failure).
# notify.py sends its own alert when an email in step 4 fails.
set -euo pipefail
cd "$(dirname "$0")"
ROOT=$PWD

STEP="preparing the exports branch"
alert_on_failure() {
  local code=$?
  if [ "$code" -ne 0 ] && [ -n "$STEP" ]; then
    cd "$ROOT"
    python3 notify.py --failure "The sync stopped while $STEP (exit code $code)." || true
  fi
  exit "$code"
}
trap alert_on_failure EXIT

EXPORT_BRANCH="${EXPORT_BRANCH:-exports}"
WT=exports_wt

git worktree remove --force "$WT" 2>/dev/null || rm -rf "$WT"
git worktree prune

if git ls-remote --exit-code --heads origin "$EXPORT_BRANCH" >/dev/null 2>&1; then
  git fetch --quiet origin "$EXPORT_BRANCH"
  git worktree add --quiet -B "$EXPORT_BRANCH" "$WT" "origin/$EXPORT_BRANCH"
else
  echo "Branch $EXPORT_BRANCH not found on origin; creating it."
  git worktree add --quiet --detach "$WT"
  (cd "$WT" && git checkout --quiet --orphan "$EXPORT_BRANCH" && git rm -rfq .)
fi

STEP="processing the reservations (sync.py)"
python3 sync.py --raw raw --out output --previous "$WT"

STEP="saving the exports"
rm -f "$WT"/*.csv "$WT"/summary.json "$WT"/summary.md
cp output/*.csv output/summary.json output/summary.md "$WT"/

# A failed push must not block the email: record it and tell the reader instead.
PUSH_NOTE=""
cd "$WT"
git add -A
if git diff --cached --quiet; then
  echo "Exports unchanged; nothing to commit."
else
  git -c user.name="Fairly Sync" -c user.email="fairly-sync@users.noreply.github.com" \
    commit --quiet -m "Reservation export $(date -u +%Y-%m-%d)"
  if PUSH_ERR=$(git push --quiet origin "$EXPORT_BRANCH" 2>&1); then
    echo "Pushed exports to $EXPORT_BRANCH."
  else
    echo "WARNING: push to $EXPORT_BRANCH failed: $PUSH_ERR" >&2
    PUSH_NOTE="Exports were NOT pushed to GitHub (git push failed: $(echo "$PUSH_ERR" | tail -n 1)). The attached CSV is current; the GitHub exports branch is not."
  fi
fi
cd ..

STEP=""   # from here on notify.py sends its own alerts
python3 notify.py --out output --note "$PUSH_NOTE"
[ -z "$PUSH_NOTE" ]   # exit non-zero if the push failed, so the run still reports it
