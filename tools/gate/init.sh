#!/bin/bash
# hive gate init: make this VM the hive gate. Runs as root on the gate itself.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=tools/hive/lib.sh
source "$REPO/tools/hive/lib.sh"

FIREWALL=true
while [ $# -gt 0 ]; do
    case "$1" in
        --no-firewall) FIREWALL=false; shift ;;
        --help|-h)
            cat <<USAGE
Usage: sudo hive gate init [--no-firewall]

Installs the gate daemon, its systemd unit, the relay account and sshd drop-in,
kernel and journald settings and the web UI from gate/, then loads the nftables
ruleset in gate/etc/nftables.conf (inbound only from tailscale0, the daemon may
reach only HTTPS and DNS). Safe to rerun: it never overwrites config.json,
policy.json or the stored GitHub token.
USAGE
            exit 0 ;;
        *) die "Unknown option: $1" ;;
    esac
done

[ "$EUID" -eq 0 ] || die "Run as root on the gate VM (sudo hive gate init)"
missing=()
for bin in python3 gh git tailscale nft sshd ssh-keygen systemctl; do
    command -v "$bin" >/dev/null 2>&1 || missing+=("$bin")
done
[ ${#missing[@]} -eq 0 ] || die "Missing on PATH: ${missing[*]} (apt install python3 gh git nftables openssh-server, plus tailscale)"

echo -e "${BLUE}[1/2]${NC} Installing the gate daemon..."
bash "$REPO/gate/install.sh"

if [ "$FIREWALL" = true ]; then
    echo -e "${BLUE}[2/2]${NC} Loading the gate firewall..."
    nft -c -f "$REPO/gate/etc/nftables.conf"
    install -m 755 "$REPO/gate/etc/nftables.conf" /etc/nftables.conf
    nft -f /etc/nftables.conf
    systemctl enable nftables >/dev/null 2>&1
    ok "nftables: inbound only from tailscale0 (22, 8484), daemon egress HTTPS + DNS"
else
    warn "Firewall skipped (--no-firewall); review gate/etc/nftables.conf before exposing this VM"
fi

addr=$(tailscale ip -4 2>/dev/null | head -1 || true)
cat <<NEXT

Gate installed. Next:
  1. GitHub token (fine-grained PAT, typed on stdin):
       sudo -u ghgate env HOME=/var/lib/ghgate GH_CONFIG_DIR=/var/lib/ghgate/gh gh auth login --with-token
       systemctl restart ghgate
  2. Telegram: put a bot token dedicated to the gate and your chat id in /etc/ghgate/config.json, then: ghgatectl reload
  3. On the manager: hive gate use ${addr:-<tailnet address of this VM>}
NEXT
