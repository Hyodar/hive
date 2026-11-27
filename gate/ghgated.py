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
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import policy  # noqa: E402

CONFIG_PATH = os.environ.get("GHGATE_CONFIG", "/etc/ghgate/config.json")
STATE_DIR = os.environ.get("STATE_DIRECTORY", "/var/lib/ghgate")
RUN_DIR = os.environ.get("RUNTIME_DIRECTORY", "/run/ghgate")
LIB_DIR = os.path.dirname(os.path.abspath(__file__))
CLIENT_SOCK = os.path.join(RUN_DIR, "client.sock")
ADMIN_SOCK = os.path.join(RUN_DIR, "admin.sock")
DB_PATH = os.path.join(STATE_DIR, "ghgate.db")
POLICY_PATH = os.path.join(STATE_DIR, "policy.json")
GH_CONFIG_DIR = os.path.join(STATE_DIR, "gh")

F_OUT, F_ERR, F_EXIT = 1, 2, 3
EXIT_PENDING, EXIT_BLOCKED, EXIT_PAUSED = 75, 77, 75
MAX_STDIN = 8 * 1024 * 1024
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


# ---- stored blobs: zlib since 2026-11-07 (rows with enc=0 are raw) ----------------

def printable(s):
    """s with control characters shown as escapes, so a command reads the same on Telegram, the UI and the log."""
    return "".join(c if c >= " " and c != "\x7f" else f"\\x{ord(c):02x}" for c in s)


def zpack(b):
    return zlib.compress(b, 6) if b else b


def zunpack(b, enc):
    return zlib.decompress(b) if (b and enc) else b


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
    if n > MAX_STDIN * 4 // 3 + 1024 * 1024:
        raise ValueError("message too large")
    return json.loads(recv_exact(sock, n).decode())


# ---- run registry ----------------------------------------------------------------

class Run:
    def __init__(self, rid, req):
        self.id = rid
        self.req = req              # dict: argv, exec_argv, op, kind, repo, hints, stdin, source, ...
        self.status = "pending"     # pending|running|done|denied|expired|cancelled|blocked|paused
        self.decision = None
        self.decided_by = None
        self.exit_code = None
        self.frames = []
        self.stored = 0
        self.truncated = False
        self.subs = []
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.created = time.time()
        self.tg_msg = None
        self.tg_text = None
        self.nonce = secrets.token_urlsafe(8)   # ties Telegram buttons to this exact request
        self.proc = None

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
            self.status = "done"
            for q in self.subs:
                try:
                    q.put_nowait((F_EXIT, bytes([code & 0xFF])))
                except queue.Full:
                    q.dropped = True
            self.subs = []
            self.cond.notify_all()

    def attach(self):
        with self.lock:
            q = queue.Queue(maxsize=SUB_QUEUE_FRAMES)
            q.dropped = False
            replay = list(self.frames)
            if self.status == "done":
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
        self.runs = {}
        self.runs_lock = threading.Lock()
        self.db_lock = threading.Lock()
        self.db = sqlite3.connect(DB_PATH, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at REAL, decided_at REAL, finished_at REAL,
            status TEXT, decision TEXT, decided_by TEXT, reason TEXT,
            op TEXT, kind TEXT, repo TEXT, argv TEXT, exec_argv TEXT, detail TEXT,
            source TEXT, host TEXT, hints TEXT,
            stdin BLOB, stdin_len INTEGER,
            exit_code INTEGER, output BLOB, output_truncated INTEGER DEFAULT 0)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)""")
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(requests)")}
        for col, decl in (("enc", "INTEGER DEFAULT 0"), ("evicted", "INTEGER DEFAULT 0"), ("caller", "TEXT DEFAULT ''")):
            if col not in cols:
                self.db.execute(f"ALTER TABLE requests ADD COLUMN {col} {decl}")
        self.db.commit()
        if self.db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
            # incremental vacuum lets the size cap actually return pages to the OS; switching needs one VACUUM
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self.db.execute("VACUUM")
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
        self._load_pending()

    # -- settings / policy --
    def setting(self, key, default=None):
        with self.db_lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.db_lock:
            self.db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, json.dumps(value)))
            self.db.commit()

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

    def save_policy(self, pol):
        pol = policy.validate_policy(pol)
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
        return True, f"{cid} revoked, {voided} pending requests cancelled"

    def void_pending(self, cid, by, reason):
        with self.runs_lock:
            mine = [r.id for r in self.runs.values() if r.status == "pending" and r.req.get("caller") == cid]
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

    # -- db --
    def _load_pending(self):
        """Requests left pending by a previous daemon instance are expired."""
        with self.db_lock:
            self.db.execute("UPDATE requests SET status='expired', decision='expired', reason='daemon restarted', finished_at=? WHERE status IN ('pending','running')", (time.time(),))
            self.db.commit()

    def insert_request(self, req, status, decision, reason):
        # blocked and paused calls never run, so their stdin is not kept; the rest is capped (the run gets all of it)
        keep = req["stdin"] if req.get("stdin") and status not in ("blocked", "paused") and not req.get("stdin_sensitive") else None
        stdin_store = zpack(keep[:MAX_STORED_STDIN]) if keep else None
        with self.db_lock:
            cur = self.db.execute(
                """INSERT INTO requests(created_at,status,decision,reason,op,kind,repo,argv,exec_argv,detail,source,host,hints,stdin,stdin_len,enc,caller)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                (time.time(), status, decision, reason, req["op"], req["kind"], req["repo"],
                 json.dumps(req["argv_disp"]), json.dumps(req["exec_disp"]), req.get("detail", ""),
                 req["source"], req["host"], json.dumps(req["hints"]),
                 stdin_store, len(req["stdin"] or b""), req.get("caller", "")))
            self.db.commit()
            return cur.lastrowid

    def update_request(self, rid, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.db_lock:
            self.db.execute(f"UPDATE requests SET {cols} WHERE id=?", (*fields.values(), rid))
            self.db.commit()

    def row(self, rid):
        with self.db_lock:
            self.db.row_factory = sqlite3.Row
            r = self.db.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
            self.db.row_factory = None
        if not r:
            return None
        d = dict(r)
        d["output"] = zunpack(d.get("output"), d.get("enc"))
        d["stdin"] = zunpack(d.get("stdin"), d.get("enc"))
        return d

    def rows(self, limit=50, status=None):
        with self.db_lock:
            self.db.row_factory = sqlite3.Row
            if status:
                rs = self.db.execute("SELECT * FROM requests WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit)).fetchall()
            else:
                rs = self.db.execute("SELECT * FROM requests ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            self.db.row_factory = None
        return self._dicts(rs)

    SEARCH_COLS = ("exec_argv", "argv", "repo", "op", "reason", "decided_by", "host", "source", "detail", "caller")

    def search(self, q="", status="", repo="", offset=0, limit=50):
        """Paginated history: free text over the command and its metadata, exact status, exact repo."""
        where, args = [], []
        if status:
            where.append("status=?")
            args.append(status)
        if repo:
            where.append("lower(repo)=?")
            args.append(repo.lower())
        if q:
            like = "%" + q.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            where.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '!'" for c in self.SEARCH_COLS) + " OR id=?)")
            num = q.lstrip("#")
            args += [like] * len(self.SEARCH_COLS) + [int(num) if num.isdecimal() and num.isascii() and len(num) <= 9 else -1]
        sql = (" WHERE " + " AND ".join(where)) if where else ""
        with self.db_lock:
            total = self.db.execute(f"SELECT count(*) FROM requests{sql}", args).fetchone()[0]
            self.db.row_factory = sqlite3.Row
            rs = self.db.execute(f"SELECT * FROM requests{sql} ORDER BY id DESC LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
            self.db.row_factory = None
        return {"rows": self._dicts(rs), "total": total, "offset": offset, "limit": limit}

    def _dicts(self, rs):
        out = []
        for r in rs:
            d = dict(r)
            d.pop("stdin", None)
            d.pop("output", None)
            d["argv"] = json.loads(d["argv"])
            d["exec_argv"] = json.loads(d["exec_argv"]) if d.get("exec_argv") else d["argv"]
            d["hints"] = json.loads(d["hints"]) if d.get("hints") else {}
            d["cmdline"] = "gh " + " ".join(shlex.quote(a) for a in d["exec_argv"])
            out.append(d)
        return out

    def prune(self):
        days = int(self.cfg.get("retention_days") or 0)
        if days > 0:
            with self.db_lock:
                n = self.db.execute("DELETE FROM requests WHERE created_at < ? AND status NOT IN ('pending','running')",
                                    (time.time() - days * 86400,)).rowcount
                self.db.commit()
            if n:
                log(f"pruned {n} requests older than {days} days")
        cap = int(float(self.cfg.get("max_db_mb") or 0) * 1024 * 1024)
        if cap > 0:
            self.enforce_db_cap(cap)
        with self.db_lock:
            try:
                self.db.execute("PRAGMA incremental_vacuum")
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as e:
                log(f"vacuum/checkpoint failed: {e}")

    def db_used(self):
        """Bytes of live pages (freed pages are returned to the OS by the next incremental vacuum)."""
        with self.db_lock:
            pc = self.db.execute("PRAGMA page_count").fetchone()[0]
            fl = self.db.execute("PRAGMA freelist_count").fetchone()[0]
            ps = self.db.execute("PRAGMA page_size").fetchone()[0]
        return (pc - fl) * ps

    def db_size(self):
        """Bytes on disk: main file plus the write-ahead log."""
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += os.stat(DB_PATH + suffix).st_size
            except OSError:
                pass
        return total

    def enforce_db_cap(self, cap):
        """Keep live data under max_db_mb: the oldest stored outputs/stdins go first (audit rows stay),
        whole rows only if that is not enough. Shrinks to 90 % of the cap so this runs rarely."""
        if self.db_used() <= cap:
            return
        target = int(cap * 0.9)
        evicted = deleted = 0
        while self.db_used() > target:
            with self.db_lock:
                n = self.db.execute("""UPDATE requests SET output=NULL, stdin=NULL, evicted=1 WHERE id IN (
                                         SELECT id FROM requests WHERE evicted=0 AND status NOT IN ('pending','running')
                                         AND (output IS NOT NULL OR stdin IS NOT NULL) ORDER BY id LIMIT 200)""").rowcount
                self.db.commit()
            evicted += n
            if n == 0:
                break
        while self.db_used() > target:
            with self.db_lock:
                n = self.db.execute("""DELETE FROM requests WHERE id IN (
                                         SELECT id FROM requests WHERE status NOT IN ('pending','running') ORDER BY id LIMIT 500)""").rowcount
                self.db.commit()
            deleted += n
            if n == 0:
                break
        log(f"database over {cap >> 20} MB: evicted stored output of {evicted} requests, deleted {deleted} requests")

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
        with self.runs_lock:
            return sum(1 for r in self.runs.values() if r.status == "pending" and r.req.get("caller") == cid)

    @staticmethod
    def owns(cid, row):
        """Whether caller `cid` made the request `row`."""
        return bool(cid) and row.get("caller") == cid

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
            wait_s = max(0, min(int(msg.get("wait", 100)), 3600))
        except Exception as e:
            return fail(f"bad request: {e}")
        if stdin is not None and len(stdin) > MAX_STDIN:
            return fail("stdin too large")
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

        c = policy.classify(argv, hints, stdin)
        exec_argv = c.exec_argv or argv
        req = {"argv": argv, "exec_argv": exec_argv, "argv_disp": [printable(a) for a in policy.redact(argv)],
               "exec_disp": [printable(a) for a in policy.redact(exec_argv)], "op": c.op, "kind": c.kind,
               "repo": c.repo, "repos": c.repos, "sensitive": c.sensitive, "detail": printable(c.detail),
               "hints": hints, "stdin": stdin, "stdin_sensitive": policy.stdin_sensitive(argv, stdin),
               "source": source, "node": nid, "caller": cid, "host": host, "classify_reason": c.reason}
        if c.kind != policy.DENY:
            ferr = policy.check_files(argv, "/nonexistent")
            if ferr:
                c = policy.Classification(policy.DENY, c.op, repo=c.repo, reason=ferr)
                req["kind"] = policy.DENY
        verdict, why = policy.decide(c, self.policy())
        desc = self.describe(req)

        if self.paused and verdict != "blocked":
            rid = self.insert_request(req, "paused", "paused", "gateway paused")
            self.update_request(rid, finished_at=time.time())
            info = self.setting("paused_info") or {}
            send_frame(conn, F_ERR, f"ghgate: gateway is paused (by {info.get('by','?')}{': ' + info['reason'] if info.get('reason') else ''}); request #{rid} rejected\n".encode())
            send_frame(conn, F_EXIT, bytes([EXIT_PAUSED]))
            self.notify("paused", f"⏸ <b>Rejected, gateway paused · #{rid}</b>\n\n{desc}\n<b>Paused by</b> {html.escape(str(info.get('by', '?')))}"
                                  + (f" · {html.escape(info['reason'])}" if info.get("reason") else ""), key="paused", min_interval=300)
            return
        if verdict == "blocked":
            rid = self.insert_request(req, "blocked", "blocked", why)
            self.update_request(rid, finished_at=time.time())
            send_frame(conn, F_ERR, f"ghgate: blocked (#{rid}): {why}\n".encode())
            send_frame(conn, F_EXIT, bytes([EXIT_BLOCKED]))
            self.notify("blocked", f"🚫 <b>Blocked · #{rid}</b>\n\n{desc}\n<b>Why</b> {html.escape(why)}", key="blocked:" + req["op"], min_interval=60)
            return
        with self.admit_lock:
            if verdict == "approve" and self.pending_from(cid) >= MAX_PENDING_PER_SOURCE:
                return fail(f"{MAX_PENDING_PER_SOURCE} requests from this caller already wait for approval; cancel some (gh ghgate cancel <id>) or wait", EXIT_PENDING)
            rid = self.insert_request(req, "pending" if verdict == "approve" else "running",
                                      "pending" if verdict == "approve" else "auto", why)
            run = Run(rid, req)
            with self.runs_lock:
                self.runs[rid] = run
        if verdict == "run":
            run.status = "running"
            run.decision = "auto"
            threading.Thread(target=self.execute, args=(run,), daemon=True).start()
            self.stream(conn, run)
            return

        # needs approval
        urls = " ".join(f"{u}/#req-{rid}" for u in self.ui_urls) or "(UI not bound yet)"
        send_frame(conn, F_ERR, f"ghgate: #{rid} needs approval ({why}). Waiting up to {wait_s}s; approve at {urls}\n".encode())
        ui = next((u for u in self.ui_urls if "[" not in u), self.ui_urls[0] if self.ui_urls else "")
        link = f'<a href="{html.escape(ui)}/#req-{rid}">Open in UI</a>' if ui else "UI not bound"
        parts = self.command_parts(req)
        for i, p in enumerate(parts):
            self.notify("approval", f"<b>#{rid} · command, part {i + 1} of {len(parts)}</b>\n<pre>{html.escape(p)}</pre>")
        run.tg_text = (f"🔔 <b>Approval needed · #{rid}</b>\n\n{desc}\n<b>Why</b> {html.escape(why)}\n\n"
                       f"{link} · expires in {int(self.cfg.get('approval_timeout_s', 1800)) // 60} min")
        run.tg_msg = self.notify("approval", run.tg_text,
                                 buttons=[[("✅ Approve", f"approve:{rid}:{run.nonce}"), ("❌ Deny", f"deny:{rid}:{run.nonce}")],
                                          [("⏸ Pause gateway", f"pause:{self.tg_nonce}")]])
        deadline = time.time() + wait_s
        with run.lock:
            while run.status == "pending" and time.time() < deadline:
                run.cond.wait(timeout=min(30, max(0.1, deadline - time.time())))
                if run.status == "pending" and time.time() < deadline:
                    try:
                        send_frame(conn, F_ERR, f"ghgate: #{rid} still waiting for approval ({int(deadline - time.time())}s left)\n".encode())
                    except Exception:
                        return
            status = run.status
        if status == "pending":
            send_frame(conn, F_ERR, f"ghgate: #{rid} still pending; it will run when approved. Attach with: gh ghgate wait {rid}\n".encode())
            send_frame(conn, F_EXIT, bytes([EXIT_PENDING]))
            return
        if status in ("denied", "expired", "cancelled"):
            send_frame(conn, F_ERR, f"ghgate: #{rid} {status} by {run.decided_by}\n".encode())
            send_frame(conn, F_EXIT, bytes([EXIT_BLOCKED]))
            return
        send_frame(conn, F_ERR, f"ghgate: #{rid} approved by {run.decided_by}\n".encode())
        self.stream(conn, run)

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

    def command_parts(self, req):
        """The command in Telegram-sized pieces when it does not fit one message, else []."""
        cmd = "gh " + " ".join(shlex.quote(a) for a in req["exec_disp"])
        return [cmd[i:i + 3000] for i in range(0, len(cmd), 3000)] if len(cmd) > 3000 else []

    def describe(self, req):
        """HTML body for Telegram: the exact (redacted) command that will run, then labelled facts."""
        cmd = "gh " + " ".join(shlex.quote(a) for a in req["exec_disp"])
        if len(cmd) > 3000:
            # never cut a command: a flag behind a long value must stay visible, so it goes in messages of its own
            cmd = f"[{len(cmd)} characters: see the command messages right above, or the UI]"
        lines = [f"<pre>{html.escape(cmd)}</pre>",
                 f"<b>Repo</b> {html.escape(req['repo'] or 'unscoped')} · {html.escape(req['op'])}"]
        if req.get("detail"):
            lines.append(f"<b>Call</b> <code>{html.escape(req['detail'][:300])}</code>")
        src = html.escape(req["host"] or "?")
        if req["source"] not in ("?", ""):
            src += f" · {html.escape(req['source'])}"
        if req["hints"].get("branch"):
            src += f" · {html.escape(req['hints']['branch'])}"
        lines.append(f"<b>From</b> {src}")
        if req.get("stdin"):
            digest = hashlib.sha256(req["stdin"]).hexdigest()[:16]
            if req.get("stdin_sensitive"):
                lines.append(f"<b>Stdin</b> {len(req['stdin'])} B, secret, not shown · sha256 {digest}")
            else:
                preview = printable(req["stdin"][:300].decode("utf-8", "replace"))
                lines.append(f"<b>Stdin</b> {len(req['stdin'])} B · sha256 {digest}\n<pre>{html.escape(preview)}{'…' if len(req['stdin']) > 300 else ''}</pre>")
        return "\n".join(lines)

    # -- decisions --
    def get_run(self, rid):
        with self.runs_lock:
            return self.runs.get(rid)

    def approve(self, rid, by, from_ip=None):
        run = self.get_run(rid)
        if not run:
            return False, "not an active request"
        if from_ip and not self.cfg.get("allow_self_approval"):
            if from_ip == run.req["source"] or self.node_of(from_ip) == self.node_of(run.req["source"]):
                return False, "self-approval from the requesting host is not allowed"
        # what was true at submission may not be any more
        if self.paused:
            return False, "the gateway is paused; resume it before approving"
        if time.time() - run.created > int(self.cfg.get("approval_timeout_s", 1800)):
            return False, "the request has expired"
        if (self.clients.get(run.req.get("caller") or "") or {}).get("status") != "allowed":
            return False, "the requesting caller is no longer allowed"
        c = policy.Classification(run.req["kind"], run.req["op"], repo=run.req.get("repo"),
                                  repos=run.req.get("repos") or [], sensitive=run.req.get("sensitive") or "")
        verdict, why = policy.decide(c, self.policy())
        if verdict == "blocked":
            return False, f"the policy now blocks it: {why}"
        with run.lock:
            if run.status != "pending":
                return False, f"request is {run.status}"
            run.status = "running"
            run.decision = "approved"
            run.decided_by = by
            run.cond.notify_all()
        self.update_request(rid, status="running", decision="approved", decided_by=by, decided_at=time.time())
        log(f"#{rid} approved by {by}")
        threading.Thread(target=self.execute, args=(run,), daemon=True).start()
        self.tg_update(run, f"✅ <b>Approved</b> by {html.escape(by)}")
        return True, "approved"

    def deny(self, rid, by, reason=""):
        run = self.get_run(rid)
        if not run:
            return False, "not an active request"
        with run.lock:
            if run.status != "pending":
                return False, f"request is {run.status}"
            run.status = "denied"
            run.decision = "denied"
            run.decided_by = by
            run.cond.notify_all()
        self.update_request(rid, status="denied", decision="denied", decided_by=by, decided_at=time.time(),
                            finished_at=time.time(), reason=reason or "denied")
        with self.runs_lock:
            self.runs.pop(rid, None)
        log(f"#{rid} denied by {by}")
        self.tg_update(run, f"❌ <b>Denied</b> by {html.escape(by)}" + (f" · {html.escape(reason)}" if reason else ""))
        return True, "denied"

    def cancel(self, rid, by, caller=None, reason=""):
        run = self.get_run(rid)
        if not run:
            return False, "not an active request"
        if caller is not None and run.req.get("caller") != caller:
            return False, "not your request"
        with run.lock:
            if run.status != "pending":
                return False, f"request is {run.status}"
            run.status = "cancelled"
            run.decision = "cancelled"
            run.decided_by = by
            run.cond.notify_all()
        self.update_request(rid, status="cancelled", decision="cancelled", decided_by=by,
                            decided_at=time.time(), finished_at=time.time(), reason=reason or "cancelled")
        with self.runs_lock:
            self.runs.pop(rid, None)
        self.tg_update(run, f"↩️ <b>Cancelled</b> by {html.escape(by)}")
        return True, "cancelled"

    def expire_loop(self):
        last_prune = 0
        while True:
            time.sleep(15)
            timeout = self.cfg.get("approval_timeout_s", 1800)
            with self.runs_lock:
                runs = list(self.runs.values())
            for run in runs:
                with run.lock:
                    old = run.status == "pending" and time.time() - run.created > timeout
                    if old:
                        run.status = "expired"
                        run.decision = "expired"
                        run.decided_by = "timeout"
                        run.cond.notify_all()
                if old:
                    self.update_request(run.id, status="expired", decision="expired", decided_by="timeout",
                                        decided_at=time.time(), finished_at=time.time())
                    with self.runs_lock:
                        self.runs.pop(run.id, None)
                    if run.tg_msg:
                        self.tg_update(run, "⌛ <b>Expired</b> without a decision")
                    else:
                        self.notify("expired", f"⌛ <b>Expired · #{run.id}</b>\n\n{self.describe(run.req)}")
            now = time.time()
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

    def execute(self, run):
        req = run.req
        rid = run.id
        start = time.time()
        tmp = None
        try:
            tmp = tempfile.mkdtemp(prefix=f"ghgate-{rid}-")
            os.chmod(tmp, 0o700)
            hints = req["hints"]
            # gh resolves the repository from this remote when argv names none, so it is the one the policy
            # judged, never the client's hint on its own
            repo = policy._norm_repo(req["repo"]) if req.get("repo") else None
            branch = hints.get("branch") if hints.get("branch") and policy.BRANCH_RE.match(hints["branch"]) else None
            git_env = {"PATH": "/usr/bin:/bin", "HOME": tmp, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
            if repo:
                subprocess.run(["git", "init", "-q", "-b", branch or "main", tmp], env=git_env, check=True, capture_output=True)
                subprocess.run(["git", "-C", tmp, "remote", "add", "origin", f"https://github.com/{repo}.git"], env=git_env, check=True, capture_output=True)
            ferr = policy.check_files(req["exec_argv"], tmp)
            if ferr:
                run.emit(F_ERR, f"ghgate: {ferr}\n".encode())
                self._finish(run, EXIT_BLOCKED, start, "file argument")
                return
            proc = subprocess.Popen(["gh", *req["exec_argv"]], cwd=tmp, env=self.gh_env(hints, tmp),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True)
            run.proc = proc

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
            def feed():
                # on its own thread: a command that never reads a large stdin must not stop the timeout below
                try:
                    if req["stdin"]:
                        proc.stdin.write(req["stdin"])
                    proc.stdin.close()
                except (BrokenPipeError, OSError):
                    pass

            threading.Thread(target=feed, daemon=True).start()
            try:
                code = proc.wait(timeout=EXEC_TIMEOUT)
            except subprocess.TimeoutExpired:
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
            self._finish(run, code, start, "")
        except Exception as e:
            run.emit(F_ERR, f"ghgate: execution failed: {e}\n".encode())
            self._finish(run, 70, start, str(e))
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)

    def _finish(self, run, code, start, note):
        run.finish(code)
        self.update_request(run.id, status="done", exit_code=code, finished_at=time.time(),
                            output=zpack(run.packed_output()), output_truncated=int(run.truncated), enc=1)
        with self.runs_lock:
            self.runs.pop(run.id, None)
        log(f"#{run.id} {run.req['op']} {run.req['repo'] or '-'} exit={code} {time.time() - start:.1f}s {run.decision}")
        if run.decision == "approved":
            icon = "✅" if code == 0 else "⚠️"
            head = f"{icon} <b>{'Done' if code == 0 else 'Failed'} · #{run.id}</b> · {html.escape(run.req['op'])} · exit {code} · {time.time() - start:.1f} s"
            self.notify("done", f"{head}\n{output_summary(run.frames, code)}", reply_to=run.tg_msg)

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
            pend = [r for r in self.rows(100, "pending") if self.owns(caller, r)]
            out(f"gateway: {'PAUSED' if self.paused else 'active'}" + (f" (by {info.get('by')} {info.get('reason','')})" if self.paused else "") + "\n")
            out(f"account: {self.account or '?'}\npending: {len(pend)}\nui: {' '.join(self.ui_urls)}\n")
            pol = self.policy()
            out(f"default: reads={pol['default']['reads']} writes={pol['default']['writes']}; unscoped: reads={pol['unscoped']['reads']} writes={pol['unscoped']['writes']}\n")
            for name, m in sorted(pol["repos"].items()):
                out(f"  {name}: reads={m['reads']} writes={m['writes']}\n")
            for r in pend:
                out(f"  #{r['id']} pending: {r['cmdline']}\n")
            return done()
        if sub == "list":
            n = min(int(args[1]), 500) if len(args) > 1 and args[1].isdecimal() and args[1].isascii() and len(args[1]) <= 4 else 20
            for r in reversed([r for r in self.rows(1000) if self.owns(caller, r)][:n]):
                ts = time.strftime("%m-%d %H:%M", time.localtime(r["created_at"]))
                ec = "" if r["exit_code"] is None else f" exit={r['exit_code']}"
                out(f"#{r['id']:<5} {ts} {r['status']:<9} {r['decision'] or '':<9}{ec:<9} {r['repo'] or '-':<32} {r['cmdline'][:100]}\n")
            return done()
        if sub in ("wait", "show", "cancel") and len(args) > 1 and args[1].isdigit():
            rid = int(args[1])
            if sub == "cancel":
                ok, why = self.cancel(rid, caller, caller=caller)
                send_frame(conn, F_ERR, f"ghgate: #{rid}: {why}\n".encode())
                return done(0 if ok else 1)
            run = self.get_run(rid)
            if run and run.req.get("caller") != caller:
                send_frame(conn, F_ERR, f"ghgate: #{rid} is not your request\n".encode())
                return done(EXIT_BLOCKED)
            if sub == "show" or (sub == "wait" and run is None):
                r = self.row(rid)
                if not r or not self.owns(caller, r):
                    send_frame(conn, F_ERR, f"ghgate: no request #{rid} of yours\n".encode())
                    return done(1)
                if sub == "show":
                    out(f"#{r['id']} {r['status']} decision={r['decision']} by={r['decided_by']} op={r['op']} repo={r['repo']} exit={r['exit_code']}\n{r['reason'] or ''}\n$ gh {' '.join(shlex.quote(a) for a in json.loads(r['exec_argv'] or r['argv']))}\n")
                    return done()
                if r["status"] != "done":
                    send_frame(conn, F_ERR, f"ghgate: #{rid} is {r['status']} ({r['reason'] or r['decided_by'] or ''})\n".encode())
                    return done(EXIT_BLOCKED)
                if r.get("evicted"):
                    send_frame(conn, F_ERR, b"ghgate: [stored output was evicted to keep the database under its size cap]\n")
                buf = r["output"] or b""
                off = 0
                while off + 5 <= len(buf):
                    k, n = struct.unpack("!BI", buf[off:off + 5])
                    send_frame(conn, k, buf[off + 5:off + 5 + n])
                    off += 5 + n
                if r["output_truncated"]:
                    send_frame(conn, F_ERR, b"ghgate: [stored output was truncated]\n")
                return done((r["exit_code"] or 0) & 0xFF)
            # wait on an active run
            deadline = time.time() + 3600
            with run.lock:
                while run.status == "pending" and time.time() < deadline:
                    send_frame(conn, F_ERR, f"ghgate: #{rid} waiting for approval\n".encode())
                    run.cond.wait(timeout=30)
                status = run.status
            if status in ("denied", "expired", "cancelled"):
                send_frame(conn, F_ERR, f"ghgate: #{rid} {status} by {run.decided_by}\n".encode())
                return done(EXIT_BLOCKED)
            if status == "pending":
                send_frame(conn, F_ERR, f"ghgate: #{rid} still pending\n".encode())
                return done(EXIT_PENDING)
            return self.stream(conn, run)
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

    def tg_update(self, run, line):
        """Record a decision on the request's own Telegram message: buttons gone, outcome appended."""
        tg = self.cfg.get("telegram") or {}
        if not run.tg_msg or not tg.get("chat_id"):
            return

        def work():
            text = (run.tg_text or f"#{run.id}").split("\n\n<a href=")[0] + "\n\n" + line
            res = self.tg_api("editMessageText", chat_id=tg["chat_id"], message_id=run.tg_msg, text=text,
                              parse_mode="HTML", disable_web_page_preview=True, reply_markup={"inline_keyboard": []})
            if not res or not res.get("ok"):
                self.tg_api("sendMessage", chat_id=tg["chat_id"], text=f"#{run.id} · {line}", parse_mode="HTML",
                            reply_to_message_id=run.tg_msg)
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
        if parts[0] in ("approve", "deny") and len(parts) == 3 and parts[1].isdigit():
            run = self.get_run(int(parts[1]))
            if not run:
                return False, "not an active request"
            if not hmac.compare_digest(run.nonce, parts[2]):
                log(f"telegram: button nonce mismatch for #{parts[1]} from {by}")
                return False, "button does not match the request (stale or forged)"
            return self.approve(run.id, by) if parts[0] == "approve" else self.deny(run.id, by)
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
            return {"paused": self.paused, "paused_info": info, "account": self.account,
                    "pending": self.rows(100, "pending"), "ui": self.ui_urls,
                    "clients": self.clients_view(), "db_bytes": self.db_size(),
                    "db_cap_mb": float(self.cfg.get("max_db_mb") or 0)}
        if op == "pending":
            return {"pending": self.rows(100, "pending")}
        if op == "history":
            return {"rows": self.rows(min(int(cmd.get("n", 50)), 1000))}
        if op == "calls":
            status = str(cmd.get("status") or "")
            if status and status not in ("done", "pending", "running", "blocked", "denied", "expired", "cancelled", "paused"):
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
            out = b"".join(self._unpack(r.get("output") or b""))
            r["output_text"] = out.decode("utf-8", "replace")
            r["stdin_text"] = (r.get("stdin") or b"").decode("utf-8", "replace") if r.get("stdin") else ("[secret, not stored]" if r.get("stdin_len") else "")
            if r.get("evicted"):
                r["output_text"] = "[evicted to keep the database under its size cap]"
                r["stdin_text"] = "[evicted to keep the database under its size cap]" if r.get("stdin_len") else ""
            r.pop("output", None)
            r.pop("stdin", None)
            return {"request": r}
        if op == "approve":
            ok, why = self.approve(int(cmd["id"]), cmd.get("by", by), cmd.get("from_ip"))
            return {"ok": ok, "msg": why}
        if op == "deny":
            ok, why = self.deny(int(cmd["id"]), cmd.get("by", by), cmd.get("reason", ""))
            return {"ok": ok, "msg": why}
        if op == "cancel":
            ok, why = self.cancel(int(cmd["id"]), cmd.get("by", by))
            return {"ok": ok, "msg": why}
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
                pol = self.save_policy(cmd["policy"])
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
                pol = self.save_policy(pol)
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

    @staticmethod
    def _unpack(buf):
        off = 0
        while off + 5 <= len(buf):
            k, n = struct.unpack("!BI", buf[off:off + 5])
            yield buf[off + 5:off + 5 + n]
            off += 5 + n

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
            pending = self.gw.rows(100, "pending")
            for r in pending:
                r["self"] = self.gw.node_of(r["source"]) == me
            return self._json(200, {
                "auth": "ok", "me": self.client_ip(), "paused": self.gw.paused, "paused_info": info,
                "account": self.gw.account, "pending": pending,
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
            return self._json(200, self.gw.admin({"op": "approve", "id": rid, "by": by, "from_ip": ip}))
        if path == "/api/deny":
            return self._json(200, self.gw.admin({"op": "deny", "id": rid, "by": by, "reason": str(body.get("reason", ""))[:200]}))
        if path == "/api/cancel":
            return self._json(200, self.gw.admin({"op": "cancel", "id": rid, "by": by}))
        if path == "/api/client":
            action = body.get("action")
            if action not in ("allow", "deny", "forget"):
                return self._json(400, {"error": "bad action"})
            return self._json(200, self.gw.admin({"op": f"{action}_client", "node": str(body.get("node", ""))[:200], "by": by}))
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
