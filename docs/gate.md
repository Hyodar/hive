# The gate

The gate is one VM on the tailnet that holds the only GitHub token in a hive. Workers have a `gh` shim that sends each invocation over ssh to the gate's relay account; the daemon there parses it, applies the policy, asks you when a call needs approval, runs it with the token and streams the output back. The gate also owns the one Telegram bot: approvals, new-caller prompts and the agents' `alertme`/`promptme` messages all go through it, so no worker ever holds bot credentials.

## Installing

Start from Debian 13 or a recent Ubuntu with `python3`, `gh`, `git`, `nftables`, `openssh-server` (9.9 or newer, for the ML-KEM key exchange) and Tailscale. Join the tailnet without Tailscale SSH, since it would take over port 22 and bypass the relay's forced command, and disable key expiry for the node in the admin console. Then copy this repository to the VM and run, as root:

```sh
sudo ./hive gate init
```

`hive gate init` runs `gate/install.sh` and loads `gate/etc/nftables.conf`. The installer creates the `ghgate` system user that runs the daemon and the `ghclient` account whose only login shell is the relay, installs the daemon, UI and `ghgatectl`, the systemd unit with its sandbox, the sshd drop-in and the kernel and journald settings. It is idempotent and never overwrites `/etc/ghgate/config.json`, the policy or the stored token. The firewall admits only tailnet traffic to ports 22 and 8484 and lets the daemon reach nothing but HTTPS and DNS; pass `--no-firewall` to load it yourself after review.

Two steps stay manual because they involve secrets. Log the daemon's gh into GitHub with a fine-grained token limited to the repositories in the policy, typed on stdin so it never lands in a file you wrote: `sudo -u ghgate env HOME=/var/lib/ghgate GH_CONFIG_DIR=/var/lib/ghgate/gh gh auth login --with-token`, then `systemctl restart ghgate`. Create a bot with BotFather that nothing else uses, put its token and your chat id in `/etc/ghgate/config.json` and run `ghgatectl reload`.

Finally, on the manager, point hive at the gate. `hive gate use` reads the gate's ssh host key over your root session and stores it, so workers later pin it instead of trusting first use:

```sh
hive gate use <gate tailnet address>
```

## Workers as callers

Each worker has its own caller key, generated on the worker by `hive worker setup` and never copied off it. Setup writes an ssh config entry `hive-gate` on the worker that uses that key and the pinned host key, then runs `ghgatectl enroll <worker> <public key>` on the gate. Enrolling adds a `restrict` line for the key to `/etc/ssh/ghgate_authorized_keys` and registers the caller `worker:<name>` as held: its first call waits while the gate asks you on Telegram, in the UI and through `hive gate callers`. Allow it once with the button or `hive gate allow <name>`; deny it and every later call fails with exit 77.

The relay learns which key authenticated from sshd's `ExposeAuthInfo`, so a worker cannot claim another worker's identity, and a key that was not enrolled (an older client machine, say) shows up as `key:<fingerprint>` and is held the same way. The tailnet nodes a caller connects from are recorded too: those nodes can never log in to the web UI or approve requests, whatever happens to their keys. `hive worker rm` revokes the caller, which removes its key line and cancels everything it has waiting, and `hive worker enroll <name>` repeats enrollment for a worker set up before the gate existed or after the gate moved.

## Notifications

`alertme` and `promptme` on a worker are calls to the same relay with a notification instead of a gh command. The gate accepts them only from allowed callers, at most twenty per caller in ten minutes and two open questions at a time, and renders them as untrusted text: the message starts with the worker's name as the gate knows it, the agent's title and description are escaped inside a quote block, and no message an agent sends ever carries buttons. A `promptme` question waits until you reply to that Telegram message (or its timeout passes, exit 2) and prints your reply on the worker.

## Requests

Every call becomes a request stored in the gate's SQLite database before anything runs. A read the policy allows runs at once; a write that needs approval waits as `queued` while the gate reads what it acts on from GitHub (the pull request's head commit and diff stat, or the branch a new pull request would come from) and asks you. The Telegram message and the UI show those gate-derived facts separately from the command and from whatever the agent wrote into it, because an agent's title or body can say anything. Approving binds to a digest over the whole request, including file contents and the head commit it was judged against; if the pull request moved in the meantime, the request expires instead of running against something you did not see.

A write that times out or loses its connection to GitHub ends as `unknown`: the gate cannot tell whether GitHub applied it, so it does not try again on its own. Check GitHub, then settle it with `hive gate reconcile <id> done|failed` or send it again with `hive gate retry <id>`, which creates a new request judged afresh. The shim gives every call a request id and repeats it when ssh drops, so a retry after a lost connection attaches to the request the gate already has instead of sending it twice.

## Pushes and receipts

Workers push through the gate too, without ever holding a token. `gh ghgate push` in a worker's clone sends the commits GitHub does not have yet as a git bundle; the gate unbundles them into a mirror, checks that they fast-forward the branch, and re-signs every new commit with a key that belongs to that worker and lives only on the gate, keeping tree, author and message and naming you as committer. The approval message then shows what the gate computed itself (how many commits, which files, the new head), and the push goes out bound to the branch tip you approved against. To have GitHub mark these commits Verified, add each worker's key to your account as a signing key (`hive gate signing-key <worker>` prints it) and set `signing.committer_name` and `signing.committer_email` in the gate's config to a verified address of that account.

Every write that runs leaves a receipt signed with the gate's own key: which worker asked, under which policy version, the digest of the request you approved, who approved it and when, and what happened, including the mapping from the worker's commits to the signed ones for a push. `hive gate receipt <id> --verify` prints one and checks its signature against the gate key that `hive gate use` pinned on the manager.

## Audit log

The gate also keeps an append-only log of everything it decides: each request as it arrives, every state change, caller decisions, policy changes and pauses. Each entry carries the hash of the one before and a signature by the gate key, so removing, reordering or editing an entry breaks the chain. `hive gate verify` fetches the log and checks the whole chain and every signature on the manager, offline, against the pinned key; a gate that rewrote its history together with its key would fail that check as well.

## Containment

`hive worker suspend <name>` is the button for a worker you no longer trust. The gate marks the caller suspended so every call fails, cancels its waiting requests and drops its tailnet addresses in the gate's firewall, which also cuts open sessions; the same happens from the suspend button in the web UI. The manager then switches the worker's own egress filter to replies-to-ssh-only, which only helps against an agent that has not taken root, since one that has can undo it. `hive worker resume <name>` reverses both. For a worker that must not come back, `hive worker rm` revokes its key for good.

## Operating it

From the manager, `hive gate status`, `hive gate log`, `hive gate show <id>`, `hive gate approve <id> [digest]`, `hive gate reject <id> [why]`, `hive gate reconcile` and `hive gate retry` wrap `ghgatectl` over ssh as root; `hive gate policy` prints the policy and `hive gate policy edit` opens it in an editor on the gate. Anything else `ghgatectl` offers is reachable as `hive gate ctl <args>`. `hive gate receipt`, `hive gate verify` and `hive gate signing-key` are described above. The web UI at `http://<gate>:8484` shows pending requests, callers, the policy and the history; its first visit asks for the setup code the daemon sends to Telegram (also in `journalctl -u ghgate`) and a password.

## `/etc/ghgate/config.json`

Edit it as root, then `ghgatectl reload`.

| field | default | meaning |
|---|---|---|
| `ui_port` | `8484` | web UI port (change it in `gate/etc/nftables.conf` too) |
| `ui_bind` | `"tailscale"` | `"tailscale"` binds every address from `tailscale ip`; otherwise one address or a list |
| `ui_allowed_ips` | `[]` | optional allow-list of UI client addresses; non-tailnet addresses are always refused |
| `approval_timeout_s` | `1800` | how long approvals and held first calls wait |
| `allow_self_approval` | `false` | lets caller nodes use the UI and approve their own calls; leave it off |
| `retention_days` | `180` | requests older than this are deleted hourly |
| `max_db_mb` | `10240` | cap on live database data; the oldest stored outputs are evicted first |
| `signing.committer_name`, `signing.committer_email` | empty | committer of commits the gate re-signs for pushes; use a verified email of the GitHub account |
| `telegram.bot_token` | empty | bot dedicated to the gate |
| `telegram.chat_id` | empty | chat that receives the messages |
| `telegram.approver_ids` | `[]` | Telegram user ids whose button presses and replies count; empty means the user of a private `chat_id` |
| `telegram.actions` | `true` | `false` sends plain notices without buttons and stops polling |
| `telegram.mute` | `[]` | events not to send: `approval`, `blocked`, `client`, `done`, `expired`, `notify`, `pause`, `paused`, `setup` |

## Operator checklist

A few protections live outside the repository. Give the gate a bot nobody else holds, keep root access to the gate to your own key (ed25519 or rsa-sha2), and replace any broad OAuth token with a fine-grained one so GitHub enforces the repository list even if the gate is compromised. In the Tailscale ACLs, let workers reach only the gate's port 22 and your own devices ports 22 and 8484, and if the provider has a cloud firewall, allow only Tailscale's UDP port in front of nftables.
