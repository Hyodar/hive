# Workers

A worker is a VM that `hive worker setup` provisions over ssh with apt. The manager sends the hive repository as a git bundle, runs `tools/hive/install-worker.sh` on the worker as root, then records the worker in `~/.hive/workers.json` with `worker@<name>` as its ssh host. Setup installs a CLI-only machine by default: Node 24, Python 3, Tailscale, Playwright with Chromium, the agent CLIs and their wrappers. Pass `--desktop` to also get Cinnamon, NoMachine (reachable only over the tailnet) and VSCode.

```bash
hive worker setup root@192.168.1.100 --name agent-vm-1 --tailscale-key tskey-auth-xxx
hive worker setup root@192.168.1.100 --name agent-vm-1 --desktop
hive worker ls
hive worker ssh agent-vm-1
```

Without `--tailscale-key`, setup ends in an ssh session on the worker so you can run `sudo tailscale up --hostname=<name>` yourself. `hive worker set quick-ssh --name <name> true` creates a per-worker key on the manager and installs it on the worker, so later hive commands do not prompt; [tools/hive/README.md](../tools/hive/README.md) has every flag.

## What runs on a worker

Agents run as the `worker` user, which has passwordless sudo: hive does not try to contain the agent inside the VM. `xclaude`, `xcodex` and `xamp` start Claude Code, Codex and Amp with their permission prompts turned off. `codex-account` and `claude-account` keep several provider logins side by side and switch between them with a symlink (`setup`, `save`, `use`, `list`, `current`); see their READMEs under `tools/`.

## Manager state

Everything the manager knows lives in `~/.hive/`: `config.json` for the role, `workers.json` for the registry and the per-worker repository names, and `ssh/` for the quick-ssh keys.
