"""Shared helpers for the gate tests: an in-process Gateway with Telegram, tailscale and gh replaced."""
import base64
import importlib.machinery
import importlib.util
import io
import json
import os
import struct
import sys
import time
from unittest.mock import patch

import pytest

sys.dont_write_bytecode = True
GATE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "gate")
sys.path.insert(0, GATE)

from ghgate import daemon as D  # noqa: E402
from ghgate import policy as P  # noqa: E402

A4, A6, B4, OP = "100.64.0.2", "fd7a:115c:a1e0::2", "100.64.0.3", "100.64.0.99"
NODES = {A4: "node:a", A6: "node:a", B4: "node:b", OP: "node:operator"}
FP_A, FP_B = "SHA256:keyA", "SHA256:keyB"
POLICY = {**P.DEFAULT_POLICY, "repos": {"owner/repo": {"reads": "auto", "writes": "approve"},
                                        "owner/open": {"reads": "auto", "writes": "auto"}}}


class Wire:
    """A client connection: one framed request in, frames out."""

    def __init__(self, message=None):
        body = json.dumps(message).encode() if message is not None else b""
        self.input = io.BytesIO(struct.pack("!I", len(body)) + body)
        self.output = bytearray()

    def recv(self, n):
        return self.input.read(n)

    def sendall(self, data):
        self.output.extend(data)

    def frames(self):
        return list(D.unpack_frames(bytes(self.output)))

    def text(self, kind):
        return b"".join(d for k, d in self.frames() if k == kind).decode()

    def exit_code(self):
        ex = [d for k, d in self.frames() if k == D.F_EXIT]
        return ex[-1][0] if ex else None


REAL_RUN = []   # the real subprocess.run and Popen, for ssh-keygen in local_tools tests


class FakeProc:
    def __init__(self, out, err, code):
        self.pid = 1
        self.stdout, self.stderr = io.BytesIO(out), io.BytesIO(err)
        self.code = code

    def wait(self, timeout=None):
        return self.code


class FakeGh:
    """Stands in for gh and git: records argv, reads the inputs the gate wrote, answers with canned output."""

    def __init__(self):
        self.calls, self.git, self.inputs = [], [], {}
        self.out, self.err, self.code = b"ok\n", b"", 0

    def popen(self, argv, cwd=None, **kw):
        if list(argv)[:1] == ["ssh-keygen"] and REAL_RUN:
            return REAL_RUN[1](argv, cwd=cwd, **kw)
        self.calls.append(list(argv))
        for a in argv:
            flag, _, val = a.partition("=")
            if cwd and val.startswith(cwd) and os.path.exists(val):
                with open(val, "rb") as f:
                    self.inputs[flag] = f.read()
        return FakeProc(self.out, self.err, self.code)

    def run(self, cmd, **kw):
        if cmd[:1] == ["ssh-keygen"] and REAL_RUN:
            return REAL_RUN[0](cmd, **kw)
        self.git.append(list(cmd))
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()


class FakeSigner:
    """Deterministic stand-in for the gate key: a signature is the namespace and the sha256 of the data."""

    def sign(self, data, namespace):
        import hashlib
        return f"fakesig:{namespace}:{hashlib.sha256(data).hexdigest()}"

    def public(self):
        return "ssh-ed25519 FAKEGATEKEY"

    def worker_key(self, name, create=True):
        return f"/nonexistent/{name}_ed25519"


def load_script(name, path):
    """Import a script without a .py name (or outside sys.path) as a module."""
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def make_pubkey(seed: bytes) -> str:
    blob = struct.pack("!I", 11) + b"ssh-ed25519" + struct.pack("!I", 32) + seed.ljust(32, b"\0")[:32]
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


@pytest.fixture(autouse=True)
def no_processes(monkeypatch, request):
    """The daemon under test never starts gh, git or tailscale; a test that needs one patches it in.
    Tests marked local_gh run the installed gh's local help (never a request) and are exempt."""
    if request.node.get_closest_marker("local_gh") or request.node.get_closest_marker("local_tools"):
        REAL_RUN[:] = [D.subprocess.run, D.subprocess.Popen]
        return
    REAL_RUN[:] = []

    def refuse(*a, **k):
        raise AssertionError(f"test tried to run a process: {a[0] if a else k}")
    monkeypatch.setattr(D.subprocess, "run", refuse)
    monkeypatch.setattr(D.subprocess, "Popen", refuse)


def build(monkeypatch, policy=None, fake_gh=True, **cfg):
    with patch.object(D, "load_config", return_value={"approval_timeout_s": 60, "telegram": {}, **cfg}), \
            patch.object(D, "DB_PATH", ":memory:"), patch.object(D, "KEY_DIR", "/nonexistent/hive-test-keys"):
        g = D.Gateway()
    g.sent = []
    g.notify = lambda event, text, **k: g.sent.append((event, text, k)) or len(g.sent)
    g.tg_client_update = lambda *a, **k: None
    pol = P.validate_policy(policy or POLICY)
    g.policy = lambda: pol
    g.node_info = lambda ip: {"id": NODES.get(ip, "ip:" + ip), "name": "", "user": ""}
    g.github = lambda path: (_ for _ in ()).throw(LookupError("no GitHub in tests"))
    g.signer = FakeSigner()
    g.fake = FakeGh()
    if fake_gh:
        monkeypatch.setattr(D.subprocess, "Popen", g.fake.popen)
        monkeypatch.setattr(D.subprocess, "run", g.fake.run)
    for n, fp in (("a", FP_A), ("b", FP_B)):
        g.clients["worker:" + n] = {"status": "allowed", "kind": "worker", "key_fp": fp, "pubkey": "", "first_seen": 0,
                                    "last_seen": None, "ips": [], "nodes": ["node:" + n], "name": n,
                                    "user": "", "host": "", "decided_by": "t", "decided_at": 0}
    return g


@pytest.fixture
def gw(monkeypatch, no_processes):
    return build(monkeypatch)


def call(g, msg, source=A4, key_fp=FP_A):
    w = Wire({"v": 1, "source": source, "key_fp": key_fp, **msg})
    g.handle_client(w)
    return w


def gh(g, argv, source=A4, key_fp=FP_A, hints=None, wait=0, **extra):
    """One gh call from worker a (or b); returns (wire, stored row)."""
    msg = {"argv": argv, "hints": {"repo": "owner/repo", "branch": "main"} if hints is None else hints, "wait": wait, **extra}
    w = call(g, msg, source, key_fp)
    rows = g.store.rows(1)
    return w, (g.store.get(rows[0]["id"]) if rows else None)


def settle(g, rid, *states, timeout=5):
    """Wait until request rid reaches one of `states` (execution runs on its own thread)."""
    end = time.time() + timeout
    while time.time() < end:
        r = g.store.get(rid, blobs=False)
        if r and r["status"] in states:
            return r
        time.sleep(0.01)
    raise AssertionError(f"#{rid} is {g.store.get(rid, blobs=False)['status']}, not {states}")
