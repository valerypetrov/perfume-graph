#!/bin/bash
# Incremental refresh for github-graph. Run daily via LaunchAgent com.gh.refresh.
# Log: ~/Library/Logs/gh-refresh.log. Exit non-zero if any step failed.
set -u
cd /Users/valerypetrov/workspace/github-graph || exit 1
PY=/Users/valerypetrov/workspace/.venv/bin/python
LOG=~/Library/Logs/gh-refresh.log
exec >>"$LOG" 2>&1
echo "=== refresh $(date) ==="
LOCKDIR=/tmp/gh-refresh.lock
if ! mkdir "$LOCKDIR" 2>/dev/null; then
  echo "already running, skip"; exit 0
fi
trap 'rmdir "$LOCKDIR"' EXIT
fail=0
run() { echo "--- $*"; "$@" || { echo "FAILED: $*"; fail=1; }; }

# 1. issues/pulls: GraphQL streams are ASC (oldest first) with done flags,
#    so a refresh re-walks from the start; imports dedupe via ReplacingMergeTree.
$PY - <<'PYEOF'
import json
p = "data/state.json"
s = json.load(open(p))
for k in ("issues", "pulls"):
    if k in s:
        s[k]["done"] = False
        s[k]["cursor"] = None
json.dump(s, open(p, "w"), indent=1)
print("reset done flags:", s)
PYEOF
run $PY scrape_github.py
run $PY import_github.py --optimize

# 2. CI events: only PRs not yet covered (max pr already in events.jsonl).
MINNUM=$($PY -c 'import json; print(max((json.loads(l).get("pr", 0) for l in open("data_ci/events.jsonl")), default=0))' 2>/dev/null || echo 0)
echo "ci min-number: $MINNUM"
run $PY scrape_ci.py --min-number "$MINNUM"
run $PY import_ci.py --optimize

# 3. commits: newest 80 master pages only (page 1 = newest; dedupe by oid).
$PY - <<'PYEOF'
import json
p = "data_commits/state.json"
s = json.load(open(p))
s["master"] = {"page": 0, "count": 0, "done": False}
json.dump(s, open(p, "w"), indent=1)
print("reset master stream:", s["master"])
PYEOF
run $PY scrape_commits.py --only master --master-pages 80
run $PY import_commits.py --optimize

# 4. Actions: day-split resume - only new days are fetched.
run $PY scrape_actions.py --attempts-days 7
run $PY import_actions.py --optimize

# 5. health gate (prints freshness; 503 if ClickHouse is down).
curl -s -m 20 http://127.0.0.1:8091/api/health || true
echo
echo "=== refresh done (fail=$fail) $(date) ==="
exit $fail
