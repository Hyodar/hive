"""The SQLite request store: states, one-way transitions, idempotent client ids, migration of old rows."""
import sqlite3

import pytest

from ghgate import store as S


def new(st=None, **kw):
    st = st or S.Store(":memory:")
    rid = st.insert({"status": "queued", "caller": "worker:a", "op": "issue create", "argv": ["x"], "exec_argv": ["issue", "create"], **kw})
    return st, rid


def test_transitions_move_only_from_the_named_states():
    st, rid = new()
    assert st.transition(rid, "queued", "approved", decided_by="t")
    assert not st.transition(rid, "queued", "approved"), "an approval is consumed once"
    assert not st.transition(rid, "queued", "denied")
    assert st.transition(rid, "approved", "executing")
    assert st.transition(rid, "executing", "unknown")
    assert st.transition(rid, "unknown", "done")
    assert st.get(rid)["status"] == "done"


def test_impossible_transitions_are_programming_errors():
    st, rid = new()
    with pytest.raises(ValueError):
        st.transition(rid, "done", "queued")
    with pytest.raises(ValueError):
        st.transition(rid, "queued", "done")


def test_client_ids_are_unique_per_caller():
    st, rid = new(client_id="abcdefgh-1")
    assert st.insert({"status": "queued", "caller": "worker:a", "client_id": "abcdefgh-1"}) is None
    other = st.insert({"status": "queued", "caller": "worker:b", "client_id": "abcdefgh-1"})
    assert other and st.by_client_id("worker:a", "abcdefgh-1")["id"] == rid


def test_json_fields_round_trip():
    st, rid = new(params={"params": {"--title": "x"}}, preconditions={"pr_head": "abc"}, hints={"repo": "a/b"})
    r = st.get(rid)
    assert r["params"] == {"params": {"--title": "x"}} and r["preconditions"] == {"pr_head": "abc"} and r["exec_argv"] == ["issue", "create"]


def test_files_are_stored_with_the_request():
    st = S.Store(":memory:")
    rid = st.insert({"status": "queued", "caller": "c"}, files=[("file:ab", "notes.md", b"hello")])
    assert st.files(rid) == {"file:ab": ("notes.md", b"hello")}


def test_old_rows_are_migrated_once(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE requests (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL, decided_at REAL, finished_at REAL,
                  status TEXT, decision TEXT, decided_by TEXT, reason TEXT, op TEXT, kind TEXT, repo TEXT, argv TEXT, exec_argv TEXT,
                  detail TEXT, source TEXT, host TEXT, hints TEXT, stdin BLOB, stdin_len INTEGER, exit_code INTEGER, output BLOB,
                  output_truncated INTEGER DEFAULT 0)""")
    for status, code in (("done", 0), ("done", 1), ("blocked", None), ("paused", None), ("pending", None), ("running", None)):
        db.execute("INSERT INTO requests(status, exit_code, argv) VALUES(?,?,?)", (status, code, '["x"]'))
    db.commit()
    db.close()
    st = S.Store(path)
    assert [r["status"] for r in reversed(st.rows(10))] == ["done", "failed", "denied", "denied", "expired", "unknown"]
    assert S.Store(path).setting("schema") == 2


def test_prune_keeps_open_and_unknown_requests():
    st, rid = new(created_at=0)
    st2, done = new(st, created_at=0)
    st.transition(done, "queued", "denied")
    st.prune(1, 0, lambda *a: None)
    assert st.get(rid) and not st.get(done)
