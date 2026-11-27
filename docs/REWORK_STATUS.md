# Rework status

Branch `rework/gate`, started from `master` at 7c0a1e3 (PR #27) after a fast-forward of 12 commits from origin. Nothing is pushed.

## Phase 0: restructure (16d0fab import, 4f55c20)

ghgate's full history (3 commits) is imported under `gate/` with `git subtree add`, so `git log -- gate/` and blame reach the original commits; `~/ghgate` itself was only read. The ralph2 loop, `prd` and their skills are gone from `tools/` and from worker setup. Worker setup is CLI-only unless `--desktop` is passed, which replaces the old `--no-desktop`. The README now describes the three roles in about 150 words, with worker details moved to `docs/workers.md`. The two ghgate test scripts gained a pytest entry point so `python3 -m pytest gate/` runs them.

## Phase 1: gate roles in the CLI

`hive gate init` installs the gate on its VM from `gate/` (daemon, relay account, sshd drop-in, sandboxed unit, nftables), and the manager drives it with `hive gate use|status|callers|allow|deny|log|show|approve|reject|policy|ctl`, which run `ghgatectl` as root over ssh with every argument quoted for the remote shell. `hive gate use` stores the gate address and its ssh host key, read over the admin session, in `~/.hive/config.json`.

Workers are now callers identified by their own key. Setup generates `/etc/hive/gate/caller_ed25519` on the worker, writes a `hive-gate` ssh entry with the pinned host key, installs the gh shim, `alertme` and `promptme`, and enrolls the key with `ghgatectl enroll`, which adds a `restrict` line to the relay's authorized_keys and registers `worker:<name>` as held. sshd's `ExposeAuthInfo` gives the relay the fingerprint of the key that authenticated, so identity no longer depends on the tailnet node; the nodes a caller uses are still recorded and kept off the UI. `hive worker rm` revokes the key and cancels the caller's pending requests, and `hive worker enroll` redoes enrollment.

The gate owns the only Telegram bot. The manager's bot, `tgsetup` and the per-worker bot service are gone (rerunning setup on an old worker removes the service and its copied credentials). `alertme` and `promptme` are notify requests over the same relay: allowed callers only, 20 per caller per 10 minutes, two open questions, the worker name from the gate followed by the agent's escaped text in a quote, never buttons. A question is answered by replying to its Telegram message.

## Decisions

- The quick-ssh key cannot be the caller identity: its private half lives on the manager. Each worker generates its own caller key instead.
- The notify endpoint is the existing relay with a `type: notify` request rather than a new HTTP port: it is already authenticated by the worker key and firewalled to the tailnet.
- Unenrolled keys (for example the pre-hive client machine) appear as `key:<fingerprint>` and are held like a new worker; records from the node-identified daemon are kept only so those nodes stay off the UI.
- `install-worker.sh` no longer receives the gate address; `hive worker enroll` writes the ssh config, so pointing workers at a moved gate is one command.
- The worker-side copy of the hive repo moved from `~/agent-setup` to `~/hive`.
- `gate/SETUP.md` became `docs/gate.md`; `gate/README.md` stays the daemon's technical reference without host-specific addresses. `gate/bob-etc/` is now `gate/etc/`. The shipped `policy.json` no longer lists real repositories and defaults to approval for reads and writes.
- Tests: `python3 -m pytest gate tests` (the CLI tests run the Bash scripts against a fake ssh). Shared helpers live in `gate/gatekit.py` and `tests/clikit.py`.
