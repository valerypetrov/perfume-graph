# VPS deployment (Ubuntu)

One-command setup on Ubuntu 22.04/24.04. Installs ClickHouse, imports
the dataset, runs `graph_server.py` as a hardened systemd service, and
configures ufw. With `--domain` it adds nginx and Let's Encrypt.

## Requirements

- Ubuntu 22.04/24.04 VPS, root or sudo
- ~4 GB RAM recommended, ~6 GB free disk
- The app files and the two data files (below)

## 1. Copy files

```bash
cd fragrantica-base
rsync -avzP clickhouse/graph_server.py clickhouse/schema.sql \
      clickhouse/*-template.html clickhouse/shared/ \
      deploy/vps-setup.sh user@VPS:~/perfume/
rsync -avzP clickhouse/fragrances.jsonl clickhouse/similar.jsonl \
      user@VPS:~/perfume/data/
```

## 2. Run the setup

```bash
ssh user@VPS
sudo bash ~/perfume/vps-setup.sh --data-dir ~/perfume/data --src-dir ~/perfume
```

Direct mode binds `0.0.0.0:8090`. With a domain, the app binds
localhost only and nginx terminates TLS on 80/443:

```bash
sudo bash ~/perfume/vps-setup.sh --data-dir ~/perfume/data --src-dir ~/perfume \
     --domain perfumes.example.com --email you@example.com
```

The script is idempotent. The import skips when tables already have rows.

## 3. Verify

```bash
systemctl status perfume-graph
curl -s localhost:8090/api/snapshot
journalctl -u perfume-graph -f
```

## Updating

```bash
rsync -avz clickhouse/graph_server.py clickhouse/*-template.html \
      clickhouse/shared/ user@VPS:~/perfume/
ssh user@VPS 'sudo systemctl restart perfume-graph'
```

Templates are read per request; only Python changes need a restart.

## Security

- ClickHouse listens on 127.0.0.1 only and is never exposed.
- The app runs as the `perfume-graph` system user with
  `NoNewPrivileges`, `ProtectSystem=full`, `ProtectHome`, `PrivateTmp`.
- Without a domain there is no TLS. For private access use Tailscale
  instead of opening the port.

## Troubleshooting

- ClickHouse will not start: `journalctl -u clickhouse-server -n 50`.
- Import is slow: normal, a few minutes on 2 cores, one-time cost.
- certbot fails: DNS must resolve to the VPS first.
- Port blocked: `sudo ufw status numbered`, then re-allow 8090/tcp.
