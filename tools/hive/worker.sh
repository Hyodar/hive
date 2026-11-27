#!/bin/bash
# hive worker: manage worker machines (setup, add, ls, rm, enroll, set, ssh).
set -euo pipefail

TOOLS="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=tools/hive/lib.sh
source "$TOOLS/hive/lib.sh"

WORKER_NAME_RE='^[a-z0-9][a-z0-9-]{0,62}$'

# ---- hive worker add ----
worker_add() {
    local name="" host="" ssh_key=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --host) host="${2:?}"; shift 2 ;;
            --ssh-key) ssh_key="${2:?}"; shift 2 ;;
            --help|-h)
                cat <<USAGE
Usage: hive worker add <name> [--host <host>] [--ssh-key <path>]

Register a worker without running setup. The name should match the machine's
Tailscale name; the host defaults to it. The ssh key is used for every hive ssh
command to this worker.
USAGE
                exit 0 ;;
            -*) die "Unknown option: $1" ;;
            *) [ -z "$name" ] || die "Too many arguments"; name="$1"; shift ;;
        esac
    done
    [ -n "$name" ] || die "Usage: hive worker add <name> [--host <host>] [--ssh-key <path>]"
    ensure_workers_file
    host="${host:-$name}"
    if jq -e --arg n "$name" '.workers[$n]' "$WORKERS_FILE" >/dev/null; then
        warn "Worker '$name' is already registered"
        return 0
    fi
    local tmp
    tmp=$(mktemp "$WORKERS_FILE.XXXXXX")
    jq --arg n "$name" --arg h "$host" --arg a "$(date -Iseconds)" --arg k "$ssh_key" \
        '.workers[$n] = ({host: $h, name: $n, added: $a} + (if $k == "" then {} else {ssh_key: $k} end))' \
        "$WORKERS_FILE" > "$tmp" && mv "$tmp" "$WORKERS_FILE"
    ok "Worker '$name' registered (host: $host)"
}

# ---- hive worker ls ----
worker_ls() {
    ensure_workers_file
    local count
    count=$(jq '.workers | length' "$WORKERS_FILE")
    if [ "$count" -eq 0 ]; then
        echo "No workers registered."
        echo "Use 'hive worker add <name>' or 'hive worker setup <host> --name <name>'"
        return 0
    fi
    echo -e "${CYAN}Registered workers ($count):${NC}"
    echo ""
    printf "  %-20s %-30s %-10s %s\n" "NAME" "HOST" "STATE" "ADDED"
    printf "  %-20s %-30s %-10s %s\n" "----" "----" "-----" "-----"
    jq -r '.workers | to_entries[] | [.value.name, .value.host, (.value.state // "active"), .value.added] | @tsv' "$WORKERS_FILE" \
        | while IFS=$'\t' read -r name host state added; do
            printf "  %-20s %-30s %-10s %s\n" "$name" "$host" "$state" "$added"
        done
    echo ""
}

# Enroll a worker's caller key with the gate: write the gate's ssh config and pinned host key on the
# worker, read the worker's public key, register it with ghgatectl. The worker stays held until
# `hive gate allow`.
enroll_worker() {
    local name="$1" target="$2"; shift 2
    local host host_key pub
    host=$(gate_host)
    host_key=$(config_get '.gate.host_key')
    if [ -z "$host" ] || [ -z "$host_key" ]; then
        warn "No gate configured ('hive gate use <host>'); '$name' has no gh access yet"
        return 0
    fi
    [[ "$host" =~ ^[A-Za-z0-9.:-]+$ ]] || die "Gate host '$host' is not a plain address"
    [[ "$host_key" =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+$ ]] || die "Stored gate host key is malformed; rerun 'hive gate use'"
    # shellcheck disable=SC2029
    pub=$(ssh "$@" "$target" "sudo bash -s -- $(printf '%q ' "$host" "$host_key")" <<'REMOTE' | tail -1 | awk '{print $1" "$2}'
set -euo pipefail
d=/etc/hive/gate
[ -f "$d/caller_ed25519.pub" ] || { echo "no caller key: rerun hive worker setup" >&2; exit 1; }
printf '%s %s\n' "$1" "$2" > "$d/known_hosts"
chmod 644 "$d/known_hosts"
cat > /etc/ssh/ssh_config.d/50-hive-gate.conf <<CONF
# hive: gh, alertme and promptme relay to the gate
Host hive-gate
    HostName $1
    User ghclient
    IdentityFile $d/caller_ed25519
    IdentitiesOnly yes
    UserKnownHostsFile $d/known_hosts
    StrictHostKeyChecking yes
    BatchMode yes
    ServerAliveInterval 30
CONF
cat "$d/caller_ed25519.pub"
REMOTE
)
    [[ "$pub" == ssh-ed25519\ * ]] || die "Could not read the caller key of '$name'"
    gate_ctl enroll "$name" "$pub"
    echo "Allow it once with: hive gate allow $name (or from Telegram when its first gh call arrives)"
}

# Push the manager's egress allowlist to a worker and load the default-deny filter.
egress_push() {
    local target="$1"; shift
    local allow="$HIVE_DIR/egress-allow.txt"
    if [ ! -f "$allow" ]; then
        cp "$TOOLS/egress/egress-allow.default" "$allow"
        ok "Created $allow from the default allowlist"
    fi
    ssh "$@" "$target" "sudo install -d -m 755 /etc/hive && sudo install -m 644 /dev/stdin /etc/hive/egress-allow.txt" < "$allow"
    ssh "$@" "$target" "sudo hive-egress apply"
}

# ---- hive worker egress ----
worker_egress() {
    local name="${1:-}" action="${2:-apply}"
    [ -n "$name" ] || die "Usage: hive worker egress <name> [apply|status|off]"
    ensure_workers_file
    jq -e --arg n "$name" '.workers[$n]' "$WORKERS_FILE" >/dev/null || die "Worker '$name' not found"
    worker_ssh_opts "$name"
    case "$action" in
        apply) egress_push "$(worker_host "$name")" "${WORKER_SSH_OPTS[@]}" ;;
        status|off) worker_ssh "$name" "sudo hive-egress $action" ;;
        *) die "Usage: hive worker egress <name> [apply|status|off]" ;;
    esac
}

set_state() {
    local tmp
    tmp=$(mktemp "$WORKERS_FILE.XXXXXX")
    jq --arg n "$1" --arg s "$2" '.workers[$n].state = $s' "$WORKERS_FILE" > "$tmp" && mv "$tmp" "$WORKERS_FILE"
}

# ---- hive worker suspend / resume ----
# The gate side is the one that holds: the caller is suspended, its pending requests are voided and its
# tailnet addresses are dropped by the gate's firewall. The worker's own egress filter is cut as well,
# best effort, since an agent with root on the worker can undo anything done there.
worker_suspend() {
    local name="${1:-}"
    [ -n "$name" ] || die "Usage: hive worker suspend <name>"
    ensure_workers_file
    jq -e --arg n "$name" '.workers[$n]' "$WORKERS_FILE" >/dev/null || die "Worker '$name' not found"
    gate_ctl suspend "$name"
    worker_ssh "$name" "sudo hive-egress suspend" || warn "Could not cut egress on '$name' (unreachable?); the gate side holds"
    set_state "$name" suspended
    ok "Worker '$name' suspended"
}

worker_resume() {
    local name="${1:-}"
    [ -n "$name" ] || die "Usage: hive worker resume <name>"
    ensure_workers_file
    jq -e --arg n "$name" '.workers[$n]' "$WORKERS_FILE" >/dev/null || die "Worker '$name' not found"
    gate_ctl resume "$name"
    worker_ssh "$name" "sudo hive-egress resume" || warn "Could not restore egress on '$name'"
    set_state "$name" active
    ok "Worker '$name' resumed"
}

# ---- hive worker logs ----
# Session recordings go from the worker to the gate through the manager; the worker never writes to
# the gate. Shipped sessions are marked so the next run sends only new ones.
worker_logs() {
    local name="${1:-}" mode="${2:-ship}"
    [ -n "$name" ] || die "Usage: hive worker logs <name> [--list | --keep <dir>]"
    ensure_workers_file
    jq -e --arg n "$name" '.workers[$n]' "$WORKERS_FILE" >/dev/null || die "Worker '$name' not found"
    if [ "$mode" = --list ]; then
        echo "On the worker:"
        worker_ssh "$name" "hive-record list"
        echo "On the gate:"
        gate_ctl logs-list "$name"
        return
    fi
    local keep=""
    if [ "$mode" = --keep ]; then
        keep="${3:?Usage: hive worker logs <name> --keep <dir>}"
        mkdir -p "$keep"
    fi
    local ids
    ids=$(worker_ssh "$name" "hive-record list --unshipped --ids")
    if [ -z "$ids" ]; then
        echo "No finished sessions to ship from '$name'."
        return 0
    fi
    # shellcheck disable=SC2086
    set -- $ids
    echo "Shipping $# sessions from '$name' to the gate..."
    if [ -n "$keep" ]; then
        worker_ssh "$name" "sudo hive-record pack $*" | tee "$keep/$name-$(date +%Y%m%d-%H%M%S).tar.gz" | gate_ctl logs-store "$name"
    else
        worker_ssh "$name" "sudo hive-record pack $*" | gate_ctl logs-store "$name"
    fi
    worker_ssh "$name" "sudo hive-record mark $*"
    ok "Shipped $# sessions"
}

# ---- hive worker enroll ----
worker_enroll() {
    local name="${1:-}"
    [ -n "$name" ] || die "Usage: hive worker enroll <name>"
    ensure_workers_file
    jq -e --arg n "$name" '.workers[$n]' "$WORKERS_FILE" >/dev/null || die "Worker '$name' not found"
    worker_ssh_opts "$name"
    enroll_worker "$name" "$(worker_host "$name")" "${WORKER_SSH_OPTS[@]}"
}

# ---- hive worker rm ----
worker_rm() {
    local name="${1:-}"
    [ -n "$name" ] || die "Usage: hive worker rm <name>"
    ensure_workers_file
    jq -e --arg n "$name" '.workers[$n]' "$WORKERS_FILE" >/dev/null || die "Worker '$name' not found"
    if [ -n "$(gate_admin)" ]; then
        gate_ctl revoke "$name" || warn "Could not revoke '$name' on the gate; run 'hive gate ctl revoke $name' later"
    fi
    local tmp
    tmp=$(mktemp "$WORKERS_FILE.XXXXXX")
    jq --arg n "$name" 'del(.workers[$n])' "$WORKERS_FILE" > "$tmp" && mv "$tmp" "$WORKERS_FILE"
    ok "Worker '$name' removed"
}

# ---- hive worker set quick-ssh ----
worker_set_quick_ssh() {
    local worker="" enable=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --name) worker="${2:?}"; shift 2 ;;
            --help|-h)
                cat <<USAGE
Usage: hive worker set quick-ssh --name <worker> <true|false>

  true   generate a quick-ssh key and copy it to the worker
  false  remove the quick-ssh key locally and from the worker
USAGE
                exit 0 ;;
            true|false) enable="$1"; shift ;;
            -*) die "Unknown option: $1" ;;
            *) die "Unexpected argument: $1" ;;
        esac
    done
    [ -n "$worker" ] && [ -n "$enable" ] || die "Usage: hive worker set quick-ssh --name <worker> <true|false>"
    ensure_workers_file
    local host key="$HIVE_SSH_DIR/${worker}_ed25519"
    host=$(jq -r --arg n "$worker" '.workers[$n].host // empty' "$WORKERS_FILE")
    [ -n "$host" ] || die "Worker '$worker' not found"

    if [ "$enable" = true ]; then
        if [ ! -f "$key" ]; then
            mkdir -p "$HIVE_SSH_DIR"
            ssh-keygen -t ed25519 -N "" -f "$key" -C "hive-$worker"
            ok "Key generated: $key"
        fi
        local base=() cfg
        cfg=$(jq -r --arg n "$worker" '.workers[$n].ssh_key // empty' "$WORKERS_FILE")
        [ -n "$cfg" ] && [ -f "$cfg" ] && base=(-o "IdentityFile=$cfg")
        ssh-copy-id "${base[@]}" -i "$key" "$host"
        ok "Quick SSH configured for worker '$worker'"
        return 0
    fi
    if [ ! -f "$key" ]; then
        warn "No quick-ssh key found for worker '$worker'"
        return 0
    fi
    if [ -f "$key.pub" ]; then
        local data
        data=$(awk '{print $2}' "$key.pub")
        # shellcheck disable=SC2029
        ssh -i "$key" "$host" "f=~/.ssh/authorized_keys; [ -f \"\$f\" ] && grep -vF '$data' \"\$f\" > \"\$f.tmp\"; mv \"\$f.tmp\" \"\$f\"" \
            || warn "Could not remove the key from the worker (unreachable?)"
    fi
    rm -f "$key" "$key.pub"
    ok "Quick SSH disabled for worker '$worker'"
}

# ---- hive worker setup ----
worker_setup() {
    local host="" name="" password="" ts_key="" desktop=false ssh_key="" egress=true
    while [ $# -gt 0 ]; do
        case "$1" in
            --name) name="${2:?}"; shift 2 ;;
            --password) password="${2:?}"; shift 2 ;;
            --tailscale-key) ts_key="${2:?}"; shift 2 ;;
            --desktop) desktop=true; shift ;;
            --no-egress) egress=false; shift ;;
            --ssh-key) ssh_key="${2:?}"; shift 2 ;;
            --help|-h)
                cat <<USAGE
Usage: hive worker setup <host> --name <name> [options]

Set up a remote machine as a hive worker via SSH.

  host              SSH host (IP address, hostname, or user@host)
  --name            Tailscale machine name for this worker (also sets hostname)
  --password        Password for the 'worker' user (default: SSH key only)
  --tailscale-key   Tailscale auth key for non-interactive setup
  --desktop         Also install Cinnamon, NoMachine and VSCode (default: CLI only)
  --ssh-key         SSH key to use for accessing this machine (stored in metadata)
  --no-egress       Leave outbound traffic unfiltered (default: deny all but the allowlist)

Steps: install git, send this repo as a git bundle, run the worker installation
(tools, gh shim pointed at the gate, caller key), enroll the caller key with the
gate (held until 'hive gate allow <name>'), load the egress allowlist from
~/.hive/egress-allow.txt, register the worker, and open an ssh
session for 'tailscale up' unless --tailscale-key was given.
USAGE
                exit 0 ;;
            -*) die "Unknown option: $1" ;;
            *) [ -z "$host" ] || die "Too many arguments"; host="$1"; shift ;;
        esac
    done
    [ -n "$host" ] && [ -n "$name" ] || die "Usage: hive worker setup <host> --name <name> [options]"
    [[ "$name" =~ $WORKER_NAME_RE ]] || die "Worker names are lowercase letters, digits and dashes"
    ensure_workers_file

    local ssh_opts=()
    [ -n "$ssh_key" ] && ssh_opts=(-i "$ssh_key")
    local gate
    gate=$(gate_host)

    echo -e "${CYAN}Hive worker setup: $name${NC}"
    echo "  Host:      $host"
    echo "  Hostname:  $name"
    echo "  User:      worker (sudo, NOPASSWD), password: $([ -n "$password" ] && echo custom || echo none)"
    echo "  Tailscale: $([ -n "$ts_key" ] && echo "auth key" || echo "manual, ssh session at the end")"
    echo "  Desktop:   $([ "$desktop" = true ] && echo "Cinnamon + NoMachine" || echo "none (CLI only)")"
    echo "  Gate:      ${gate:-none configured (no gh access)}"
    [ -n "$ssh_key" ] && echo "  SSH key:   $ssh_key"
    echo ""
    local confirm
    read -r -p "Continue? (y/N): " confirm
    [ "$confirm" = y ] || [ "$confirm" = Y ] || { echo "Cancelled."; exit 0; }

    local repo_dir=""
    [ -f "$HIVE_DIR/.source_repo" ] && repo_dir=$(cat "$HIVE_DIR/.source_repo")
    [ -n "$repo_dir" ] && [ -d "$repo_dir/.git" ] || die "Cannot find the hive repo. Run 'hive init' first."

    echo -e "${BLUE}[1/7]${NC} Installing git on remote..."
    ssh "${ssh_opts[@]}" "$host" "apt-get update -qq && apt-get install -y -qq git" >/dev/null 2>&1 \
        || warn "Could not install git (may need sudo or already installed)"

    echo -e "${BLUE}[2/7]${NC} Sending the hive repo..."
    local bundle
    bundle=$(mktemp /tmp/hive-XXXXXX.bundle)
    # shellcheck disable=SC2064
    trap "rm -f '$bundle'" EXIT
    git -C "$repo_dir" bundle create "$bundle" --all >/dev/null 2>&1
    scp "${ssh_opts[@]}" -q "$bundle" "$host:/tmp/hive.bundle"
    ssh "${ssh_opts[@]}" "$host" "rm -rf ~/hive && git clone -q /tmp/hive.bundle ~/hive && rm -f /tmp/hive.bundle"

    echo -e "${BLUE}[3/7]${NC} Running worker installation..."
    local args=(--name "$name")
    [ -n "$password" ] && args+=(--password "$password")
    [ -n "$ts_key" ] && args+=(--tailscale-key "$ts_key")
    [ "$desktop" = true ] && args+=(--desktop)
    # shellcheck disable=SC2029
    ssh "${ssh_opts[@]}" -t "$host" "cd ~/hive && sudo bash tools/hive/install-worker.sh $(printf '%q ' "${args[@]}")"

    echo -e "${BLUE}[4/7]${NC} Enrolling with the gate..."
    enroll_worker "$name" "$host" "${ssh_opts[@]}"

    if [ "$egress" = true ]; then
        echo -e "${BLUE}[5/7]${NC} Loading the egress filter..."
        egress_push "$host" "${ssh_opts[@]}" || warn "Egress filter not loaded; run 'hive worker egress $name' later"
    fi

    echo -e "${BLUE}[6/7]${NC} Registering worker..."
    if [ -n "$ssh_key" ]; then
        worker_add "$name" --host "worker@$name" --ssh-key "$ssh_key"
    else
        worker_add "$name" --host "worker@$name"
    fi

    echo -e "${BLUE}[7/7]${NC} Worker '$name' is ready"
    if [ -n "$ts_key" ]; then
        echo "Connect with: hive worker ssh $name"
    else
        echo "Opening an ssh session for the last step. Run:"
        echo "  sudo tailscale up --hostname=$name"
        echo "  exit"
        ssh "${ssh_opts[@]}" -t "worker@${host#*@}" || true
    fi
}

usage() {
    cat <<USAGE
Usage: hive worker <command>

  setup <host> --name <name> [--desktop]  set up a remote worker via ssh
  add <name> [--host <host>]              register a worker without setup
  ls                                      list registered workers
  rm <name>                               revoke the worker on the gate and remove it
  enroll <name>                           (re)enroll the worker's caller key with the gate
  egress <name> [apply|status|off]        push ~/.hive/egress-allow.txt and load the default-deny filter
  suspend <name> | resume <name>          contain a worker (gate access, pending requests, egress) or undo it
  logs <name> [--list | --keep <dir>]     ship finished session recordings to the gate
  set quick-ssh --name <n> true|false     set up or remove passwordless ssh
  ssh <name>                              ssh into a worker
USAGE
}

SUBCMD="${1:-}"
shift || true
case "$SUBCMD" in
    setup) worker_setup "$@" ;;
    add) worker_add "$@" ;;
    ls|list) worker_ls ;;
    rm|remove) worker_rm "$@" ;;
    enroll) worker_enroll "$@" ;;
    egress) worker_egress "$@" ;;
    suspend) worker_suspend "$@" ;;
    resume) worker_resume "$@" ;;
    logs) worker_logs "$@" ;;
    set)
        SET_SUBCMD="${1:-}"
        shift || true
        case "$SET_SUBCMD" in
            quick-ssh) worker_set_quick_ssh "$@" ;;
            ""|help|--help|-h) echo "Usage: hive worker set quick-ssh --name <worker> <true|false>" ;;
            *) die "Unknown setting: $SET_SUBCMD" ;;
        esac ;;
    ssh)
        [ -n "${1:-}" ] || die "Usage: hive worker ssh <name>"
        ensure_workers_file
        worker_ssh_opts "$1"
        exec ssh "${WORKER_SSH_OPTS[@]}" -t "$(worker_host "$1")" ;;
    help|--help|-h) usage ;;
    *) usage >&2; exit 1 ;;
esac
