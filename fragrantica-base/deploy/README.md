# VPS deployment (Ubuntu)

One-command deployment of the graph + search stack on any Ubuntu 22.04/24.04
VPS (x86_64 or ARM). The script installs ClickHouse from the official apt
repo, imports the dataset, runs `graph_server.py` as a hardened systemd
service, and configures ufw. With `--domain` it adds nginx + Let's Encrypt.

## Requirements

- Ubuntu 22.04 / 24.04 VPS, root or sudo
- ~4 GB RAM recommended (works on 2 GB with the auto-tuned memory cap),
  ~6 GB free disk (455 MB of JSONL + ClickHouse tables)
- The two data files (`fragrances.jsonl`, `similar.jsonl`) and the four app
  files copied to the VPS (see below)

## 1. Copy files from your machine

```bash
cd fragrantica-base
# app + schema (small)
rsync -avzP clickhouse/graph_server.py clickhouse/schema.sql \
      clickhouse/base-graph-template.html clickhouse/search-template.html \
      deploy/vps-setup.sh  user@VPS:~/perfume/
# dataset (455 MB, takes a moment)
rsync -avzP clickhouse/fragrances.jsonl clickhouse/similar.jsonl \
      user@VPS:~/perfume/data/
```

(If the repo is private and you prefer git on the VPS, use a deploy key or a
fine-grained PAT instead of rsync — the script only needs the files listed
above.)

## 2. Run the setup

```bash
ssh user@VPS
sudo bash ~/perfume/vps-setup.sh --data-dir ~/perfume/data --src-dir ~/perfume
```

Direct mode (no domain): the app binds `0.0.0.0:8090`, ufw allows 22 + 8090.
Reach it at `http://<server-ip>:8090/` and `http://<server-ip>:8090/search`.

With a domain (DNS A record → VPS IP first):

```bash
sudo bash ~/perfume/vps-setup.sh --data-dir ~/perfume/data --src-dir ~/perfume \
     --domain perfumes.example.com --email you@example.com
```

Then the app binds localhost only; nginx terminates TLS on 80/443 and
redirects HTTP → HTTPS.

The script is idempotent — re-running is safe; the import step skips when the
tables already have rows.

## 3. Verify

```bash
systemctl status perfume-graph          # active (running)
curl -s localhost:8090/api/snapshot     # JSON with row counts
journalctl -u perfume-graph -f          # live logs
```

## Updating the app

```bash
rsync -avz clickhouse/graph_server.py clickhouse/*-template.html user@VPS:~/perfume/
ssh user@VPS 'sudo systemctl restart perfume-graph'
```

The server reads the HTML templates per request; only Python changes need a
restart.

## Security notes

- ClickHouse is configured `listen_host 127.0.0.1` and never exposed; the
  default local user has no password, which is fine because only localhost
  can reach it.
- The app runs as the dedicated `perfume-graph` system user with
  `NoNewPrivileges`, `ProtectSystem=full`, `ProtectHome`, `PrivateTmp`.
- Without a domain there is no TLS — for private access prefer
  `tailscale up` + `tailscale funnel`/`serve` on the VPS instead of opening
  the port.

## Troubleshooting

- **ClickHouse won't start**: `journalctl -u clickhouse-server -n 50`; check
  `/etc/clickhouse-server/config.d/90-perfume.xml` (memory cap vs RAM).
- **Import is slow**: normal — ~455 MB through JSONEachRow takes a few
  minutes on 2 cores. One-time cost.
- **certbot fails**: DNS must already resolve to the VPS; retry
  `sudo certbot --nginx -d DOMAIN`.
- **Port blocked**: `sudo ufw status numbered`, re-allow
  (`sudo ufw allow 8090/tcp`) or your provider's external firewall panel.
- **Chrome warns on HTTP blob downloads**: expected on plain-HTTP
  deployments — serve over `--domain` (TLS) or tailscale; when the
  clipboard is blocked the app falls back to a selectable URL field.