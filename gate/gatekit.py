"""Shared helpers for the gate tests: an in-process Gateway with Telegram, tailscale and gh replaced."""
import base64
import io
import json
import os
import struct
import sys
from unittest.mock import patch

import pytest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ghgated as D  # noqa: E402
import policy as P  # noqa: E402

A4, B4, OP = "100.64.0.2", "100.64.0.3", "100.64.0.99"
NODES = {A4: "node:a", B4: "node:b", OP: "node:operator"}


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
        out, buf = [], bytes(self.output)
        while len(buf) >= 5:
            k, n = struct.unpack("!BI", buf[:5])
            out.append((k, buf[5:5 + n]))
            buf = buf[5 + n:]
        return out

    def text(self, kind):
        return b"".join(d for k, d in self.frames() if k == kind).decode()

    def exit_code(self):
        ex = [d for k, d in self.frames() if k == D.F_EXIT]
        return ex[-1][0] if ex else None


def make_pubkey(seed: bytes) -> str:
    blob = struct.pack("!I", 11) + b"ssh-ed25519" + struct.pack("!I", 32) + seed.ljust(32, b"\0")[:32]
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


@pytest.fixture(autouse=True)
def no_processes(monkeypatch):
    """The daemon under test never starts gh, git or tailscale; a test that needs one patches it in."""
    def refuse(*a, **k):
        raise AssertionError(f"test tried to run a process: {a[0] if a else k}")
    monkeypatch.setattr(D.subprocess, "run", refuse)
    monkeypatch.setattr(D.subprocess, "Popen", refuse)


@pytest.fixture
def gw():
    with patch.object(D, "load_config", return_value={"approval_timeout_s": 10, "telegram": {}}), \
            patch.object(D, "DB_PATH", ":memory:"):
        g = D.Gateway()
    g.sent = []
    g.notify = lambda event, text, **k: g.sent.append((event, text, k)) or len(g.sent)
    g.tg_update = lambda *a, **k: None
    g.tg_client_update = lambda *a, **k: None
    pol = P.validate_policy({**P.DEFAULT_POLICY, "repos": {"owner/repo": {"reads": "auto", "writes": "approve"}}})
    g.policy = lambda: pol
    g.node_info = lambda ip: {"id": NODES.get(ip, "ip:" + ip), "name": "", "user": ""}
    g.executed = []
    g.execute = lambda run: (g.executed.append(run.req), g._finish(run, 0, run.created, ""))
    return g


def call(g, msg, source=A4, key_fp="SHA256:a"):
    w = Wire({"v": 1, "source": source, "key_fp": key_fp, **msg})
    with patch.object(P, "check_files", return_value=None):
        g.handle_client(w)
    return w
