"""CLI tests: hive's Bash scripts run against a fake ssh that logs its argv and answers a few known commands."""
import json
import os
import stat
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGatehostkeygatehostkeygatehostkeygateho"
CALLER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIcallerkeycallerkeycallerkeycallerkey"

FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps({"argv": argv, "stdin": stdin}) + "\n")
cmd = argv[-1] if argv else ""
if os.environ.get("FAKE_SSH_LOCAL") and not cmd.startswith(("ghgatectl", "ghgate ")) and "ssh_host_ed25519_key.pub" not in cmd:
    # run the remote command here, in a stand-in home directory for the worker
    import subprocess
    remote = sys.argv[1:]
    while remote and remote[0].startswith("-"):
        remote = remote[2:] if remote[0] in ("-i", "-o", "-p") else remote[1:]
    command = " ".join(remote[1:])
    env = {**os.environ, "HOME": os.environ["FAKE_REMOTE_HOME"]}
    r = subprocess.run(["bash", "-c", command], input=stdin, text=True, env=env, capture_output=True)
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    sys.exit(r.returncode)
if cmd.startswith("ghgate "):
    import base64
    b64 = cmd.split(" ", 1)[1]
    msg = json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))
    if msg.get("argv", [None])[0] == "git-ls-remote":
        sys.stdout.write(os.environ.get("FAKE_LS_REMOTE", ""))
elif "ssh_host_ed25519_key.pub" in cmd:
    print(os.environ["FAKE_HOST_KEY"] + " root@gate")
elif cmd.startswith("sudo bash -s"):
    print(os.environ["FAKE_CALLER_KEY"] + " hive-worker:alpha")
elif cmd.startswith("ghgatectl gate-key"):
    print(os.environ.get("FAKE_GATE_KEY", "ssh-ed25519 AAAAgatesigningkey"))
elif cmd.startswith("ghgatectl"):
    print("ok: " + cmd)
sys.exit(int(os.environ.get("FAKE_SSH_EXIT", "0")))
'''


FAKE_SCP = r'''#!/usr/bin/env python3
import os, shutil, sys
args = [a for a in sys.argv[1:] if not a.startswith("-")]
home = os.environ["FAKE_REMOTE_HOME"]
src, dst = args[-2], args[-1]
def local(p):
    if ":" in p:
        path = p.split(":", 1)[1]
        return path if path.startswith("/") else os.path.join(home, path)
    return p
shutil.copyfile(local(src), local(dst))
'''


class Env:
    def __init__(self, tmp):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        ssh = self.bin / "ssh"
        ssh.write_text(FAKE_SSH.replace("/usr/bin/env python3", sys.executable))
        ssh.chmod(ssh.stat().st_mode | stat.S_IEXEC)
        scp = self.bin / "scp"
        scp.write_text(FAKE_SCP.replace("/usr/bin/env python3", sys.executable))
        scp.chmod(scp.stat().st_mode | stat.S_IEXEC)
        self.hive_dir = tmp / "hivedir"
        self.hive_dir.mkdir()
        (self.hive_dir / "workers.json").write_text(json.dumps({"workers": {}}))
        (self.hive_dir / ".source_repo").write_text(ROOT)
        self.log = tmp / "ssh.log"
        self.env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "HIVE_DIR": str(self.hive_dir),
                    "FAKE_SSH_LOG": str(self.log), "FAKE_HOST_KEY": HOST_KEY, "FAKE_CALLER_KEY": CALLER_KEY,
                    "HOME": str(tmp)}

    def run(self, *args, input=None, check=True, exe=None):
        cmd = [exe or os.path.join(ROOT, "hive"), *args]
        r = subprocess.run(cmd, env=self.env, input=input, capture_output=True, text=True, cwd=self.tmp, timeout=30)
        if check and r.returncode != 0:
            raise AssertionError(f"{cmd} exited {r.returncode}\nstdout:{r.stdout}\nstderr:{r.stderr}")
        return r

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def config(self):
        return json.loads((self.hive_dir / "config.json").read_text())

    def add_worker(self, name, host=None):
        w = json.loads((self.hive_dir / "workers.json").read_text())
        w["workers"][name] = {"name": name, "host": host or f"worker@{name}", "added": "now"}
        (self.hive_dir / "workers.json").write_text(json.dumps(w))


@pytest.fixture
def cli(tmp_path):
    return Env(tmp_path)
