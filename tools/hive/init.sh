#!/bin/bash
# hive init: make this machine the hive manager. Installs the hive CLI and creates the config and
# worker registry in ~/.hive of the invoking user. The manager holds no GitHub or Telegram credential.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BIN_DIR=/usr/local/bin

[ "$EUID" -eq 0 ] || { echo "Please run as root (sudo ./hive init)" >&2; exit 1; }
REAL_USER="${SUDO_USER:-$USER}"
REAL_HOME=$(getent passwd "$REAL_USER" | cut -d: -f6)
HIVE_DIR="$REAL_HOME/.hive"
# shellcheck source=tools/hive/lib.sh
source "$SCRIPT_DIR/tools/hive/lib.sh"

echo -e "${CYAN}Hive manager initialization${NC}"

echo -e "${BLUE}[1/2]${NC} Installing hive..."
mkdir -p "$HIVE_DIR"
install -m 755 "$SCRIPT_DIR/hive" "$BIN_DIR/hive"
echo "$SCRIPT_DIR" > "$HIVE_DIR/.source_repo"
ok "hive installed to $BIN_DIR/hive"

echo -e "${BLUE}[2/2]${NC} Setting up config..."
if [ ! -f "$CONFIG_FILE" ]; then
    echo '{"role": "manager", "version": "2.0.0"}' | jq . > "$CONFIG_FILE"
    ok "Manager config created"
fi
if [ ! -f "$WORKERS_FILE" ]; then
    echo '{"workers":{}}' | jq . > "$WORKERS_FILE"
    ok "Workers registry created"
else
    ok "Workers registry exists ($(jq '.workers | length' "$WORKERS_FILE") workers)"
fi
[ -f "$HIVE_DIR/telegram_config.json" ] && warn "$HIVE_DIR/telegram_config.json is no longer used: the gate owns the Telegram bot. Delete it once the gate has its own bot."
chown -R "$REAL_USER" "$HIVE_DIR"

cat <<NEXT

Hive manager ready. Next:
  hive gate use <gate tailnet address>      # after 'sudo hive gate init' on the gate VM
  hive worker setup <host> --name <name>    # set up a worker
  hive repo send <worker> [refspec]         # send the current repo
NEXT
