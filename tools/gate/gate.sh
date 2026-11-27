#!/bin/bash
# hive gate: `init` runs on the gate VM; every other subcommand runs on the manager and drives
# ghgatectl on the gate as root over the tailnet.
set -euo pipefail

TOOLS="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=tools/hive/lib.sh
source "$TOOLS/hive/lib.sh"

usage() {
    cat <<USAGE
Usage: hive gate <command>

On the gate VM:
  init [--no-firewall]          install the gate daemon, relay account, sshd and firewall

On the manager:
  use <host> [--admin <user@host>] [--no-check]   remember the gate (tailnet address); admin ssh defaults to root@<host>
  status                        gate state, account, callers and pending requests
  callers                       worker keys known to the gate and their status
  allow <worker> | deny <worker>   answer a held worker (or block one)
  log [n]                       recent requests (default 30)
  show <id>                     one request with its stored output
  approve <id> [digest] | reject <id> [why]
  reconcile <id> done|failed [note]   settle a request whose outcome is unknown, after checking GitHub
  retry <id>                    send an unknown or failed request again (a new request, judged afresh)
  policy [edit | set-repo <owner/repo> <reads> <writes> | rm-repo <owner/repo>]
  receipt <id> [--verify]       the signed receipt of a write that ran; --verify checks it against the pinned gate key
  verify                        fetch the audit log and check its hash chain and signatures here, offline
  signing-key <worker>          the worker's commit-signing key, to add to GitHub (Settings, SSH keys, signing)
  ctl <args...>                 any other ghgatectl command
USAGE
}

gate_use() {
    local host="" admin="" check=true key
    while [ $# -gt 0 ]; do
        case "$1" in
            --admin) admin="${2:?}"; shift 2 ;;
            --no-check) check=false; shift ;;
            -*) die "Unknown option: $1" ;;
            *) [ -z "$host" ] || die "Too many arguments"; host="$1"; shift ;;
        esac
    done
    [ -n "$host" ] || die "Usage: hive gate use <host> [--admin <user@host>]"
    admin="${admin:-root@$host}"
    [ -d "$HIVE_DIR" ] || die "Run 'hive init' first."
    key=$(ssh -o BatchMode=yes "$admin" cat /etc/ssh/ssh_host_ed25519_key.pub | awk '{print $1" "$2}') \
        || die "Cannot read the gate's host key as $admin"
    [[ "$key" == ssh-ed25519\ * ]] || die "Unexpected host key from $admin: $key"
    # shellcheck disable=SC2016
    config_set '.gate = {host: $h, admin: $a, host_key: $k}' --arg h "$host" --arg a "$admin" --arg k "$key"
    ok "Gate set to $host (admin $admin)"
    local signing
    if signing=$(gate_ctl gate-key 2>/dev/null) && [[ "$signing" == ssh-ed25519\ * ]]; then
        # shellcheck disable=SC2016
        config_set '.gate.signing_key = $s' --arg s "$signing"
        ok "Pinned the gate's signing key for receipts and the audit log"
    else
        warn "Could not read the gate's signing key yet; rerun 'hive gate use $host' once the daemon runs"
    fi
    if [ "$check" = true ]; then
        gate_ctl status | head -3
    fi
}

verifier() {
    local repo
    repo="$(cd "$TOOLS/.." && pwd)"
    [ -f "$repo/gate/hive_verify.py" ] || repo=$(cat "$HIVE_DIR/.source_repo" 2>/dev/null || true)
    [ -f "$repo/gate/hive_verify.py" ] || die "gate/hive_verify.py not found next to the hive tools"
    echo "$repo/gate/hive_verify.py"
}

pinned_key() {
    local key
    key=$(config_get '.gate.signing_key')
    [ -n "$key" ] || die "No gate signing key pinned; run 'hive gate use <host>' while the daemon runs"
    echo "$key"
}

gate_receipt() {
    local id="" do_verify=false
    while [ $# -gt 0 ]; do
        case "$1" in
            --verify) do_verify=true; shift ;;
            -*) die "Unknown option: $1" ;;
            *) id="$1"; shift ;;
        esac
    done
    [[ "$id" =~ ^[0-9]+$ ]] || die "Usage: hive gate receipt <id> [--verify]"
    local doc
    doc=$(gate_ctl receipt "$id")
    echo "$doc"
    if [ "$do_verify" = true ]; then
        local tmp
        tmp=$(mktemp)
        printf '%s\n' "$doc" > "$tmp"
        python3 -I "$(verifier)" receipt "$tmp" --key "$(pinned_key)" >&2 || { rm -f "$tmp"; exit 1; }
        rm -f "$tmp"
    fi
}

gate_verify() {
    local tmp rc=0
    tmp=$(mktemp)
    gate_ctl audit-export > "$tmp" || { rm -f "$tmp"; die "Could not export the audit log"; }
    python3 -I "$(verifier)" audit "$tmp" --key "$(pinned_key)" || rc=$?
    rm -f "$tmp"
    return "$rc"
}

SUB="${1:-help}"
shift || true
case "$SUB" in
    init) exec bash "$TOOLS/gate/init.sh" "$@" ;;
    use) gate_use "$@" ;;
    status) gate_ctl status ;;
    callers|clients) gate_ctl clients ;;
    allow) [ $# -eq 1 ] || die "Usage: hive gate allow <worker>"; gate_ctl allow-client "$1" ;;
    deny) [ $# -eq 1 ] || die "Usage: hive gate deny <worker>"; gate_ctl deny-client "$1" ;;
    log|history) gate_ctl history "${1:-30}" ;;
    show) [ $# -eq 1 ] || die "Usage: hive gate show <id>"; gate_ctl show "$1" ;;
    approve) [ $# -ge 1 ] && [ $# -le 2 ] || die "Usage: hive gate approve <id> [digest]"; gate_ctl approve "$@" ;;
    reconcile) [ $# -ge 2 ] || die "Usage: hive gate reconcile <id> done|failed [note]"; gate_ctl reconcile "$@" ;;
    retry) [ $# -eq 1 ] || die "Usage: hive gate retry <id>"; gate_ctl retry "$1" ;;
    reject) [ $# -ge 1 ] || die "Usage: hive gate reject <id> [why]"; gate_ctl deny "$@" ;;
    policy)
        if [ "${1:-}" = edit ]; then gate_ctl -t policy edit; else gate_ctl policy "$@"; fi ;;
    receipt) gate_receipt "$@" ;;
    verify) gate_verify ;;
    signing-key) [ $# -eq 1 ] || die "Usage: hive gate signing-key <worker>"; gate_ctl signing-key "$1" ;;
    ctl) gate_ctl "$@" ;;
    help|--help|-h) usage ;;
    *) usage >&2; exit 1 ;;
esac
