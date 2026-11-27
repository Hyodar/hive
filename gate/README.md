# ghgate — gh CLI gateway on bob

Every `gh` call on this machine goes through `~/.local/bin/gh`, which ships the
argv (plus local git context: origin repo + branch) over ssh to `ghclient@bob`
(tailnet only, key `~/.ssh/ghgate_ed25519`, forced command). `ghgated` on bob
classifies the call, applies the policy, asks for approval when needed, runs
`gh` with the token stored on bob, and streams the output back. No GitHub
credential lives on this machine for gh.

Setting it up from scratch (server VM and client machine): see [SETUP.md](SETUP.md).

## Layout on bob
- `/usr/local/lib/ghgate/{ghgated.py,policy.py,ghgate_client.py,ghgate_shell,ui.html,ui.js}` — daemon, classifier, ssh forced command, ghclient login shell, UI
- `/usr/local/bin/ghgatectl` — operator CLI (root): status, approve/deny/cancel, pause/resume, history, show, policy, passwd, clients
- `/etc/ghgate/config.json` — UI port/bind, approval timeout, retention, telegram bot, UI password hash (root:ghgate 0640)
- `/etc/ssh/ghgate_authorized_keys` — keys allowed to relay gh (one per client machine, `restrict,command=...`)
- `/etc/ssh/sshd_config.d/10-ghgate.conf` — hardened sshd (key only, ed25519 host key, modern algorithms, root + ghclient from the tailnet only, ghclient forced command)
- `/var/lib/ghgate/policy.json` — repo modes + always_approve/always_deny (edit via UI or `ghgatectl policy edit`)
- `/var/lib/ghgate/gh/hosts.yml` — the GitHub token (user ghgate, 0600)
- `/var/lib/ghgate/ghgate.db` — audit log: every request, decision, stored output (512 KiB cap, pruned after `retention_days`, default 180)
- `/etc/nftables.conf` — inbound only from tailscale0 (22, 8484) + tailscale UDP; user ghgate may only reach tcp/443 + DNS, user ghclient has no network
- `/etc/sysctl.d/90-ghgate.conf`, `/etc/systemd/journald.conf.d/ghgate.conf`, `/etc/gai.conf` — kernel hardening, persistent journal (1 year), prefer IPv4

## Policy model
- reads (list/view/diff/checks/status/api GET) vs writes (everything else); per repo `reads`/`writes` ∈ auto | approve | deny; repo names compare case-insensitively
- `default` = repos not listed, `unscoped` = calls with no repo (user/org/search/gist/repo create); `unscoped.writes` can never be `auto`
- `always_approve` ops need approval even on auto repos; `always_deny` ops are blocked
- "sensitive" writes need approval even on auto repos, whatever the policy says: every GraphQL mutation (node ids are unscoped), REST writes to repo settings, collaborators, keys, hooks, secrets, refs, protection, rulesets, pages, merges, `/user/*`, `/orgs/*`, `/gists`
- hard blocks (not policy): `repo delete` and `DELETE /repos/o/r`, auth (except bare `auth status [--active]`), config, alias, extension, codespace, ssh-key, gpg-key, browse, clone/checkout/download/upload, --web/--editor/--fill, writes to `/user/keys|emails|gpg_keys`, `/authorizations`, `/applications`, `actions/runners`, numeric `repositories/<id>` paths, `Authorization`/`Cookie`/`Host` headers, any argument naming a file on bob (only `-` = stdin)
- only canonical spellings pass (gh/cobra accept more, the gateway refuses the rest): flags after the subcommand (`gh pr -R x merge` is blocked), `-R` once, short flags with a separate value (`-L 10`, never `-L10`/`-wq`), `--help` only alone, no `--` (gh takes it as a flag value and keeps parsing flags after it), typed `api` field values never `@file` (`@-` only), `release create` without assets
- CLI operations that change access, settings, secrets, history or CI, or cannot be undone (`pr merge`, `repo create/fork/edit/rename/archive`, `secret`/`variable set/delete`, deploy keys, `workflow run/enable/disable`, deletes, gists) need approval whatever `always_approve` says; the list is `SENSITIVE_OPS` in policy.py, `always_approve` only extends it
- every repository a call names counts and the strictest mode wins: `issue transfer` and `label clone` name two, `search` and `api search/*` name those in `repo:` qualifiers, a GraphQL document names every `repository(owner:, name:)`; a repository the gateway cannot resolve (variables with defaults, block strings, nested owners) means approval. `project` calls and organisation-level `secret`/`variable`/`ruleset` calls are unscoped
- the request runs in a scratch git directory whose `origin` is the repository the policy judged, so gh cannot resolve a different one from the client's hint
- exit codes: 75 pending/paused/rate-limited, 77 blocked

## Approvals
- Telegram message with Approve / Deny / Pause buttons (only the configured approver pressing in the configured chat counts; each button carries a per-request nonce, so a forged or stale button does nothing). A command longer than one message is sent whole, in numbered parts before the approval message, never cut; stdin shows its length and sha256. Approving re-checks that the gateway is not paused, the request has not expired, the node is still allowed and the policy still permits the call
- Web UI http://<gate-address>:8484. First access (no password yet) shows a setup form: enter the 8-character setup code the daemon sent to Telegram (also in `journalctl -u ghgate` on bob) and choose a password; the hash lives in the state db (`ghgatectl passwd` sets or `--clear`s it, clearing sends a fresh code). Wrong codes are rate limited like logins and reported to Telegram. Tailnet nodes that have used the gh relay are **never** operators: the UI answers 403 to them and self-approval is refused by node identity (`tailscale whois`), both IPv4 and IPv6. `ghgatectl clients` lists them.
- Caller allowlist: a tailnet node may relay gh only after Franco allowed it once. Its first call is **held** (up to `approval_timeout_s`, 30 min) while one Telegram prompt (✅ Allow / 🚫 Deny, nonce-protected), the UI *Callers* section and `ghgatectl allow-client|deny-client <node>` wait for the answer; on Allow the held call runs under the normal policy, on Deny every later call from that node fails (exit 77) with one Telegram notice per hour. Identity is the tailscale node id (`node:<StableID>`, v4 and v6 alike), with an `ip:` fallback flagged in the prompt when `tailscale whois` fails. `ghgatectl clients` lists nodes with status; `forget-client` makes a node ask again. Nodes recorded before this feature (hetzner) were migrated as allowed.
- `sudo ghgatectl approve <id>` on bob
- a call waits `GHGATE_WAIT` seconds (default 100) then exits 75; the request stays pending and runs when approved:
  `gh ghgate wait <id>` attaches / replays, `gh ghgate list`, `gh ghgate status`, `gh ghgate cancel <id>` (own requests only)
- limits per client: 10 pending approvals, 240 requests per 10 minutes, 8 calls held while the node waits to be allowed
- audit db `/var/lib/ghgate/ghgate.db`: stdin and output stored zlib-compressed (512 KB output cap per request); rows older than `retention_days` (180) are deleted hourly; `max_db_mb` (10240) caps live data: when exceeded the oldest stored outputs/stdins are evicted first (the audit row stays, marked *evicted*), whole rows only if that is not enough, then an incremental vacuum returns the space. `ghgatectl status` and the UI show the size.
- secrets are redacted before anything is stored, shown or sent: `secret set -b`, api fields named *secret/token/password/encrypted_value*, stdin of those calls

## Security model (audit 2026-11-06)
Threat: the client machine (hetzner, where the agent runs) is compromised or misbehaves. It must not be able to perform a write GitHub operation that Franco did not approve, read the token, or approve its own requests.
- Found and fixed: flags before the subcommand ran unclassified (`gh pr -R x merge 5` = merge without approval); `--help` swallowed as a flag value classified writes as help; `-h` is `--homepage` on `repo create`; `-R` given twice (gh uses the last); attached short values (`-Ftitle=x` turned a GET into a POST); GraphQL `operationName` selecting a mutation behind a decoy query; mutations by node id scoped to an auto repo; numeric `repositories/<id>` paths; case-variant repo names; `Authorization` header override; secrets stored and sent in clear; `auth status --json`.
- Second audit (2026-11-07, Codex runs plus hand review; regressions pinned in `test_policy.py` and `test_daemon.py`) found and fixed: a `"""` inside `#` comments hid a mutation from the GraphQL check and CR did not end a comment; `--field=key=@file` escaped the file check although gh reads the file for typed fields (with `api markdown` that was an automatic read echoing the file back); the scratch git remote came from the client's hint while the policy had judged a repository named by a bare URL in a flag value or by a `--repo=` token that gh takes as another flag's value; `--` stopped the gateway's parser while gh kept parsing flags after it; `release create` assets named files; `project`, organisation-level secrets, `issue transfer`, `label clone`, `repo:` search qualifiers and multi-repository GraphQL reads were judged on the wrong or only the first repository; sensitive CLI operations lived only in the editable `always_approve`; `wait`/`show`/`list`/`status` showed other clients' requests and outputs; approval did not re-check pause, expiry, the node or the policy; the Telegram command was cut at 3000 characters, so a trailing `-F private=false` vanished; a negative `Content-Length` bypassed the body cap; concurrent logins beat the attempt counter; reader queues were unbounded; blocked calls kept their stdin; denying a held call crashed on str+bytes; limits were per IP instead of per node; client-button nonces could be reused and did not fit Telegram's 64 bytes for IPv6 fallbacks; a press in another chat counted; `reload` did not reach the Telegram poller; uppercase API roots and case variants of sensitive sub-resources were not matched.
- Known and accepted: outputs are stored and shown unredacted (gh prints what GitHub returns); reads of a repository the policy denies cannot be fully prevented while the token can read it (`api user/repos`, node ids), which operator step 4 fixes at the source; calls from a denied node are logged but not written to the audit table.
- Still Franco's: see "Operator steps" below. Until those are done, the hetzner machine can still (a) ssh to bob as root with its old key, (b) use the local gh token, (c) send/edit Telegram messages as the shared notifyme bot.
- Daemon sandbox: systemd exposure 1.4 (CapabilityBoundingSet empty, seccomp @system-service minus @privileged/@resources, no exec from writable dirs, hidden /proc, MemoryDenyWriteExecute); egress limited by nftables to tcp/443 + DNS.
- sshd: publickey only, ed25519 host key, chacha20/aes-gcm, mlkem/curve25519 kex, MaxAuthTries 3, no forwarding, `AllowUsers` tailnet only. ghclient: root-owned empty home, login shell that only execs the relay, locked password, no network.

## Operator steps (Franco, in this order)
1. **Dedicated Telegram bot.** The current bot token is the same one `notifyme` uses on hetzner, so that machine can send and edit messages in the approval chat. BotFather → new bot → put its token in `/etc/ghgate/config.json` (`telegram.bot_token`), send the bot one message, `sudo ghgatectl reload`.
2. **Root key handover.** Add your laptop key to `/root/.ssh/authorized_keys` on bob (ed25519 or rsa-sha2; ecdsa and ssh-rsa/sha1 are refused), test, then delete the `hetzner` line. Do not enable Tailscale SSH on bob (it takes over port 22 and bypasses the forced command).
3. **Local token.** Add `~/.ssh/github_hyodar_ed25519.pub` to GitHub, switch remotes to ssh, then `/usr/bin/gh auth logout` on hetzner.
4. **Token scope.** Replace the OAuth token (scopes: gist, read:org, read:project, repo, workflow) with a fine-grained PAT limited to the repos in the policy; GitHub then enforces the repo list even if bob is compromised.
5. UI password: open http://<gate-address>:8484 from the laptop or phone and use the setup code from Telegram (or `sudo ghgatectl passwd` on bob). 12 h sessions, 8 attempts / 10 min per IP.
6. Tailscale admin: disable key expiry for bob (expires 2027-05-05, otherwise bob drops off the tailnet and only the Hetzner console remains); ACL: hetzner → bob:22 only, your devices → bob:22,8484.
7. Hetzner Cloud Firewall on bob: inbound only UDP 41641 + ICMP (second layer in front of nftables).

## Reinstall / update
`tar -C ~/ghgate -cf - . | ssh root@<gate-address> 'tar -C /root/ghgate-src -xf - && cd /root/ghgate-src && bash install.sh'`
(install.sh never overwrites config.json / policy.json / gh config; the firewall is applied separately with `nft -f bob-etc/nftables.conf` after review). Logs: `journalctl -u ghgate -f`.
Tests: `python3 -I ~/ghgate/test_policy.py && python3 -I ~/ghgate/test_daemon.py` after any change to policy.py or ghgated.py (the daemon suite runs the daemon in-process with gh, Telegram and tailscale replaced; nothing listens on a port).

## Network notes
- bob has a Hetzner primary IPv4 (<bob-public-ipv4>) and IPv6 (<bob-public-ipv6>); both firewalled, inbound only from tailscale0.
- `/etc/gai.conf` prefers IPv4 destinations: Telegram's IPv6 path from Hetzner drops ~10% of connections.
- DNS: tailscaled manages `/etc/resolv.conf` (MagicDNS 100.100.100.100 forwarding to the Hetzner resolvers learned from dhcpcd). If resolution breaks after network changes, `systemctl restart tailscaled`.
- Admin ssh is `root@<gate-address>` (tailnet). Recovery without tailscale: Hetzner console.
