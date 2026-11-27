# worker

Everything a worker runs comes from this directory. `hive worker setup` sends the hive repository to the machine as a git bundle, clones it to `~/hive` and runs `worker/install.sh` there as root; [docs/workers.md](../docs/workers.md) explains what a worker is for and how the gate sees it, and this page covers the files and flags.

## What install.sh puts on the machine

The installer sets the hostname, creates the `worker` user with passwordless sudo and the setup user's ssh keys, and installs Node 24, Python 3, Tailscale, Playwright with Chromium and the Claude Code, Codex and Amp CLIs, along with the `xclaude`, `xcodex` and `xamp` wrappers that start them without permission prompts under `hive-record`. It copies `cli/` to `/etc/hive/cli` together with the `hive` entrypoint, so `hive repo apply` works on the worker, and generates the caller key in `/etc/hive/gate/` that the manager later enrolls with the gate. With `--desktop` it adds Cinnamon, NoMachine (reachable only over the tailnet) and VSCode.

From `bin/`, `gh` is the shim that relays every call to the gate and becomes `/usr/local/bin/gh`, `notify` is installed twice as `alertme` and `promptme`, and `hive-record`, `claude-account` and `codex-account` land next to them; `hive-egress` goes to `/usr/local/sbin`. `etc/` holds the egress units and timer, plus `egress-allow.default`, which the manager copies to `~/.hive/egress-allow.txt` the first time it pushes an allowlist.

## Setup

```bash
hive worker setup root@192.168.1.100 --name agent-vm-1 --tailscale-key tskey-auth-xxx
hive worker setup root@192.168.1.100 --name agent-vm-1 --ssh-key ~/.ssh/id_root --desktop
hive worker add agent-vm-2 --host user@10.0.0.5 --ssh-key ~/.ssh/id_agent2
```

| Option | Description |
|--------|-------------|
| `--name <name>` | Tailscale machine name, also used as the hostname |
| `--password <pw>` | password for the `worker` user (default: ssh keys only) |
| `--tailscale-key <key>` | auth key for a non-interactive `tailscale up` |
| `--desktop` | also install Cinnamon, NoMachine and VSCode |
| `--ssh-key <path>` | key used for every hive ssh command to this worker, kept in the registry |
| `--no-egress` | leave outbound traffic unfiltered |

`hive worker add` registers a machine without running setup, with the host defaulting to the name for Tailscale DNS. Every hive ssh command picks its identity in the same order: the per-worker quick-ssh key in `~/.hive/ssh/<worker>_ed25519` when `hive worker set quick-ssh --name <worker> true` made one, then the worker's `--ssh-key`, then ssh's own defaults.

## Provider accounts

`claude-account` and `codex-account` keep several provider logins side by side on one machine and switch between them with a symlink, so changing accounts needs no new login. Both take the same commands: `setup <name>` logs out, logs in and saves the result, `save <name>` keeps the current login, `use [name]` switches (picking from a list without a name), and `list` and `current` show what is saved and active.

`claude-account` manages `~/.claude/.credentials.json` and the `oauthAccount` section of `.claude.json`, keeps snapshots in `~/.claude/accounts/` and needs `jq`. `codex-account` does the same for `~/.codex/auth.json` with snapshots in `~/.codex/accounts/`. They follow [cc-account-switcher](https://github.com/ming86/cc-account-switcher) and [codex-auth](https://github.com/Sls0n/codex-account-switcher), are Linux-only, and setup installs both.
