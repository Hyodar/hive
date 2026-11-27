# Rework status

Branch `rework/gate`, started from `master` at 7c0a1e3 (PR #27) after a fast-forward of 12 commits from origin. Nothing is pushed.

## Phase 0: restructure (16d0fab import, 4f55c20)

ghgate's full history (3 commits) is imported under `gate/` with `git subtree add`, so `git log -- gate/` and blame reach the original commits; `~/ghgate` itself was only read. The ralph2 loop, `prd` and their skills are gone from `tools/` and from worker setup. Worker setup is CLI-only unless `--desktop` is passed, which replaces the old `--no-desktop`. The README now describes the three roles in about 150 words, with worker details moved to `docs/workers.md`. The two ghgate test scripts gained a pytest entry point so `python3 -m pytest gate/` runs them.

## Phase 1: gate roles in the CLI (d3979ef)

`hive gate init` installs the gate on its VM from `gate/` (daemon, relay account, sshd drop-in, sandboxed unit, nftables), and the manager drives it with `hive gate use|status|callers|allow|deny|log|show|approve|reject|policy|ctl`, which run `ghgatectl` as root over ssh with every argument quoted for the remote shell. `hive gate use` stores the gate address and its ssh host key, read over the admin session, in `~/.hive/config.json`.

Workers are now callers identified by their own key. Setup generates `/etc/hive/gate/caller_ed25519` on the worker, writes a `hive-gate` ssh entry with the pinned host key, installs the gh shim, `alertme` and `promptme`, and enrolls the key with `ghgatectl enroll`, which adds a `restrict` line to the relay's authorized_keys and registers `worker:<name>` as held. sshd's `ExposeAuthInfo` gives the relay the fingerprint of the key that authenticated, so identity no longer depends on the tailnet node; the nodes a caller uses are still recorded and kept off the UI. `hive worker rm` revokes the key and cancels the caller's pending requests, and `hive worker enroll` redoes enrollment.

The gate owns the only Telegram bot. The manager's bot, `tgsetup` and the per-worker bot service are gone (rerunning setup on an old worker removes the service and its copied credentials). `alertme` and `promptme` are notify requests over the same relay: allowed callers only, 20 per caller per 10 minutes, two open questions, the worker name from the gate followed by the agent's escaped text in a quote, never buttons. A question is answered by replying to its Telegram message.

## Phase 2: gate hardening

`gate/ops.py` turns argv into one of 46 typed operations (issues, pull requests, releases, labels, runs, workflows, repo view/list/create/fork, search, auth status) with explicit flags, value types and positional kinds; anything else is refused, including aliases, extensions, unknown flags, bundles, `--` and flags before the subcommand. The gate executes the argv it rebuilds (`--flag=value`, explicit `--repo`), not the one it received. `gh api` passes only for REST shapes and GraphQL documents named in the policy. The flag tables come from gh 2.87.2's help and `gate/check_gh_flags.py` reports no difference against it; the daemon refuses every operation under any other gh release.

`gate/policy.py` evaluates `always_deny`, then ordered `rules` over (worker, repo, op, params), then per-worker repository lists (a worker with an entry reads nothing else), then the global table, with floors for sensitive and unscoped writes and the strictest outcome across repositories. The old `policy.json` format still loads; `docs/policy.md` documents it with the full operation table.

`gate/store.py` keeps every request in SQLite with states queued, approved, executing, done, failed, unknown, plus denied, expired and cancelled, moved by conditional updates. Requests carry a content digest and a request digest (one-use id, expiry, preconditions, policy version, caller); approval and execution recompute both. File inputs and stdin are content-addressed, stored with the request and written into the scratch directory at execution. A repeated client request id attaches to the existing request. Writes that time out or hit network errors become `unknown`, as does anything executing when the daemon restarts; `hive gate reconcile|retry` settle them. PR-targeted writes bind the head SHA read from GitHub (and `pr merge` passes `--match-head-commit`); approval and execution expire the request if it moved. Telegram and the UI show gate facts, the rebuilt command and the agent's text as separate, escaped blocks.

`hive worker suspend|resume` suspends the caller on the gate (calls fail, pending requests cancelled, tailnet addresses dropped by the gate firewall via `ghgatectl nft-sync` and the `ghgate-suspend.path` unit) and switches the worker's egress filter to replies-to-ssh only. `hive-egress` on workers loads a default-deny nftables output table from the manager's `~/.hive/egress-allow.txt`, refreshed every ten minutes.

## Decisions

- The quick-ssh key cannot be the caller identity: its private half lives on the manager. Each worker generates its own caller key instead.
- The notify endpoint is the existing relay with a `type: notify` request rather than a new HTTP port: it is already authenticated by the worker key and firewalled to the tailnet.
- Unenrolled keys (for example the pre-hive client machine) appear as `key:<fingerprint>` and are held like a new worker; records from the node-identified daemon are kept only so those nodes stay off the UI.
- `install-worker.sh` no longer receives the gate address; `hive worker enroll` writes the ssh config, so pointing workers at a moved gate is one command.
- The worker-side copy of the hive repo moved from `~/agent-setup` to `~/hive`.
- `gate/SETUP.md` became `docs/gate.md`; `gate/README.md` stays the daemon's technical reference without host-specific addresses. `gate/bob-etc/` is now `gate/etc/`. The shipped `policy.json` no longer lists real repositories and defaults to approval for reads and writes.
- Tests: `python3 -m pytest gate tests` (the CLI tests run the Bash scripts against a fake ssh). Shared helpers live in `gate/gatekit.py` and `tests/clikit.py`.
- Typed operations drop commands the old classifier relayed: secrets, variables, gists, projects, caches, rulesets, `issue transfer`, `label clone`, and `gh api` beyond the named shapes (six common GET shapes ship by default). Agents that need them get a clear refusal; adding an operation means a table entry in `ops.py` and a test.
- PR and issue writes must name their target by number or URL, so the gate can bind the PR head; `pr create` needs `--title` and `--body`/`--body-file` because nothing is filled from local commits on the gate.
- The pinned gh release is 2.87 because that is the gh the tables were checked against here. bob runs gh 2.103.3, so the deployed gate would refuse every operation until `check_gh_flags.py` is run against 2.103 and `ops.GH_VERSION` moves (or bob's gh is pinned to 2.87).
- Precondition checks are check-then-act except for `pr merge`, where GitHub enforces `--match-head-commit`; for other PR writes a push between the re-check and the call can still slip through, which matters little for comments and edits.
- A restart turns `approved` requests back into `queued` (the approval is asked again) and `executing` ones into `unknown`; queued requests survive restarts and their Telegram buttons keep working because the nonce is stored.
- Suspension on the worker side is best effort by design (agents have root there); the gate side is what holds. The suspended-address drop set is written by the daemon and applied by root, so a compromised daemon could drop arbitrary tailnet addresses; it already holds the token, and recovery is the provider console.
- Worker egress allows the whole tailnet, so any tailnet node is reachable from a worker; Tailscale ACLs are where worker-to-worker traffic is restricted. DNS through the system resolver stays open, which leaves DNS exfiltration possible.
- nftables rulesets were checked for syntax with `nft -c` (the kernel-side checks need root, which this machine does not give); they have not been loaded on a real worker or gate.
- Codex's points 1, 9 and 12 (unprivileged agent user, per-session provider accounts, cgroup limits) conflict with the fixed decisions and were not applied.
