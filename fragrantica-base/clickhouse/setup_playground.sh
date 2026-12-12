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
USERS_XML="$CFGDIR/users.xml"
[ -r "$PWFILE" ] || { echo "password file not readable: $PWFILE" >&2; exit 1; }
[ -f "$CFGDIR/config.xml" ] || { echo "config dir not found: $CFGDIR" >&2; exit 1; }
HASH=$(tr -d ' \t\r\n' < "$PWFILE" | shasum -a 256 | cut -d' ' -f1)
sed "s|__PW_SHA256__|$HASH|" "$DIR/playground_users.xml.template" > "$USERS_XML.tmp"
chmod 600 "$USERS_XML.tmp"
mv "$USERS_XML.tmp" "$USERS_XML"
clickhouse client --query "SYSTEM RELOAD CONFIG" >/dev/null
echo "playground user installed -> $USERS_XML (config reloaded)"
