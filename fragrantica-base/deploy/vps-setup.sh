#!/usr/bin/env bash
# One-shot setup for the perfume graph + search stack on an Ubuntu VPS
# (22.04 / 24.04, x86_64 or aarch64).
#
# Installs ClickHouse, imports the dataset, installs graph_server.py as a
# systemd service, configures the firewall, and optionally sets up nginx +
# Let's Encrypt for a domain.
#
# Usage (on the VPS, as a sudo user):
#   sudo bash vps-setup.sh --data-dir ~/perfume/data --src-dir ~/perfume
#   sudo bash vps-setup.sh --data-dir ~/perfume/data --src-dir ~/perfume \
#        --domain perfumes.example.com --email you@example.com
#
# Flags:
#   --data-dir   directory containing fragrances.jsonl + similar.jsonl (required)
#   --src-dir    directory containing graph_server.py + both HTML templates (required)
#   --domain     optional: nginx reverse proxy + TLS for this domain
#   --email      Let's Encrypt contact; required when --domain is set
#   --port       app port (default 8090)
#
# The script is idempotent: re-running it is safe (the import step skips when
# the tables are already populated).
set -euo pipefail

DATA_DIR="" SRC_DIR="" DOMAIN="" EMAIL="" PORT="8090"
while [ $# -gt 0 ]; do
  case "$1" in
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --src-dir)  SRC_DIR="$2";  shift 2 ;;
    --domain)   DOMAIN="$2";   shift 2 ;;
    --email)    EMAIL="$2";    shift 2 ;;
    --port)     PORT="$2";     shift 2 ;;
    -h|--help)  grep '^#' "$0" | head -20; exit 0 ;;
    *) echo "unknown flag: $1" >&2; exit 1 ;;
  esac
done

[ -n "$DATA_DIR" ] && [ -n "$SRC_DIR" ] || { echo "usage: vps-setup.sh --data-dir DIR --src-dir DIR [--domain HOST --email MAIL] [--port N]" >&2; exit 1; }
[ -f "$DATA_DIR/fragrances.jsonl" ] && [ -f "$DATA_DIR/similar.jsonl" ] || { echo "data-dir must contain fragrances.jsonl + similar.jsonl" >&2; exit 1; }
for f in graph_server.py base-graph-template.html search-template.html; do
  [ -f "$SRC_DIR/$f" ] || { echo "src-dir missing $f" >&2; exit 1; }
done
[ -f "$SRC_DIR/schema.sql" ] || { echo "src-dir missing schema.sql" >&2; exit 1; }
if [ -n "$DOMAIN" ] && [ -z "$EMAIL" ]; then echo "--domain requires --email (Let's Encrypt contact)" >&2; exit 1; fi

[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || echo "warning: not Ubuntu ($ID) — apt steps may differ" >&2
RAM_MB=$(( $(awk '/MemTotal/ {print $2}' /proc/meminfo) / 1024 ))
[ "$RAM_MB" -ge 3800 ] || echo "warning: only ${RAM_MB} MiB RAM — ClickHouse will be tuned down" >&2

echo "==> [1/8] base packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl ca-certificates gnupg python3 ufw rsync > /dev/null

echo "==> [2/8] ClickHouse (official apt repo)"
if ! dpkg -s clickhouse-server > /dev/null 2>&1; then
  install -d -m 0755 /etc/apt/keyrings
  curl -fsSL https://packages.clickhouse.com/deb/pubkey.gpg \
    | gpg --dearmor -o /etc/apt/keyrings/clickhouse-keyrings.gpg
  echo "deb [signed-by=/etc/apt/keyrings/clickhouse-keyrings.gpg] https://packages.clickhouse.com/deb stable main" \
    > /etc/apt/sources.list.d/clickhouse.list
  apt-get update -qq
  apt-get install -y -qq clickhouse-server clickhouse-client > /dev/null
fi

echo "==> [3/8] ClickHouse config (localhost-only + memory cap)"
# memory cap: 60% of RAM; mark cache 1 GiB on small boxes
MEM_LIMIT_MIB=$(( RAM_MB * 6 / 10 ))
MARK_CACHE=$(( RAM_MB < 8192 ? 1 : 2 ))GiB
cat > /etc/clickhouse-server/config.d/90-perfume.xml <<EOF
<clickhouse>
    <!-- VPS tuning applied by vps-setup.sh -->
    <listen_host>127.0.0.1</listen_host>
    <max_server_memory_usage>${MEM_LIMIT_MIB}M</max_server_memory_usage>
    <mark_cache_size>${MARK_CACHE}</mark_cache_size>
</clickhouse>
EOF
# review-4 pipeline: the packaged 'default' user ships with
# access_management=1; nothing in the pipeline issues GRANTs, so drop it —
# the loopback listen_host above stays the real wall
cat > /etc/clickhouse-server/users.d/90-perfume.xml <<EOF
<clickhouse>
    <profiles>
        <default>
            <access_management>0</access_management>
        </default>
    </profiles>
</clickhouse>
EOF
systemctl enable --now clickhouse-server > /dev/null 2>&1 || true
systemctl restart clickhouse-server
for _ in $(seq 1 30); do
  clickhouse client --query "SELECT 1" > /dev/null 2>&1 && break
  sleep 2
done
clickhouse client --query "SELECT 1" > /dev/null || { echo "ClickHouse did not come up — check: journalctl -u clickhouse-server" >&2; exit 1; }
# verify ClickHouse is NOT exposed outside localhost
if ss -tln | awk '{print $4}' | grep -Eq '(^|\:)(9000|8123)$' && ss -tlnp | grep -E ':(9000|8123)\b' | grep -qv '127.0.0.1'; then
  echo "warning: ClickHouse ports answer on a non-localhost address!" >&2
fi

echo "==> [4/8] import dataset via import.sh (full derived pipeline)"
# review-4 #10: the old manual block skipped family_norm, opinions, families,
# snapshot, the year guard and the pack — /api/health then 503'd on the
# missing tables. import.sh runs the whole pipeline; it reads the data files
# next to itself, so symlink the --data-dir copies in (idempotent).
if [ -f "$SRC_DIR/import.sh" ]; then
  for f in fragrances.jsonl similar.jsonl; do
    [ -e "$SRC_DIR/$f" ] || ln -sf "$DATA_DIR/$f" "$SRC_DIR/$f"
  done
  bash "$SRC_DIR/import.sh"
else
  echo "    (import.sh not found in \$SRC_DIR — manual base import only)"
  clickhouse client --query "CREATE DATABASE IF NOT EXISTS fragrantica"
  CNT=$(clickhouse client --database fragrantica --query "SELECT count() FROM fragrances" 2> /dev/null || echo 0)
  if [ "$CNT" != "0" ]; then
    echo "    fragrances already has $CNT rows — import skipped"
  else
    clickhouse client --database fragrantica --multiquery < "$SRC_DIR/schema.sql"
    echo "    importing fragrances.jsonl (262 MB)…"
    time clickhouse client --database fragrantica --query "INSERT INTO fragrances FORMAT JSONEachRow" < "$DATA_DIR/fragrances.jsonl"
    echo "    importing similar.jsonl (194 MB)…"
    time clickhouse client --database fragrantica --query "INSERT INTO fragrance_similar FORMAT JSONEachRow" < "$DATA_DIR/similar.jsonl"
  fi
fi
clickhouse client --database fragrantica --query "SELECT count() AS fragrances FROM fragrances"
clickhouse client --database fragrantica --query "SELECT count() AS similar_edges FROM fragrance_similar"

echo "==> [5/8] install app to /opt/perfume-graph"
id -u perfume-graph > /dev/null 2>&1 || useradd --system --home /opt/perfume-graph --shell /usr/sbin/nologin perfume-graph
install -d -m 0755 /opt/perfume-graph
install -m 0644 "$SRC_DIR/graph_server.py" \
                "$SRC_DIR/base-graph-template.html" "$SRC_DIR/search-template.html" \
                "$SRC_DIR/timeline-template.html" "$SRC_DIR/analytics-template.html" \
                "$SRC_DIR/brand-template.html" "$SRC_DIR/note-template.html" \
                "$SRC_DIR/watchlist-template.html" "$SRC_DIR/playground-template.html" \
                "$SRC_DIR/compare-template.html" /opt/perfume-graph/
# the server reads shared/pg.css + pg.js + chsql.js per request (/shared/* route)
install -d -m 0755 /opt/perfume-graph/shared
install -m 0644 "$SRC_DIR/shared/pg.css" "$SRC_DIR/shared/pg.js" \
                "$SRC_DIR/shared/chsql.js" /opt/perfume-graph/shared/
chown -R perfume-graph:perfume-graph /opt/perfume-graph

echo "==> [6/8] systemd service"
# behind nginx the app stays on localhost; direct mode binds all interfaces
BIND="0.0.0.0"; [ -n "$DOMAIN" ] && BIND="127.0.0.1"
cat > /etc/systemd/system/perfume-graph.service <<EOF
[Unit]
Description=Perfume graph + search server (ClickHouse-backed)
After=network-online.target clickhouse-server.service
Wants=clickhouse-server.service

[Service]
Type=simple
User=perfume-graph
Group=perfume-graph
Environment=GRAPH_BIND=$BIND
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 /opt/perfume-graph/graph_server.py $PORT
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=full
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now perfume-graph > /dev/null 2>&1 || true
systemctl restart perfume-graph
sleep 2
systemctl is-active --quiet perfume-graph || { echo "service failed — check: journalctl -u perfume-graph -n 50" >&2; exit 1; }
curl -sf -o /dev/null "http://127.0.0.1:$PORT/api/snapshot" || { echo "app not answering on 127.0.0.1:$PORT" >&2; exit 1; }

echo "==> [7/8] firewall (ufw)"
ufw allow OpenSSH > /dev/null
if [ -n "$DOMAIN" ]; then
  ufw allow 80/tcp > /dev/null
  ufw allow 443/tcp > /dev/null
else
  ufw allow "$PORT"/tcp > /dev/null
fi
ufw --force enable > /dev/null
ufw status numbered

echo "==> [8/8] nginx + TLS"
if [ -n "$DOMAIN" ]; then
  apt-get install -y -qq nginx certbot python3-certbot-nginx > /dev/null
  cat > /etc/nginx/sites-available/perfume-graph <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $DOMAIN;

    gzip on;
    gzip_types text/html application/json;
    gzip_min_length 1024;

    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
EOF
  ln -sf /etc/nginx/sites-available/perfume-graph /etc/nginx/sites-enabled/perfume-graph
  rm -f /etc/nginx/sites-enabled/default
  nginx -t > /dev/null && systemctl reload nginx
  certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos -m "$EMAIL" --redirect > /dev/null \
    && echo "    TLS certificate issued for $DOMAIN" \
    || echo "    warning: certbot failed — DNS for $DOMAIN must point at this server; retry: certbot --nginx -d $DOMAIN"
  systemctl enable --now nginx > /dev/null 2>&1 || true
fi

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo
echo "=========================================================="
echo " done."
if [ -n "$DOMAIN" ]; then
  echo "  URL:      https://$DOMAIN  (graph)   https://$DOMAIN/search"
else
  echo "  URL:      http://${IP:-<server-ip>}:$PORT  (graph)   …:$PORT/search"
  echo "  (no TLS without a domain — put nginx+certbot in front, or use"
  echo "   tailscale/ngrok if you only need private access)"
fi
echo "  logs:     journalctl -u perfume-graph -f"
echo "  restart:  systemctl restart perfume-graph"
echo "  ClickHouse stays on 127.0.0.1 (9000/8123 not exposed)."
echo "=========================================================="