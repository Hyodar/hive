#!/bin/bash
# Installs/updates ghgate on this host. Idempotent. Run as root from the directory holding the files.
set -euo pipefail
cd "$(dirname "$0")"

getent group ghgate >/dev/null || groupadd --system ghgate
getent passwd ghgate >/dev/null || useradd --system --gid ghgate --home-dir /var/lib/ghgate --shell /usr/sbin/nologin --no-create-home ghgate
getent group ghclient >/dev/null || groupadd ghclient
install -d -m 555 -o root -g root /var/empty/ghclient
getent passwd ghclient >/dev/null || useradd --gid ghclient --home-dir /var/empty/ghclient --no-create-home --shell /usr/local/lib/ghgate/ghgate_shell ghclient
passwd -l ghclient >/dev/null
usermod -a -G ghclient ghgate

install -d -m 755 /usr/local/lib/ghgate
install -m 644 ops.py policy.py store.py signing.py gitpush.py ghgated.py ui.html calls.html ui.css ui.js /usr/local/lib/ghgate/
install -m 755 hive_verify.py check_gh_flags.py /usr/local/lib/ghgate/
# session recordings shipped by hive worker logs: root only, outside what the daemon can read
install -d -m 700 -o root -g root /var/lib/hive-logs
install -m 755 ghgate_client.py ghgate_shell /usr/local/lib/ghgate/
install -m 755 ghgatectl /usr/local/bin/ghgatectl
# the relay account: root-owned empty home, login shell that only runs the relay
usermod -d /var/empty/ghclient -s /usr/local/lib/ghgate/ghgate_shell ghclient
[ -d /home/ghclient ] && rm -rf /home/ghclient

install -d -m 750 -o root -g ghgate /etc/ghgate
[ -f /etc/ghgate/config.json ] || install -m 640 -o root -g ghgate config.json /etc/ghgate/config.json
touch /etc/ssh/ghgate_authorized_keys
chown root:root /etc/ssh/ghgate_authorized_keys
chmod 644 /etc/ssh/ghgate_authorized_keys

install -d -m 700 -o ghgate -g ghgate /var/lib/ghgate
install -d -m 700 -o ghgate -g ghgate /var/lib/ghgate/gh
[ -f /var/lib/ghgate/policy.json ] || install -m 600 -o ghgate -g ghgate policy.json /var/lib/ghgate/policy.json
[ -f /var/lib/ghgate/gh/config.yml ] || install -m 600 -o ghgate -g ghgate gh-config.yml /var/lib/ghgate/gh/config.yml
# files kept from an earlier install get their owners and modes repaired, whatever happened to them since
chown root:ghgate /etc/ghgate/config.json; chmod 640 /etc/ghgate/config.json
chown -R ghgate:ghgate /var/lib/ghgate; chmod 700 /var/lib/ghgate /var/lib/ghgate/gh
find /var/lib/ghgate -type f -exec chmod 600 {} +
for f in /etc/ghgate/config.json /var/lib/ghgate/policy.json /var/lib/ghgate/gh/hosts.yml /var/lib/ghgate/gh/config.yml; do
  [ -L "$f" ] && { echo "refusing: $f is a symlink" >&2; exit 1; }
done

install -m 644 ghgate.service /etc/systemd/system/ghgate.service
install -m 644 ghgate-suspend.path ghgate-suspend.service /etc/systemd/system/
install -m 644 sshd-ghgate.conf /etc/ssh/sshd_config.d/10-ghgate.conf
install -d -m 755 /etc/systemd/journald.conf.d
install -m 644 etc/journald-ghgate.conf /etc/systemd/journald.conf.d/ghgate.conf
install -m 644 etc/sysctl-ghgate.conf /etc/sysctl.d/90-ghgate.conf
install -m 644 etc/gai.conf /etc/gai.conf
sysctl -q --system >/dev/null
sshd -t
systemctl daemon-reload
systemctl enable --now ghgate >/dev/null
systemctl enable --now ghgate-suspend.path >/dev/null
systemctl restart ghgate
systemctl reload ssh
systemctl restart systemd-journald
echo "ghgate installed (firewall: review etc/nftables.conf, then: nft -f /etc/nftables.conf after copying it)"
