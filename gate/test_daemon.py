#!/usr/bin/env python3
"""In-process checks of ghgated.py: request parsing, ownership, approvals, limits, Telegram buttons and the
UI, with the subprocess, Telegram and tailscale lookups replaced. Nothing listens on a port and gh never runs.
Run: python3 -I test_daemon.py
"""
import base64
import io
import json
import os
import struct
import sys
import threading
import time
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ghgated as D  # noqa: E402
import policy as P  # noqa: E402

fails = 0


def check(name, cond):
    global fails
    print(("ok  " if cond else "FAIL"), name)
    if not cond:
        fails += 1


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


A4, A6, B4, OP = "100.64.0.2", "fd7a:115c:a1e0::2", "100.64.0.3", "100.64.0.99"
NODES = {A4: "node:client-a", A6: "node:client-a", B4: "node:client-b", OP: "node:operator"}
FP_A, FP_B = "SHA256:keyA", "SHA256:keyB"
KEYS = {A4: FP_A, A6: FP_A, B4: FP_B}
CALLER = {A4: "worker:client-a", A6: "worker:client-a", B4: "worker:client-b"}
POLICY = P.validate_policy({**P.DEFAULT_POLICY, "repos": {"owner/repo": {"reads": "auto", "writes": "approve"}}})


def gateway(**cfg):
    with patch.object(D, "load_config", return_value={"approval_timeout_s": 10, "telegram": {}, **cfg}), \
            patch.object(D, "DB_PATH", ":memory:"):
        g = D.Gateway()
    g.notify = lambda *a, **k: None
    g.tg_update = lambda *a, **k: None
    g.policy = lambda: POLICY
    g.node_info = lambda ip: {"id": NODES.get(ip, "ip:" + ip), "name": "", "user": ""}
    for n, fp in (("client-a", FP_A), ("client-b", FP_B)):
        g.clients["worker:" + n] = {"status": "allowed", "kind": "worker", "key_fp": fp, "pubkey": "", "first_seen": 0,
                                    "last_seen": None, "ips": [], "nodes": ["node:" + n], "name": n,
                                    "user": "", "host": "", "decided_by": "t", "decided_at": 0}
    return g


def submit(g, argv, source=A4, stdin=None, wait=0, hints=None, **extra):
    """handle_client on one request; (output bytes, the Run registered by it or None)."""
    msg = {"v": 1, "argv": argv, "hints": {"repo": "owner/repo", "branch": "main"} if hints is None else hints,
           "source": source, "key_fp": KEYS.get(source, "SHA256:other"), "wait": wait, **extra}
    if stdin is not None:
        msg["stdin"] = base64.b64encode(stdin).decode()
    w = Wire(msg)
    before = set(g.runs)
    with patch.object(P, "check_files", return_value=None), \
            patch.object(g, "execute", lambda run: g._finish(run, 0, time.time(), "")):
        g.handle_client(w)
    new = [g.runs[r] for r in g.runs if r not in before]
    return bytes(w.output), (new[0] if new else None)


def meta(g, args, source):
    w = Wire()
    g.handle_meta(w, args, CALLER[source])
    return bytes(w.output)


def http(g, path, body, length=None, ip=OP):
    h = D.UIHandler.__new__(D.UIHandler)
    h.gw = g
    h.path = path
    h.client_address = (ip, 12345)
    data = json.dumps(body).encode()
    h.rfile = io.BytesIO(data)
    h.headers = {"X-Ghgate": "1", "Content-Type": "application/json",
                 "Content-Length": str(len(data) if length is None else length)}
    h.replies = []
    h._json = lambda code, body: h.replies.append((code, body))
    return h


# -- request parsing --
g = gateway()
for name, msg in (("argv not a list", {"argv": "issue list"}), ("argv element not a string", {"argv": ["issue", None]}),
                  ("NUL in argv", {"argv": ["issue", "li\x00st"]}), ("unknown version", {"v": 2, "argv": ["issue", "list"]}),
                  ("hints not an object", {"argv": ["issue", "list"], "hints": [1]}),
                  ("wait not a number", {"argv": ["issue", "list"], "wait": "soon"})):
    w = Wire({"source": A4, "key_fp": FP_A, **msg})
    g.handle_client(w)
    check(f"parsing: {name} is a bad request", b"bad request" in bytes(w.output))
out, run = submit(g, ["issue", "create", "--title", "\x1b[31mred"])
check("control characters are escaped in the shown command", "\\x1b[31mred" in run.req["argv_disp"][-1] and "\x1b" not in run.req["argv_disp"][-1])

# -- ownership: wait/show/list/status/cancel are per tailscale node --
g = gateway()
out, run = submit(g, ["issue", "create", "--title", "x"])
rid = run.id
check("a write on an approve repo waits for approval", run.status == "pending" and b"needs approval" in out)
check("show from another node is refused", b"not your request" in meta(g, ["show", str(rid)], B4))
check("show from the same node's other address works", b"$ gh issue create" in meta(g, ["show", str(rid)], A6))
check("wait from another node is refused", b"not your request" in meta(g, ["wait", str(rid)], B4))
check("list from another node hides it", f"#{rid}".encode() not in meta(g, ["list"], B4))
check("list from the owner shows it", f"#{rid}".encode() in meta(g, ["list"], A4))
check("status from another node hides the pending request", f"#{rid} pending".encode() not in meta(g, ["status"], B4))
check("cancel from another node is refused", b"not your request" in meta(g, ["cancel", str(rid)], B4))
check("cancel from the owner's other address works", b"cancelled" in meta(g, ["cancel", str(rid)], A6))
out, run = submit(g, ["issue", "list"])
for _ in range(50):   # the run finishes on its own thread
    if run.id not in g.runs:
        break
    time.sleep(0.05)
check("a finished request's output replays only for its owner",
      b"of yours" in meta(g, ["wait", str(run.id)], B4) and meta(g, ["wait", str(run.id)], A6).endswith(bytes([D.F_EXIT, 0, 0, 0, 1, 0])))

# -- approval re-checks what was true at submission --
g = gateway()
_, run = submit(g, ["issue", "create", "--title", "x"])
g.set_paused(True, "t")
check("approve while paused is refused", not g.approve(run.id, "t")[0])
g.set_paused(False, "t")
run.created -= 100
check("approve after the timeout is refused", "expired" in g.approve(run.id, "t")[1])
run.created = time.time()
g.clients["worker:client-a"]["status"] = "denied"
check("approve for a node denied since is refused", "no longer allowed" in g.approve(run.id, "t")[1])
g.clients["worker:client-a"]["status"] = "allowed"
g.policy = lambda: P.validate_policy({**P.DEFAULT_POLICY, "repos": {"owner/repo": {"reads": "auto", "writes": "deny"}}})
check("approve under a policy that now denies it is refused", "blocks" in g.approve(run.id, "t")[1])
g.policy = lambda: POLICY
with patch.object(g, "execute", lambda run: g._finish(run, 0, time.time(), "")):
    ok, _ = g.approve(run.id, "t")
    time.sleep(0.2)
check("approve otherwise runs the request once", ok and not g.approve(run.id, "t")[0])

# -- what the audit db keeps --
g = gateway()
out, _ = submit(g, ["config", "get", "x"], stdin=b"x" * 100)
r = g.rows(1)[0]
check("blocked requests keep no stdin, only its length", r["status"] == "blocked" and g.row(r["id"])["stdin"] is None and r["stdin_len"] == 100)
_, run = submit(g, ["api", "repos/owner/repo/issues", "--input", "-"], stdin=b"y" * (D.MAX_STORED_STDIN + 10))
check("stored stdin is capped, the run keeps all of it",
      len(g.row(run.id)["stdin"]) == D.MAX_STORED_STDIN and len(run.req["stdin"]) == D.MAX_STORED_STDIN + 10)
_, run = submit(g, ["api", "graphql", "--input", "-"], stdin=b'{"query":"mutation{ x(password:\\"h\\") }"}')
check("a GraphQL body with a secret-looking argument is not stored", run.req["stdin_sensitive"] and g.row(run.id)["stdin"] is None)

# -- a slow reader is dropped instead of growing without bound --
r = D.Run(1, {"source": A4})
_, q = r.attach()
for _ in range(D.SUB_QUEUE_FRAMES + 50):
    r.emit(D.F_OUT, b"x" * 1024)
check("reader queue is bounded and the laggard detached", q.dropped and q not in r.subs and q.qsize() == D.SUB_QUEUE_FRAMES)


class Conn:
    def __init__(self):
        self.out = bytearray()

    def sendall(self, b):
        self.out.extend(b)


c = Conn()
r.attach = lambda: ([], q)   # stream reads from the dropped queue: it drains the backlog, then learns it was dropped
g.stream(c, r)
check("a dropped reader is told so and gets an exit frame", b"fell too far behind" in c.out and c.out.endswith(struct.pack("!BI", D.F_EXIT, 1) + b"\x46"))

# -- execution --
g = gateway()
_, run = submit(g, ["issue", "create", "--title", "x"], hints={"repo": "other/one", "branch": "main"}, wait=0)
remotes = []


class FakeProc:
    pid = 1
    stdin = io.BytesIO()
    stdout = io.BytesIO()
    stderr = io.BytesIO()

    def wait(self, **kw):
        return -9


def fake_run(cmd, **kw):
    remotes.append(cmd)
    return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()


run.req["repo"] = "owner/repo"
with patch.object(D.subprocess, "run", fake_run), patch.object(D.subprocess, "Popen", lambda *a, **k: FakeProc()), \
        patch.object(P, "check_files", return_value=None):
    g.execute(run)
check("the git remote is the repository the policy judged, not the hint",
      any("https://github.com/owner/repo.git" in c for c in remotes if c[:1] == ["git"]))
check("a signal-terminated gh gives a byte-sized exit code", run.exit_code == 137)

# -- Telegram buttons --
g = gateway()
g.client_nonce["node:x"] = "abc123"
g.clients["node:x"] = {**g.clients["worker:client-a"], "status": "pending"}
first = g.tg_action("allowclient:abc123", "t")[0]
check("a client button works once", first and not g.tg_action("denyclient:abc123", "t")[0] and g.clients["node:x"]["status"] == "allowed")
buttons = []
g.notify = lambda *a, **k: buttons.append(k.get("buttons")) or 1
g.ask_client("ip:fd7a:115c:a1e0:ab12:4843:cd96:6263:aaaa", {"ips": []}, ["issue", "list"])
check("client button data fits Telegram's 64 bytes", all(len(d.encode()) <= 64 for row in buttons[-1] for _, d in row))
g = gateway(telegram={"bot_token": "x", "chat_id": "123"})
seen = []
g.tg_action = lambda data, by: seen.append(data) or (True, "ok")


class StopPoll(Exception):
    pass


def tg_api(method, **kw):
    if method == "getUpdates":
        if tg_api.calls:
            raise StopPoll
        tg_api.calls += 1
        return {"ok": True, "result": [
            {"update_id": 1, "callback_query": {"id": "a", "from": {"id": 123}, "data": "approve:1:n", "message": {"chat": {"id": -999}}}},
            {"update_id": 2, "callback_query": {"id": "b", "from": {"id": 123}, "data": "approve:2:n", "message": {"chat": {"id": 123}}}},
            {"update_id": 3, "callback_query": {"id": "c", "from": {"id": 777}, "data": "approve:3:n", "message": {"chat": {"id": 123}}}}]}
    return {"ok": True}


tg_api.calls = 0
g.tg_api = tg_api
try:
    g.tg_poll_loop()
except StopPoll:
    pass
check("only the approver's press in the configured chat counts", seen == ["approve:2:n"])
sent = []


def tg_api2(method, **kw):
    sent.append(kw)
    return {"ok": False, "error_code": 400} if len(sent) == 1 else {"ok": True, "result": {"message_id": 1}}


g = gateway(telegram={"bot_token": "x", "chat_id": "123"})
g.tg_api = tg_api2
g.notify = D.Gateway.notify.__get__(g)   # the real one, not the helper's stub
g.notify("approval", "<pre>gh issue create --title &lt;x&gt;</pre>")
check("the plain-text fallback keeps a literal <x> from the command", "--title <x>" in sent[1]["text"])

# -- held calls and limits are per node --
g = gateway()
g.clients["worker:client-b"]["status"] = "denied"
c = Conn()
check("a call from a denied node gets exit 77 and no exception",
      g.gate_client(c, "worker:client-b", ["issue", "list"]) is False and c.out.endswith(bytes([D.F_EXIT, 0, 0, 0, 1, D.EXIT_BLOCKED])))
g.clients["node:new"] = {**g.clients["worker:client-a"], "status": "pending"}
c = Conn()
res = []
t = threading.Thread(target=lambda: res.append(g.gate_client(c, "node:new", ["issue", "list"])))
t.start()
time.sleep(0.2)
g.decide_client("node:new", False, "t")
t.join(5)
check("a held call denied while waiting is told so without crashing", res == [False] and b"caller denied" in c.out)
with patch.object(D, "RATE_MAX", 2):
    g = gateway()
    submit(g, ["issue", "list"], source=A4)
    submit(g, ["issue", "list"], source=A6)
    out, _ = submit(g, ["issue", "list"], source=A4)
check("the rate limit counts both addresses of one caller together", b"rate limit" in out)
with patch.object(D, "MAX_PENDING_PER_SOURCE", 1):
    g = gateway()
    submit(g, ["issue", "create", "--title", "a"], source=A4)
    out, _ = submit(g, ["issue", "create", "--title", "b"], source=A6)
check("the pending cap counts both addresses of one caller together", b"already wait" in out)

# -- the approver sees the whole command --
g = gateway()
_, run = submit(g, ["api", "repos/owner/repo", "-X", "PATCH", "-f", "description=" + "x" * 3100, "-F", "private=false"])
parts = g.command_parts(run.req)
check("a long command is never cut: it goes out in parts and the message says so",
      "private=false" in "".join(parts) and "see the command messages" in g.describe(run.req))
_, run = submit(g, ["issue", "create", "--body-file", "-"], stdin=b"hello")
check("stdin is described with its digest", "sha256" in g.describe(run.req))

# -- the UI --
g = gateway()
h = http(g, "/api/login", {"password": "x"}, length=-1)
D.UIHandler.do_POST(h)
check("a negative Content-Length is refused before the body is read", h.replies == [(413, {"error": "too large"})] and h.rfile.tell() == 0)
g.password_hash = lambda: D.hash_password("correct horse")
handlers = [http(g, "/api/login", {"password": "wrong"}) for _ in range(16)]
with patch.object(D.time, "sleep", lambda *_: None):
    threads = [threading.Thread(target=D.UIHandler.do_POST, args=(h,)) for h in handlers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
codes = sorted(h.replies[0][0] for h in handlers)
check("concurrent wrong logins: eight are checked, the rest refused, all counted", codes == [401] * 8 + [429] * 8 and len(g.login_fail[OP]) == 8)
g = gateway()
g.sessions["old"] = {"ip": OP, "exp": time.time() + 3600}
g.set_password_hash("pbkdf2$a$b", "t")
check("a new password ends existing sessions", not g.sessions)
h = http(g, "/", {}, ip="100.64.0.50")
check("a tailnet address without node identity may not reach the UI", h.allowed()[0] is False)
h = http(g, "/", {}, ip=A4)
check("a gh client node may not reach the UI", "not an operator" in h.allowed()[1])
h = http(g, "/", {}, ip=OP)
check("an operator node may", h.allowed()[0])



def test_all_checks_pass():
    assert fails == 0


if __name__ == "__main__":
    print("FAILS:", fails)
    sys.exit(1 if fails else 0)
