#!/usr/bin/env python3
"""ghgated: GitHub CLI gateway.

Receives gh invocations from the ssh forced-command client over a unix socket,
classifies them (policy.py), runs them with the credentials stored on this host
after automatic or human approval, and streams the output back. Hosts the
approval web UI on the tailnet, an admin socket for ghgatectl, and Telegram
notifications with inline approve/deny buttons.

Trust model: the ssh client (ghclient) is the thing being gated. Nothing it sends
is trusted beyond "this is the command it wants to run". Operators act through
the UI (password + tailnet node identity), Telegram (approver user id + per-request
nonce) or ghgatectl (root / group ghgate on this host).
"""
import base64
import binascii
import collections
import hashlib
import hmac
import html
import ipaddress
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gitpush  # noqa: E402
import ops  # noqa: E402
import policy  # noqa: E402
import signing  # noqa: E402
from store import STATES, Store, canonical, zpack  # noqa: E402

CONFIG_PATH = os.environ.get("GHGATE_CONFIG", "/etc/ghgate/config.json")
STATE_DIR = os.environ.get("STATE_DIRECTORY", "/var/lib/ghgate")
RUN_DIR = os.environ.get("RUNTIME_DIRECTORY", "/run/ghgate")
LIB_DIR = os.path.dirname(os.path.abspath(__file__))
CLIENT_SOCK = os.path.join(RUN_DIR, "client.sock")
ADMIN_SOCK = os.path.join(RUN_DIR, "admin.sock")
DB_PATH = os.path.join(STATE_DIR, "ghgate.db")
POLICY_PATH = os.path.join(STATE_DIR, "policy.json")
GH_CONFIG_DIR = os.path.join(STATE_DIR, "gh")
KEY_DIR = os.path.join(STATE_DIR, "keys")
MIRROR_DIR = os.path.join(STATE_DIR, "git")

F_OUT, F_ERR, F_EXIT = 1, 2, 3
EXIT_PENDING, EXIT_BLOCKED, EXIT_PAUSED, EXIT_UNKNOWN = 75, 77, 75, 75
PAUSED_REASON = "the gateway is paused"
MAX_FILES = 8                    # files one call may send for --body-file and friends
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
# gh stderr that means the request may have reached GitHub without an answer coming back
UNKNOWN_RE = re.compile(r"timeout|timed out|deadline exceeded|connection reset|connection refused|unexpected EOF|"
                        r"TLS handshake|HTTP 50[234]|i/o timeout|no such host|network is unreachable|broken pipe", re.I)
MAX_STDIN = 8 * 1024 * 1024
MAX_BUNDLE = 16 * 1024 * 1024    # files and stdin, base64 in JSON, sent by the shim on the ssh channel
MAX_STORED_OUTPUT = 512 * 1024
EXEC_TIMEOUT = 45 * 60
MAX_PENDING_PER_SOURCE = 10      # approvals one client may have waiting at once
MAX_CLIENT_WAITERS = 8           # calls held at once while a node waits to be allowed
SETUP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # first-access setup code, no look-alike characters
RATE_WINDOW_S, RATE_MAX = 600, 240   # requests per client per window
MAX_ARGV_ITEMS, MAX_ARG_CHARS, MAX_ARGV_CHARS = 512, 32 * 1024, 256 * 1024
MAX_STORED_STDIN = 1024 * 1024   # stdin kept in the audit db per request (the run itself gets all of it)
SUB_QUEUE_FRAMES = 512           # frames a `wait` reader may lag behind before it is dropped
NODE_CACHE_S = 600               # ip -> tailscale node identity
NOTIFY_WINDOW_S, NOTIFY_MAX = 600, 20   # agent notifications per caller per window
MAX_OPEN_PROMPTS = 2             # promptme calls one caller may have waiting for an answer
PROMPT_TIMEOUT_S = (10, 3600)    # bounds of a promptme timeout
NOTIFY_LIMITS = {"title": 200, "description": 2000, "codeblock": 3000}
NOTIFY_STATUS = {"success": "✅", "info": "ℹ️", "warning": "⚠️", "error": "❌"}

WORKER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            c = json.load(f)
    except FileNotFoundError:
        c = {}
    c.setdefault("ui_port", 8484)
    c.setdefault("ui_bind", "tailscale")
    c.setdefault("approval_timeout_s", 1800)
    c.setdefault("allow_self_approval", False)
    c.setdefault("ui_allowed_ips", [])
    c.setdefault("retention_days", 180)
    c.setdefault("max_db_mb", 10240)
    c.setdefault("telegram", {})
    return c


def pubkey_fp(line):
    """SHA256 fingerprint (ssh-keygen format) of an ssh-ed25519 public key line, or None."""
    parts = str(line or "").split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (ValueError, binascii.Error):
        return None
    if not blob.startswith(b"\x00\x00\x00\x0bssh-ed25519"):
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def in_tailnet(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a in TAILNET_V4 or a in TAILNET_V6


# ---- output summaries for Telegram ------------------------------------------------

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
SUMMARY_KEYS = ("html_url", "number", "title", "name", "full_name", "login", "state", "status",
                "tag_name", "sha", "id", "message", "url")


def clip_head(text, chars=700, lines=12):
    rows = text.splitlines()
    out, used = [], 0
    for r in rows:
        if len(out) >= lines or used + len(r) > chars:
            break
        out.append(r)
        used += len(r) + 1
    rest = len(rows) - len(out)
    body = "\n".join(out)
    if rest > 0 or len(text) > len(body) + 1:
        body += f"\n… {rest} more line{'s' if rest != 1 else ''}" if rest > 0 else " …"
    return body


def clip_tail(text, chars=700):
    return text if len(text) <= chars else "… " + text[-chars:]


def json_summary(data):
    """A few lines of HTML that say what a gh JSON result is, instead of dumping it."""
    if isinstance(data, dict):
        lines = []
        for k in SUMMARY_KEYS:
            v = data.get(k)
            if v is None or isinstance(v, (dict, list)):
                continue
            lines.append(f"<b>{html.escape(k)}</b> {html.escape(str(v)[:200])}")
            if len(lines) >= 5:
                break
        if lines:
            return "\n".join(lines)
        keys = ", ".join(list(data.keys())[:8])
        return f"object with {len(data)} fields: {html.escape(keys)}{'…' if len(data) > 8 else ''}"
    if isinstance(data, list):
        if not data:
            return "<i>empty list</i>"
        head = f"{len(data)} item{'s' if len(data) != 1 else ''}"
        if all(isinstance(x, dict) for x in data[:5]):
            rows = []
            for x in data[:5]:
                label = x.get("number")
                label = f"#{label} " if label is not None else ""
                label += str(x.get("title") or x.get("name") or x.get("full_name") or x.get("login") or x.get("html_url") or "")[:120]
                if label.strip():
                    rows.append(html.escape(label))
            if rows:
                return head + "\n" + "\n".join(rows) + ("\n…" if len(data) > 5 else "")
        return head
    return html.escape(str(data)[:300])


def output_summary(frames, code):
    out = ANSI_RE.sub("", b"".join(d for k, d in frames if k == F_OUT).decode("utf-8", "replace")).strip()
    err = ANSI_RE.sub("", b"".join(d for k, d in frames if k == F_ERR).decode("utf-8", "replace")).strip()
    if code != 0:
        text = err or out
        return f"<pre>{html.escape(clip_tail(text))}</pre>" if text else "<i>no output</i>"
    if out[:1] in ("{", "["):
        try:
            return json_summary(json.loads(out))
        except ValueError:
            pass
    text = out or err   # gh reports some successes on stderr ("✓ Created issue")
    return f"<pre>{html.escape(clip_head(text))}</pre>" if text else "<i>no output</i>"


def printable(s):
    """s with control characters shown as escapes, so a command reads the same on Telegram, the UI and the log."""
    return "".join(c if c >= " " and c != "\x7f" else f"\\x{ord(c):02x}" for c in s)


# ---- password hashing ----------------------------------------------------------

def hash_password(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000)
    return "pbkdf2$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(pw, stored):
    try:
        _, salt, dk = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), 200_000)
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


# ---- framing helpers -------------------------------------------------------------

def send_frame(sock, kind, data):
    sock.sendall(struct.pack("!BI", kind, len(data)) + data)


def recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("eof")
        buf += chunk
    return buf


def recv_msg(sock):
    (n,) = struct.unpack("!I", recv_exact(sock, 4))
    if n > MAX_BUNDLE * 4 // 3 + 1024 * 1024:
        raise ValueError("message too large")
    return json.loads(recv_exact(sock, n).decode())


# ---- run registry ----------------------------------------------------------------

# ---- requests: digests, the agent's own words, inputs for execution ------------------------

def sha256_hex(s):
    return hashlib.sha256(s.encode() if isinstance(s, str) else s).hexdigest()


def request_digest(rec):
    """What an approval binds: the call (content digest), this request's one-use id, its expiry, the
    preconditions read from GitHub, the policy that judged it and the caller."""
    return sha256_hex(ops.canonical({k: rec.get(k) for k in
                                     ("content_digest", "uid", "expires_at", "preconditions", "policy_version", "caller")}))


AGENT_FIELDS = ("--title", "--subject", "--body", "--notes", "--comment", "--description", "--name")


def agent_text(op, files):
    """The free text an agent wrote into the call (titles, bodies, file contents), for the approver to read as such."""
    out = []
    for f in AGENT_FIELDS:
        v = op.params.get(f)
        if isinstance(v, str) and v:
            out.append({"label": f.lstrip("-"), "text": v[:4000]})
    for ref, meta in sorted(op.files.items()):
        data = files.get(meta["name"]) or b""
        out.append({"label": meta["flag"].lstrip("-"), "text": data[:4000].decode("utf-8", "replace"),
                    "sha256": ref[5:], "size": meta["size"]})
    for c, k, v in (op.params.get("fields") or []) if isinstance(op.params.get("fields"), list) else []:
        if k in ("body", "title"):
            out.append({"label": k, "text": str(v)[:4000]})
    return out


def materialize(argv, files, tmp):
    """argv with every --flag=file:<sha256> pointing at that content written into the scratch directory."""
    out = []
    for tok in argv:
        flag, eq, ref = tok.partition("=")
        if eq and flag.startswith("--") and ref.startswith("file:"):
            if ref not in files:
                raise ValueError(f"{flag}: the stored input {ref[:17]} is missing")
            data = files[ref][1]
            if sha256_hex(data) != ref[5:]:
                raise ValueError(f"{flag}: the stored input does not match its digest")
            path = os.path.join(tmp, "input-" + ref[5:21])
            with open(path, "wb") as f:
                f.write(data)
            tok = f"{flag}={path}"
        out.append(tok)
    return out


def unpack_frames(buf):
    off = 0
    while off + 5 <= len(buf):
        k, n = struct.unpack("!BI", buf[off:off + 5])
        yield k, buf[off + 5:off + 5 + n]
        off += 5 + n


class Run:
    """Live output of one request while it executes, for the caller that sent it and anyone attached with `wait`."""

    def __init__(self, rid):
        self.id = rid
        self.exit_code = None
        self.done = False
        self.frames = []
        self.stored = 0
        self.truncated = False
        self.subs = []
        self.lock = threading.Lock()

    def emit(self, kind, data):
        with self.lock:
            if self.stored < MAX_STORED_OUTPUT:
                keep = data[: MAX_STORED_OUTPUT - self.stored]
                self.frames.append((kind, keep))
                self.stored += len(keep)
                if len(keep) < len(data):
                    self.truncated = True
            else:
                self.truncated = True
            for q in list(self.subs):
                try:
                    q.put_nowait((kind, data))
                except queue.Full:
                    q.dropped = True   # the reader fell too far behind; it learns so once it drains its queue
                    self.subs.remove(q)

    def finish(self, code):
        with self.lock:
            self.exit_code = code
            self.done = True
            for q in self.subs:
                try:
                    q.put_nowait((F_EXIT, bytes([code & 0xFF])))
                except queue.Full:
                    q.dropped = True
            self.subs = []

    def attach(self):
        with self.lock:
            q = queue.Queue(maxsize=SUB_QUEUE_FRAMES)
            q.dropped = False
            replay = list(self.frames)
            if self.done:
                replay.append((F_EXIT, bytes([(self.exit_code or 0) & 0xFF])))
            else:
                self.subs.append(q)
            return replay, q

    def detach(self, q):
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)

    def packed_output(self):
        return b"".join(struct.pack("!BI", k, len(d)) + d for k, d in self.frames)


class Gateway:
    def __init__(self):
        self.cfg = load_config()
        self.store = Store(DB_PATH)
        self.runs = {}
        self.runs_lock = threading.Lock()
        self.changed = threading.Condition()   # notified on every request transition
        self.tg_msgs = {}                      # request id -> (Telegram message id, text)
        self.gh_problem = None                 # set when the installed gh is not the pinned release family
        self._policy_cache = (None, None)
        self.sessions = {}
        self.login_fail = {}
        self.setup_code = None
        self.account = None
        self.last_notify = {}
        self.ui_urls = []
        self.node_cache = {}
        self.node_lock = threading.Lock()
        self.admit_lock = threading.Lock()   # pending-cap check and registration of a request, together
        self.login_lock = threading.Lock()   # one UI login or setup attempt at a time
        self.req_times = collections.defaultdict(collections.deque)
        self.tg_nonce = secrets.token_urlsafe(8)
        self.client_lock = threading.Condition()
        self.clients = self._load_clients()
        self.client_nonce = {}
        self.client_msg = {}
        self.client_waiters = collections.Counter()
        self.notify_times = collections.defaultdict(collections.deque)
        self.prompts = {}                    # Telegram message id -> {"caller", "event", "reply"}
        self.prompt_lock = threading.Lock()
        self.signer = signing.Signer(KEY_DIR)
        try:
            # before anything is audited: every entry, the first included, must be signed
            log(f"gate key {self.signer.ensure()}")
        except (OSError, subprocess.SubprocessError) as e:
            log(f"no gate signing key: {e}; receipts and audit entries stay unsigned")
        self.recover()

    # -- settings / policy --
    def setting(self, key, default=None):
        return self.store.setting(key, default)

    def set_setting(self, key, value):
        self.store.set_setting(key, value)

    # -- UI password: stored in the state db (the sandbox cannot write /etc/ghgate); a value in config.json is legacy --
    def password_hash(self):
        return self.setting("ui_password_hash") or load_config().get("ui_password_hash")

    def set_password_hash(self, h, by):
        self.set_setting("ui_password_hash", h)
        self.setup_code = None
        self.sessions.clear()   # a new password ends every session the old one opened
        log(f"UI password set by {by}")

    def clear_password(self, by):
        self.set_setting("ui_password_hash", None)
        self.setup_code = None
        self.sessions.clear()
        log(f"UI password cleared by {by}")
        self.announce_setup()

    def announce_setup(self):
        """While no password exists, first access to the UI needs a one-time code; it goes to Telegram and the journal."""
        if self.password_hash():
            return None
        if not self.setup_code:
            self.setup_code = "".join(secrets.choice(SETUP_ALPHABET) for _ in range(8))
            ui = next((u for u in self.ui_urls if "[" not in u), self.ui_urls[0] if self.ui_urls else "the UI")
            log(f"UI has no password: set it at {ui} with setup code {self.setup_code}")
            self.notify("setup", f"🔑 <b>Web UI has no password yet</b>\nOpen {html.escape(ui)} from a tailnet device that is not a gh caller "
                                 f"and set one with setup code <code>{self.setup_code}</code>.\n"
                                 "The code stays valid until a password is set; <code>journalctl -u ghgate</code> on bob shows it too.")
        return self.setup_code

    @property
    def paused(self):
        return bool(self.setting("paused", False))

    def set_paused(self, flag, by, reason=""):
        self.audit("pause", None, paused=bool(flag), by=by, reason=reason)
        self.set_setting("paused", bool(flag))
        self.set_setting("paused_info", {"by": by, "at": time.time(), "reason": reason})
        log(f"{'paused' if flag else 'resumed'} by {by} {reason}")

    def policy(self):
        try:
            mtime = os.stat(POLICY_PATH).st_mtime
        except FileNotFoundError:
            pol = policy.validate_policy(policy.DEFAULT_POLICY)
            self.save_policy(pol)
            return pol
        if self._policy_cache[0] != mtime:
            with open(POLICY_PATH) as f:
                pol = policy.validate_policy(json.load(f))
            self._policy_cache = (mtime, pol)
        return self._policy_cache[1]

    def save_policy(self, pol, by="daemon"):
        pol = policy.validate_policy(pol)
        self.audit("policy", None, version=policy.policy_version(pol), by=by)
        tmp = POLICY_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(pol, f, indent=2, sort_keys=True)
        os.replace(tmp, POLICY_PATH)
        self._policy_cache = (None, None)
        return pol

    # -- tailnet node identity --
    def node_info(self, ip):
        """{'id','name','user'} of the tailscale node behind a tailnet ip (its v4 and v6 map to the same id).
        Non-tailnet addresses, or a failed whois, give an ip-based identity (the failure is not cached)."""
        with self.node_lock:
            hit = self.node_cache.get(ip)
            if hit and time.time() - hit[1] < NODE_CACHE_S:
                return dict(hit[0])
        info = {"id": "ip:" + ip, "name": "", "user": ""}
        cache = True
        if in_tailnet(ip):
            cache = False
            try:
                r = subprocess.run(["tailscale", "whois", "--json", ip], capture_output=True, text=True, timeout=5)
                if r.returncode == 0:
                    d = json.loads(r.stdout)
                    n = d["Node"]
                    info = {"id": "node:" + str(n.get("StableID") or n["ID"]),
                            "name": str(n.get("ComputedName") or n.get("Name") or (n.get("Hostinfo") or {}).get("Hostname") or "")[:80],
                            "user": str((d.get("UserProfile") or {}).get("LoginName") or "")[:80]}
                    cache = True
                else:
                    log(f"whois {ip} failed: {r.stderr.strip()[:200]}")
            except Exception as e:
                log(f"whois {ip} failed: {e!r}")
        if cache:
            with self.node_lock:
                self.node_cache[ip] = (dict(info), time.time())
        return info

    def node_of(self, ip):
        return self.node_info(ip)["id"]

    # -- callers: a key relays gh calls only after the operator allowed it once --
    # A caller is identified by the ssh key sshd accepted (the relay reports its fingerprint). Keys enrolled by
    # `ghgatectl enroll <worker>` are "worker:<name>"; any other key in the authorized_keys file is "key:<fp>".
    # The tailscale node ids a caller connected from are kept too: those nodes may never operate the UI.
    def _load_clients(self):
        clients = self.setting("clients")
        if clients is None:
            clients = {}
            for nid in self.setting("client_nodes") or []:  # daemons before the allowlist registered callers automatically
                clients[nid] = {"status": "allowed", "first_seen": time.time(), "last_seen": None, "ips": [], "name": "",
                                "user": "", "host": "", "decided_by": "migrated", "decided_at": time.time()}
        for cid, rec in clients.items():
            # records from node-identified daemons can no longer call (identity is the key) but keep their node off the UI
            rec.setdefault("kind", "node" if cid.startswith(("node:", "ip:")) else "key")
            rec.setdefault("nodes", [cid] if rec["kind"] == "node" else [])
            rec.setdefault("key_fp", "")
            rec.setdefault("pubkey", "")
        self.set_setting("clients", clients)
        return clients

    def save_clients(self):
        self.set_setting("clients", self.clients)

    def caller_of_key(self, key_fp):
        """The caller id an authenticated key maps to."""
        for cid, rec in self.clients.items():
            if rec.get("kind") == "worker" and rec.get("key_fp") == key_fp:
                return cid
        return "key:" + key_fp

    def resolve_caller(self, name):
        """A caller id from what an operator typed: an id, or a bare worker name."""
        name = str(name or "")
        if name in self.clients:
            return name
        if WORKER_NAME_RE.match(name) and "worker:" + name in self.clients:
            return "worker:" + name
        return name

    def client_record(self, ip, key_fp, host=""):
        """(caller id, record copy) for a call; a key seen for the first time starts as pending."""
        info = self.node_info(ip)
        with self.client_lock:
            cid = self.caller_of_key(key_fp)
            rec = self.clients.get(cid)
            changed = rec is None
            if changed:
                rec = {"status": "pending", "kind": "key", "key_fp": key_fp, "pubkey": "", "first_seen": time.time(),
                       "last_seen": None, "ips": [], "nodes": [], "name": "", "user": "", "host": "",
                       "decided_by": "", "decided_at": None}
                self.clients[cid] = rec
            if ip not in rec["ips"]:
                rec["ips"] = (rec["ips"] + [ip])[-4:]
                changed = True
            if info["id"] not in rec["nodes"]:
                rec["nodes"] = (rec["nodes"] + [info["id"]])[-4:]
                changed = True
            for k in ("user",):
                if info[k] and rec.get(k) != info[k]:
                    rec[k] = info[k]
                    changed = True
            if rec["kind"] != "worker" and info["name"] and rec.get("name") != info["name"]:
                rec["name"] = info["name"]
                changed = True
            if host and rec.get("host") != host:
                rec["host"] = host
                changed = True
            rec["last_seen"] = time.time()
            if changed:
                self.save_clients()
            return cid, info["id"], dict(rec)

    def enroll(self, name, pubkey, by):
        """Register a worker's caller key. It starts held: its first call waits until the operator allows it."""
        if not WORKER_NAME_RE.match(str(name)):
            return False, "worker names are lowercase letters, digits and dashes"
        fp = pubkey_fp(pubkey)
        if not fp:
            return False, "not an ssh-ed25519 public key"
        cid = "worker:" + name
        with self.client_lock:
            other = next((c for c, r in self.clients.items() if r.get("key_fp") == fp and c != cid), None)
            if other and self.clients[other].get("kind") == "worker":
                return False, f"that key is already enrolled as {other}"
            old = self.clients.get(cid)
            keep = old and old.get("key_fp") == fp
            rec = dict(old) if keep else {"status": "pending", "first_seen": time.time(), "last_seen": None, "ips": [],
                                          "nodes": [], "user": "", "host": "", "decided_by": "", "decided_at": None}
            rec.update({"kind": "worker", "name": name, "key_fp": fp, "pubkey": pubkey.strip()})
            self.clients[cid] = rec
            if other:
                self.clients.pop(other, None)   # the unenrolled key:<fp> record of the same key becomes this worker
            self.save_clients()
            self.client_lock.notify_all()
        log(f"caller {cid} enrolled by {by} ({fp}){' again, status kept' if keep else ''}")
        self.audit("caller", None, caller=cid, action="enroll", key=fp, by=by)
        try:
            self.signer.worker_key(name)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            log(f"no signing key for {cid}: {e}")
        return True, f"{cid} enrolled ({rec['status']})"

    def revoke(self, name, by):
        """Withdraw a caller: its later calls fail and its waiting approvals are cancelled."""
        cid = self.resolve_caller(name)
        with self.client_lock:
            rec = self.clients.get(cid)
            if not rec:
                return False, "unknown caller"
            rec["status"] = "revoked"
            rec["decided_by"] = by
            rec["decided_at"] = time.time()
            self.save_clients()
            self.client_nonce.pop(cid, None)
            self.client_lock.notify_all()
        voided = self.void_pending(cid, by, "caller revoked")
        log(f"caller {cid} revoked by {by}, {voided} pending requests cancelled")
        self.audit("caller", None, caller=cid, action="revoke", by=by)
        return True, f"{cid} revoked, {voided} pending requests cancelled"

    def suspend(self, name, by):
        """Containment: the caller's calls fail, its waiting requests are cancelled, its addresses are dropped
        by the gate's firewall (ghgatectl applies them as root). `unsuspend` undoes it."""
        cid = self.resolve_caller(name)
        with self.client_lock:
            rec = self.clients.get(cid)
            if not rec:
                return False, "unknown caller"
            if rec["status"] == "suspended":
                return True, f"{cid} already suspended"
            rec["before_suspend"] = rec["status"]
            rec["status"] = "suspended"
            rec["decided_by"] = by
            rec["decided_at"] = time.time()
            self.save_clients()
            self.client_nonce.pop(cid, None)
            self.client_lock.notify_all()
        voided = self.void_pending(cid, by, "caller suspended")
        self.write_suspended()
        log(f"caller {cid} suspended by {by}, {voided} requests cancelled")
        self.audit("caller", None, caller=cid, action="suspend", by=by)
        self.notify("client", f"⛔ <b>Suspended</b> {self.client_label(cid)} by {html.escape(by)}; {voided} requests cancelled")
        return True, f"{cid} suspended, {voided} pending requests cancelled"

    def unsuspend(self, name, by):
        cid = self.resolve_caller(name)
        with self.client_lock:
            rec = self.clients.get(cid)
            if not rec or rec["status"] != "suspended":
                return False, "not a suspended caller"
            rec["status"] = rec.pop("before_suspend", "allowed") or "allowed"
            if rec["status"] == "suspended":
                rec["status"] = "allowed"
            rec["decided_by"] = by
            rec["decided_at"] = time.time()
            self.save_clients()
            self.client_lock.notify_all()
        self.write_suspended()
        log(f"caller {cid} resumed by {by} ({rec['status']})")
        self.audit("caller", None, caller=cid, action="resume", by=by)
        return True, f"{cid} resumed ({rec['status']})"

    def suspended_addresses(self):
        with self.client_lock:
            return {cid: [ip for ip in rec.get("ips") or [] if in_tailnet(ip)] for cid, rec in self.clients.items()
                    if rec.get("status") == "suspended"}

    def write_suspended(self):
        """The suspended callers' tailnet addresses, for the root path unit that loads them into nftables."""
        path = os.path.join(STATE_DIR, "suspended.json")
        try:
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.suspended_addresses(), f, sort_keys=True)
            os.replace(tmp, path)
        except OSError as e:
            log(f"could not write {path}: {e}")

    def void_pending(self, cid, by, reason):
        mine = [r["id"] for r in self.store.rows(1000, ("queued", "approved"), cid)]
        return sum(1 for rid in mine if self.cancel(rid, by, reason=reason)[0])

    def client_status(self, cid):
        rec = self.clients.get(cid)
        return rec["status"] if rec else "forgotten"

    def clients_view(self):
        with self.client_lock:
            items = sorted(self.clients.items(), key=lambda kv: (kv[1]["status"] != "pending", kv[1].get("first_seen") or 0))
            return [{"node": cid, "id": cid, **{k: v for k, v in rec.items() if k != "pubkey"}} for cid, rec in items]

    def is_client_node(self, ip):
        nid = self.node_of(ip)
        return any(nid in (rec.get("nodes") or []) for rec in self.clients.values())

    def client_label(self, cid, rec=None):
        rec = rec or self.clients.get(cid) or {}
        if rec.get("kind") == "worker":
            return f"worker <b>{html.escape(rec.get('name') or cid)}</b>"
        name = rec.get("name") or rec.get("host") or ""
        return f"{html.escape(name)} ({html.escape(cid)})" if name else html.escape(cid)

    def decide_client(self, cid, allow, by):
        new = "allowed" if allow else "denied"
        cid = self.resolve_caller(cid)
        with self.client_lock:
            rec = self.clients.get(cid)
            if not rec:
                return False, "unknown caller"
            if rec["status"] == new:
                return True, f"caller already {new}"
            if allow and rec.get("kind") == "node":
                return False, "this record is a tailnet node from before key identities; it cannot call any more"
            rec["status"] = new
            rec["decided_by"] = by
            rec["decided_at"] = time.time()
            self.save_clients()
            self.client_nonce.pop(cid, None)
            self.client_lock.notify_all()
        log(f"caller {cid} {new} by {by}")
        self.audit("caller", None, caller=cid, action=new, by=by)
        if not allow:
            self.void_pending(cid, by, "caller denied")
        self.tg_client_update(cid, f"{'✅' if allow else '🚫'} <b>{new.capitalize()}</b> by {html.escape(by)}")
        return True, f"caller {new}"

    def forget_client(self, cid):
        """Drop the record: the key is asked about again on its next call (an enrolled worker must enroll again)."""
        cid = self.resolve_caller(cid)
        with self.client_lock:
            rec = self.clients.pop(cid, None)
            self.client_nonce.pop(cid, None)
            self.client_msg.pop(cid, None)
            if rec:
                self.save_clients()
            self.client_lock.notify_all()
        with self.node_lock:
            self.node_cache.clear()
        if rec:
            log(f"caller {cid} forgotten")
        return rec is not None

    def ask_client(self, cid, rec, argv):
        """One Telegram prompt per unknown caller, repeated at most every 10 minutes while it keeps calling."""
        with self.client_lock:
            nonce = self.client_nonce.setdefault(cid, secrets.token_urlsafe(8))
        ui = next((u for u in self.ui_urls if "[" not in u), self.ui_urls[0] if self.ui_urls else "")
        link = f'<a href="{html.escape(ui)}/#clients">Open in UI</a>' if ui else "UI not bound"
        cmd = " ".join(policy.redact(argv))
        text = (f"🆕 <b>New caller wants gh access</b>\n\n"
                f"<b>Caller</b> {self.client_label(cid, rec)}\n"
                + f"<b>Key</b> <code>{html.escape(rec.get('key_fp') or '?')}</code>\n"
                + (f"<b>Tailscale user</b> {html.escape(rec['user'])}\n" if rec.get("user") else "")
                + (f"<b>Host</b> {html.escape(rec['host'])}\n" if rec.get("host") else "")
                + f"<b>Address</b> {html.escape(', '.join(rec.get('ips') or []))}\n"
                + f"<b>First call</b>\n<pre>{html.escape(cmd[:300])}</pre>\n"
                + ("\n⚠️ This key was not enrolled with <code>hive worker setup</code>. Allow only if you know why.\n"
                   if rec.get("kind") != "worker" else "")
                + "\nThe call is on hold until you answer (30 min). Allow lets this caller relay gh calls under the normal policy; its node can never operate the UI."
                + f"\n\n{link}")
        mid = self.notify("client", text, key="client:" + cid, min_interval=600,
                          buttons=[[("✅ Allow", f"allowclient:{nonce}"), ("🚫 Deny", f"denyclient:{nonce}")]])
        if mid:
            with self.client_lock:
                self.client_msg[cid] = (mid, text)

    def gate_client(self, conn, cid, argv):
        """Hold a call from a caller that is not allowed yet until the operator answers; False when it must not proceed."""
        rec = self.clients.get(cid) or {}
        if rec.get("status") in ("denied", "revoked", "suspended"):
            log(f"call from {rec['status']} caller {cid}: {policy.redact(argv)}")
            self.notify("client", f"🚫 <b>Call from a {rec['status']} caller</b>\n<b>Caller</b> {self.client_label(cid, rec)}\n"
                                  f"<pre>{html.escape(' '.join(policy.redact(argv))[:300])}</pre>\n"
                                  "Use the UI or <code>hive gate allow</code> if it should be let in.",
                        key="denied:" + cid, min_interval=3600)
            send_frame(conn, F_ERR, f"ghgate: this caller ({cid}) is {rec['status']} (by {rec.get('decided_by') or '?'})\n".encode())
            send_frame(conn, F_EXIT, bytes([EXIT_BLOCKED]))
            return False
        with self.client_lock:
            if self.client_waiters[cid] >= MAX_CLIENT_WAITERS:
                send_frame(conn, F_ERR, f"ghgate: {MAX_CLIENT_WAITERS} calls from this caller already wait for the operator to allow it\n".encode())
                send_frame(conn, F_EXIT, bytes([EXIT_PENDING]))
                return False
            self.client_waiters[cid] += 1
        wait_s = int(self.cfg.get("approval_timeout_s", 1800))
        try:
            self.ask_client(cid, rec, argv)
            send_frame(conn, F_ERR, (f"ghgate: this caller ({cid}) is not allowed to use the gateway yet; the operator was asked "
                                     f"(Telegram / UI). Waiting up to {wait_s // 60} min for the answer\n").encode())
            deadline = time.time() + wait_s
            while True:
                with self.client_lock:
                    st = self.client_status(cid)
                    if st == "pending" and time.time() < deadline:
                        self.client_lock.wait(timeout=min(30, max(0.1, deadline - time.time())))
                        st = self.client_status(cid)
                if st != "pending" or time.time() >= deadline:
                    break
                try:
                    send_frame(conn, F_ERR, f"ghgate: still waiting for the operator to allow this caller ({int(deadline - time.time())}s left)\n".encode())
                except Exception:
                    return False
        finally:
            with self.client_lock:
                self.client_waiters[cid] -= 1
        rec = self.clients.get(cid) or {}
        if st == "allowed":
            send_frame(conn, F_ERR, f"ghgate: caller allowed by {rec.get('decided_by') or '?'}\n".encode())
            return True
        if st == "pending":
            send_frame(conn, F_ERR, "ghgate: no answer from the operator yet; the call was not run. Retry once the caller is allowed\n".encode())
            send_frame(conn, F_EXIT, bytes([EXIT_PENDING]))
            return False
        send_frame(conn, F_ERR, (f"ghgate: caller {st}" + (f" by {rec['decided_by']}" if rec.get("decided_by") else "") + "\n").encode())
        send_frame(conn, F_EXIT, bytes([EXIT_BLOCKED]))
        return False

    # -- request store --
    def recover(self):
        """A restart loses the gh processes and the waiting callers, never the requests."""
        for rid in self.store.ids_in("executing"):
            self.store.transition(rid, "executing", "unknown", finished_at=time.time(),
                                  reason="the daemon restarted while it ran; check GitHub, then hive gate reconcile")
        for rid in self.store.ids_in("approved"):
            self.store.transition(rid, "approved", "queued", decision=None, decided_by=None,
                                  reason="the daemon restarted before it ran; approve it again")

    def transition(self, rid, frm, to, **fields):
        moved = self.store.transition(rid, frm, to, **fields)
        if moved:
            self.audit("state", rid, to=to, by=fields.get("decided_by"), reason=fields.get("reason"))
            with self.changed:
                self.changed.notify_all()
        return moved

    def audit(self, event, rid=None, **data):
        """Append to the hash-chained audit log, signed with the gate key (hive gate verify checks it offline)."""
        entry = self.store.audit(event, rid, {k: v for k, v in data.items() if v is not None},
                                 lambda b: self.signer.sign(b, "hive-audit"))
        if not entry["sig"]:
            log(f"audit entry {entry['seq']} could not be signed")
        return entry

    def view(self, r):
        """A request row as callers, ghgatectl and the UI see it: display argv and command line."""
        if r is None:
            return None
        r = dict(r)
        r.pop("stdin", None)
        r.pop("output", None)
        shown = [printable(a) for a in policy.redact(r.get("exec_argv") or [])]
        r["exec_disp"] = shown
        r["cmdline"] = "gh " + " ".join(shlex.quote(a) for a in shown)
        return r

    def row(self, rid):
        return self.store.get(rid)

    def rows(self, limit=50, status=None, caller=None):
        return [self.view(r) for r in self.store.rows(limit, status, caller)]

    def search(self, q="", status="", repo="", offset=0, limit=50):
        res = self.store.search(q, status, repo, offset, limit)
        res["rows"] = [self.view(r) for r in res["rows"]]
        return res

    def prune(self):
        self.store.prune(int(self.cfg.get("retention_days") or 0), int(float(self.cfg.get("max_db_mb") or 0) * 1024 * 1024), log)

    def db_size(self):
        """Bytes on disk: main file plus the write-ahead log."""
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += os.stat(DB_PATH + suffix).st_size
            except OSError:
                pass
        return total

    # -- request handling --
    def rate_limited(self, source):
        now = time.time()
        q = self.req_times[source]
        while q and now - q[0] > RATE_WINDOW_S:
            q.popleft()
        if len(q) >= RATE_MAX:
            return True
        q.append(now)
        return False

    def pending_from(self, cid):
        return len(self.store.rows(MAX_PENDING_PER_SOURCE + 1, "queued", cid))

    @staticmethod
    def owns(cid, row):
        """Whether caller `cid` made the request `row`."""
        return bool(cid) and row.get("caller") == cid

    @staticmethod
    def worker_of(cid, rec):
        return rec.get("name") if rec.get("kind") == "worker" and rec.get("name") else cid

    @staticmethod
    def request_files(msg, stdin):
        """name -> bytes the shim sent: the files named by file flags, and stdin as '-'."""
        files = msg.get("files") or {}
        if not isinstance(files, dict) or len(files) > MAX_FILES:
            raise ValueError(f"files must be an object with at most {MAX_FILES} entries")
        out, total = {}, 0
        for name, b64 in files.items():
            if not isinstance(name, str) or not 0 < len(name) <= 512 or "\x00" in name or name == "-" or not isinstance(b64, str):
                raise ValueError("bad file entry")
            out[name] = base64.b64decode(b64, validate=True)
            total += len(out[name])
        if total > MAX_STDIN:
            raise ValueError("files too large")
        if stdin is not None:
            out["-"] = stdin
        return out

    def handle_client(self, conn):
        def fail(text, code=70):
            try:
                send_frame(conn, F_ERR, f"ghgate: {text}\n".encode())
                send_frame(conn, F_EXIT, bytes([code]))
            except Exception:
                pass
        try:
            msg = recv_msg(conn)
            if not isinstance(msg, dict):
                raise ValueError("not an object")
            if msg.get("v", 1) != 1:
                raise ValueError("unsupported request version")
            mtype = msg.get("type", "gh")
            if mtype not in ("gh", "notify"):
                raise ValueError("unknown request type")
            argv = msg.get("argv") if mtype == "gh" else []
            if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
                raise ValueError("argv must be a list of strings")
            if len(argv) > MAX_ARGV_ITEMS or sum(map(len, argv)) > MAX_ARGV_CHARS or any(len(a) > MAX_ARG_CHARS or "\x00" in a for a in argv):
                raise ValueError("argv too long or contains NUL")
            hints = msg.get("hints") or {}
            if not isinstance(hints, dict):
                raise ValueError("hints must be an object")
            hints = {k: str(v) for k, v in hints.items()
                     if isinstance(k, str) and isinstance(v, (str, int, bool)) and len(str(v)) <= 300}
            stdin = base64.b64decode(msg["stdin"], validate=True) if msg.get("stdin") else None
            if stdin is not None and len(stdin) > MAX_BUNDLE:
                raise ValueError("stdin too large")
            if msg.get("bundle") and mtype == "gh":
                # the shim sends file contents and its own stdin as one JSON document on the ssh channel
                bundle = json.loads(stdin or b"{}")
                if not isinstance(bundle, dict):
                    raise ValueError("bundle must be an object")
                inner = base64.b64decode(bundle["stdin"], validate=True) if bundle.get("stdin") else None
                if inner is not None and len(inner) > MAX_STDIN:
                    raise ValueError("stdin too large")
                files = self.request_files({"files": bundle.get("files") or {}}, inner)
            elif mtype == "gh":
                if stdin is not None and len(stdin) > MAX_STDIN:
                    raise ValueError("stdin too large")
                files = self.request_files(msg, stdin)
            else:
                files = {}
            client_id = msg.get("request_id")
            if client_id is not None and not (isinstance(client_id, str) and CLIENT_ID_RE.match(client_id)):
                raise ValueError("request_id must be 8-64 letters, digits or dashes")
            wait_s = max(0, min(int(msg.get("wait", 100)), 3600))
        except Exception as e:
            return fail(f"bad request: {e}")
        source = str(msg.get("source") or "?")
        key_fp = msg.get("key_fp")
        if not isinstance(key_fp, str) or not key_fp.startswith("SHA256:"):
            return fail("the relay could not tell which key this call authenticated with (sshd ExposeAuthInfo)", EXIT_BLOCKED)
        host = hints.get("host", "")[:80]
        cid, nid, rec = self.client_record(source, key_fp, host)
        if self.rate_limited(cid):
            return fail(f"rate limit: more than {RATE_MAX} requests in {RATE_WINDOW_S // 60} minutes from {cid}", EXIT_PENDING)
        if mtype == "notify":
            if rec["status"] != "allowed":
                return fail(f"caller {cid} is {rec['status']}; notifications need an allowed caller", EXIT_BLOCKED)
            return self.handle_notify(conn, msg, cid, rec)
        is_meta = argv[:1] == ["ghgate"]
        if rec["status"] != "allowed" and not self.gate_client(conn, cid, argv):
            return
        if is_meta:
            return self.handle_meta(conn, argv[1:], cid)
        row, how = self.submit(argv, hints, files, cid, rec, source, nid, host, client_id)
        if how == "full":
            return fail(f"{MAX_PENDING_PER_SOURCE} requests from this caller already wait for approval; cancel some (gh ghgate cancel <id>) or wait", EXIT_PENDING)
        if how == "conflict":
            return fail(f"request id {client_id} was already used for a different call (#{row['id']})", 64)
        rid = row["id"]
        if how == "existing":
            send_frame(conn, F_ERR, f"ghgate: request id {client_id} is #{rid} ({row['status']}); attaching\n".encode())
        elif row["status"] == "queued":
            urls = " ".join(f"{u}/#req-{rid}" for u in self.ui_urls) or "(UI not bound yet)"
            send_frame(conn, F_ERR, f"ghgate: #{rid} needs approval ({row['reason']}). Waiting up to {wait_s}s; approve at {urls}\n".encode())
        return self.follow(conn, rid, wait_s)

    def submit(self, argv, hints, files, cid, rec, source, nid, host, client_id=None, retry_of=None):
        """Judge one gh call and record it: (row, "new" | "existing" | "conflict" | "full"). A repeated client request id
        returns the request it named, if the call is the same; nothing is judged or run twice."""
        pol = self.policy()
        worker = self.worker_of(cid, rec)
        op = ops.parse(argv, hints, files, pol["api_shapes"])
        if self.gh_problem and isinstance(op, ops.Operation) and op.kind != ops.HELP:
            op = ops.Refusal(op.name, self.gh_problem)
        content = {"caller": cid, **(op.content() if isinstance(op, ops.Operation) else {"refused": argv})}
        content_digest = sha256_hex(ops.canonical(content))
        if client_id:
            ex = self.store.by_client_id(cid, client_id)
            if ex:
                return ex, ("existing" if ex["content_digest"] == content_digest else "conflict")
        outcome, why = policy.decide(op, worker, pol)
        now = time.time()
        version = policy.policy_version(pol)
        base = {"created_at": now, "caller": cid, "source": source, "host": host, "hints": hints, "client_id": client_id,
                "argv": [printable(a) for a in policy.redact(argv)], "retry_of": retry_of, "policy_version": version,
                "stdin_len": len(files.get("-") or b""), "content_digest": content_digest, "uid": secrets.token_hex(8),
                "nonce": secrets.token_urlsafe(8)}
        if isinstance(op, ops.Operation) and outcome != "deny" and self.paused:
            outcome, why = "deny", PAUSED_REASON
            base["client_id"] = None   # a paused call may be sent again once the gate is resumed
        if outcome == "deny":
            name = op.name
            rid = self.store.insert({**base, "status": "denied", "decision": "denied", "decided_by": "gate" if isinstance(op, ops.Refusal) else "policy",
                                     "decided_at": now, "finished_at": now, "reason": why, "op": name, "kind": "deny",
                                     "exec_argv": [], "detail": printable(" ".join(argv))[:300]})
            if rid is None:
                return self.store.by_client_id(cid, client_id), "existing"
            self.audit("request", rid, status="denied", op=name, caller=cid, reason=why, content_digest=content_digest)
            if why != PAUSED_REASON:
                self.notify("blocked", f"🚫 <b>Denied · #{rid}</b> · {html.escape(worker)}\n<pre>{html.escape(' '.join(base['argv'])[:500])}</pre>\n"
                                       f"<b>Why</b> {html.escape(why)}", key="blocked:" + cid + name, min_interval=60)
            else:
                info = self.setting("paused_info") or {}
                self.notify("paused", f"⏸ <b>Rejected, gateway paused · #{rid}</b> · {html.escape(worker)}\n<b>Paused by</b> "
                                      f"{html.escape(str(info.get('by', '?')))}", key="paused", min_interval=300)
            return self.store.get(rid), "new"
        if outcome == "approve" and self.pending_from(cid) >= MAX_PENDING_PER_SOURCE:
            return None, "full"
        pre, facts = {}, {}
        if (outcome == "approve" and op.kind == ops.WRITE) or op.name == "git-push":
            pre, facts, err = self.bind(op, files, base["uid"], cid, rec)
            if err:
                rid = self.store.insert({**base, "status": "denied", "decision": "denied", "decided_by": "gate", "decided_at": now,
                                         "finished_at": now, "reason": f"the gate could not read the target on GitHub: {err}",
                                         "op": op.name, "kind": op.kind, "repo": op.repo, "exec_argv": op.exec_argv, "detail": op.detail})
                return self.store.get(rid) if rid else self.store.by_client_id(cid, client_id), "new"
            if op.name == "pr merge" and pre.get("pr_head"):
                op.exec_argv.append(f"--match-head-commit={pre['pr_head']}")
                content = {"caller": cid, **op.content()}
                base["content_digest"] = sha256_hex(ops.canonical(content))
        expires = now + int(self.cfg.get("approval_timeout_s", 1800))
        rec_ = {**base, "status": "queued" if outcome == "approve" else "approved",
                "decision": None if outcome == "approve" else "auto", "decided_by": None if outcome == "approve" else "policy",
                "decided_at": None if outcome == "approve" else now, "reason": why, "op": op.name, "kind": op.kind,
                "repo": op.repo, "exec_argv": op.exec_argv, "detail": printable(op.detail)[:300],
                "params": {**op.content(), "sensitive": op.sensitive}, "preconditions": pre, "facts": facts,
                "expires_at": expires, "agent_text": agent_text(op, files)}
        rec_["digest"] = request_digest(rec_)
        stored = [(ref, meta["name"], files[meta["name"]]) for ref, meta in op.files.items()]
        with self.admit_lock:
            if outcome == "approve" and self.pending_from(cid) >= MAX_PENDING_PER_SOURCE:
                return None, "full"
            rid = self.store.insert(rec_, files=stored)
        if rid is None:
            ex = self.store.by_client_id(cid, client_id)
            return ex, ("existing" if ex["content_digest"] == base["content_digest"] else "conflict")
        self.audit("request", rid, status=rec_["status"], op=op.name, repo=op.repo, caller=cid, digest=rec_["digest"],
                   content_digest=rec_["content_digest"], policy_version=version, reason=why)
        row = self.store.get(rid)
        if outcome == "approve":
            self.ask_approval(row)
        else:
            threading.Thread(target=self.execute, args=(rid,), daemon=True).start()
        return row, "new"

    def operation(self, row):
        """The typed operation a stored request names."""
        p = row.get("params") or {}
        return ops.Operation(row["op"], row["kind"], row.get("repo"), p.get("repos") or [], p.get("params") or {},
                             p.get("positionals") or [], row.get("exec_argv") or [], target=p.get("target") or {},
                             files={ref: {} for ref in p.get("files") or []}, sensitive=p.get("sensitive") or "")

    def verify(self, row):
        """The stored request still is what was judged: its content and request digests recompute."""
        op = self.operation(row)
        content = {"caller": row["caller"], **op.content()}
        content["files"] = sorted((row.get("params") or {}).get("files") or [])
        return (sha256_hex(ops.canonical(content)) == row.get("content_digest")
                and request_digest(row) == row.get("digest"))

    # -- what the gate reads from GitHub before asking: facts for the approver, preconditions for execution --
    def github(self, path, timeout=20):
        """GET https://api.github.com/<path> with the gate's token; parsed JSON, or LookupError."""
        tmp = tempfile.mkdtemp(prefix="ghgate-read-")
        try:
            r = subprocess.run(["gh", "api", path], env=self.gh_env({}, tmp), cwd=tmp, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise LookupError(type(e).__name__) from None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if r.returncode != 0:
            raise LookupError((r.stderr.strip() or f"gh api exited {r.returncode}")[:200])
        try:
            return json.loads(r.stdout)
        except ValueError:
            raise LookupError("GitHub answered something that is not JSON") from None

    def mirror(self, repo):
        return gitpush.Mirror(MIRROR_DIR, repo, self.gh_env({}, STATE_DIR))

    def committer(self):
        sig = self.cfg.get("signing") or {}
        name, email = sig.get("committer_name"), sig.get("committer_email")
        if not name or not email:
            raise LookupError("signing.committer_name and signing.committer_email are not set in /etc/ghgate/config.json")
        return str(name), str(email)

    def prepare_push(self, op, files, uid, cid, rec):
        """Unbundle the worker's commits into the mirror and re-sign them with the worker's key."""
        if rec.get("kind") != "worker":
            raise LookupError("only enrolled workers have a signing identity on the gate")
        key = self.signer.worker_key(rec["name"])
        ref = op.params["--bundle"]
        data = files[op.files[ref]["name"]]
        tmp = tempfile.mkdtemp(prefix="ghgate-push-")
        try:
            path = os.path.join(tmp, "push.bundle")
            with open(path, "wb") as f:
                f.write(data)
            facts = gitpush.prepare(self.mirror(op.repo), path, op.params["--branch"], op.params["--head"], uid, key,
                                    self.committer(), op.params.get("--tag"), op.params.get("--tag-message") or "")
        except gitpush.PushError as e:
            raise LookupError(str(e)) from None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        facts["signed_by"] = signing.pubkey(key)
        return {"branch_tip": facts["upstream"] or ""}, facts

    def bind(self, op, files=None, uid=None, cid=None, rec=None):
        """(preconditions, facts, error) for a write about to wait for approval (and for every push)."""
        try:
            if op.name == "git-push":
                pre, facts = self.prepare_push(op, files or {}, uid, cid, rec or {})
                return pre, facts, None
            if op.target.get("pr"):
                pr = self.github(f"repos/{op.repo}/pulls/{op.target['pr']}")
                facts = {"pr": op.target["pr"], "title": str(pr.get("title") or "")[:200], "state": pr.get("state"),
                         "base": pr["base"]["ref"], "head": pr["head"]["ref"], "head_sha": pr["head"]["sha"],
                         "additions": pr.get("additions"), "deletions": pr.get("deletions"),
                         "changed_files": pr.get("changed_files"), "author": (pr.get("user") or {}).get("login")}
                return {"pr_head": pr["head"]["sha"]}, facts, None
            if op.name == "pr create":
                base = op.params.get("--base") or self.github(f"repos/{op.repo}")["default_branch"]
                head = op.params["--head"]
                cmp = self.github(f"repos/{op.repo}/compare/{urllib.parse.quote(base, safe='/')}...{urllib.parse.quote(head, safe='/')}")
                commits = cmp.get("commits") or []
                files = cmp.get("files") or []
                facts = {"base": base, "head": head, "head_sha": commits[-1]["sha"] if commits else None,
                         "ahead_by": cmp.get("ahead_by"), "behind_by": cmp.get("behind_by"), "changed_files": len(files),
                         "additions": sum(f.get("additions", 0) for f in files), "deletions": sum(f.get("deletions", 0) for f in files)}
                return ({"head_sha": facts["head_sha"]} if facts["head_sha"] else {}), facts, None
        except (LookupError, KeyError, TypeError, IndexError, OSError, subprocess.SubprocessError) as e:
            return None, None, str(e) or type(e).__name__
        return {}, {}, None

    def check_preconditions(self, row):
        """(ok, why): what the approval was bound to on GitHub has not moved since."""
        pre = row.get("preconditions") or {}
        if not pre:
            return True, ""
        if row["op"] == "git-push":
            try:
                tip = self.mirror(row["repo"]).tip((row.get("facts") or {}).get("branch") or "") or ""
            except gitpush.PushError as e:
                return False, f"could not re-read the branch on GitHub: {e}"
            if tip != pre.get("branch_tip"):
                return False, f"the branch moved since it was judged ({pre.get('branch_tip')[:12] or 'absent'} -> {tip[:12] or 'absent'})"
            return True, ""
        op = self.operation(row)
        now, _, err = self.bind(op)
        if err:
            return False, f"could not re-read the target on GitHub: {err}"
        for k, v in pre.items():
            if (now or {}).get(k) != v:
                return False, f"the target moved since it was judged ({k} {str(v)[:12]} -> {str((now or {}).get(k))[:12]})"
        return True, ""

    # -- waiting, streaming --
    def follow(self, conn, rid, wait_s):
        """Tell a caller what became of request rid: its output once it runs, or why it did not."""
        deadline = time.time() + wait_s
        last_note = time.time()
        try:
            while True:
                r = self.store.get(rid, blobs=False)
                st = r["status"]
                run = self.get_run(rid)
                if run:
                    return self.stream(conn, run)
                if st in ("done", "failed"):
                    return self.replay(conn, self.store.get(rid))
                if st in ("denied", "expired", "cancelled"):
                    by = f" by {r['decided_by']}" if r.get("decided_by") else ""
                    send_frame(conn, F_ERR, f"ghgate: #{rid} {st}{by}: {r.get('reason') or ''}\n".encode())
                    return send_frame(conn, F_EXIT, bytes([EXIT_PAUSED if r.get("reason") == PAUSED_REASON else EXIT_BLOCKED]))
                if st == "unknown":
                    send_frame(conn, F_ERR, (f"ghgate: #{rid} outcome unknown: {r.get('reason') or ''}. It is not retried automatically; "
                                             "the operator reconciles it (hive gate reconcile) or retries it\n").encode())
                    return send_frame(conn, F_EXIT, bytes([EXIT_UNKNOWN]))
                now = time.time()
                if now >= deadline and st == "queued":
                    send_frame(conn, F_ERR, f"ghgate: #{rid} still pending; it runs when approved. Attach with: gh ghgate wait {rid}\n".encode())
                    return send_frame(conn, F_EXIT, bytes([EXIT_PENDING]))
                if now >= deadline + 30:
                    send_frame(conn, F_ERR, f"ghgate: #{rid} is {st}; attach with: gh ghgate wait {rid}\n".encode())
                    return send_frame(conn, F_EXIT, bytes([EXIT_PENDING]))
                if st == "queued" and now - last_note >= 30:
                    last_note = now
                    send_frame(conn, F_ERR, f"ghgate: #{rid} still waiting for approval ({int(deadline - now)}s left)\n".encode())
                with self.changed:
                    self.changed.wait(timeout=min(5, max(0.05, deadline - now)))
        except (BrokenPipeError, ConnectionError, OSError):
            return None

    def replay(self, conn, r):
        if r.get("evicted"):
            send_frame(conn, F_ERR, b"ghgate: [stored output was evicted to keep the database under its size cap]\n")
        for k, d in unpack_frames(r.get("output") or b""):
            send_frame(conn, k, d)
        if r.get("output_truncated"):
            send_frame(conn, F_ERR, b"ghgate: [stored output was truncated]\n")
        send_frame(conn, F_EXIT, bytes([(r.get("exit_code") or 0) & 0xFF]))

    def stream(self, conn, run):
        replay, q = run.attach()
        try:
            for kind, data in replay:
                send_frame(conn, kind, data)
                if kind == F_EXIT:
                    return
            while True:
                try:
                    kind, data = q.get(timeout=5)
                except queue.Empty:
                    if q.dropped:
                        send_frame(conn, F_ERR, b"ghgate: this reader fell too far behind and was dropped; gh ghgate wait <id> replays the stored output\n")
                        send_frame(conn, F_EXIT, bytes([70]))
                        return
                    continue
                send_frame(conn, kind, data)
                if kind == F_EXIT:
                    return
        except (BrokenPipeError, ConnectionError, OSError):
            pass
        finally:
            run.detach(q)

    # -- what the approver sees --
    def command_parts(self, row):
        """The command in Telegram-sized pieces when it does not fit one message, else []."""
        cmd = self.view(row)["cmdline"]
        return [cmd[i:i + 3000] for i in range(0, len(cmd), 3000)] if len(cmd) > 3000 else []

    def describe(self, row):
        """HTML for Telegram: the gate's own facts, then the exact command, then the agent's words, marked as such."""
        v = self.view(row)
        rec = self.clients.get(row.get("caller") or "") or {}
        facts = row.get("facts") or {}
        lines = ["<b>Gate facts</b>",
                 f"<b>Worker</b> {html.escape(self.worker_of(row.get('caller') or '?', rec))}"
                 + (f" · {html.escape(row['host'])}" if row.get("host") else ""),
                 f"<b>Repo</b> {html.escape(row.get('repo') or 'none')} · <b>Op</b> {html.escape(row['op'])}"]
        if facts.get("pr"):
            lines.append(f"<b>PR</b> #{facts['pr']} {html.escape(facts.get('head') or '')} → {html.escape(facts.get('base') or '')} · "
                         f"head <code>{html.escape(str(facts.get('head_sha'))[:12])}</code> · {html.escape(str(facts.get('state')))}")
        elif facts.get("head"):
            lines.append(f"<b>Branch</b> {html.escape(facts['head'])} → {html.escape(facts.get('base') or '')} · "
                         f"head <code>{html.escape(str(facts.get('head_sha'))[:12])}</code> · {facts.get('ahead_by')} commits ahead")
        if facts.get("changed_files") is not None:
            lines.append(f"<b>Diff</b> {facts.get('changed_files')} files, +{facts.get('additions')} −{facts.get('deletions')}")
        lines.append(f"<b>Policy</b> {html.escape(row.get('reason') or '')} · <code>{html.escape((row.get('policy_version') or '')[:12])}</code>")
        lines.append(f"<b>Digest</b> <code>{html.escape((row.get('digest') or '')[:16])}</code>"
                     + (f" · expires {time.strftime('%H:%M', time.localtime(row['expires_at']))}" if row.get("expires_at") else ""))
        cmd = v["cmdline"]
        if len(cmd) > 3000:
            cmd = f"[{len(cmd)} characters: see the command messages right above, or the UI]"
        lines.append(f"<b>Command</b>\n<pre>{html.escape(cmd)}</pre>")
        texts = row.get("agent_text") or []
        if texts:
            body = "\n".join(f"{t['label']}: {t['text']}" for t in texts)
            lines.append("<b>Agent text</b> <i>(written by the agent, not checked by the gate)</i>\n"
                         f"<blockquote>{html.escape(printable(body)[:900])}{'…' if len(body) > 900 else ''}</blockquote>")
        return "\n".join(lines)

    def ask_approval(self, row):
        rid = row["id"]
        ui = next((u for u in self.ui_urls if "[" not in u), self.ui_urls[0] if self.ui_urls else "")
        link = f'<a href="{html.escape(ui)}/#req-{rid}">Open in UI</a>' if ui else "UI not bound"
        parts = self.command_parts(row)
        for i, p in enumerate(parts):
            self.notify("approval", f"<b>#{rid} · command, part {i + 1} of {len(parts)}</b>\n<pre>{html.escape(p)}</pre>")
        text = f"🔔 <b>Approval needed · #{rid}</b>\n\n{self.describe(row)}\n\n{link}"
        mid = self.notify("approval", text, buttons=[[("✅ Approve", f"approve:{rid}:{row['nonce']}"), ("❌ Deny", f"deny:{rid}:{row['nonce']}")],
                                                     [("⏸ Pause gateway", f"pause:{self.tg_nonce}")]])
        if mid:
            self.tg_msgs[rid] = (mid, text)

    # -- decisions --
    def get_run(self, rid):
        with self.runs_lock:
            return self.runs.get(rid)

    def approve(self, rid, by, from_ip=None, digest=None):
        r = self.store.get(rid, blobs=False)
        if not r:
            return False, "no such request"
        if r["status"] != "queued":
            return False, f"request is {r['status']}"
        if from_ip and not self.cfg.get("allow_self_approval"):
            caller_nodes = (self.clients.get(r.get("caller") or "") or {}).get("nodes") or []
            if from_ip == r.get("source") or self.node_of(from_ip) in caller_nodes or self.node_of(from_ip) == self.node_of(r.get("source") or ""):
                return False, "self-approval from the requesting node is not allowed"
        if digest is not None and not (len(digest) >= 8 and (r.get("digest") or "").startswith(digest)):
            return False, "the digest does not match the request (it changed, or the approval is for another request)"
        if self.paused:
            return False, "the gateway is paused; resume it before approving"
        if time.time() > (r.get("expires_at") or 0):
            self.expire(rid, "approval window passed")
            return False, "the request has expired"
        if (self.clients.get(r.get("caller") or "") or {}).get("status") != "allowed":
            return False, "the requesting caller is no longer allowed"
        if not self.verify(r):
            log(f"#{rid} failed its integrity check; not approving")
            return False, "the stored request does not match its digest"
        rec = self.clients.get(r["caller"]) or {}
        verdict, why = policy.decide(self.operation(r), self.worker_of(r["caller"], rec), self.policy())
        if verdict == "deny":
            return False, f"the policy now denies it: {why}"
        ok, why = self.check_preconditions(r)
        if not ok:
            self.expire(rid, why)
            return False, f"expired: {why}"
        if not self.transition(rid, "queued", "approved", decision="approved", decided_by=by, decided_at=time.time(),
                               approved_digest=r["digest"]):
            return False, f"request is {self.store.get(rid, blobs=False)['status']}"
        log(f"#{rid} approved by {by}")
        threading.Thread(target=self.execute, args=(rid,), daemon=True).start()
        self.tg_update(rid, f"✅ <b>Approved</b> by {html.escape(by)}")
        return True, "approved"

    def deny(self, rid, by, reason=""):
        if not self.transition(rid, "queued", "denied", decision="denied", decided_by=by, decided_at=time.time(),
                               finished_at=time.time(), reason=reason or "denied by the operator"):
            r = self.store.get(rid, blobs=False)
            return False, f"request is {r['status']}" if r else "no such request"
        log(f"#{rid} denied by {by}")
        self.tg_update(rid, f"❌ <b>Denied</b> by {html.escape(by)}" + (f" · {html.escape(reason)}" if reason else ""))
        return True, "denied"

    def cancel(self, rid, by, caller=None, reason=""):
        r = self.store.get(rid, blobs=False)
        if not r:
            return False, "no such request"
        if caller is not None and r.get("caller") != caller:
            return False, "not your request"
        if not self.transition(rid, ("queued", "approved"), "cancelled", decision="cancelled", decided_by=by,
                               decided_at=time.time(), finished_at=time.time(), reason=reason or "cancelled"):
            return False, f"request is {self.store.get(rid, blobs=False)['status']}"
        self.tg_update(rid, f"↩️ <b>Cancelled</b> by {html.escape(by)}" + (f" · {html.escape(reason)}" if reason else ""))
        return True, "cancelled"

    def expire(self, rid, why):
        if self.transition(rid, ("queued", "approved"), "expired", decision="expired", decided_by="gate",
                           decided_at=time.time(), finished_at=time.time(), reason=why):
            self.tg_update(rid, f"⌛ <b>Expired</b>: {html.escape(why)}")
            return True
        return False

    def reconcile(self, rid, outcome, by, note=""):
        """The operator checked GitHub and says what became of an unknown request."""
        if outcome not in ("done", "failed"):
            return False, "outcome is done or failed"
        if not self.transition(rid, "unknown", outcome, reason=f"reconciled by {by}" + (f": {note}" if note else "")):
            r = self.store.get(rid, blobs=False)
            return False, f"request is {r['status']}" if r else "no such request"
        log(f"#{rid} reconciled as {outcome} by {by}")
        return True, f"#{rid} is now {outcome}"

    def retry(self, rid, by):
        """A new request with the same call as an unknown or failed one, judged afresh; returns its id."""
        r = self.store.get(rid)
        if not r:
            return False, "no such request"
        if r["status"] not in ("unknown", "failed"):
            return False, f"only unknown or failed requests are retried (this one is {r['status']})"
        rec = self.clients.get(r["caller"]) or {}
        if rec.get("status") != "allowed":
            return False, "the caller is not allowed any more"
        files = {ref: data for ref, (_, data) in self.store.files(rid).items()}
        argv = [a for a in r["exec_argv"] if not a.startswith("--match-head-commit=")]
        row, _ = self.submit(argv, r.get("hints") or {}, files, r["caller"], rec, r.get("source") or "?", "", r.get("host") or "",
                             retry_of=rid)
        log(f"#{rid} retried by {by} as #{row['id']} ({row['status']})")
        return True, f"retried as #{row['id']} ({row['status']})"

    def expire_due(self):
        now = time.time()
        for rid in self.store.ids_in("queued"):
            r = self.store.get(rid, blobs=False)
            if r and (r.get("expires_at") or 0) < now:
                if self.expire(rid, "no decision before the approval window closed") and rid not in self.tg_msgs:
                    self.notify("expired", f"⌛ <b>Expired · #{rid}</b>\n\n{self.describe(r)}")

    def expire_loop(self):
        last_prune = 0
        while True:
            time.sleep(15)
            now = time.time()
            self.expire_due()
            for tok, s in list(self.sessions.items()):
                if s["exp"] < now:
                    self.sessions.pop(tok, None)
            if now - last_prune > 3600:
                last_prune = now
                try:
                    self.prune()
                except Exception as e:
                    log(f"prune failed: {e!r}")

    # -- execution --
    def gh_env(self, hints, cwd):
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": STATE_DIR,
            "GH_CONFIG_DIR": GH_CONFIG_DIR,
            "GH_PAGER": "cat",
            "PAGER": "cat",
            "GH_NO_UPDATE_NOTIFIER": "1",
            "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
            "GH_PROMPT_DISABLED": "1",
            "GH_EDITOR": "/bin/false",
            "EDITOR": "/bin/false",
            "VISUAL": "/bin/false",
            "GH_BROWSER": "/bin/false",
            "BROWSER": "/bin/false",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TMPDIR": cwd,
        }
        if hints.get("tty") in ("1", "True", "true"):
            cols = hints.get("cols") or "120"
            env["GH_FORCE_TTY"] = cols if cols.isdecimal() and cols.isascii() and 0 < int(cols) <= 9999 else "120"
            env["CLICOLOR_FORCE"] = "1"
            env["TERM"] = "xterm-256color"
        else:
            env["NO_COLOR"] = "1"
        return env

    def execute(self, rid):
        """Run an approved request: re-check its preconditions and digest, then gh with the argv that was judged."""
        r = self.store.get(rid)
        if not r or r["status"] != "approved":
            return
        if not self.verify(r) or (r.get("decision") == "approved" and r.get("approved_digest") != r.get("digest")):
            log(f"#{rid} failed its integrity check before running")
            self.transition(rid, "approved", "cancelled", finished_at=time.time(), reason="integrity check failed: the stored request changed")
            return
        ok, why = self.check_preconditions(r)
        if not ok:
            self.expire(rid, why)
            return
        run = Run(rid)
        with self.runs_lock:
            self.runs[rid] = run
        start = time.time()
        tmp = None
        try:
            if not self.transition(rid, "approved", "executing"):
                return
            tmp = tempfile.mkdtemp(prefix=f"ghgate-{rid}-")
            os.chmod(tmp, 0o700)
            hints = r.get("hints") or {}
            # gh resolves the repository from this remote when argv names none; it is the one the policy judged
            repo = r.get("repo")
            branch = hints.get("branch") if hints.get("branch") and ops.BRANCH_RE.match(hints["branch"]) else None
            git_env = {"PATH": "/usr/bin:/bin", "HOME": tmp, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
            if repo:
                subprocess.run(["git", "init", "-q", "-b", branch or "main", tmp], env=git_env, check=True, capture_output=True)
                subprocess.run(["git", "-C", tmp, "remote", "add", "origin", f"https://github.com/{repo}.git"], env=git_env, check=True, capture_output=True)
            spec = ops.OPS.get(r["op"])
            if spec and spec.runner == "gate":
                code = self.execute_gate(r, run)
                err = b"".join(d for k, d in run.frames if k == F_ERR).decode("utf-8", "replace")
                if code == 0:
                    self._finish(rid, run, "done", 0, start, "")
                elif r["kind"] == ops.WRITE and UNKNOWN_RE.search(err):
                    self._finish(rid, run, "unknown", code, start, "GitHub may or may not have applied it (network error)")
                else:
                    self._finish(rid, run, "failed", code, start, "")
                return
            argv = materialize(r["exec_argv"], self.store.files(rid), tmp)
            proc = subprocess.Popen(["gh", *argv], cwd=tmp, env=self.gh_env(hints, tmp), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)

            def pump(stream, kind):
                try:
                    while True:
                        chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
                        if not chunk:
                            break
                        run.emit(kind, chunk)
                except Exception:
                    pass

            t1 = threading.Thread(target=pump, args=(proc.stdout, F_OUT), daemon=True)
            t2 = threading.Thread(target=pump, args=(proc.stderr, F_ERR), daemon=True)
            t1.start()
            t2.start()
            timed_out = False
            try:
                code = proc.wait(timeout=EXEC_TIMEOUT)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
                code = 124
                run.emit(F_ERR, b"ghgate: command timed out\n")
            if code < 0:
                code = 128 - code   # killed by a signal: the shell convention, and a byte
            t1.join(5)
            t2.join(5)
            err = b"".join(d for k, d in run.frames if k == F_ERR).decode("utf-8", "replace")
            if code == 0:
                state, note = "done", ""
            elif r["kind"] == ops.WRITE and (timed_out or UNKNOWN_RE.search(err)):
                state, note = "unknown", "GitHub may or may not have applied it (timeout or network error)"
            else:
                state, note = "failed", ""
            self._finish(rid, run, state, code, start, note)
        except Exception as e:
            run.emit(F_ERR, f"ghgate: execution failed: {e}\n".encode())
            self._finish(rid, run, "failed", 70, start, f"execution failed: {e}")
        finally:
            with self.runs_lock:
                self.runs.pop(rid, None)
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)

    def execute_gate(self, r, run):
        """Operations the gate carries out itself; the exit code."""
        try:
            m = self.mirror(r["repo"])
            if r["op"] == "git-ls-remote":
                for ref, sha in sorted(m.remote_refs().items()):
                    run.emit(F_OUT, f"{sha}\t{ref}\n".encode())
                return 0
            if r["op"] == "git-push":
                facts = r.get("facts") or {}
                new_head, out = gitpush.push(m.init(), facts["branch"], r["uid"], (r.get("preconditions") or {}).get("branch_tip") or None,
                                             facts.get("tag"))
                run.emit(F_OUT, f"pushed {facts['branch']} -> {new_head} ({facts['commits']} commits signed as {r.get('caller')})\n".encode())
                run.emit(F_ERR, out.encode())
                return 0
        except gitpush.PushError as e:
            run.emit(F_ERR, f"ghgate: {e}\n".encode())
            return 1
        run.emit(F_ERR, b"ghgate: no gate runner for this operation\n")
        return 70

    def _finish(self, rid, run, state, code, start, note):
        fields = {"exit_code": code, "finished_at": time.time(), "output": zpack(run.packed_output()), "output_truncated": int(run.truncated)}
        if note:
            fields["reason"] = note
        before = self.store.get(rid, blobs=False)
        receipt = self.make_receipt({**before, **fields, "status": state})
        if receipt:
            fields["receipt"] = receipt
        self.transition(rid, "executing", state, **fields)
        if receipt:
            self.audit("receipt", rid, sha256=sha256_hex(canonical(receipt["receipt"]).encode()))
        run.finish(code)
        r = self.store.get(rid, blobs=False)
        log(f"#{rid} {r['op']} {r.get('repo') or '-'} {state} exit={code} {time.time() - start:.1f}s {r.get('decision')}")
        if r.get("decision") == "approved" or state == "unknown":
            icon = {"done": "✅", "failed": "⚠️", "unknown": "❓"}[state]
            head = f"{icon} <b>{state.capitalize()} · #{rid}</b> · {html.escape(r['op'])} · exit {code} · {time.time() - start:.1f} s"
            body = output_summary(run.frames, code) + (f"\n{html.escape(note)}" if note else "")
            self.notify("done", f"{head}\n{body}", reply_to=(self.tg_msgs.get(rid) or (None,))[0])

    def make_receipt(self, row):
        """A write that ran gets a receipt signed with the gate key: who asked, under which policy, what was
        approved by whom, and what happened. Stored in the same update that finishes the request."""
        if row["status"] != "done" or row.get("kind") != ops.WRITE:
            return None
        rec = self.clients.get(row.get("caller") or "") or {}
        facts = row.get("facts") or {}
        result = ({"branch": facts.get("branch"), "upstream": facts.get("upstream"), "new_head": facts.get("new_head"),
                   "commits": facts.get("map"), "tag": facts.get("tag"), "signed_by": facts.get("signed_by")}
                  if row["op"] == "git-push" else {"argv": row.get("exec_argv")})
        receipt = {"v": 1, "request": row["id"], "uid": row.get("uid"), "worker": self.worker_of(row.get("caller") or "", rec),
                   "caller": row.get("caller"), "op": row["op"], "repo": row.get("repo"), "policy_version": row.get("policy_version"),
                   "digest": row.get("digest"), "content_digest": row.get("content_digest"), "decision": row.get("decision"),
                   "approved_by": row.get("decided_by"), "approved_at": row.get("decided_at"), "executed_at": row.get("finished_at"),
                   "exit_code": row.get("exit_code"), "result": result}
        try:
            sig = self.signer.sign(canonical(receipt).encode(), "hive-receipt")
        except Exception as e:
            log(f"#{row['id']}: receipt not signed: {e}")
            sig = ""
        return {"receipt": receipt, "signature": sig}

    def receipt_valid(self, doc):
        try:
            return signing.verify(self.signer.public(), "hive-receipt", canonical(doc["receipt"]).encode(), doc.get("signature") or "")
        except (OSError, KeyError, TypeError, subprocess.SubprocessError):
            return False

    def inbox(self):
        """What needs a look, newest first: waiting and unknown requests, and recent denials and expiries."""
        recent = time.time() - 3 * 86400
        rows = self.rows(200, ("queued", "unknown")) + [r for r in self.rows(200, ("denied", "expired")) if r["created_at"] > recent]
        return sorted(rows, key=lambda r: -r["id"])

    def receipts_for(self, caller, shas):
        """Receipts of pushes by `caller` whose commits (as the worker had them, or as pushed) include any of `shas`."""
        want = set(shas)
        found = []
        for r in self.store.rows(1000, "done", caller):
            if r["op"] != "git-push" or not r.get("receipt"):
                continue
            pairs = (r["receipt"]["receipt"]["result"] or {}).get("commits") or []
            hits = [p for p in pairs if p[0] in want or p[1] in want]
            if hits:
                found.append({"request": r["id"], "approved_by": r.get("decided_by"), "branch": r["receipt"]["receipt"]["result"].get("branch"),
                              "commits": hits})
        return found

    # -- agent notifications (alertme / promptme on workers) --
    def notify_text(self, cid, rec, msg, prompt):
        """Telegram HTML for an agent's message: the gate's facts first, the agent's words escaped and marked as such."""
        fields = {k: printable(str(msg.get(k) or ""))[:n] for k, n in NOTIFY_LIMITS.items()}
        status = msg.get("status") if msg.get("status") in NOTIFY_STATUS else "info"
        who = html.escape(rec.get("name") or cid)
        head = f"{'❓' if prompt else '📨'} <b>{'Question' if prompt else 'Message'} from {who}</b> · {NOTIFY_STATUS[status]} {status}"
        body = [head, "<i>Text below is written by the agent; the gate has not checked it.</i>"]
        quoted = "\n".join(x for x in (fields["title"], fields["description"]) if x)
        if quoted:
            body.append(f"<blockquote>{html.escape(quoted)}</blockquote>")
        if fields["codeblock"]:
            body.append(f"<pre>{html.escape(fields['codeblock'])}</pre>")
        if prompt:
            body.append(f"Reply to this message to answer {who}.")
        return "\n".join(body)

    def notify_limited(self, cid):
        now = time.time()
        q = self.notify_times[cid]
        while q and now - q[0] > NOTIFY_WINDOW_S:
            q.popleft()
        if len(q) >= NOTIFY_MAX:
            return True
        q.append(now)
        return False

    def handle_notify(self, conn, msg, cid, rec):
        def fail(text, code):
            send_frame(conn, F_ERR, f"ghgate: {text}\n".encode())
            send_frame(conn, F_EXIT, bytes([code]))

        prompt = msg.get("kind") == "prompt"
        if msg.get("kind") not in ("alert", "prompt"):
            return fail("notify kind must be alert or prompt", 64)
        if not str(msg.get("title") or "").strip():
            return fail("a title is required", 64)
        if self.notify_limited(cid):
            return fail(f"more than {NOTIFY_MAX} notifications in {NOTIFY_WINDOW_S // 60} minutes from this caller", EXIT_PENDING)
        tg = self.cfg.get("telegram") or {}
        if not tg.get("bot_token") or not tg.get("chat_id") or "notify" in (tg.get("mute") or []):
            return fail("the gate has no Telegram chat configured for notifications", 69)
        text = self.notify_text(cid, rec, msg, prompt)
        if not prompt:
            mid = self.notify("notify", text)
            if not mid:
                return fail("Telegram did not accept the message", 69)
            send_frame(conn, F_OUT, b"sent\n")
            return send_frame(conn, F_EXIT, b"\x00")
        try:
            timeout = max(PROMPT_TIMEOUT_S[0], min(int(msg.get("timeout") or 300), PROMPT_TIMEOUT_S[1]))
        except (TypeError, ValueError):
            return fail("timeout must be a number of seconds", 64)
        with self.prompt_lock:
            if sum(1 for p in self.prompts.values() if p["caller"] == cid) >= MAX_OPEN_PROMPTS:
                return fail(f"{MAX_OPEN_PROMPTS} questions from this caller already wait for an answer", EXIT_PENDING)
            slot = {"caller": cid, "event": threading.Event(), "reply": None}
            mid = self.notify("notify", text)
            if mid:
                self.prompts[mid] = slot
        if not mid:
            return fail("Telegram did not accept the message", 69)
        try:
            deadline = time.time() + timeout
            while not slot["event"].wait(timeout=min(30, max(0.1, deadline - time.time()))):
                if time.time() >= deadline:
                    return fail("no answer before the timeout", 2)
                send_frame(conn, F_ERR, b"")   # keeps the relay connection from idling out
            send_frame(conn, F_OUT, (slot["reply"] + "\n").encode())
            send_frame(conn, F_EXIT, b"\x00")
        except (BrokenPipeError, ConnectionError, OSError):
            pass
        finally:
            with self.prompt_lock:
                self.prompts.pop(mid, None)

    def tg_reply(self, message, by):
        """An approver's text reply to an open question: it goes back to the waiting agent."""
        to = (message.get("reply_to_message") or {}).get("message_id")
        text = message.get("text")
        if not isinstance(text, str) or to is None:
            return False
        with self.prompt_lock:
            slot = self.prompts.get(to)
            if not slot or slot["event"].is_set():
                return False
            slot["reply"] = text[:4000]
            slot["event"].set()
        log(f"prompt {to} answered by {by} for {slot['caller']}")
        return True

    # -- meta commands (gh ghgate ...) --
    def handle_meta(self, conn, args, caller):
        def out(s):
            send_frame(conn, F_OUT, s.encode())

        def done(code=0):
            send_frame(conn, F_EXIT, bytes([code]))

        sub = args[0] if args else "status"
        if sub == "status":
            info = self.setting("paused_info") or {}
            pend = self.rows(100, ("queued", "approved", "executing"), caller)
            out(f"gateway: {'PAUSED' if self.paused else 'active'}" + (f" (by {info.get('by')} {info.get('reason','')})" if self.paused else "") + "\n")
            out(f"caller: {caller}\naccount: {self.account or '?'}\nopen requests: {len(pend)}\nui: {' '.join(self.ui_urls)}\n")
            for r in pend:
                out(f"  #{r['id']} {r['status']}: {r['cmdline']}\n")
            return done()
        if sub == "list":
            n = min(int(args[1]), 500) if len(args) > 1 and args[1].isdecimal() and args[1].isascii() and len(args[1]) <= 4 else 20
            for r in reversed(self.rows(n, None, caller)):
                ts = time.strftime("%m-%d %H:%M", time.localtime(r["created_at"]))
                ec = "" if r["exit_code"] is None else f" exit={r['exit_code']}"
                out(f"#{r['id']:<5} {ts} {r['status']:<9}{ec:<9} {r['repo'] or '-':<32} {r['cmdline'][:100]}\n")
            return done()
        if sub in ("wait", "show", "cancel") and len(args) > 1 and args[1].isdecimal() and args[1].isascii() and len(args[1]) <= 12:
            rid = int(args[1])
            r = self.store.get(rid, blobs=False)
            if not r or not self.owns(caller, r):
                send_frame(conn, F_ERR, f"ghgate: no request #{rid} of yours\n".encode())
                return done(1)
            if sub == "cancel":
                ok, why = self.cancel(rid, caller, caller=caller)
                send_frame(conn, F_ERR, f"ghgate: #{rid}: {why}\n".encode())
                return done(0 if ok else 1)
            if sub == "show":
                v = self.view(r)
                out(f"#{r['id']} {r['status']} decided_by={r.get('decided_by')} op={r['op']} repo={r.get('repo')} exit={r.get('exit_code')}\n"
                    f"digest={r.get('digest') or '-'}\n{r.get('reason') or ''}\n$ {v['cmdline']}\n")
                return done()
            return self.follow(conn, rid, 3600)
        out("usage: gh ghgate status | list [n] | wait <id> | show <id> | cancel <id>\n")
        return done(64)

    # -- telegram --
    def tg_api(self, method, _timeout=20, _retries=5, **params):
        tg = self.cfg.get("telegram") or {}
        token = tg.get("bot_token")
        if not token:
            return None
        data = urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items()}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
        for attempt in range(_retries):
            try:
                with urllib.request.urlopen(req, timeout=_timeout) as resp:
                    return json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                desc = ""
                try:
                    desc = str(json.loads(e.read().decode()).get("description", ""))[:200]
                except Exception:
                    pass
                if e.code != 429 and e.code < 500:
                    log(f"telegram {method}: HTTP {e.code} {desc}")
                    return {"ok": False, "error_code": e.code, "description": desc}
                err = f"HTTP {e.code}"
            except Exception as e:
                # never log the exception text: urllib may echo the request URL (token) in it
                err = type(e).__name__
            if attempt + 1 == _retries:
                log(f"telegram {method} failed after {_retries} tries: {err}")
            time.sleep(1.5 * (attempt + 1))
        return None

    def notify(self, event, text, key=None, min_interval=0, buttons=None, reply_to=None):
        tg = self.cfg.get("telegram") or {}
        if not tg.get("bot_token") or not tg.get("chat_id"):
            return None
        if event in (tg.get("mute") or []):
            return None
        if key and min_interval:
            last = self.last_notify.get(key, 0)
            if time.time() - last < min_interval:
                return None
            self.last_notify[key] = time.time()
        params = {"chat_id": tg["chat_id"], "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if reply_to:
            params["reply_to_message_id"] = reply_to
        if buttons and tg.get("actions", True):
            params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        res = self.tg_api("sendMessage", **params)
        if res and not res.get("ok") and res.get("error_code") == 400:
            # HTML did not parse or the text is too long: deliver it plain rather than not at all
            params["text"] = html.unescape(re.sub(r"<[^>]+>", "", text))[:4000]   # tags first, then entities: a literal <x> in a command survives
            params.pop("parse_mode", None)
            params.pop("reply_to_message_id", None)
            res = self.tg_api("sendMessage", **params)
        try:
            return res["result"]["message_id"]
        except Exception:
            return None

    def tg_update(self, rid, line):
        """Record a decision on the request's own Telegram message: buttons gone, outcome appended."""
        tg = self.cfg.get("telegram") or {}
        entry = self.tg_msgs.get(rid)
        if not tg.get("chat_id") or not tg.get("bot_token"):
            return
        if not entry:
            threading.Thread(target=self.notify, args=("approval", f"#{rid} · {line}"), daemon=True).start()
            return
        mid, text = entry

        def work():
            new = text.split("\n\n<a href=")[0] + "\n\n" + line
            res = self.tg_api("editMessageText", chat_id=tg["chat_id"], message_id=mid, text=new,
                              parse_mode="HTML", disable_web_page_preview=True, reply_markup={"inline_keyboard": []})
            if not res or not res.get("ok"):
                self.tg_api("sendMessage", chat_id=tg["chat_id"], text=f"#{rid} · {line}", parse_mode="HTML", reply_to_message_id=mid)
        threading.Thread(target=work, daemon=True).start()

    def tg_client_update(self, nid, line):
        """Record the decision on the node's own Telegram prompt (buttons gone), or announce it if none was sent."""
        tg = self.cfg.get("telegram") or {}
        with self.client_lock:
            entry = self.client_msg.pop(nid, None)
        if not entry:
            self.notify("client", f"{line}\n<b>Node</b> {self.client_label(nid)}")
            return
        if not tg.get("chat_id"):
            return
        mid, text = entry

        def work():
            new = text.split("\n\n<a href=")[0] + "\n\n" + line
            res = self.tg_api("editMessageText", chat_id=tg["chat_id"], message_id=mid, text=new,
                              parse_mode="HTML", disable_web_page_preview=True, reply_markup={"inline_keyboard": []})
            if not res or not res.get("ok"):
                self.tg_api("sendMessage", chat_id=tg["chat_id"], text=line, parse_mode="HTML", reply_to_message_id=mid)
        threading.Thread(target=work, daemon=True).start()

    def tg_action(self, data, by):
        """Apply a button press. Buttons carry the request nonce so a forged or stale button does nothing."""
        parts = data.split(":")
        if parts[0] in ("allowclient", "denyclient") and len(parts) == 2:
            # the nonce alone names the node (a node id does not fit Telegram's 64-byte callback data);
            # taking it out under the lock makes the first press the only one that counts
            with self.client_lock:
                nid = next((k for k, v in self.client_nonce.items() if hmac.compare_digest(v, parts[1])), None)
                if nid:
                    self.client_nonce.pop(nid, None)
            if not nid:
                log(f"telegram: client button nonce mismatch from {by}")
                return False, "button does not match a waiting node (stale, forged or already answered)"
            return self.decide_client(nid, parts[0] == "allowclient", by)
        if parts[0] in ("approve", "deny") and len(parts) == 3 and parts[1].isdecimal() and len(parts[1]) <= 12:
            r = self.store.get(int(parts[1]), blobs=False)
            if not r or not r.get("nonce"):
                return False, "no such request"
            if not hmac.compare_digest(r["nonce"], parts[2]):
                log(f"telegram: button nonce mismatch for #{parts[1]} from {by}")
                return False, "button does not match the request (stale or forged)"
            return self.approve(r["id"], by) if parts[0] == "approve" else self.deny(r["id"], by)
        if parts[0] in ("pause", "resume"):
            if len(parts) != 2 or not hmac.compare_digest(self.tg_nonce, parts[1]):
                return False, "button expired (daemon restarted); use ghgatectl"
            self.set_paused(parts[0] == "pause", by, "via telegram")
            return True, "gateway " + ("paused" if parts[0] == "pause" else "resumed")
        return False, "unknown action"

    def tg_approvers(self):
        """Telegram user ids whose button presses count, from the current config (a private chat's id is its user's)."""
        tg = self.cfg.get("telegram") or {}
        approvers = set(str(x) for x in (tg.get("approver_ids") or []))
        chat = str(tg.get("chat_id", ""))
        if not approvers and chat.isdigit():
            approvers = {chat}
        return approvers

    def tg_poll_loop(self):
        offset = None
        state = None
        while True:
            # read the config every round, so `ghgatectl reload` changes the bot, the chat and the approvers
            tg = self.cfg.get("telegram") or {}
            approvers = self.tg_approvers()
            if not tg.get("bot_token") or not tg.get("actions", True) or not approvers:
                if state != "off":
                    log("telegram actions off: no bot token, actions disabled, or a group chat without approver_ids")
                    state = "off"
                time.sleep(10)
                continue
            if state != "on":
                self.tg_api("deleteWebhook")
                log(f"telegram: polling for button presses, approvers={sorted(approvers)}")
                state = "on"
            params = {"timeout": 50, "allowed_updates": ["callback_query", "message"]}
            if offset is not None:
                params["offset"] = offset
            res = self.tg_api("getUpdates", _timeout=65, _retries=1, **params)
            if not res or not res.get("ok"):
                time.sleep(10)
                continue
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                cq = upd.get("callback_query")
                m = upd.get("message")
                if m and not cq:
                    uid = str((m.get("from") or {}).get("id"))
                    if uid in approvers and str((m.get("chat") or {}).get("id", "")) == str(tg.get("chat_id", "")):
                        who = (m.get("from") or {}).get("username") or uid
                        if self.tg_reply(m, f"telegram:{who}"):
                            self.tg_api("sendMessage", chat_id=tg["chat_id"], text="↩️ answer delivered",
                                        reply_to_message_id=m.get("message_id"))
                    continue
                if not cq:
                    continue
                uid = str(cq.get("from", {}).get("id"))
                who = cq.get("from", {}).get("username") or cq.get("from", {}).get("first_name") or uid
                data = str(cq.get("data", ""))[:64]
                chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
                if uid not in approvers or chat != str(tg.get("chat_id", "")):
                    self.tg_api("answerCallbackQuery", callback_query_id=cq["id"], text="not allowed", show_alert=True)
                    log(f"telegram: ignored callback from {uid} ({who}) in chat {chat}: {data}")
                    continue
                try:
                    ok, why = self.tg_action(data, f"telegram:{who}")
                except Exception as e:
                    ok, why = False, f"error: {type(e).__name__}"
                self.tg_api("answerCallbackQuery", callback_query_id=cq["id"], text=why, show_alert=not ok)

    # -- admin --
    def admin(self, cmd, by="ctl"):
        op = cmd.get("op")
        if op == "status":
            info = self.setting("paused_info") or {}
            return {"paused": self.paused, "paused_info": info, "account": self.account, "gh_problem": self.gh_problem,
                    "pending": self.rows(100, "queued"), "unknown": self.rows(100, "unknown"), "ui": self.ui_urls,
                    "clients": self.clients_view(), "db_bytes": self.db_size(),
                    "db_cap_mb": float(self.cfg.get("max_db_mb") or 0), "policy_version": policy.policy_version(self.policy())}
        if op == "pending":
            return {"pending": self.rows(100, "queued")}
        if op == "history":
            return {"rows": self.rows(min(int(cmd.get("n", 50)), 1000))}
        if op == "calls":
            status = str(cmd.get("status") or "")
            if status and status not in STATES:
                return {"error": "bad status"}
            try:
                offset, limit = max(0, int(cmd.get("offset") or 0)), max(1, min(int(cmd.get("limit") or 50), 100))
            except (TypeError, ValueError):
                return {"error": "bad offset/limit"}
            return self.search(str(cmd.get("q") or "")[:200], status, str(cmd.get("repo") or "")[:120], offset, limit)
        if op == "show":
            r = self.row(int(cmd["id"]))
            if not r:
                return {"error": "no such request"}
            out = b"".join(d for _, d in unpack_frames(r.get("output") or b""))
            v = self.view(r)
            v["output_text"] = "[evicted to keep the database under its size cap]" if r.get("evicted") else out.decode("utf-8", "replace")
            v["inputs"] = [{"ref": ref, "name": name, "size": len(data)} for ref, (name, data) in self.store.files(r["id"]).items()]
            if v.get("receipt"):
                v["receipt_valid"] = self.receipt_valid(v["receipt"])
            return {"request": v}
        if op == "approve":
            ok, why = self.approve(int(cmd["id"]), cmd.get("by", by), cmd.get("from_ip"), cmd.get("digest"))
            return {"ok": ok, "msg": why}
        if op == "deny":
            ok, why = self.deny(int(cmd["id"]), cmd.get("by", by), cmd.get("reason", ""))
            return {"ok": ok, "msg": why}
        if op == "cancel":
            ok, why = self.cancel(int(cmd["id"]), cmd.get("by", by), reason=cmd.get("reason", ""))
            return {"ok": ok, "msg": why}
        if op == "reconcile":
            ok, why = self.reconcile(int(cmd["id"]), str(cmd.get("outcome") or ""), cmd.get("by", by), str(cmd.get("note") or "")[:300])
            return {"ok": ok, "msg": why}
        if op == "retry":
            ok, why = self.retry(int(cmd["id"]), cmd.get("by", by))
            return {"ok": ok, "msg": why}
        if op in ("suspend", "unsuspend"):
            ok, why = (self.suspend if op == "suspend" else self.unsuspend)(str(cmd.get("name") or ""), cmd.get("by", by))
            return {"ok": ok, "msg": why, "suspended": self.suspended_addresses()}
        if op == "suspended":
            return {"suspended": self.suspended_addresses()}
        if op == "receipt":
            r = self.store.get(int(cmd["id"]), blobs=False)
            if not r or not r.get("receipt"):
                return {"error": "no receipt for that request (only writes that ran have one)"}
            return {**r["receipt"], "gate_key": self.signer.public()}
        if op == "receipts_for":
            return {"receipts": self.receipts_for(self.resolve_caller(str(cmd.get("worker") or "")),
                                                  [str(x) for x in cmd.get("shas") or []][:2000])}
        if op == "audit":
            return {"entries": self.store.audit_entries(int(cmd.get("after") or 0), int(cmd.get("limit") or 0) or None),
                    "gate_key": self.signer.public()}
        if op == "gate_key":
            return {"gate_key": self.signer.public()}
        if op == "signing_key":
            path = self.signer.worker_key(str(cmd.get("name") or ""), create=False)
            return {"key": signing.pubkey(path)} if path else {"error": "no signing key for that worker (enroll it)"}
        if op == "pause":
            self.set_paused(True, cmd.get("by", by), cmd.get("reason", ""))
            self.notify("pause", f"⏸ <b>Gateway paused</b>\n<b>By</b> {html.escape(cmd.get('by', by))}"
                                 + (f"\n<b>Reason</b> {html.escape(cmd['reason'])}" if cmd.get("reason") else "")
                                 + "\nEvery gh call is rejected until resumed.",
                        buttons=[[("▶️ Resume", f"resume:{self.tg_nonce}")]])
            return {"ok": True, "paused": True}
        if op == "resume":
            self.set_paused(False, cmd.get("by", by), "")
            self.notify("pause", f"▶️ <b>Gateway resumed</b>\n<b>By</b> {html.escape(cmd.get('by', by))}")
            return {"ok": True, "paused": False}
        if op == "policy":
            return {"policy": self.policy()}
        if op == "set_policy":
            try:
                pol = self.save_policy(cmd["policy"], cmd.get("by", by))
            except (ValueError, TypeError, AttributeError) as e:
                return {"error": str(e)}
            log(f"policy updated by {cmd.get('by', by)}")
            return {"ok": True, "policy": pol}
        if op == "set_repo":
            pol = dict(self.policy())
            repos = dict(pol["repos"])
            if cmd.get("remove"):
                repos.pop(cmd["repo"], None)
            else:
                repos[cmd["repo"]] = {"reads": cmd.get("reads", "auto"), "writes": cmd.get("writes", "approve")}
            pol["repos"] = repos
            try:
                pol = self.save_policy(pol, cmd.get("by", by))
            except ValueError as e:
                return {"error": str(e)}
            return {"ok": True, "policy": pol}
        if op == "clients":
            return {"clients": self.clients_view()}
        if op in ("allow_client", "deny_client"):
            ok, why = self.decide_client(str(cmd.get("node")), op == "allow_client", cmd.get("by", by))
            return {"ok": ok, "msg": why, "clients": self.clients_view()}
        if op == "enroll":
            ok, why = self.enroll(str(cmd.get("name") or ""), str(cmd.get("pubkey") or ""), cmd.get("by", by))
            return {"ok": ok, "msg": why}
        if op == "revoke":
            ok, why = self.revoke(str(cmd.get("name") or ""), cmd.get("by", by))
            return {"ok": ok, "msg": why}
        if op == "forget_client":
            ok = self.forget_client(str(cmd.get("node")))
            return {"ok": ok, "msg": "forgotten" if ok else "unknown node", "clients": self.clients_view()}
        if op == "set_password":
            h = str(cmd.get("hash", ""))
            if not h.startswith("pbkdf2$") or h.count("$") != 2:
                return {"error": "bad hash"}
            self.set_password_hash(h, cmd.get("by", by))
            return {"ok": True}
        if op == "clear_password":
            self.clear_password(cmd.get("by", by))
            return {"ok": True, "setup_code": self.setup_code, "legacy_in_config": bool(load_config().get("ui_password_hash"))}
        if op == "reload":
            self.cfg = load_config()
            return {"ok": True}
        return {"error": f"unknown op {op}"}

    # -- servers --
    def serve_unix(self, path, handler, mode, gid=None):
        if os.path.exists(path):
            os.unlink(path)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        if gid is not None:
            os.chown(path, -1, gid)
        os.chmod(path, mode)
        s.listen(32)
        log(f"listening on {path}")
        while True:
            conn, _ = s.accept()
            threading.Thread(target=self._wrap, args=(handler, conn), daemon=True).start()

    def _wrap(self, handler, conn):
        try:
            handler(conn)
        except Exception as e:
            log(f"handler error: {e!r}")
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def handle_admin(self, conn):
        msg = recv_msg(conn)
        res = self.admin(msg)
        data = json.dumps(res).encode()
        conn.sendall(struct.pack("!I", len(data)) + data)

    def tailscale_addrs(self):
        """This node's tailnet addresses, from the tailscale CLI (works inside the sandbox)."""
        try:
            out = subprocess.run(["tailscale", "ip"], capture_output=True, text=True, timeout=5).stdout
            return [a for a in out.split() if in_tailnet(a)]
        except Exception as e:
            log(f"tailscale ip failed: {e!r}")
            return []

    def serve_http(self):
        bind = self.cfg.get("ui_bind")
        port = int(self.cfg.get("ui_port", 8484))
        if bind == "tailscale":
            addrs = []
            while not addrs:
                addrs = self.tailscale_addrs()
                if not addrs:
                    log("waiting for tailscale0 address to bind the UI")
                    time.sleep(5)
        else:
            addrs = bind if isinstance(bind, list) else [bind]
        gw = self
        for addr in addrs:
            fam = socket.AF_INET6 if ":" in addr else socket.AF_INET

            class Srv(ThreadingHTTPServer):
                address_family = fam
                daemon_threads = True
                allow_reuse_address = True

            srv = Srv((addr, port), lambda *a, **k: UIHandler(gw, *a, **k))
            url = f"http://[{addr}]:{port}" if ":" in addr else f"http://{addr}:{port}"
            self.ui_urls.append(url)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            log(f"UI on {url}")
        self.announce_setup()

    def fetch_account(self):
        try:
            tmp = tempfile.mkdtemp(prefix="ghgate-acct-")
            r = subprocess.run(["gh", "api", "user", "--jq", ".login"], env=self.gh_env({}, tmp), cwd=tmp,
                               capture_output=True, text=True, timeout=30)
            shutil.rmtree(tmp, ignore_errors=True)
            self.account = r.stdout.strip() or f"(gh error: {r.stderr.strip()[:80]})"
        except Exception as e:
            self.account = f"(error: {e})"
        log(f"gh account: {self.account}")

    def check_gh(self):
        """Refuse every gh operation when the installed gh is not the release family the operation tables were checked against."""
        try:
            out = subprocess.run(["gh", "--version"], capture_output=True, text=True, timeout=10, env={"PATH": "/usr/local/bin:/usr/bin:/bin"}).stdout
            m = re.search(r"gh version (\d+)\.(\d+)\.(\d+)", out)
            ver = ".".join(m.groups()) if m else "?"
        except (OSError, subprocess.TimeoutExpired):
            ver = "?"
        family = ".".join(ver.split(".")[:2])
        self.gh_problem = None if family == ops.GH_VERSION else (
            f"gh {ver} on the gate is not the pinned {ops.GH_VERSION} release; check gate/ops.py against it "
            "(gate/check_gh_flags.py) and move GH_VERSION")
        log(f"gh {ver}" + (f": {self.gh_problem}" if self.gh_problem else " (pinned release)"))

    def run(self):
        import grp
        try:
            gid = grp.getgrnam("ghclient").gr_gid
        except KeyError:
            gid = None
        threading.Thread(target=self.serve_unix, args=(CLIENT_SOCK, self.handle_client, 0o660, gid), daemon=True).start()
        threading.Thread(target=self.serve_unix, args=(ADMIN_SOCK, self.handle_admin, 0o660), daemon=True).start()
        threading.Thread(target=self.expire_loop, daemon=True).start()
        threading.Thread(target=self.tg_poll_loop, daemon=True).start()
        threading.Thread(target=self.fetch_account, daemon=True).start()
        self.check_gh()
        self.write_suspended()
        self.serve_http()
        while True:
            time.sleep(3600)


# ---- web UI ----------------------------------------------------------------------

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
}


STATIC_FILES = {
    "/": ("ui.html", "text/html; charset=utf-8"),
    "/calls": ("calls.html", "text/html; charset=utf-8"),
    "/ui.js": ("ui.js", "text/javascript; charset=utf-8"),
    "/ui.css": ("ui.css", "text/css; charset=utf-8"),
}


class UIHandler(BaseHTTPRequestHandler):
    server_version = "ghgate"
    sys_version = ""
    timeout = 30

    def __init__(self, gw, *a, **k):
        self.gw = gw
        super().__init__(*a, **k)

    def log_message(self, fmt, *args):
        pass

    def client_ip(self):
        ip = self.client_address[0]
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        return ip

    def _send(self, code, ctype, data):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, "application/json", json.dumps(obj).encode())

    def session(self):
        c = http_cookies.SimpleCookie(self.headers.get("Cookie", ""))
        tok = c["ghgate"].value if "ghgate" in c else None
        s = self.gw.sessions.get(tok)
        if not s or s["exp"] < time.time():
            return None
        if s["ip"] != self.client_ip():
            return None
        return s

    def allowed(self):
        """(ok, why): tailnet or loopback only, optional allow-list, never a gh client node."""
        allowed = self.gw.cfg.get("ui_allowed_ips") or []
        ip = self.client_ip()
        if allowed and ip not in allowed:
            return False, "forbidden"
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False, "forbidden"
        if not (a.is_loopback or in_tailnet(ip)):
            return False, "forbidden"
        if not self.gw.cfg.get("allow_self_approval"):
            nid = self.gw.node_of(ip)
            if self.gw.is_client_node(ip):
                return False, "this host is a gh client of the gateway, not an operator"
            if in_tailnet(ip) and nid.startswith("ip:"):
                # without the node identity a gh client could not be told apart from an operator: fail closed
                return False, "tailscale node identity unavailable for this address right now; retry"
        return True, ""

    def do_GET(self):
        ok, why = self.allowed()
        if not ok:
            return self._json(403, {"error": why})
        url = urllib.parse.urlparse(self.path)
        path = url.path
        if path in STATIC_FILES:
            name, ctype = STATIC_FILES[path]
            with open(os.path.join(LIB_DIR, name), "rb") as f:
                return self._send(200, ctype, f.read())
        if path == "/api/calls":
            if not self.session():
                return self._json(401, {"error": "login required"})
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query, max_num_fields=10).items()}
            res = self.gw.admin({"op": "calls", "q": qs.get("q", ""), "status": qs.get("status", ""),
                                 "repo": qs.get("repo", ""), "offset": qs.get("offset", 0), "limit": qs.get("limit", 50)})
            return self._json(400 if "error" in res else 200, res)
        if path == "/api/state":
            cfg = load_config()
            if not self.gw.password_hash():
                self.gw.announce_setup()
                return self._json(200, {"auth": "unset"})
            if not self.session():
                return self._json(200, {"auth": "required"})
            info = self.gw.setting("paused_info") or {}
            me = self.gw.node_of(self.client_ip())
            pending = self.gw.rows(100, "queued")
            for r in pending:
                nodes = (self.gw.clients.get(r.get("caller") or "") or {}).get("nodes") or []
                r["self"] = me in nodes or self.gw.node_of(r.get("source") or "") == me
            return self._json(200, {
                "auth": "ok", "me": self.client_ip(), "paused": self.gw.paused, "paused_info": info,
                "account": self.gw.account, "pending": pending, "inbox": self.gw.inbox(),
                "recent": self.gw.rows(20), "policy": self.gw.policy(),
                "allow_self_approval": bool(cfg.get("allow_self_approval")),
                "clients": self.gw.clients_view(), "db_bytes": self.gw.db_size(),
                "db_cap_mb": float(self.gw.cfg.get("max_db_mb") or 0),
                "now": time.time(), "ui": self.gw.ui_urls,
            })
        if path.startswith("/api/request/"):
            if not self.session():
                return self._json(401, {"error": "login required"})
            try:
                rid = int(path.rsplit("/", 1)[1])
            except ValueError:
                return self._json(400, {"error": "bad id"})
            res = self.gw.admin({"op": "show", "id": rid})
            return self._json(200, res)
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        ok, why = self.allowed()
        if not ok:
            return self._json(403, {"error": why})
        if self.headers.get("X-Ghgate") != "1":
            return self._json(400, {"error": "missing header"})
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._json(400, {"error": "json only"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "bad length"})
        if n < 0 or n > 1_000_000:
            return self._json(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(n).decode() or "{}")
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return self._json(400, {"error": "bad json"})
        path = urllib.parse.urlparse(self.path).path
        ip = self.client_ip()
        if path in ("/api/login", "/api/setup"):
            with self.gw.login_lock:   # attempts are counted and verified one at a time
                return self.auth_post(path, body, ip)
        s = self.session()
        if not s:
            return self._json(401, {"error": "login required"})
        return self.admin_post(path, body, ip)

    def auth_post(self, path, body, ip):
        now = time.time()
        fails = [t for t in self.gw.login_fail.get(ip, []) if now - t < 600]
        total = sum(1 for ts in self.gw.login_fail.values() for t in ts if now - t < 600)
        if len(fails) >= 8 or total >= 30:
            return self._json(429, {"error": "too many attempts, wait 10 minutes"})
        # the attempt counts from here, whatever happens to it
        fails.append(now)
        self.gw.login_fail[ip] = fails
        stored = self.gw.password_hash()
        password = str(body.get("password", ""))[:256]
        if path == "/api/setup":
            if stored:
                return self._json(409, {"error": "a password is already set; log in"})
            code = str(body.get("code", "")).strip().upper()[:32]
            expected = self.gw.announce_setup() or ""
            if not code or not hmac.compare_digest(code, expected):
                log(f"ui setup: wrong setup code from {ip} ({self.gw.node_of(ip)})")
                self.gw.notify("setup", f"⚠️ <b>Wrong UI setup code</b> from {html.escape(ip)} ({html.escape(self.gw.node_of(ip))})",
                               key="setup-fail", min_interval=600)
                time.sleep(1)
                return self._json(401, {"error": "wrong setup code"})
            if len(password) < 8:
                return self._json(400, {"error": "password needs at least 8 characters"})
            self.gw.set_password_hash(hash_password(password), f"ui:{ip}")
            self.gw.notify("setup", f"🔑 <b>UI password set</b> from {html.escape(ip)} ({html.escape(self.gw.node_of(ip))})")
        elif not stored or not verify_password(password, stored):
            time.sleep(1)
            return self._json(401, {"error": "wrong password"})
        self.gw.login_fail.pop(ip, None)
        tok = secrets.token_urlsafe(32)
        self.gw.sessions[tok] = {"ip": ip, "exp": now + 12 * 3600}
        log(f"ui login from {ip} ({self.gw.node_of(ip)})")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", f"ghgate={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={12 * 3600}")
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')
        return

    def admin_post(self, path, body, ip):
        by = f"ui:{ip}"
        if path == "/api/logout":
            c = http_cookies.SimpleCookie(self.headers.get("Cookie", ""))
            self.gw.sessions.pop(c["ghgate"].value if "ghgate" in c else None, None)
            return self._json(200, {"ok": True})
        try:
            rid = int(body.get("id", 0))
        except (TypeError, ValueError):
            return self._json(400, {"error": "bad id"})
        if path == "/api/approve":
            digest = str(body.get("digest") or "")[:64]
            return self._json(200, self.gw.admin({"op": "approve", "id": rid, "by": by, "from_ip": ip, "digest": digest}))
        if path == "/api/deny":
            return self._json(200, self.gw.admin({"op": "deny", "id": rid, "by": by, "reason": str(body.get("reason", ""))[:200]}))
        if path == "/api/cancel":
            return self._json(200, self.gw.admin({"op": "cancel", "id": rid, "by": by}))
        if path == "/api/client":
            action = body.get("action")
            node = str(body.get("node", ""))[:200]
            if action in ("suspend", "resume"):
                return self._json(200, self.gw.admin({"op": "suspend" if action == "suspend" else "unsuspend", "name": node, "by": by}))
            if action not in ("allow", "deny", "forget"):
                return self._json(400, {"error": "bad action"})
            return self._json(200, self.gw.admin({"op": f"{action}_client", "node": node, "by": by}))
        if path == "/api/reconcile":
            return self._json(200, self.gw.admin({"op": "reconcile", "id": rid, "by": by, "outcome": str(body.get("outcome") or ""),
                                                  "note": str(body.get("note") or "")[:300]}))
        if path == "/api/retry":
            return self._json(200, self.gw.admin({"op": "retry", "id": rid, "by": by}))
        if path == "/api/pause":
            op = "pause" if body.get("paused") else "resume"
            return self._json(200, self.gw.admin({"op": op, "by": by, "reason": str(body.get("reason", ""))[:200]}))
        if path == "/api/policy":
            return self._json(200, self.gw.admin({"op": "set_policy", "policy": body.get("policy"), "by": by}))
        return self._json(404, {"error": "not found"})


if __name__ == "__main__":
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(RUN_DIR, exist_ok=True)
    Gateway().run()
