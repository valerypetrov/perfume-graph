#!/bin/sh
# Install the ClickHouse-side playground user (wall 2) from the template.
# Password stored as sha256 of ~/.perfume-graph/playground.pass (no plaintext).
# SQL CREATE USER does not work on this server (static users.xml, no writable
# access storage — Code 514), so the user is defined in users.xml + RELOAD CONFIG.
# Usage: sh setup_playground.sh
set -e
DIR=$(cd "$(dirname "$0")" && pwd)
PWFILE="${PLAYGROUND_PASS_FILE:-$HOME/.perfume-graph/playground.pass}"
CFGDIR="${CLICKHOUSE_CFG_DIR:-$DIR/../../clickhouse-server}"
# review-7 #2: VPS deploys render into a users.d overlay instead of replacing
# the packaged users.xml (PLAYGROUND_USERS_XML env override)
USERS_XML="${PLAYGROUND_USERS_XML:-$CFGDIR/users.xml}"
mkdir -p "$(dirname "$USERS_XML")"
[ -r "$PWFILE" ] || { echo "password file not readable: $PWFILE" >&2; exit 1; }
[ -f "$CFGDIR/config.xml" ] || { echo "config dir not found: $CFGDIR" >&2; exit 1; }
# Hash exactly like the server does (graph_server._pg_password): strip() the
# file, keep inner whitespace. tr -d ' \t\r\n' used to eat inner spaces, so a
# passphr**se with them could never authenticate (review-3).
HASH=$(python3 -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read().strip()).hexdigest())' "$PWFILE")
APIPW="${API_PASS_FILE:-$HOME/.perfume-graph/api.pass}"
if [ ! -r "$APIPW" ]; then
  umask 077; openssl rand -hex 32 > "$APIPW"
  echo "generated $APIPW"
fi
APIHASH=$(python3 -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read().strip()).hexdigest())' "$APIPW")
sed -e "s|__PW_SHA256__|$HASH|" -e "s|__API_PW_SHA256__|$APIHASH|" \
  "$DIR/playground_users.xml.template" > "$USERS_XML.tmp"
chmod 600 "$USERS_XML.tmp"
mv "$USERS_XML.tmp" "$USERS_XML"
clickhouse client --query "SYSTEM RELOAD CONFIG" >/dev/null
echo "playground user installed -> $USERS_XML (config reloaded)"
