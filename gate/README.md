# ghgate: the hive gate daemon

Every `gh` call on a hive worker goes through `/usr/local/bin/gh`, which ships the argv (plus local git context: origin repo and branch) over ssh to `ghclient@<gate>` with the worker's own caller key and a forced command. `ghgated` (the `ghgate` package) on the gate classifies the call, applies the policy, asks for approval when needed, runs `gh` with the token stored there and streams the output back. Installation and day-to-day operation are in [docs/gate.md](../docs/gate.md); this file is the technical reference.

## Layout in the repository
`ghgate/` is the Python package (`daemon.py`, `ops.py`, `policy.py`, `store.py`, `signing.py`, `gitpush.py`, `verify.py`), `bin/` holds the entry points (`ghgated`, `ghgatectl`, `ghgate_shell`, the `ghgate_client.py` relay, `hive_verify`, `check_gh_flags.py`), `ui/` the web UI and `etc/` the systemd units, sshd drop-in, nftables ruleset, system settings and the shipped `config.json`, `policy.json` and `gh-config.yml`. Each entry point puts its parent directory on `sys.path` and imports the package from there, so the same files run from a checkout and from the install; the tests live in `tests/gate/`.

## Layout on the gate
- `/usr/local/lib/ghgate/ghgate/*.py`: the package (daemon, operation parser, policy, request store, signing, push mirror, verifier)
- `/usr/local/lib/ghgate/bin/`: `ghgated` (run by `ghgate.service` as `python3 -I`), `ghgate_client.py` (ssh forced command), `ghgate_shell` (ghclient login shell), `ghgatectl`, `hive_verify`, `check_gh_flags.py`
- `/usr/local/lib/ghgate/ui/`: the web UI
- `ghgate-suspend.path`/`.service`: loads suspended workers' addresses into nftables when `suspended.json` changes
- `/usr/local/bin/ghgatectl`: symlink to the operator CLI (root), also driven by `hive gate` from the manager
- `/etc/ghgate/config.json`: UI port/bind, approval timeout, retention, Telegram bot (root:ghgate 0640)
- `/etc/ssh/ghgate_authorized_keys`: one `restrict,command=...` line per enrolled worker key (`hive-worker:<name>`), written by `ghgatectl enroll|revoke`
- `/etc/ssh/sshd_config.d/10-ghgate.conf`: hardened sshd (key only, ed25519 host key, modern algorithms, root and ghclient from the tailnet only, ghclient forced command with `ExposeAuthInfo`)
- `/var/lib/ghgate/policy.json`: the policy ([docs/policy.md](../docs/policy.md)); edit via `ghgatectl policy edit`
- `/var/lib/ghgate/gh/hosts.yml`: the GitHub token (user ghgate, 0600)
- `/var/lib/ghgate/keys/gate_ed25519`: the gate's signing key (receipts, audit log); `keys/workers/<name>_ed25519`: each worker's commit-signing key, made at enrollment, never leaves the gate
- `/var/lib/ghgate/git/<owner>/<repo>.git`: bare mirrors where pushes are unbundled and re-signed
- `/var/lib/hive-logs/<worker>/`: session recordings shipped by `hive worker logs` (root only)
- `/var/lib/ghgate/ghgate.db`: the request store (every request, its state, digests, inputs and stored output), callers and settings
- `/etc/nftables.conf` (from `etc/nftables.conf`): inbound only from tailscale0 (22, 8484) plus tailscale UDP; user ghgate may reach only tcp/443 and DNS, user ghclient has no network
- `/etc/sysctl.d/90-ghgate.conf`, `/etc/systemd/journald.conf.d/ghgate.conf`, `/etc/gai.conf`: kernel hardening, persistent journal (1 year), prefer IPv4

## Operations and policy
- the shim sends an argv array plus hints (origin repo, branch, host), a client request id, and the contents of files named by `--body-file`/`--notes-file` and stdin; `ops.py` maps the argv to a typed operation or refuses it (unknown flags, aliases, extensions, bundles, `--`, flags before the subcommand, anything outside the table), and the gate runs the argv it rebuilds, never the one it received
- `gh api` only for REST shapes and GraphQL documents the policy names; gh other than the pinned release (`ops.GH_VERSION`) refuses everything
- `policy.py` decides allow / approve / deny over (worker, repo, operation, params); per-worker repository lists make reads capabilities. Format, evaluation order and the full operation table: [docs/policy.md](../docs/policy.md)
- exit codes: 75 pending, paused, rate-limited or outcome unknown; 77 denied

## Requests
- every call is a row in `/var/lib/ghgate/ghgate.db` (`store.py`) whose status moves `queued → approved → executing → done | failed | unknown`, or ends `denied`, `expired`, `cancelled`; each move is one conditional UPDATE, so an approval is consumed once
- a request carries a content digest (caller, operation, params, rebuilt argv, input digests) and a request digest over that plus a one-use id, the expiry, the preconditions and the policy version; approving recomputes both and refuses a stored request that no longer matches, and the UI and `ghgatectl approve <id> <digest-prefix>` can name the digest they were shown
- a repeated client request id returns the existing request (and its output) instead of running the call again; the same id with a different call is refused
- PR-targeted writes bind the PR head SHA read from GitHub when the request is queued, and `pr create` binds the head branch tip; approval and execution re-read it and expire the request if it moved. `pr merge` also passes `--match-head-commit`, so GitHub enforces it atomically
- a write that times out or fails with a network error becomes `unknown`, and so does one that was executing when the daemon restarted; it is never retried automatically. `hive gate reconcile <id> done|failed` settles it after checking GitHub, `hive gate retry <id>` sends it again as a new request judged afresh
- stored output is capped at 512 KiB per request; rows older than `retention_days` are deleted hourly except open and unknown ones, and `max_db_mb` evicts the oldest stored outputs first

## Approvals
- Telegram message with Approve / Deny / Pause buttons; only the configured approver pressing in the configured chat counts, and each button carries the request's stored nonce, so a forged or stale button does nothing and buttons keep working across daemon restarts. The message lists gate-derived facts (worker, repository, operation, PR or branch with head SHA, diff stat, policy reason and version, digest, expiry) apart from the command and from the agent's own text (titles, bodies, file contents), which is escaped and marked as unchecked. A command longer than one message is sent whole in numbered parts first
- approving re-checks pause, expiry, the caller's status, the policy, the digests and the preconditions
- Web UI `http://<gate>:8484`. First access (no password yet) shows a setup form: enter the 8-character setup code the daemon sent to Telegram (also in `journalctl -u ghgate`) and choose a password; the hash lives in the state db (`ghgatectl passwd` sets or `--clear`s it). Wrong codes are rate limited like logins and reported to Telegram. Tailnet nodes a caller has connected from are **never** operators: the UI answers 403 to them and self-approval is refused by node identity
- Caller allowlist: a caller is the ssh key sshd accepted, reported by the relay from `ExposeAuthInfo`; keys enrolled by `ghgatectl enroll <worker>` are `worker:<name>`, any other key is `key:<SHA256 fingerprint>`. A caller may relay gh only after the operator allowed it once; its first call is **held** (up to `approval_timeout_s`) while one Telegram prompt, the UI *Callers* section and `ghgatectl allow-client|deny-client <caller>` wait for the answer. `ghgatectl revoke <worker>` removes the key line and cancels the caller's pending requests
- `ghgatectl suspend <worker>` (or `hive worker suspend`) fails the caller's calls, cancels its waiting requests and loads its tailnet addresses into the `hive_suspended4/6` drop sets of the gate firewall; the daemon writes them to `suspended.json` and `ghgate-suspend.path` runs `ghgatectl nft-sync` as root, so a suspension from the UI reaches nftables too. `resume` undoes it
- `gh ghgate wait <id>` attaches or replays, `gh ghgate list|status|show|cancel` work on the caller's own requests
- limits per caller: 10 pending approvals, 240 requests per 10 minutes, 8 calls held while it waits to be allowed, 20 notifications per 10 minutes and 2 open `promptme` questions

## Pushes, receipts and the audit log
- `gh ghgate push [--branch B] [--tag T]` on a worker asks the gate for the upstream refs (`git-ls-remote`, a read the policy judges), bundles only the commits GitHub lacks and sends a `git-push` request with the bundle. The gate fetches every upstream branch into its mirror, unbundles, refuses anything that is not a fast-forward, and rewrites each new commit with the same tree, author, date and message, the configured committer (`signing` in config.json) and an SSH signature by the worker's key; GitHub shows "Verified" once that key is added to the account as a signing key (`hive gate signing-key <worker>`) and the committer email is one of its verified addresses. The approval message shows the commit count, diff stat and new head computed by the gate, and the push goes out with `--force-with-lease` on the tip the approval saw
- every write that runs gets a receipt (worker, caller, operation, repository, policy version, request digest, approver, times, result; for pushes the old-to-new commit map) signed with the gate key, stored with the request and exported by `hive gate receipt <id>`
- every request, state change, caller decision, policy change and pause goes into an append-only audit table: each entry's hash covers the previous one and is signed with the gate key. `hive gate verify` exports it and checks the chain and every signature on the manager against the key `hive gate use` pinned (`gate/bin/hive_verify`, `ghgate.verify`)

## Security model
The audits below were of the free-form classifier that typed operations replaced; their regression cases live on in `tests/gate/test_ops.py` and `tests/gate/test_daemon.py`.

### Audits of the earlier classifier (2026-11-06, 2026-11-07)
Threat: a worker (where the agent runs with root) is compromised or misbehaves. It must not be able to perform a write GitHub operation the operator did not approve, read the token, or approve its own requests.
- Found and fixed: flags before the subcommand ran unclassified (`gh pr -R x merge 5` = merge without approval); `--help` swallowed as a flag value classified writes as help; `-h` is `--homepage` on `repo create`; `-R` given twice (gh uses the last); attached short values (`-Ftitle=x` turned a GET into a POST); GraphQL `operationName` selecting a mutation behind a decoy query; mutations by node id scoped to an auto repo; numeric `repositories/<id>` paths; case-variant repo names; `Authorization` header override; secrets stored and sent in clear; `auth status --json`.
- Second audit (2026-11-07, Codex runs plus hand review; regressions pinned in `test_policy.py` and `test_daemon.py`) found and fixed: a `"""` inside `#` comments hid a mutation from the GraphQL check and CR did not end a comment; `--field=key=@file` escaped the file check although gh reads the file for typed fields (with `api markdown` that was an automatic read echoing the file back); the scratch git remote came from the client's hint while the policy had judged a repository named by a bare URL in a flag value or by a `--repo=` token that gh takes as another flag's value; `--` stopped the gateway's parser while gh kept parsing flags after it; `release create` assets named files; `project`, organisation-level secrets, `issue transfer`, `label clone`, `repo:` search qualifiers and multi-repository GraphQL reads were judged on the wrong or only the first repository; sensitive CLI operations lived only in the editable `always_approve`; `wait`/`show`/`list`/`status` showed other clients' requests and outputs; approval did not re-check pause, expiry, the node or the policy; the Telegram command was cut at 3000 characters, so a trailing `-F private=false` vanished; a negative `Content-Length` bypassed the body cap; concurrent logins beat the attempt counter; reader queues were unbounded; blocked calls kept their stdin; denying a held call crashed on str+bytes; limits were per IP instead of per node; client-button nonces could be reused and did not fit Telegram's 64 bytes for IPv6 fallbacks; a press in another chat counted; `reload` did not reach the Telegram poller; uppercase API roots and case variants of sensitive sub-resources were not matched.
- Known and accepted: outputs are stored and shown unredacted (gh prints what GitHub returns); reads of a repository the policy denies cannot be fully prevented while the token can read it (`api user/repos`, node ids), which a fine-grained token fixes at the source; calls from a denied node are logged but not written to the audit table.
- Operator-side protections (dedicated bot, root key, token scope, Tailscale ACLs) are listed in docs/gate.md.
- Daemon sandbox: systemd exposure 1.4 (CapabilityBoundingSet empty, seccomp @system-service minus @privileged/@resources, no exec from writable dirs, hidden /proc, MemoryDenyWriteExecute); egress limited by nftables to tcp/443 + DNS.
- sshd: publickey only, ed25519 host key, chacha20/aes-gcm, mlkem/curve25519 kex, MaxAuthTries 3, no forwarding, `AllowUsers` tailnet only. ghclient: root-owned empty home, login shell that only execs the relay, locked password, no network.

## Reinstall / update
Rerun `sudo hive gate init` from an updated checkout on the gate: `install.sh` never overwrites config.json, policy.json or the gh config, and restarts the daemon. Logs: `journalctl -u ghgate -f`. Tests: `python3 -m pytest tests/gate` from the repository root (the daemon tests run the daemon in-process with gh, Telegram and tailscale replaced; nothing listens on a port and no process is started).

## Network notes
- The gate should have no public inbound at all: nftables admits only tailscale0, and a provider firewall in front of it should allow only Tailscale's UDP port.
- `/etc/gai.conf` prefers IPv4 destinations, because Telegram's IPv6 path from some providers drops connections.
- DNS: tailscaled manages `/etc/resolv.conf` (MagicDNS 100.100.100.100 forwarding to the provider's resolvers). If resolution breaks after network changes, `systemctl restart tailscaled`.
