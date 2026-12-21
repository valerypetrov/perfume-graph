#!/bin/bash
# ClickHouse backup for github_graph via native BACKUP. Weekly via com.gh.backup.
# Restore (same-name only in this CH version): DROP DATABASE github_graph;
#   RESTORE DATABASE github_graph FROM File('<backup dir>')
# Retention: keep last 4.
set -eu
DEST=/Users/valerypetrov/workspace/clickhouse-backups
mkdir -p "$DEST"
STAMP=$(date +%Y-%m-%d_%H%M)
NAME="github_graph_$STAMP"
echo "=== backup $NAME $(date) ==="
/opt/homebrew/bin/clickhouse client --query "BACKUP DATABASE github_graph TO File('$DEST/$NAME')"
echo "backup done: $DEST/$NAME"
# only prune if this backup actually completed (F26)
STATUS=$(/opt/homebrew/bin/clickhouse client --query \
  "SELECT status FROM system.backups WHERE name LIKE '%$STAMP%' FORMAT TSV" || true)
if [ "$STATUS" != "BACKUP_CREATED" ]; then
  echo "backup status '$STATUS' - skipping retention prune"
  exit 1
fi
# retention: keep the last 4 backups
/opt/homebrew/bin/python3 - <<'PYEOF'
import glob, shutil
dirs = sorted(glob.glob("/Users/valerypetrov/workspace/clickhouse-backups/github_graph_*"))
for d in dirs[:-4]:
    print("pruning", d)
    shutil.rmtree(d, ignore_errors=True)
PYEOF
echo "=== backup ok $(date) ==="
