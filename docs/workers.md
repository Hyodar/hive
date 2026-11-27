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

Agents run as the `worker` user, which has passwordless sudo: hive does not try to contain the agent inside the VM, and instead keeps everything worth protecting off it. `xclaude`, `xcodex` and `xamp` start Claude Code, Codex and Amp with their permission prompts turned off. `codex-account` and `claude-account` keep several provider logins side by side and switch between them with a symlink (`setup`, `save`, `use`, `list`, `current`); see their READMEs under `tools/`.

`gh` on a worker is a shim that relays every call to the gate, and `alertme` and `promptme` send messages to your Telegram through the gate as well; none of them needs a credential beyond the worker's caller key in `/etc/hive/gate/`, which is generated on the worker and never leaves it. Setup enrolls that key with the gate, after which the worker is held until you allow it once (`hive gate allow <name>` or the Telegram button). `hive worker rm` revokes the key on the gate before dropping the worker from the registry, and `hive worker enroll <name>` repeats enrollment, for instance for a worker set up before the gate existed. [The gate docs](gate.md) explain what happens to a call on the other side.

## Pushing

`gh ghgate push` in a clone on a worker pushes the current branch (or `--branch <name>`, optionally with `--tag <name>`) through the gate, which signs the commits with the worker's own key and pushes them once the policy or you allow it; [the gate docs](gate.md) explain the rest. A worker never needs a GitHub credential for this, and the usual way back to your laptop, `hive repo fetch`, keeps working alongside it.

## Session recordings

`xclaude`, `xcodex` and `xamp` run their agent under `hive-record`, which records the terminal with timing through `script(1)` into `/var/log/hive/sessions/<session>/` and keeps a command log next to it: every Bash call Claude Code makes (through a hook installed in the worker's Claude settings) and every `gh` call with the request id the gate knows it by. Finished recordings are compressed and the oldest are dropped once the directory passes 2 GiB, shipped ones first. `hive worker logs <name>` packs the finished sessions that have not been shipped and streams them through the manager into `/var/lib/hive-logs/<name>/` on the gate, where neither the worker nor the gate daemon can change them; `--keep <dir>` keeps a copy on the manager and `--list` shows what is where. An agent with root can of course edit its recordings before they are shipped, so ship them before you need them. Replay a session with `scriptreplay --log-timing timing.log --log-out terminal.log` after unpacking.

## Egress

Outbound traffic from a worker is denied by default. `hive-egress` loads an nftables table that lets through loopback, the tailnet (and with it the gate), Tailscale's own connections, the system resolver, time sync and whatever `~/.hive/egress-allow.txt` on the manager lists: model provider APIs and package mirrors to start with, as hostnames resolved again every ten minutes, or as addresses and CIDRs. Setup pushes the list and loads the filter at the end, after the installers have downloaded what they need; `hive worker egress <name>` pushes an edited list, `hive worker egress <name> status` shows what is loaded and `--no-egress` at setup skips it. Agents run as root, so the filter guards against accidents and careless exfiltration rather than against an agent determined to remove it; the gate is what keeps the GitHub token out of reach either way.

## Manager state

Everything the manager knows lives in `~/.hive/`: `config.json` for the role and the gate's address and pinned host key, `workers.json` for the registry and the per-worker repository names, `egress-allow.txt` for the workers' outbound allowlist, and `ssh/` for the quick-ssh keys.
