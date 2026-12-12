#!/usr/bin/env bash
# Launch one scrape worker per language edition (staggered). Idempotent:
# skips workers whose state file + log already exist and process is alive.
set -u
cd "$(dirname "$0")"

launch() { # domain lang name [shard]
  local dom=$1 lang=$2 name=$3 shard=${4:-0/1}
  if pgrep -f "scrape_state.${name}.json" >/dev/null 2>&1; then
    echo "skip ${name} (already running)"; return
  fi
  nohup uv run --with curl_cffi python scrape_reviews.py \
    --no-filter --domain "$dom" --lang "$lang" --shard "$shard" \
    --state "scrape_state.${name}.json" --out "comments.${name}.jsonl" \
    --start-delay 25 >> "scrape.${name}.log" 2>&1 < /dev/null &
  disown
  echo "launched ${name} (${dom} shard ${shard})"
  sleep 3
}

launch www.fragrantica.ru          ru  wru
launch www.fragrantica.com         en  w0  0/2
launch www.fragrantica.com         en  w1  1/2
echo "total scrape_reviews processes: $(pgrep -f scrape_reviews.py | wc -l | tr -d ' ')"
