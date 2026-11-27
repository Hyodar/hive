#!/bin/bash
# Shared helpers for the hive manager scripts. Source it; it sets strict mode and defines functions and colours.
set -euo pipefail

if [ -z "${HIVE_DIR:-}" ]; then
    if [ -d "$HOME/.hive" ] || [ ! -d /etc/hive ]; then
        HIVE_DIR="$HOME/.hive"
    else
        HIVE_DIR=/etc/hive
    fi
fi
export HIVE_DIR
WORKERS_FILE="$HIVE_DIR/workers.json"
CONFIG_FILE="$HIVE_DIR/config.json"
HIVE_SSH_DIR="$HIVE_DIR/ssh"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'
export RED GREEN YELLOW BLUE CYAN NC

die() { echo -e "${RED}[ERROR]${NC} $*" >&2; exit 1; }
warn() { echo -e "${YELLOW}[WARN]${NC} $*" >&2; }
ok() { echo -e "${GREEN}[OK]${NC} $*"; }

ensure_workers_file() {
    [ -f "$WORKERS_FILE" ] || die "Workers registry not found. Run 'hive init' first."
}

config_get() {
    [ -f "$CONFIG_FILE" ] || return 0
    jq -r "$1 // empty" "$CONFIG_FILE"
}

config_set() {
    local filter="$1"; shift
    local tmp
    [ -f "$CONFIG_FILE" ] || echo '{"role":"manager"}' > "$CONFIG_FILE"
    tmp=$(mktemp "$CONFIG_FILE.XXXXXX")
    jq "$@" "$filter" "$CONFIG_FILE" > "$tmp" && mv "$tmp" "$CONFIG_FILE"
}

worker_host() {
    local host=""
    [ -f "$WORKERS_FILE" ] && host=$(jq -r --arg n "$1" '.workers[$n].host // empty' "$WORKERS_FILE")
    echo "${host:-$1}"
}

# ssh options for a worker as an array in WORKER_SSH_OPTS: quick-ssh key > configured ssh_key > ssh defaults
worker_ssh_opts() {
    WORKER_SSH_OPTS=()
    local key="$HIVE_SSH_DIR/${1}_ed25519" cfg=""
    if [ -f "$key" ]; then
        WORKER_SSH_OPTS=(-i "$key")
        return
    fi
    [ -f "$WORKERS_FILE" ] && cfg=$(jq -r --arg n "$1" '.workers[$n].ssh_key // empty' "$WORKERS_FILE")
    if [ -n "$cfg" ] && [ -f "$cfg" ]; then
        WORKER_SSH_OPTS=(-i "$cfg")
    fi
}

worker_ssh() {
    local name="$1"; shift
    worker_ssh_opts "$name"
    # shellcheck disable=SC2029
    ssh "${WORKER_SSH_OPTS[@]}" "$(worker_host "$name")" "$@"
}

gate_host() { config_get '.gate.host'; }
gate_admin() { config_get '.gate.admin'; }

# Run ghgatectl on the gate as root over the tailnet; arguments are quoted for the remote shell.
gate_ctl() {
    local admin tty=()
    admin=$(gate_admin)
    [ -n "$admin" ] || die "No gate configured. Run 'hive gate use <tailnet-host>' first."
    if [ "${1:-}" = "-t" ]; then
        tty=(-t); shift
    fi
    # shellcheck disable=SC2029
    ssh "${tty[@]}" -o BatchMode=yes "$admin" "ghgatectl $(printf '%q ' "$@")"
}
