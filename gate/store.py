"""SQLite request store for the gate.

Every request is a row whose `status` moves through a fixed state machine:

    queued -> approved -> executing -> done | failed | unknown
    queued -> denied | expired | cancelled;  approved -> expired | cancelled
    unknown -> done | failed                 (hive gate reconcile)

transition() moves a row only from the states it names, in one UPDATE, so an approval is consumed
once and two deciders cannot both win. `unknown` means a write may or may not have reached GitHub
(timeout, network error, daemon restart while it ran); it is never retried automatically.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import zlib

STATES = ("queued", "approved", "executing", "done", "failed", "unknown", "denied", "expired", "cancelled")
TERMINAL = {"done", "failed", "denied", "expired", "cancelled"}
TRANSITIONS = {
    "queued": {"approved", "denied", "expired", "cancelled"},
    "approved": {"executing", "expired", "cancelled", "queued"},
    "executing": {"done", "failed", "unknown"},
    "unknown": {"done", "failed"},
}
# statuses written by the daemon before the request store, mapped once by migrate()
LEGACY = {"pending": "expired", "running": "unknown", "blocked": "denied", "paused": "denied"}
COLUMNS = (("enc", "INTEGER DEFAULT 0"), ("evicted", "INTEGER DEFAULT 0"), ("caller", "TEXT DEFAULT ''"),
           ("uid", "TEXT"), ("client_id", "TEXT"), ("content_digest", "TEXT"), ("digest", "TEXT"),
           ("expires_at", "REAL"), ("params", "TEXT"), ("preconditions", "TEXT"), ("facts", "TEXT"),
           ("policy_version", "TEXT"), ("nonce", "TEXT"), ("approved_digest", "TEXT"), ("receipt", "TEXT"),
           ("agent_text", "TEXT"), ("retry_of", "INTEGER"))
JSON_FIELDS = ("argv", "exec_argv", "hints", "params", "preconditions", "facts", "receipt", "agent_text")


GENESIS = "0" * 64


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def audit_hash(entry):
    """sha256 over the canonical JSON of an entry without its hash and signature; the verifier recomputes it."""
    body = {k: entry[k] for k in ("seq", "ts", "event", "request_id", "data", "prev")}
    return hashlib.sha256(canonical(body).encode()).hexdigest()


def zpack(b):
    return zlib.compress(b, 6) if b else b


def zunpack(b, enc):
    return zlib.decompress(b) if (b and enc) else b


class Store:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at REAL, decided_at REAL, finished_at REAL,
            status TEXT, decision TEXT, decided_by TEXT, reason TEXT,
            op TEXT, kind TEXT, repo TEXT, argv TEXT, exec_argv TEXT, detail TEXT,
            source TEXT, host TEXT, hints TEXT,
            stdin BLOB, stdin_len INTEGER,
            exit_code INTEGER, output BLOB, output_truncated INTEGER DEFAULT 0)""")
        self.db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        self.db.execute("""CREATE TABLE IF NOT EXISTS audit (
            seq INTEGER PRIMARY KEY, ts REAL, event TEXT, request_id INTEGER, data TEXT, prev TEXT, hash TEXT, sig TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS request_files (
            request_id INTEGER, ref TEXT, name TEXT, size INTEGER, data BLOB, PRIMARY KEY (request_id, ref))""")
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(requests)")}
        for col, decl in COLUMNS:
            if col not in cols:
                self.db.execute(f"ALTER TABLE requests ADD COLUMN {col} {decl}")
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS requests_client ON requests(caller, client_id) WHERE client_id IS NOT NULL")
        self.db.execute("CREATE INDEX IF NOT EXISTS requests_status ON requests(status)")
        self.db.commit()
        if self.db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
            # incremental vacuum lets the size cap return pages to the OS; switching needs one VACUUM
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self.db.execute("VACUUM")
        self.migrate()

    def migrate(self):
        if self.setting("schema", 1) >= 2:
            return
        with self.lock:
            for old, new in LEGACY.items():
                self.db.execute("UPDATE requests SET status=? WHERE status=?", (new, old))
            self.db.execute("UPDATE requests SET status='failed' WHERE status='done' AND exit_code IS NOT NULL AND exit_code != 0")
            self.db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('schema','2')")
            self.db.commit()

    # -- settings --
    def setting(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, json.dumps(value)))
            self.db.commit()

    # -- requests --
    def insert(self, rec, stdin_store=None, files=()):
        """Insert a request row; files are (ref, name, data). Returns the id, or None when (caller, client_id) exists."""
        rec = dict(rec)
        for k in JSON_FIELDS:
            if k in rec and not isinstance(rec[k], str) and rec[k] is not None:
                rec[k] = json.dumps(rec[k], sort_keys=True)
        rec.setdefault("created_at", time.time())
        rec["enc"] = 1
        if stdin_store is not None:
            rec["stdin"] = zpack(stdin_store)
        cols = ",".join(rec)
        with self.lock:
            try:
                cur = self.db.execute(f"INSERT INTO requests({cols}) VALUES({','.join('?' * len(rec))})", tuple(rec.values()))
            except sqlite3.IntegrityError:
                self.db.rollback()
                return None
            rid = cur.lastrowid
            for ref, name, data in files:
                self.db.execute("INSERT OR REPLACE INTO request_files VALUES(?,?,?,?,?)", (rid, ref, name, len(data), zpack(data)))
            self.db.commit()
            return rid

    def update(self, rid, **fields):
        for k in JSON_FIELDS:
            if k in fields and fields[k] is not None and not isinstance(fields[k], str):
                fields[k] = json.dumps(fields[k], sort_keys=True)
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self.db.execute(f"UPDATE requests SET {cols} WHERE id=?", (*fields.values(), rid))
            self.db.commit()

    def transition(self, rid, frm, to, **fields):
        """Move request rid to state `to` if it is in one of the states `frm`; True when this call moved it."""
        frm = (frm,) if isinstance(frm, str) else tuple(frm)
        for f in frm:
            if to not in TRANSITIONS.get(f, ()):
                raise ValueError(f"no transition {f} -> {to}")
        extra = {k: (json.dumps(v, sort_keys=True) if k in JSON_FIELDS and v is not None and not isinstance(v, str) else v)
                 for k, v in fields.items()}
        sets = ", ".join(["status=?"] + [f"{k}=?" for k in extra])
        with self.lock:
            n = self.db.execute(f"UPDATE requests SET {sets} WHERE id=? AND status IN ({','.join('?' * len(frm))})",
                                (to, *extra.values(), rid, *frm)).rowcount
            self.db.commit()
        return n == 1

    def get(self, rid, blobs=True):
        with self.lock:
            self.db.row_factory = sqlite3.Row
            r = self.db.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
            self.db.row_factory = None
        if not r:
            return None
        d = dict(r)
        if blobs:
            d["output"] = zunpack(d.get("output"), d.get("enc"))
            d["stdin"] = zunpack(d.get("stdin"), d.get("enc"))
        return self._decode(d)

    def by_client_id(self, caller, client_id):
        with self.lock:
            r = self.db.execute("SELECT id FROM requests WHERE caller=? AND client_id=?", (caller, client_id)).fetchone()
        return self.get(r[0]) if r else None

    def files(self, rid):
        with self.lock:
            rows = self.db.execute("SELECT ref, name, data FROM request_files WHERE request_id=?", (rid,)).fetchall()
        return {ref: (name, zlib.decompress(data) if data else b"") for ref, name, data in rows}

    def ids_in(self, *states):
        with self.lock:
            return [r[0] for r in self.db.execute(
                f"SELECT id FROM requests WHERE status IN ({','.join('?' * len(states))}) ORDER BY id", states)]

    @staticmethod
    def _decode(d):
        for k in JSON_FIELDS:
            if d.get(k):
                try:
                    d[k] = json.loads(d[k])
                except ValueError:
                    pass
        if not d.get("exec_argv"):
            d["exec_argv"] = d.get("argv") or []
        return d

    def rows(self, limit=50, status=None, caller=None):
        where, args = [], []
        if status:
            st = (status,) if isinstance(status, str) else tuple(status)
            where.append(f"status IN ({','.join('?' * len(st))})")
            args += st
        if caller:
            where.append("caller=?")
            args.append(caller)
        sql = (" WHERE " + " AND ".join(where)) if where else ""
        with self.lock:
            self.db.row_factory = sqlite3.Row
            rs = self.db.execute(f"SELECT * FROM requests{sql} ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
            self.db.row_factory = None
        return [self._light(r) for r in rs]

    def _light(self, r):
        d = dict(r)
        d.pop("stdin", None)
        d.pop("output", None)
        return self._decode(d)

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
        with self.lock:
            total = self.db.execute(f"SELECT count(*) FROM requests{sql}", args).fetchone()[0]
            self.db.row_factory = sqlite3.Row
            rs = self.db.execute(f"SELECT * FROM requests{sql} ORDER BY id DESC LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
            self.db.row_factory = None
        return {"rows": [self._light(r) for r in rs], "total": total, "offset": offset, "limit": limit}

    # -- audit log: append-only, each entry hashed over the previous one and signed --
    def audit(self, event, request_id, data, sign):
        """Append an entry; `sign(bytes) -> str` signs its hash. Returns the entry."""
        with self.lock:
            last = self.db.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev = (last[0] + 1, last[1]) if last else (1, GENESIS)
            entry = {"seq": seq, "ts": round(time.time(), 6), "event": event, "request_id": request_id, "data": data, "prev": prev}
            h = audit_hash(entry)
            try:
                sig = sign(h.encode())
            except Exception:
                sig = ""
            self.db.execute("INSERT INTO audit VALUES(?,?,?,?,?,?,?,?)",
                            (seq, entry["ts"], event, request_id, canonical(data), prev, h, sig))
            self.db.commit()
        return {**entry, "hash": h, "sig": sig}

    def audit_entries(self, after=0, limit=None):
        with self.lock:
            rows = self.db.execute("SELECT seq, ts, event, request_id, data, prev, hash, sig FROM audit WHERE seq > ? ORDER BY seq"
                                   + (" LIMIT ?" if limit else ""), (after, limit) if limit else (after,)).fetchall()
        return [{"seq": r[0], "ts": r[1], "event": r[2], "request_id": r[3], "data": json.loads(r[4]), "prev": r[5],
                 "hash": r[6], "sig": r[7]} for r in rows]

    # -- retention --
    def prune(self, days, cap_bytes, log):
        open_states = ("queued", "approved", "executing", "unknown")
        q = ",".join("?" * len(open_states))
        if days > 0:
            with self.lock:
                n = self.db.execute(f"DELETE FROM requests WHERE created_at < ? AND status NOT IN ({q})",
                                    (time.time() - days * 86400, *open_states)).rowcount
                self.db.execute("DELETE FROM request_files WHERE request_id NOT IN (SELECT id FROM requests)")
                self.db.commit()
            if n:
                log(f"pruned {n} requests older than {days} days")
        if cap_bytes > 0 and self.used() > cap_bytes:
            target, evicted, deleted = int(cap_bytes * 0.9), 0, 0
            while self.used() > target:
                with self.lock:
                    n = self.db.execute(f"""UPDATE requests SET output=NULL, stdin=NULL, evicted=1 WHERE id IN (
                                           SELECT id FROM requests WHERE evicted=0 AND status NOT IN ({q})
                                           AND (output IS NOT NULL OR stdin IS NOT NULL) ORDER BY id LIMIT 200)""", open_states).rowcount
                    self.db.commit()
                evicted += n
                if n == 0:
                    break
            while self.used() > target:
                with self.lock:
                    n = self.db.execute(f"""DELETE FROM requests WHERE id IN (
                                           SELECT id FROM requests WHERE status NOT IN ({q}) ORDER BY id LIMIT 500)""", open_states).rowcount
                    self.db.commit()
                deleted += n
                if n == 0:
                    break
            log(f"database over {cap_bytes >> 20} MB: evicted stored output of {evicted} requests, deleted {deleted} requests")
        with self.lock:
            try:
                self.db.execute("PRAGMA incremental_vacuum")
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as e:
                log(f"vacuum/checkpoint failed: {e}")

    def used(self):
        with self.lock:
            pc = self.db.execute("PRAGMA page_count").fetchone()[0]
            fl = self.db.execute("PRAGMA freelist_count").fetchone()[0]
            ps = self.db.execute("PRAGMA page_size").fetchone()[0]
        return (pc - fl) * ps
