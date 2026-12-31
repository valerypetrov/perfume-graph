# perfume-graph

Interactive graph of perfume similarities from the Fragrantica dump:
140,228 perfumes, September 2026 snapshot. Public data only, English UI.

## Inside

- `fragrantica-base/` is the whole project: dataset download, ClickHouse
  schema and import, scraper, server, and UIs.
- `fragrantica-base/clickhouse/base-graph.html` is the static graph:
  a single file you can open directly in a browser.

## Quick start

```bash
cd fragrantica-base
./download_dataset.sh          # ~146 MB, then fragrances.jsonl + similar.jsonl
cd clickhouse && ./import.sh   # load into ClickHouse
python3 build_base_graph.py    # build base-graph.html
python3 graph_server.py        # live server on :8090
```

The graph uses the top-500 perfumes by community votes in each of 9
directions, plus "smells like" edges with 2 or more votes.
