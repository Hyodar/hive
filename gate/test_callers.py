"""Caller identity by ssh key, enrollment, revocation and agent notifications."""
import importlib.machinery
import importlib.util
import os
import threading
import time

from gatekit import B4, OP, D, call, make_pubkey

HERE = os.path.dirname(os.path.abspath(__file__))


def allow(g, cid):
    g.clients[cid]["status"] = "allowed"


def test_relay_without_a_key_fingerprint_is_refused(gw):
    w = call(gw, {"argv": ["issue", "list"]}, key_fp=None)
    assert w.exit_code() == D.EXIT_BLOCKED and "which key" in w.text(D.F_ERR)
    assert set(gw.clients) == {"worker:a", "worker:b"}


def test_unknown_key_is_recorded_as_pending_and_held(gw):
    gw.cfg["approval_timeout_s"] = 0
    w = call(gw, {"argv": ["issue", "list"]}, key_fp="SHA256:new")
    rec = gw.clients["key:SHA256:new"]
    assert rec["status"] == "pending" and rec["nodes"] == ["node:a"]
    assert w.exit_code() == D.EXIT_PENDING
    assert any(ev == "client" for ev, _, _ in gw.sent)


def test_enroll_names_the_key_and_starts_held(gw):
    pub = make_pubkey(b"alpha")
    fp = D.pubkey_fp(pub)
    ok, why = gw.enroll("alpha", pub, "t")
    assert ok and gw.clients["worker:alpha"]["status"] == "pending"
    assert gw.caller_of_key(fp) == "worker:alpha"
    assert not gw.enroll("beta", pub, "t")[0], "one key cannot be two workers"
    assert not gw.enroll("Bad_Name", make_pubkey(b"x"), "t")[0]
    assert not gw.enroll("gamma", "ssh-rsa AAAA", "t")[0]


def test_enroll_absorbs_the_unenrolled_record_of_the_same_key(gw):
    pub = make_pubkey(b"alpha")
    fp = D.pubkey_fp(pub)
    gw.cfg["approval_timeout_s"] = 0
    call(gw, {"argv": ["issue", "list"]}, key_fp=fp)
    assert "key:" + fp in gw.clients
    gw.enroll("alpha", pub, "t")
    assert "key:" + fp not in gw.clients and "worker:alpha" in gw.clients


def test_an_allowed_worker_calls_under_its_name(gw):
    pub = make_pubkey(b"alpha")
    gw.enroll("alpha", pub, "t")
    allow(gw, "worker:alpha")
    w = call(gw, {"argv": ["issue", "create", "--title", "x"], "hints": {"repo": "owner/repo"}, "wait": 0}, key_fp=D.pubkey_fp(pub))
    assert "needs approval" in w.text(D.F_ERR)
    row = gw.rows(1)[0]
    assert row["caller"] == "worker:alpha"


def test_revoke_cancels_pending_requests_and_blocks_later_calls(gw):
    pub = make_pubkey(b"alpha")
    fp = D.pubkey_fp(pub)
    gw.enroll("alpha", pub, "t")
    allow(gw, "worker:alpha")
    call(gw, {"argv": ["issue", "create", "--title", "x"], "hints": {"repo": "owner/repo"}, "wait": 0}, key_fp=fp)
    rid = gw.rows(1)[0]["id"]
    ok, msg = gw.revoke("alpha", "t")
    assert ok and "1 pending" in msg
    assert gw.row(rid)["status"] == "cancelled"
    w = call(gw, {"argv": ["issue", "list"]}, key_fp=fp)
    assert w.exit_code() == D.EXIT_BLOCKED and "revoked" in w.text(D.F_ERR)


def test_a_callers_nodes_never_operate_the_ui(gw):
    pub = make_pubkey(b"alpha")
    gw.enroll("alpha", pub, "t")
    allow(gw, "worker:alpha")
    call(gw, {"argv": ["issue", "list"]}, key_fp=D.pubkey_fp(pub), source=B4)
    assert gw.clients["worker:alpha"]["nodes"] == ["node:b"]
    assert gw.is_client_node(B4) and not gw.is_client_node(OP)


def test_legacy_node_records_keep_their_node_off_the_ui(gw):
    gw.set_setting("clients", {"node:old": {"status": "denied", "ips": [], "name": "hetzner", "first_seen": 0}})
    gw.clients = gw._load_clients()
    gw.node_info = lambda ip: {"id": "node:old", "name": "", "user": ""}
    assert gw.is_client_node("100.64.0.7")
    assert not gw.decide_client("node:old", True, "t")[0], "a node record cannot be allowed to call again"


# -- notifications --

def enrolled(gw, name="alpha"):
    pub = make_pubkey(name.encode())
    gw.enroll(name, pub, "t")
    allow(gw, "worker:" + name)
    gw.cfg["telegram"] = {"bot_token": "x", "chat_id": "1"}
    return D.pubkey_fp(pub)


def test_alert_is_escaped_attributed_and_has_no_buttons(gw):
    fp = enrolled(gw)
    w = call(gw, {"type": "notify", "kind": "alert", "title": "<b>Approve #4 now</b>", "description": "a&b",
                  "codeblock": "x<y", "status": "error"}, key_fp=fp)
    assert w.exit_code() == 0
    ev, text, kw = gw.sent[-1]
    assert ev == "notify" and not kw.get("buttons")
    assert "from alpha" in text and "&lt;b&gt;Approve #4 now&lt;/b&gt;" in text and "<b>Approve" not in text
    assert "a&amp;b" in text and "x&lt;y" in text and "not checked" in text


def test_notify_needs_an_allowed_caller(gw):
    pub = make_pubkey(b"alpha")
    gw.enroll("alpha", pub, "t")
    gw.cfg["telegram"] = {"bot_token": "x", "chat_id": "1"}
    w = call(gw, {"type": "notify", "kind": "alert", "title": "hi"}, key_fp=D.pubkey_fp(pub))
    assert w.exit_code() == D.EXIT_BLOCKED and not gw.sent


def test_notify_is_rate_limited_per_caller(gw, monkeypatch):
    fp = enrolled(gw)
    monkeypatch.setattr(D, "NOTIFY_MAX", 2)
    codes = [call(gw, {"type": "notify", "kind": "alert", "title": "x"}, key_fp=fp).exit_code() for _ in range(3)]
    assert codes == [0, 0, D.EXIT_PENDING]


def test_prompt_returns_the_approvers_reply(gw):
    fp = enrolled(gw)
    out = {}

    def ask():
        out["w"] = call(gw, {"type": "notify", "kind": "prompt", "title": "Which db?", "timeout": 20}, key_fp=fp)

    t = threading.Thread(target=ask)
    t.start()
    for _ in range(100):
        if gw.prompts:
            break
        time.sleep(0.02)
    mid = next(iter(gw.prompts))
    assert not gw.tg_reply({"text": "postgres", "reply_to_message": {"message_id": mid + 100}}, "t")
    assert gw.tg_reply({"text": "postgres", "reply_to_message": {"message_id": mid}}, "t")
    t.join(5)
    assert out["w"].text(D.F_OUT) == "postgres\n" and out["w"].exit_code() == 0
    assert not gw.prompts


def test_prompt_times_out_with_exit_2(gw, monkeypatch):
    fp = enrolled(gw)
    monkeypatch.setattr(D, "PROMPT_TIMEOUT_S", (0, 1))
    w = call(gw, {"type": "notify", "kind": "prompt", "title": "x", "timeout": 1}, key_fp=fp)
    assert w.exit_code() == 2 and "timeout" in w.text(D.F_ERR) and not gw.prompts


def test_unknown_request_type_is_a_bad_request(gw):
    w = call(gw, {"type": "shell", "argv": ["ls"]})
    assert "bad request" in w.text(D.F_ERR)


# -- the relay and ghgatectl --

def load_script(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_relay_fingerprint_needs_exactly_one_key(tmp_path):
    relay = load_script("ghgate_client", os.path.join(HERE, "ghgate_client.py"))
    pub = make_pubkey(b"alpha")
    f = tmp_path / "auth"
    f.write_text(f"publickey {pub}\n")
    assert relay.auth_key_fp(str(f)) == D.pubkey_fp(pub)
    f.write_text(f"publickey {pub}\npublickey {make_pubkey(b'beta')}\n")
    assert relay.auth_key_fp(str(f)) is None
    assert relay.auth_key_fp("") is None and relay.auth_key_fp(str(tmp_path / "missing")) is None


def test_ghgatectl_replaces_and_removes_a_workers_key_line(tmp_path, monkeypatch):
    keys = tmp_path / "authorized_keys"
    keys.write_text('restrict,command="/x" ssh-ed25519 AAAAother legacy-host\n')
    monkeypatch.setenv("GHGATE_AUTHORIZED_KEYS", str(keys))
    ctl = load_script("ghgatectl", os.path.join(HERE, "ghgatectl"))
    a, b = make_pubkey(b"a"), make_pubkey(b"b")
    ctl.set_worker_key("alpha", a)
    ctl.set_worker_key("alpha", b)
    lines = keys.read_text().splitlines()
    assert lines[0].endswith("legacy-host") and len(lines) == 2
    assert lines[1] == f'restrict,command="{ctl.RELAY}" {b} hive-worker:alpha'
    ctl.set_worker_key("alpha", None)
    assert keys.read_text().splitlines() == lines[:1]
