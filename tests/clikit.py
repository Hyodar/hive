"""CLI tests: hive's Bash scripts run against a fake ssh that logs its argv and answers a few known commands."""
import json
import os
import stat
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGatehostkeygatehostkeygatehostkeygateho"
CALLER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIcallerkeycallerkeycallerkeycallerkey"

FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps({"argv": argv, "stdin": stdin}) + "\n")
cmd = argv[-1] if argv else ""
if "ssh_host_ed25519_key.pub" in cmd:
    print(os.environ["FAKE_HOST_KEY"] + " root@gate")
elif cmd.startswith("sudo bash -s"):
    print(os.environ["FAKE_CALLER_KEY"] + " hive-worker:alpha")
elif cmd.startswith("ghgatectl"):
    print("ok: " + cmd)
sys.exit(int(os.environ.get("FAKE_SSH_EXIT", "0")))
'''


class Env:
    def __init__(self, tmp):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        ssh = self.bin / "ssh"
        ssh.write_text(FAKE_SSH.replace("/usr/bin/env python3", sys.executable))
        ssh.chmod(ssh.stat().st_mode | stat.S_IEXEC)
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
