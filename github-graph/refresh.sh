#!/bin/bash
# Incremental refresh for github-graph. Run daily via LaunchAgent com.gh.refresh.
# Log: ~/Library/Logs/gh-refresh.log. Exit non-zero if any step failed.
set -u
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
cd /Users/valerypetrov/workspace/github-graph || exit 1
PY=/Users/valerypetrov/workspace/.venv/bin/python
LOG=~/Library/Logs/gh-refresh.log
exec >>"$LOG" 2>&1
echo "=== refresh $(date) ==="
LOCKDIR=/tmp/gh-refresh.lock
if [ -d "$LOCKDIR" ]; then
  OLD_PID=$(cat "$LOCKDIR/pid" 2>/dev/null || echo "")
  AGE=$(( $(date +%s) - $(stat -f %m "$LOCKDIR" 2>/dev/null || echo 0) ))
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null && [ "$AGE" -lt 43200 ]; then
    echo "already running (pid $OLD_PID, age ${AGE}s), skip"; exit 0
  fi
  echo "stale lock (pid=$OLD_PID age=${AGE}s), breaking"
  rm -rf "$LOCKDIR"
fi
mkdir "$LOCKDIR"
echo $$ > "$LOCKDIR/pid"
trap 'rm -rf "$LOCKDIR"' EXIT
fail=0
run() { echo "--- $*"; "$@" || { echo "FAILED: $*"; fail=1; }; }
UPDATED_SINCE=$(date -v-2d +%Y-%m-%d)

# 1. issues/pulls: UPDATED_AT DESC walk into delta files, stop at watermark (F5).
run $PY scrape_github.py --incremental
run $PY import_github.py --optimize

# 2. CI events: re-scan PRs updated in the last 2 days (F2).
run $PY scrape_ci.py --updated-since "$UPDATED_SINCE"
run $PY import_ci.py --optimize

# 3. commits: newest 80 master pages + pr/force for recently updated PRs (F3).
$PY - <<'PYEOF'
import json
p = "data_commits/state.json"
s = json.load(open(p))
s["master"] = {"page": 0, "count": 0, "done": False}
json.dump(s, open(p, "w"), indent=1)
print("reset master stream:", s["master"])
PYEOF
run $PY scrape_commits.py --only master --master-pages 80
run $PY scrape_commits.py --only pr --updated-since "$UPDATED_SINCE"
run $PY scrape_commits.py --only force --updated-since "$UPDATED_SINCE"
run $PY import_commits.py --optimize

# 4. Actions: day-split resume; days younger than --rolling-days are re-fetched (F4).
run $PY scrape_actions.py --attempts-days 7 --rolling-days 7
run $PY import_actions.py --optimize

# 5. health gate: fail the run if data is stale after import (F8).
if ! curl -s -m 20 "http://127.0.0.1:8091/api/health?strict=1" >/dev/null; then
  echo "health gate FAILED (stale or ClickHouse down)"
  fail=1
fi
echo "=== refresh done (fail=$fail) $(date) ==="
exit $fail
