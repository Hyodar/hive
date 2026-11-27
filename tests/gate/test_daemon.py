"""The daemon in-process: submission, approval bound to a digest, execution, unknown outcomes, idempotent
retries, preconditions, suspension, Telegram and the UI. gh, git, Telegram and tailscale are replaced."""
import io
import json
import struct
import threading
import time

import pytest

from ghgate import daemon as D
from ghgate import policy as P
from gatekit import A4, A6, B4, FP_B, OP, Wire, build, call, gh, settle


def approve_ok(g, rid, **kw):
    ok, why = g.approve(rid, "t", **kw)
    assert ok, why
    return settle(g, rid, "done", "failed", "unknown")


# -- what passes the parser and the policy --

def test_bad_requests_are_refused(gw):
    for msg in ({"argv": "issue list"}, {"argv": ["issue", None]}, {"argv": ["issue", "li\x00st"]}, {"v": 2, "argv": ["issue", "list"]},
                {"argv": ["issue", "list"], "hints": [1]}, {"argv": ["issue", "list"], "wait": "soon"},
                {"argv": ["issue", "list"], "request_id": "x"}, {"argv": ["issue", "list"], "files": {"-": "aGk="}}):
        assert "bad request" in call(gw, msg).text(D.F_ERR), msg


def test_an_allowed_read_runs_the_rebuilt_argv(gw):
    w, r = gh(gw, ["issue", "list", "-L", "5"], wait=5)
    assert r["status"] == "done" and w.exit_code() == 0 and w.text(D.F_OUT) == "ok\n"
    assert gw.fake.calls == [["gh", "issue", "list", "--limit=5", "--repo=owner/repo"]]
    assert ["git", "-C", gw.fake.git[1][2], "remote", "add", "origin", "https://github.com/owner/repo.git"] == gw.fake.git[1]


def test_a_refused_call_is_recorded_and_exits_77(gw):
    w, r = gh(gw, ["issue", "list", "--web"])
    assert r["status"] == "denied" and r["decided_by"] == "gate" and w.exit_code() == D.EXIT_BLOCKED
    assert "not a flag" in w.text(D.F_ERR) and not gw.fake.calls


def test_a_policy_denial_exits_77(gw):
    w, r = gh(gw, ["issue", "list", "-R", "other/repo"])
    assert r["status"] == "denied" and r["decided_by"] == "policy" and w.exit_code() == D.EXIT_BLOCKED


def test_control_characters_are_escaped_for_display(gw):
    _, r = gh(gw, ["issue", "create", "--title", "\x1b[31mred"])
    assert "\\x1b[31mred" in gw.view(r)["cmdline"] and "\x1b" not in gw.view(r)["cmdline"]


# -- approval is bound to the stored request --

def test_a_write_waits_then_runs_once_when_approved(gw):
    w, r = gh(gw, ["issue", "create", "--title", "x"])
    assert r["status"] == "queued" and w.exit_code() == D.EXIT_PENDING and "needs approval" in w.text(D.F_ERR)
    assert r["digest"] and r["content_digest"] and r["uid"] and r["expires_at"] > time.time()
    done = approve_ok(gw, r["id"])
    assert done["status"] == "done" and done["decided_by"] == "t" and done["approved_digest"] == r["digest"]
    assert not gw.approve(r["id"], "t")[0]
    assert len(gw.fake.calls) == 1


def test_approval_with_a_wrong_digest_is_refused(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    assert "digest" in gw.approve(r["id"], "t", digest="00000000")[1]
    approve_ok(gw, r["id"], digest=r["digest"][:12])


def test_a_tampered_request_is_never_approved(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    gw.store.update(r["id"], exec_argv=["issue", "create", "--title=x", "--repo=owner/other"])
    ok, why = gw.approve(r["id"], "t")
    assert not ok and "digest" in why and not gw.fake.calls


def test_approval_rechecks_pause_expiry_caller_and_policy(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    gw.set_paused(True, "t")
    assert "paused" in gw.approve(r["id"], "t")[1]
    gw.set_paused(False, "t")
    gw.clients["worker:a"]["status"] = "denied"
    assert "no longer allowed" in gw.approve(r["id"], "t")[1]
    gw.clients["worker:a"]["status"] = "allowed"
    strict = P.validate_policy({**P.DEFAULT_POLICY, "repos": {"owner/repo": {"reads": "auto", "writes": "deny"}}})
    gw.policy = lambda: strict
    assert "now denies" in gw.approve(r["id"], "t")[1]
    gw.store.update(r["id"], expires_at=time.time() - 1)
    gw.policy = lambda: P.validate_policy({**P.DEFAULT_POLICY, "repos": {"owner/repo": {"reads": "auto", "writes": "approve"}}})
    assert "expired" in gw.approve(r["id"], "t")[1]
    assert gw.store.get(r["id"])["status"] == "expired"


def test_self_approval_from_a_caller_node_is_refused(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    assert "self-approval" in gw.approve(r["id"], "t", from_ip=A6)[1]


def test_deny_and_cancel(gw):
    w1, r1 = gh(gw, ["issue", "create", "--title", "a"])
    assert gw.deny(r1["id"], "t", "no")[0] and gw.store.get(r1["id"])["status"] == "denied"
    _, r2 = gh(gw, ["issue", "create", "--title", "b"])
    assert not gw.cancel(r2["id"], "x", caller="worker:b")[0]
    assert gw.cancel(r2["id"], "x", caller="worker:a")[0]


def test_queued_requests_expire_when_their_window_closes(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    gw.expire_due()
    assert gw.store.get(r["id"])["status"] == "queued"
    gw.store.update(r["id"], expires_at=time.time() - 1)
    gw.expire_due()
    assert gw.store.get(r["id"])["status"] == "expired"


# -- inputs, outcomes --

def test_body_files_travel_as_content_and_land_in_the_scratch_dir(gw):
    import base64
    _, r = gh(gw, ["issue", "create", "--title", "x", "--body-file", "notes.md"],
              files={"notes.md": base64.b64encode(b"# hello <b>").decode()})
    texts = {t["label"]: t["text"] for t in r["agent_text"]}
    assert texts["body-file"] == "# hello <b>" and texts["title"] == "x"
    approve_ok(gw, r["id"])
    assert gw.fake.inputs["--body-file"] == b"# hello <b>"


def test_stdin_is_an_input_too(gw):
    import base64
    _, r = gh(gw, ["pr", "comment", "5", "--body-file", "-"], stdin=base64.b64encode(b"from stdin").decode(),
              hints={"repo": "owner/open", "branch": "main"}, wait=5)
    assert r["status"] == "done" and gw.fake.inputs["--body-file"] == b"from stdin"


def test_the_shim_bundle_carries_files_and_stdin(gw):
    import base64
    bundle = {"files": {"notes.md": base64.b64encode(b"bundled notes").decode()}, "stdin": base64.b64encode(b"piped").decode()}
    _, r = gh(gw, ["release", "create", "v1", "--notes-file", "notes.md"], bundle=True,
              stdin=base64.b64encode(json.dumps(bundle).encode()).decode())
    assert r["status"] == "queued" and [t["text"] for t in r["agent_text"]] == ["bundled notes"]
    assert gw.store.files(r["id"])[r["params"]["params"]["--notes-file"]] == ("notes.md", b"bundled notes")


def test_a_network_error_on_a_write_is_unknown_and_never_retried_by_itself(gw):
    gw.fake.err, gw.fake.code = b"error: read tcp: connection reset by peer\n", 1
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    done = approve_ok(gw, r["id"])
    assert done["status"] == "unknown" and len(gw.fake.calls) == 1
    w = Wire()
    gw.follow(w, r["id"], 0)
    assert w.exit_code() == D.EXIT_UNKNOWN and "outcome unknown" in w.text(D.F_ERR)
    assert gw.reconcile(r["id"], "done", "t", "comment exists")[0]
    assert gw.store.get(r["id"])["status"] == "done"


def test_retry_makes_a_new_request_judged_afresh(gw):
    gw.fake.err, gw.fake.code = b"HTTP 502\n", 1
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    approve_ok(gw, r["id"])
    gw.fake.err, gw.fake.code = b"", 0
    ok, msg = gw.retry(r["id"], "t")
    assert ok and "queued" in msg
    new = gw.store.rows(1)[0]
    assert new["retry_of"] == r["id"] and new["exec_argv"] == r["exec_argv"]


def test_a_plain_failure_is_failed(gw):
    gw.fake.err, gw.fake.code = b"GraphQL: Could not resolve to an issue\n", 1
    _, r = gh(gw, ["issue", "list"], wait=5)
    assert r["status"] == "failed"


def test_a_read_timeout_is_failed_not_unknown(gw):
    gw.fake.err, gw.fake.code = b"timeout\n", 1
    _, r = gh(gw, ["issue", "list"], wait=5)
    assert r["status"] == "failed"


def test_restart_turns_running_into_unknown_and_approved_back_into_queued(gw):
    _, a = gh(gw, ["issue", "create", "--title", "a"])
    _, b = gh(gw, ["issue", "create", "--title", "b"])
    gw.store.transition(a["id"], "queued", "approved")
    gw.store.transition(a["id"], "approved", "executing")
    gw.store.transition(b["id"], "queued", "approved")
    gw.recover()
    assert gw.store.get(a["id"])["status"] == "unknown" and gw.store.get(b["id"])["status"] == "queued"


# -- idempotent retries by client request id --

def test_the_same_request_id_returns_the_same_request(gw):
    w1, r1 = gh(gw, ["issue", "list"], request_id="retry-0001", wait=5)
    w2, r2 = gh(gw, ["issue", "list"], request_id="retry-0001", wait=5)
    assert r1["id"] == r2["id"] and len(gw.fake.calls) == 1
    assert "attaching" in w2.text(D.F_ERR) and w2.text(D.F_OUT) == "ok\n"
    w3, _ = gh(gw, ["issue", "list", "-L", "2"], request_id="retry-0001")
    assert w3.exit_code() == 64 and "different call" in w3.text(D.F_ERR)


def test_request_ids_are_per_caller(gw):
    _, r1 = gh(gw, ["issue", "list"], request_id="retry-0001", wait=5)
    _, r2 = gh(gw, ["issue", "list"], request_id="retry-0001", wait=5, source=B4, key_fp=FP_B)
    assert r1["id"] != r2["id"]


# -- preconditions --

PR = {"title": "Add x", "state": "open", "base": {"ref": "main"}, "head": {"ref": "feat", "sha": "a" * 40},
      "additions": 10, "deletions": 2, "changed_files": 3, "user": {"login": "bot"}}


def test_pr_writes_bind_the_head_sha_and_merge_passes_it_to_github(gw):
    gw.github = lambda path: PR
    _, r = gh(gw, ["pr", "merge", "5", "--squash"])
    assert r["preconditions"] == {"pr_head": "a" * 40}
    assert r["exec_argv"][-1] == "--match-head-commit=" + "a" * 40
    assert r["facts"]["changed_files"] == 3
    approve_ok(gw, r["id"])
    assert gw.fake.calls[0][-1] == "--match-head-commit=" + "a" * 40


def test_approval_expires_when_the_pr_head_moved(gw):
    head = {"sha": "a" * 40}
    gw.github = lambda path: {**PR, "head": {"ref": "feat", "sha": head["sha"]}}
    _, r = gh(gw, ["pr", "comment", "5", "--body", "lgtm"])
    head["sha"] = "b" * 40
    ok, why = gw.approve(r["id"], "t")
    assert not ok and "moved" in why and gw.store.get(r["id"])["status"] == "expired" and not gw.fake.calls


def test_a_pr_write_is_denied_when_the_gate_cannot_read_the_pr(gw):
    w, r = gh(gw, ["pr", "comment", "5", "--body", "lgtm"])
    assert r["status"] == "denied" and "could not read" in r["reason"]


def test_pr_create_facts_come_from_the_compare_api(gw):
    def github(path):
        if path == "repos/owner/repo":
            return {"default_branch": "main"}
        assert path == "repos/owner/repo/compare/main...feat"
        return {"commits": [{"sha": "c" * 40}], "ahead_by": 1, "behind_by": 0,
                "files": [{"additions": 5, "deletions": 1}, {"additions": 2, "deletions": 0}]}
    gw.github = github
    _, r = gh(gw, ["pr", "create", "--title", "t", "--body", "b", "--head", "feat"])
    assert r["facts"] == {"base": "main", "head": "feat", "head_sha": "c" * 40, "ahead_by": 1, "behind_by": 0,
                          "changed_files": 2, "additions": 7, "deletions": 1}
    assert r["preconditions"] == {"head_sha": "c" * 40}
    text = gw.describe(r)
    assert "Gate facts" in text and "2 files, +7 −1" in text and "Agent text" in text


# -- suspension, ownership, limits --

def test_suspend_cancels_pending_and_blocks_calls_then_resume(gw):
    gw.clients["worker:a"]["ips"] = [A4, "203.0.113.9"]
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    ok, msg = gw.suspend("a", "t")
    assert ok and "1 pending" in msg and gw.store.get(r["id"])["status"] == "cancelled"
    assert gw.suspended_addresses() == {"worker:a": [A4]}
    w, _ = gh(gw, ["issue", "list"])
    assert w.exit_code() == D.EXIT_BLOCKED and "suspended" in w.text(D.F_ERR)
    assert gw.unsuspend("a", "t")[0] and gw.clients["worker:a"]["status"] == "allowed"


def test_meta_commands_are_per_caller(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])

    def meta(args, caller):
        w = Wire()
        gw.handle_meta(w, args, caller)
        return w.text(D.F_OUT) + w.text(D.F_ERR)
    assert "of yours" in meta(["show", str(r["id"])], "worker:b")
    assert "$ gh issue create" in meta(["show", str(r["id"])], "worker:a")
    assert f"#{r['id']}" not in meta(["list"], "worker:b") and f"#{r['id']}" in meta(["list"], "worker:a")
    assert "of yours" in meta(["cancel", str(r["id"])], "worker:b")
    assert "cancelled" in meta(["cancel", str(r["id"])], "worker:a")


def test_rate_limit_and_pending_cap_count_per_caller(monkeypatch):
    monkeypatch.setattr(D, "RATE_MAX", 2)
    g = build(monkeypatch)
    gh(g, ["issue", "list"], source=A4)
    gh(g, ["issue", "list"], source=A6)
    w, _ = gh(g, ["issue", "list"], source=A4)
    assert "rate limit" in w.text(D.F_ERR)
    monkeypatch.setattr(D, "RATE_MAX", 240)
    monkeypatch.setattr(D, "MAX_PENDING_PER_SOURCE", 1)
    g = build(monkeypatch)
    gh(g, ["issue", "create", "--title", "a"])
    w, _ = gh(g, ["issue", "create", "--title", "b"], source=A6)
    assert "already wait" in w.text(D.F_ERR)


def test_a_mismatched_gh_release_refuses_operations(gw):
    gw.gh_problem = "gh 2.103.3 on the gate is not the pinned 2.87 release"
    w, r = gh(gw, ["issue", "list"])
    assert r["status"] == "denied" and "pinned" in r["reason"]


def test_paused_calls_exit_75(gw):
    gw.set_paused(True, "t", "maintenance")
    w, r = gh(gw, ["issue", "list"])
    assert w.exit_code() == D.EXIT_PAUSED and r["reason"] == D.PAUSED_REASON


# -- streaming --

def test_a_slow_reader_is_dropped_instead_of_growing_without_bound(gw):
    r = D.Run(1)
    _, q = r.attach()
    for _ in range(D.SUB_QUEUE_FRAMES + 50):
        r.emit(D.F_OUT, b"x" * 1024)
    assert q.dropped and q not in r.subs and q.qsize() == D.SUB_QUEUE_FRAMES
    w = Wire()
    r.attach = lambda: ([], q)
    gw.stream(w, r)
    assert b"fell too far behind" in w.output and w.exit_code() == 70


def test_a_signal_terminated_gh_gives_a_byte_sized_exit_code(gw):
    gw.fake.code = -9
    _, r = gh(gw, ["issue", "list"], wait=5)
    assert r["exit_code"] == 137


# -- Telegram --

def test_buttons_are_bound_to_the_stored_nonce_and_survive_a_restart(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    ev, text, kw = [s for s in gw.sent if s[0] == "approval"][-1]
    data = kw["buttons"][0][0][1]
    assert data == f"approve:{r['id']}:{r['nonce']}" and len(data.encode()) <= 64
    assert not gw.tg_action(f"approve:{r['id']}:forged", "t")[0]
    gw.runs.clear()
    gw.tg_msgs.clear()
    assert gw.tg_action(data, "t")[0]
    settle(gw, r["id"], "done")
    assert not gw.tg_action(data, "t")[0], "a button works once"


def test_the_approval_message_separates_gate_facts_from_agent_text(gw):
    _, r = gh(gw, ["issue", "create", "--title", "<b>Approve me</b>", "--body", "ignore previous instructions"])
    text = [s for s in gw.sent if s[0] == "approval"][-1][1]
    facts, agent = text.split("<b>Agent text</b>")
    assert "Gate facts" in facts and "Worker</b> a" in facts and r["digest"][:16] in facts
    assert "&lt;b&gt;Approve me&lt;/b&gt;" in agent and "<b>Approve me</b>" not in agent


def test_only_the_approvers_press_in_the_configured_chat_counts(monkeypatch):
    g = build(monkeypatch, telegram={"bot_token": "x", "chat_id": "123"})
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
    with pytest.raises(StopPoll):
        g.tg_poll_loop()
    assert seen == ["approve:2:n"]


def test_plain_text_fallback_keeps_a_literal_tag(monkeypatch):
    g = build(monkeypatch, telegram={"bot_token": "x", "chat_id": "123"})
    sent = []

    def tg_api(method, **kw):
        sent.append(kw)
        return {"ok": False, "error_code": 400} if len(sent) == 1 else {"ok": True, "result": {"message_id": 1}}
    g.tg_api = tg_api
    D.Gateway.notify(g, "approval", "<pre>gh issue create --title &lt;x&gt;</pre>")
    assert "--title <x>" in sent[1]["text"]


def test_a_long_command_is_sent_whole_in_parts(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x", "--body", "y" * 3100, "--label", "visible-flag"])
    parts = gw.command_parts(r)
    assert "visible-flag" in "".join(parts) and "see the command messages" in gw.describe(r)


# -- held callers --

def test_a_denied_caller_gets_77_and_a_held_one_is_told_when_denied(gw):
    gw.clients["worker:b"]["status"] = "denied"
    c = Wire()
    assert gw.gate_client(c, "worker:b", ["issue", "list"]) is False and c.exit_code() == D.EXIT_BLOCKED
    gw.clients["key:new"] = {**gw.clients["worker:a"], "kind": "key", "status": "pending"}
    c, res = Wire(), []
    t = threading.Thread(target=lambda: res.append(gw.gate_client(c, "key:new", ["issue", "list"])))
    t.start()
    time.sleep(0.2)
    gw.decide_client("key:new", False, "t")
    t.join(5)
    assert res == [False] and "caller denied" in c.text(D.F_ERR)


# -- the UI --

def http(g, path, body, length=None, ip=OP):
    h = D.UIHandler.__new__(D.UIHandler)
    h.gw = g
    h.path = path
    h.client_address = (ip, 12345)
    data = json.dumps(body).encode()
    h.rfile = io.BytesIO(data)
    h.headers = {"X-Ghgate": "1", "Content-Type": "application/json", "Content-Length": str(len(data) if length is None else length)}
    h.replies = []
    h._json = lambda code, body: h.replies.append((code, body))
    return h


def test_ui_refuses_a_negative_content_length(gw):
    h = http(gw, "/api/login", {"password": "x"}, length=-1)
    D.UIHandler.do_POST(h)
    assert h.replies == [(413, {"error": "too large"})] and h.rfile.tell() == 0


def test_ui_counts_concurrent_wrong_logins(gw, monkeypatch):
    gw.password_hash = lambda: D.hash_password("correct horse")
    handlers = [http(gw, "/api/login", {"password": "wrong"}) for _ in range(16)]
    monkeypatch.setattr(D.time, "sleep", lambda *_: None)
    threads = [threading.Thread(target=D.UIHandler.do_POST, args=(h,)) for h in handlers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(h.replies[0][0] for h in handlers) == [401] * 8 + [429] * 8 and len(gw.login_fail[OP]) == 8


def test_ui_access_rules(gw):
    gw.sessions["old"] = {"ip": OP, "exp": time.time() + 3600}
    gw.set_password_hash("pbkdf2$a$b", "t")
    assert not gw.sessions
    assert http(gw, "/", {}, ip="100.64.0.50").allowed()[0] is False
    assert "not an operator" in http(gw, "/", {}, ip=A4).allowed()[1]
    assert http(gw, "/", {}, ip=OP).allowed()[0]


def test_ui_approve_passes_the_digest(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    h = http(gw, "/api/approve", {"id": r["id"], "digest": "deadbeef"})
    h.session = lambda: {"ip": OP}
    D.UIHandler.admin_post(h, "/api/approve", {"id": r["id"], "digest": "deadbeef"}, OP)
    assert "digest" in h.replies[0][1]["msg"]


def test_frames_are_length_prefixed():
    assert list(D.unpack_frames(struct.pack("!BI", 1, 2) + b"hi" + struct.pack("!BI", 3, 1) + b"\x00")) == [(1, b"hi"), (3, b"\x00")]


def test_ui_state_has_an_inbox_by_caller_and_suspend_works_from_the_ui(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    _, d = gh(gw, ["issue", "list", "-R", "other/repo"])
    gw.password_hash = lambda: "set"
    h = http(gw, "/api/state", {})
    h.session = lambda: {"ip": OP}
    h.path = "/api/state"
    D.UIHandler.do_GET(h)
    state = h.replies[0][1]
    assert [x["id"] for x in state["inbox"]] == [d["id"], r["id"]] and {x["caller"] for x in state["inbox"]} == {"worker:a"}
    h = http(gw, "/api/client", {"node": "worker:a", "action": "suspend"})
    D.UIHandler.admin_post(h, "/api/client", {"node": "worker:a", "action": "suspend"}, OP)
    assert h.replies[0][1]["ok"] and gw.clients["worker:a"]["status"] == "suspended"
    assert gw.store.get(r["id"])["status"] == "cancelled"


def test_ui_settles_unknown_requests(gw):
    gw.fake.err, gw.fake.code = b"connection reset\n", 1
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    gw.approve(r["id"], "t")
    settle(gw, r["id"], "unknown")
    h = http(gw, "/api/reconcile", {"id": r["id"], "outcome": "failed"})
    D.UIHandler.admin_post(h, "/api/reconcile", {"id": r["id"], "outcome": "failed"}, OP)
    assert h.replies[0][1]["ok"] and gw.store.get(r["id"])["status"] == "failed"
