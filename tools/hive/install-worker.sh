#!/bin/bash
# install-worker.sh - Internal script run ON the worker during hive worker setup
# Not a user-facing command. Called by worker.sh via SSH.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONFIG_DIR="/etc/hive"
BIN_DIR="/usr/local/bin"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_success() { echo -e "${GREEN}[OK]${NC} $1"; }

if [ "$EUID" -ne 0 ]; then
    echo -e "${RED}[ERROR]${NC} Please run as root (use sudo)"
    exit 1
fi

# Parse arguments
WORKER_NAME=""
WORKER_PASSWORD=""
TAILSCALE_KEY=""
DESKTOP=false
while [[ $# -gt 0 ]]; do
    case $1 in
        --name) WORKER_NAME="$2"; shift 2 ;;
        --password) WORKER_PASSWORD="$2"; shift 2 ;;
        --tailscale-key) TAILSCALE_KEY="$2"; shift 2 ;;
        --desktop) DESKTOP=true; shift ;;
        *) shift ;;
    esac
done

echo "========================================"
echo "  Hive Worker Installation"
echo "========================================"
echo ""

# ---- Hostname ----

if [ -n "$WORKER_NAME" ]; then
    log_info "Setting hostname to '$WORKER_NAME'..."
    hostnamectl set-hostname "$WORKER_NAME"
    if grep -q "127.0.1.1" /etc/hosts; then
        sed -i "s/127.0.1.1.*/127.0.1.1\t$WORKER_NAME/" /etc/hosts
    else
        echo "127.0.1.1	$WORKER_NAME" >> /etc/hosts
    fi
    log_success "Hostname: $WORKER_NAME"
fi

# ---- Worker user ----

log_info "Setting up 'worker' user..."
if ! id worker &>/dev/null; then
    useradd -m -s /bin/bash worker
fi
usermod -aG sudo worker

if [ -n "$WORKER_PASSWORD" ]; then
    echo "worker:$WORKER_PASSWORD" | chpasswd
    log_success "'worker' user created (password set)"
else
    passwd -l worker 2>/dev/null || true
    log_success "'worker' user created (no password, SSH key auth only)"
fi

# NOPASSWD sudo
echo "worker ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/worker
chmod 440 /etc/sudoers.d/worker

# Copy SSH authorized_keys from the setup user
SETUP_USER="${SUDO_USER:-root}"
if [ "$SETUP_USER" = "root" ]; then
    SETUP_HOME="/root"
else
    SETUP_HOME=$(getent passwd "$SETUP_USER" | cut -d: -f6)
fi
if [ -f "$SETUP_HOME/.ssh/authorized_keys" ]; then
    mkdir -p /home/worker/.ssh
    cp "$SETUP_HOME/.ssh/authorized_keys" /home/worker/.ssh/authorized_keys
    chown -R worker:worker /home/worker/.ssh
    chmod 700 /home/worker/.ssh
    chmod 600 /home/worker/.ssh/authorized_keys
    log_success "SSH keys copied to worker user"
else
    log_info "No SSH authorized_keys found for '$SETUP_USER' — configure manually"
fi

# ---- System ----

log_info "Updating system..."
apt-get update -y
apt-get upgrade -y

log_info "Installing dependencies..."
apt-get install -y \
    curl wget git jq gnupg apt-transport-https ca-certificates \
    software-properties-common unzip build-essential netcat-openbsd

log_info "Installing Python 3..."
apt-get install -y python3 python3-pip python3-venv python3-dev
apt-get install -y python3-full 2>/dev/null || true
if ! command -v pip3 &> /dev/null; then
    curl -fsSL https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py
    python3 /tmp/get-pip.py --break-system-packages
    rm /tmp/get-pip.py
fi
log_success "Python 3"

log_info "Installing Node.js 24..."
export NVM_DIR="/usr/local/nvm"
mkdir -p "$NVM_DIR"
if [ ! -f "$NVM_DIR/nvm.sh" ]; then
    curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | NVM_DIR="$NVM_DIR" bash
fi
# shellcheck disable=SC1091
\. "$NVM_DIR/nvm.sh"
nvm install 24
nvm use 24
nvm alias default 24
NODE_PATH=$(nvm which 24)
NODE_DIR=$(dirname "$NODE_PATH")
ln -sf "$NODE_PATH" /usr/local/bin/node
ln -sf "$NODE_DIR/npm" /usr/local/bin/npm
ln -sf "$NODE_DIR/npx" /usr/local/bin/npx
cat > /etc/profile.d/nvm.sh << 'NVMEOF'
export NVM_DIR="/usr/local/nvm"
[ -s "$NVM_DIR/nvm.sh" ] && \. "$NVM_DIR/nvm.sh"
[ -s "$NVM_DIR/bash_completion" ] && \. "$NVM_DIR/bash_completion"
NVMEOF
chmod +x /etc/profile.d/nvm.sh
log_success "Node.js $(node --version)"

# ---- AI Tools ----

log_info "Installing AI coding tools..."
command -v claude &>/dev/null || npm install -g @anthropic-ai/claude-code
command -v codex &>/dev/null || npm install -g @openai/codex
command -v amp &>/dev/null || npm install -g @anthropic-ai/amp
log_success "claude, codex, amp"

log_info "Creating sandboxless wrappers (recorded by hive-record)..."
install -m 755 "$SCRIPT_DIR/tools/flight/hive-record" "$BIN_DIR/hive-record"
install -d -m 1777 /var/log/hive/sessions
cat > "$BIN_DIR/xclaude" << 'EOF'
#!/bin/bash
exec hive-record run claude --dangerously-skip-permissions "$@"
EOF
cat > "$BIN_DIR/xcodex" << 'EOF'
#!/bin/bash
exec hive-record run codex --dangerously-bypass-approvals-and-sandbox -m "gpt-5.2-codex xhigh" "$@"
EOF
cat > "$BIN_DIR/xamp" << 'EOF'
#!/bin/bash
exec hive-record run amp --dangerously-allow-all "$@"
EOF
chmod +x "$BIN_DIR/xclaude" "$BIN_DIR/xcodex" "$BIN_DIR/xamp"
log_success "xclaude, xcodex, xamp"

# ---- Browser Tools ----

log_info "Installing dev-browser for Claude Code..."
npm install -g @anthropic-ai/dev-browser
log_success "dev-browser (Claude MCP)"

log_info "Installing Playwright for Codex..."
npm install -g playwright
npx playwright install --with-deps chromium
log_success "Playwright + Chromium"

# Configure dev-browser MCP for Claude Code (worker user)
log_info "Configuring Claude Code MCP settings..."
WORKER_CLAUDE_DIR="/home/worker/.claude"
mkdir -p "$WORKER_CLAUDE_DIR"

CLAUDE_SETTINGS="$WORKER_CLAUDE_DIR/settings.json"
[ -f "$CLAUDE_SETTINGS" ] || echo '{}' > "$CLAUDE_SETTINGS"
# dev-browser MCP, and the flight recorder's hook that logs every Bash tool call of a recorded session
jq --arg hook "$BIN_DIR/hive-record hook" '
    .mcpServers["dev-browser"] = {"command": "dev-browser"}
    | .hooks.PreToolUse = ([(.hooks.PreToolUse // [])[] | select(any(.hooks[]?; .command == $hook) | not)]
                           + [{"matcher": "Bash", "hooks": [{"type": "command", "command": $hook}]}])' \
    "$CLAUDE_SETTINGS" > "$CLAUDE_SETTINGS.tmp" && mv "$CLAUDE_SETTINGS.tmp" "$CLAUDE_SETTINGS"
chown -R worker:worker "$WORKER_CLAUDE_DIR"
log_success "Claude MCP (dev-browser) and session hook configured"

# Configure Codex to use Playwright for browser testing
log_info "Configuring Codex Playwright instructions..."
WORKER_CODEX_DIR="/home/worker/.codex"
mkdir -p "$WORKER_CODEX_DIR"

CODEX_INSTRUCTIONS="$WORKER_CODEX_DIR/instructions.md"
if [ ! -f "$CODEX_INSTRUCTIONS" ] || ! grep -q "Playwright" "$CODEX_INSTRUCTIONS" 2>/dev/null; then
    cat >> "$CODEX_INSTRUCTIONS" << 'CODEXEOF'

## Browser Testing with Playwright

Playwright is installed globally for browser testing. Use it to verify UI changes:

```bash
# Take a screenshot of a page
npx playwright screenshot --browser chromium http://localhost:3000 screenshot.png

# Run a quick browser check script
node -e "
const { chromium } = require('playwright');
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage();
  await page.goto('http://localhost:3000');
  await page.screenshot({ path: 'screenshot.png' });
  console.log('Title:', await page.title());
  await browser.close();
})();
"
```

Verify UI changes visually with Playwright before calling them done.
CODEXEOF
fi
chown -R worker:worker "$WORKER_CODEX_DIR"
log_success "Codex Playwright instructions configured"

# ---- Desktop & Remote Access ----

if [ "$DESKTOP" = true ]; then
    log_info "Installing VSCode..."
    if ! command -v code &>/dev/null; then
        wget -qO- https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor > /tmp/packages.microsoft.gpg
        install -D -o root -g root -m 644 /tmp/packages.microsoft.gpg /etc/apt/keyrings/packages.microsoft.gpg
        echo "deb [arch=amd64,arm64,armhf signed-by=/etc/apt/keyrings/packages.microsoft.gpg] https://packages.microsoft.com/repos/code stable main" > /etc/apt/sources.list.d/vscode.list
        rm -f /tmp/packages.microsoft.gpg
        apt-get update
        apt-get install -y code
    fi
    log_success "VSCode"

    log_info "Installing NoMachine..."
    if ! command -v nxserver &>/dev/null; then
        ARCH=$(dpkg --print-architecture)
        [ "$ARCH" = "amd64" ] && NM_ARCH="amd64" || NM_ARCH="arm64"
        wget -q "https://download.nomachine.com/download/8.14/Linux/nomachine_8.14.2_1_${NM_ARCH}.deb" -O /tmp/nomachine.deb
        apt-get install -y /tmp/nomachine.deb
        rm /tmp/nomachine.deb
    fi
    log_success "NoMachine"
else
    log_info "Skipping desktop environment (pass --desktop to install it)"
    log_success "CLI-only mode"
fi

log_info "Installing Tailscale..."
command -v tailscale &>/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
log_success "Tailscale"

if [ -n "$TAILSCALE_KEY" ]; then
    log_info "Authenticating Tailscale..."
    tailscale up --authkey="$TAILSCALE_KEY" --hostname="$WORKER_NAME"
    log_success "Tailscale connected (hostname: $WORKER_NAME)"
fi

log_info "Configuring firewall..."
command -v ufw &>/dev/null || apt-get install -y ufw
ufw allow ssh
if [ "$DESKTOP" = true ]; then
    ufw allow from 100.64.0.0/10 to any port 4000 proto tcp
    ufw allow from 100.64.0.0/10 to any port 4000 proto udp
    ufw deny 4000
fi
ufw --force enable
if [ "$DESKTOP" = true ]; then
    log_success "UFW (NoMachine restricted to Tailscale)"
else
    log_success "UFW (SSH only)"
fi

if [ "$DESKTOP" = true ]; then
    log_info "Installing Cinnamon desktop..."
    apt-get install -y cinnamon-desktop-environment lightdm
    systemctl set-default graphical.target
    log_success "Cinnamon"
fi

# ---- Agent Tools ----

log_info "Installing agent tools..."
mkdir -p "$CONFIG_DIR/tools"

# hive itself (repo apply runs on the worker)
cp -r "$SCRIPT_DIR/tools/hive" "$CONFIG_DIR/tools/"
cp -r "$SCRIPT_DIR/tools/repo" "$CONFIG_DIR/tools/"
install -m 755 "$SCRIPT_DIR/hive" "$BIN_DIR/hive"

install -m 755 "$SCRIPT_DIR/tools/codex-account/codex-account" "$BIN_DIR/codex-account"
install -m 755 "$SCRIPT_DIR/tools/claude-account/claude-account" "$BIN_DIR/claude-account"

# A worker from before the gate ran its own Telegram bot with the shared credentials: remove it
if [ -f /etc/systemd/system/agent-telegram-bot.service ]; then
    systemctl disable --now agent-telegram-bot >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/agent-telegram-bot.service "$BIN_DIR/tgsetup"
    rm -rf "$CONFIG_DIR/venv" "$CONFIG_DIR/pending_prompts" "$CONFIG_DIR/agent_telegram_bot.py" "$CONFIG_DIR/telegram_config.json"
    systemctl daemon-reload
    log_success "Removed the old per-worker Telegram bot and its credentials"
fi

# ---- Gate client ----
# gh, alertme and promptme relay to the gate over ssh as user ghclient, with a caller key that never leaves
# this machine. `hive worker enroll` (part of setup) writes the ssh config and the gate's pinned host key.

log_info "Installing the gate client..."
GATE_DIR="$CONFIG_DIR/gate"
install -d -m 755 "$GATE_DIR"
if [ ! -f "$GATE_DIR/caller_ed25519" ]; then
    ssh-keygen -q -t ed25519 -N "" -C "hive-worker:${WORKER_NAME:-$(hostname)}" -f "$GATE_DIR/caller_ed25519"
fi
chown worker:worker "$GATE_DIR/caller_ed25519" "$GATE_DIR/caller_ed25519.pub"
chmod 600 "$GATE_DIR/caller_ed25519"
touch "$GATE_DIR/known_hosts"
install -m 755 "$SCRIPT_DIR/gate/gh-wrapper.sh" "$BIN_DIR/gh"
install -m 755 "$SCRIPT_DIR/tools/notify/notify" "$BIN_DIR/alertme"
install -m 755 "$SCRIPT_DIR/tools/notify/notify" "$BIN_DIR/promptme"
log_success "gh, alertme, promptme (relay to the gate once the manager enrolls this worker)"

# ---- Egress filter ----
# Installed here, loaded by the manager once it has pushed the allowlist (hive worker egress).

install -m 755 "$SCRIPT_DIR/tools/egress/hive-egress" /usr/local/sbin/hive-egress
install -m 644 "$SCRIPT_DIR/tools/egress/hive-egress.service" "$SCRIPT_DIR/tools/egress/hive-egress-refresh.service" \
    "$SCRIPT_DIR/tools/egress/hive-egress-refresh.timer" /etc/systemd/system/
command -v nft >/dev/null || apt-get install -y nftables
systemctl daemon-reload
systemctl enable hive-egress.service hive-egress-refresh.timer >/dev/null 2>&1
log_success "hive-egress (default-deny outbound, applied by the manager)"

log_success "All agent tools installed"

echo ""
echo "========================================"
log_success "Worker installation complete!"
echo "========================================"
echo ""
