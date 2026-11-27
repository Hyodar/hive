# ghgate setup

From scratch: one server VM on the tailnet ("bob") that holds the only GitHub token, and any number of client machines whose `gh` is a wrapper relaying to it. Placeholders: `<bob-tailnet-ip>` (bob's `100.x` address), `<telegram-chat-id>`, `<you>`.

## Part 1: server (VM on the tailnet)

### 1. Base system
Debian 13. The repo does not install packages; the daemon and installer need these on `PATH` (`/usr/local/bin:/usr/bin:/bin`):

- `python3` (standard library only)
- `gh` (GitHub CLI), `git`
- `tailscale` (the daemon runs `tailscale ip` to bind the UI and `tailscale whois` to identify callers)
- `nftables`, `openssh-server`

`sshd-ghgate.conf` uses the `mlkem768x25519-sha256` kex, which needs OpenSSH 9.9 or newer (Debian 13 ships it). If sshd is older, the `sshd -t` step in `install.sh` fails.

### 2. Join the tailnet
```sh
tailscale up
tailscale ip            # note the 100.x address: <bob-tailnet-ip>
```
Do not enable Tailscale SSH on this host: it takes over port 22 and bypasses the forced command. Disable key expiry for the node in the Tailscale admin console, or the VM drops off the tailnet when the key expires.

### 3. Install
Copy the repo to the VM and run the installer as root from the repo directory:
```sh
tar -C ghgate -cf - . | ssh root@<bob-tailnet-ip> 'mkdir -p /root/ghgate-src && tar -C /root/ghgate-src -xf - && cd /root/ghgate-src && bash install.sh'
```
`install.sh` is idempotent. It:

- creates system user/group `ghgate` (home `/var/lib/ghgate`, no login) and user `ghclient` (root-owned empty home `/var/empty/ghclient`, password locked, login shell `/usr/local/lib/ghgate/ghgate_shell`, which only execs the relay); adds `ghgate` to group `ghclient`
- installs `ghgated.py policy.py ui.html calls.html ui.css ui.js ghgate_client.py ghgate_shell` to `/usr/local/lib/ghgate/` and `ghgatectl` to `/usr/local/bin/`
- creates `/etc/ghgate/` (root:ghgate 0750) and copies `config.json` there only if missing (0640)
- creates `/etc/ssh/ghgate_authorized_keys` (0644) if missing
- creates `/var/lib/ghgate/` and `/var/lib/ghgate/gh/` (ghgate, 0700); copies `policy.json` and `gh-config.yml` (as `gh/config.yml`) only if missing
- installs `ghgate.service`, the sshd drop-in `/etc/ssh/sshd_config.d/10-ghgate.conf`, `bob-etc/journald-ghgate.conf` → `/etc/systemd/journald.conf.d/ghgate.conf`, `bob-etc/sysctl-ghgate.conf` → `/etc/sysctl.d/90-ghgate.conf`, `bob-etc/gai.conf` → `/etc/gai.conf`
- applies sysctl, checks `sshd -t`, enables and restarts `ghgate`, reloads ssh, restarts journald

It never overwrites `config.json`, `policy.json` or the gh config, and it does **not** touch the firewall.

### 4. sshd
The drop-in allows public-key logins only, ed25519 host key only, and `AllowUsers` root and ghclient from `100.64.0.0/10` and `fd7a:115c:a1e0::/48` only. For `ghclient` it sets `AuthorizedKeysFile /etc/ssh/ghgate_authorized_keys`, `ForceCommand /usr/local/lib/ghgate/ghgate_client.py`, no TTY, no forwarding.

Make sure root has a working key in `/root/.ssh/authorized_keys` (ed25519 or rsa-sha2; ecdsa and ssh-rsa/sha1 are refused) before you log out.

`/etc/ssh/ghgate_authorized_keys` holds one line per client machine:
```
restrict,command="/usr/local/lib/ghgate/ghgate_client.py" ssh-ed25519 AAAA... <client-name>
```
Changes take effect on the next connection; no reload needed.

### 5. Firewall
Review `bob-etc/nftables.conf`, then:
```sh
install -m 755 bob-etc/nftables.conf /etc/nftables.conf
nft -f /etc/nftables.conf
systemctl enable nftables     # Debian's unit loads /etc/nftables.conf at boot; install.sh does not enable it
```
Inbound: only `tailscale0` tcp/22 + tcp/8484, tailscale UDP 41641, ICMP, DHCP. Outbound: user `ghgate` may reach only tcp/443 and DNS, user `ghclient` has no network, everything else is open. If you change `ui_port`, edit the `8484` in this file too.

### 6. GitHub account
Use a fine-grained PAT limited to the repos in your policy (GitHub then enforces the repo list even if the VM is compromised). Never paste the token into a file; type it on stdin:
```sh
sudo -u ghgate env HOME=/var/lib/ghgate GH_CONFIG_DIR=/var/lib/ghgate/gh gh auth login --with-token
# paste the token, Enter, Ctrl-D
systemctl restart ghgate      # the daemon looks up the account (gh api user) at start
ghgatectl status              # "account:" shows the login
```
The token ends up in `/var/lib/ghgate/gh/hosts.yml` (ghgate, 0600). `GH_CONFIG_DIR` is the directory the daemon passes to `gh`.

### 7. `/etc/ghgate/config.json`
Edit as root, then `ghgatectl reload` (or `systemctl restart ghgate`). Fields and defaults (from `load_config()` and the daemon):

| field | default | meaning |
|---|---|---|
| `ui_port` | `8484` | web UI port |
| `ui_bind` | `"tailscale"` | `"tailscale"` binds every address from `tailscale ip` (waits until tailscale has one); otherwise one address or a list |
| `ui_allowed_ips` | `[]` | optional allow-list of UI client IPs; the UI always refuses non-tailnet, non-loopback addresses |
| `approval_timeout_s` | `1800` | how long approvals and held first calls from new nodes wait |
| `allow_self_approval` | `false` | `true` lets gh client nodes use the UI and approve their own calls; leave it off |
| `retention_days` | `180` | audit rows older than this are deleted hourly |
| `max_db_mb` | `10240` | cap on live db data; oldest stored outputs are evicted first |
| `telegram.bot_token` | empty | bot from BotFather, dedicated to ghgate (no other program should hold it) |
| `telegram.chat_id` | empty | chat that gets the messages (`<telegram-chat-id>`) |
| `telegram.approver_ids` | `[]` | Telegram user ids allowed to press buttons; if empty and `chat_id` is a private chat, that chat's user is the approver; otherwise buttons are disabled |
| `telegram.actions` | `true` | `false` sends plain notices without buttons and stops polling |
| `telegram.mute` | `[]` | events not to send: `approval`, `blocked`, `client`, `done`, `expired`, `pause`, `paused`, `setup` |

Without `bot_token` and `chat_id`, nothing is sent to Telegram. Send the bot one message from the chat before the first notice.

### 8. Policy
```sh
ghgatectl policy                                   # print
ghgatectl policy set-repo <owner/repo> auto approve   # reads, writes: auto|approve|deny
ghgatectl policy rm-repo <owner/repo>
ghgatectl policy edit                              # $EDITOR on the full json, validated before applying
```
Stored in `/var/lib/ghgate/policy.json`. `default` covers repos not listed, `unscoped` covers calls without a repo (`unscoped.writes` cannot be `auto`), `always_approve` / `always_deny` list ops such as `pr merge` or `repo delete`. See README "Policy model" for what is read, write, sensitive and hard-blocked.

### 9. First UI access
Open `http://<bob-tailnet-ip>:8484` from a tailnet device that is **not** a gh client (client nodes get 403). With no password set, the UI asks for the 8-character setup code the daemon sent to Telegram; it is also in the journal:
```sh
journalctl -u ghgate | grep 'setup code'
```
Choose a password there, or set it on the VM with `ghgatectl passwd`. `ghgatectl passwd --clear` drops it and issues a new code. Sessions last 12 h; logins and setup codes are limited to 8 attempts per 10 min per IP.

### 10. Operating it
`ghgatectl` talks to `/run/ghgate/admin.sock` and needs root or group `ghgate`:
```
status | pending | history [n] | search <text> [status] | show <id>
approve <id> | deny <id> [why] | cancel <id>
pause [reason] | resume
clients | allow-client <node> | deny-client <node> | forget-client <node>
policy [edit | set-repo ... | rm-repo ...]
passwd [--clear] | reload
```
Where things live:

- logs: `journalctl -u ghgate -f` (journal is persistent, 400 MB, 1 year)
- audit db: `/var/lib/ghgate/ghgate.db` (every request, decision, compressed stdin/output; secrets redacted)
- policy: `/var/lib/ghgate/policy.json`; gh token: `/var/lib/ghgate/gh/hosts.yml`; config: `/etc/ghgate/config.json`

### 11. Update / reinstall
Same as install: copy the files and rerun `install.sh` (it restarts `ghgate`):
```sh
tar -C ghgate -cf - . | ssh root@<bob-tailnet-ip> 'tar -C /root/ghgate-src -xf - && cd /root/ghgate-src && bash install.sh'
```
For a one-file change you can also `install` it into `/usr/local/lib/ghgate/` and `systemctl restart ghgate`. Reapply the firewall only if `bob-etc/nftables.conf` changed (step 5). After any change to `policy.py`, run the classifier tests:
```sh
python3 -I test_policy.py
```
(`test_policy.py` imports `policy` from `/home/franco/ghgate`; from another checkout path, adjust its `sys.path.insert` line.)

## Part 2: client machine

### 1. Key
```sh
ssh-keygen -t ed25519 -f ~/.ssh/ghgate_ed25519 -C "ghgate-$(hostname)"
cat ~/.ssh/ghgate_ed25519.pub
```
On the VM, append it with the forced command:
```sh
echo 'restrict,command="/usr/local/lib/ghgate/ghgate_client.py" ssh-ed25519 AAAA... ghgate-<client>' >> /etc/ssh/ghgate_authorized_keys
```
The client must be on the tailnet: sshd only admits `ghclient` from tailnet addresses.

### 2. ssh config
`~/.ssh/config` (the wrapper uses host alias `ghgate-bob` unless `GHGATE_HOST` is set):
```
Host ghgate-bob
    HostName <bob-tailnet-ip>
    User ghclient
    IdentityFile ~/.ssh/ghgate_ed25519
    IdentitiesOnly yes
    StrictHostKeyChecking yes
```
With `StrictHostKeyChecking yes` the host key must already be in `~/.ssh/known_hosts`. Compare fingerprints before adding it:
```sh
ssh root@<bob-tailnet-ip> ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub    # from an admin machine
ssh-keyscan -t ed25519 <bob-tailnet-ip> | tee /tmp/bob.key | ssh-keygen -lf -  # on the client
cat /tmp/bob.key >> ~/.ssh/known_hosts
```

### 3. Wrapper
```sh
install -D -m 755 gh-wrapper.sh ~/.local/bin/gh
export PATH="$HOME/.local/bin:$PATH"     # in your shell rc; must come before /usr/bin
command -v gh                             # ~/.local/bin/gh
```
The wrapper needs `bash`, `ssh`, `python3` and `git` locally. It sends argv plus hints (origin repo from `GH_REPO` or `git remote get-url origin`, current branch, hostname, tty/columns), and stdin only when the arguments ask for it (`-`, `@-`, `secret set`/`variable set` without a body, `workflow run --json`). No GitHub credential is needed on the client; remove any local one (`/usr/bin/gh auth logout`).

Environment:

- `GHGATE_WAIT`: seconds a call waits for approval before returning (default 100; the daemon caps it at 3600)
- `GHGATE_HOST`: ssh alias (default `ghgate-bob`)

### 4. First call
```sh
gh api user --jq .login
```
The first call from a new tailnet node is **held** (up to `approval_timeout_s`) while the operator gets one Telegram prompt (Allow / Deny), a UI *Callers* entry and `ghgatectl clients`. Allow runs the held call under the normal policy; Deny makes every later call from that node fail with exit 77. The node is identified by its tailscale node id.

### 5. Using it
Exit codes:

- `75`: pending approval (the request stays pending and runs when approved: `gh ghgate wait <id>`), or rejected for now because the gateway is paused or the client is rate-limited (nothing is queued; retry later).
- `77`: blocked (policy, hard block, or denied node)
- `255` from ssh: the VM is down, tailscale is off, or the key was rejected

Pending requests:
```sh
gh ghgate status          # gateway state, policy, your pending requests
gh ghgate list [n]
gh ghgate wait <id>       # attach to a pending request, or replay a finished one
gh ghgate show <id>
gh ghgate cancel <id>     # own requests only
```
Limits per client: 10 pending approvals, 240 requests per 10 minutes, 8 calls held while the node waits to be allowed.

Only canonical spellings pass (gh accepts more, the gateway refuses the rest):

- flags after the subcommand: `gh pr merge 5 -R o/r`, not `gh pr -R o/r merge 5`
- `-R` at most once
- short flags with a separate value: `-L 10`, not `-L10`; no combined short flags (`-wq`)
- `--help` only on its own
- no file arguments (the files would be on the VM); use `-` for stdin
- `--web`, `--editor`, `--fill`, `browse`, `clone`, `auth` (except `auth status`), `config`, `alias`, `extension` and others are hard-blocked; see README "Policy model"
