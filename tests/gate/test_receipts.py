"""Receipts, the audit chain and pushes through the gate."""
import base64
import json
import subprocess

import pytest

from ghgate import daemon as D
from ghgate import signing as S
from ghgate import verify as V
from gatekit import build, gh, make_pubkey, settle


def approve_ok(g, rid):
    ok, why = g.approve(rid, "telegram:franco")
    assert ok, why
    return settle(g, rid, "done", "failed", "unknown")


def test_a_write_that_ran_gets_a_signed_receipt(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    done = approve_ok(gw, r["id"])
    rec = done["receipt"]["receipt"]
    assert rec["request"] == r["id"] and rec["worker"] == "a" and rec["approved_by"] == "telegram:franco"
    assert rec["digest"] == r["digest"] and rec["policy_version"] == r["policy_version"] and rec["result"]["argv"] == r["exec_argv"]
    assert done["receipt"]["signature"].startswith("fakesig:hive-receipt:")
    exported = gw.admin({"op": "receipt", "id": r["id"]})
    assert exported["gate_key"] == "ssh-ed25519 FAKEGATEKEY" and exported["receipt"] == rec


def test_reads_get_no_receipt(gw):
    _, r = gh(gw, ["issue", "list"], wait=5)
    assert r["status"] == "done" and not r.get("receipt")
    assert "no receipt" in gw.admin({"op": "receipt", "id": r["id"]})["error"]


def test_every_transition_is_in_the_audit_chain(gw):
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    approve_ok(gw, r["id"])
    events = [(e["event"], e["data"].get("to") or e["data"].get("status")) for e in gw.store.audit_entries() if e["request_id"] == r["id"]]
    assert events == [("request", "queued"), ("state", "approved"), ("state", "executing"), ("state", "done"), ("receipt", None)]
    entries = gw.store.audit_entries()
    assert entries[0]["prev"] == "0" * 64 and all(b["prev"] == a["hash"] for a, b in zip(entries, entries[1:]))


@pytest.mark.local_tools
def test_the_audit_export_verifies_offline_and_tampering_is_found(gw, tmp_path):
    signer = S.Signer(str(tmp_path / "keys"))
    key = signer.ensure()
    gw.signer = signer
    gw.set_paused(True, "t")
    gw.set_paused(False, "t")
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    gw.deny(r["id"], "t", "no")
    lines = [json.dumps({"type": "hive-audit", "gate_key": key})] + [json.dumps(e) for e in gw.store.audit_entries()
                                                                     if e["sig"]]
    ok, msgs = V.check_audit(lines, key)
    assert ok, msgs
    tampered = json.loads(lines[2])
    tampered["data"]["by"] = "someone else"
    assert not V.check_audit([lines[0], lines[1], json.dumps(tampered), *lines[3:]], key)[0]
    assert not V.check_audit([lines[0], lines[1], *lines[3:]], key)[0], "a removed entry breaks the chain"
    other = S.Signer(str(tmp_path / "other")).ensure()
    assert not V.check_audit(lines, other)[0], "the pinned key decides, not the one the export names"


@pytest.mark.local_tools
def test_receipts_verify_offline(gw, tmp_path):
    gw.signer = S.Signer(str(tmp_path / "keys"))
    key = gw.signer.ensure()
    _, r = gh(gw, ["issue", "create", "--title", "x"])
    approve_ok(gw, r["id"])
    doc = gw.admin({"op": "receipt", "id": r["id"]})
    assert V.check_receipt(doc, key)[0]
    doc["receipt"]["approved_by"] = "nobody"
    assert not V.check_receipt(doc, key)[0]


# -- pushes, end to end with real git and keys; a file:// remote stands in for GitHub --

ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


def git(cwd, *args, **env):
    return subprocess.run(["git", "-C", str(cwd), *args], env={**ENV, **env}, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.local_tools
def test_a_push_is_resigned_approved_pushed_and_receipted(monkeypatch, tmp_path):
    g = build(monkeypatch, fake_gh=False, signing={"committer_name": "Franco", "committer_email": "franco@example.com"})
    g.signer = S.Signer(str(tmp_path / "keys"))
    gate_key = g.signer.ensure()
    pub = make_pubkey(b"alpha")
    g.enroll("alpha", pub, "t")
    g.clients["worker:alpha"]["status"] = "allowed"
    upstream = tmp_path / "upstream.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(upstream)], env=ENV, check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], env=ENV, check=True)
    ident = {"GIT_AUTHOR_NAME": "Agent", "GIT_AUTHOR_EMAIL": "a@w", "GIT_COMMITTER_NAME": "Agent", "GIT_COMMITTER_EMAIL": "a@w"}
    (work / "a").write_text("a")
    git(work, "add", "a")
    git(work, "commit", "-q", "-m", "a", **ident)
    git(work, "push", "-q", str(upstream), "main")
    base = git(work, "rev-parse", "HEAD")
    (work / "b").write_text("b")
    git(work, "add", "b")
    git(work, "commit", "-q", "-m", "add b", **ident)
    head = git(work, "rev-parse", "HEAD")
    bundle = tmp_path / "p.bundle"
    git(work, "bundle", "create", str(bundle), "main", f"^{base}")
    real_mirror = g.mirror

    def mirror(repo):
        m = real_mirror(repo)
        m.env = {**ENV, "GIT_DIR": m.path}
        m.url = str(upstream)
        return m
    monkeypatch.setattr(D, "MIRROR_DIR", str(tmp_path / "mirrors"))
    g.mirror = mirror
    files = {"p.bundle": base64.b64encode(bundle.read_bytes()).decode()}
    w, r = gh(g, ["git-push", "--branch", "main", "--head", head, "--bundle", "p.bundle"], key_fp=D.pubkey_fp(pub), files=files)
    assert r["status"] == "queued", r["reason"]
    f = r["facts"]
    assert f["upstream"] == base and f["commits"] == 1 and f["head"] == head and f["new_head"] != head
    assert r["preconditions"] == {"branch_tip": base} and f["signed_by"] == S.pubkey(g.signer.worker_key("alpha"))
    assert "1 files, +1" in g.describe(r)
    done = approve_ok(g, r["id"])
    assert done["status"] == "done", done["reason"]
    assert git(upstream, "rev-parse", "main") == f["new_head"]
    doc = g.admin({"op": "receipt", "id": r["id"]})
    assert doc["receipt"]["result"]["commits"] == [[head, f["new_head"]]] and V.check_receipt(doc, gate_key)[0]
    found = g.receipts_for("worker:alpha", [head])
    assert found and found[0]["request"] == r["id"] and found[0]["approved_by"] == "telegram:franco"


def test_pushes_need_an_enrolled_worker_and_a_committer(gw):
    data = base64.b64encode(b"not a bundle").decode()
    w, r = gh(gw, ["git-push", "--branch", "main", "--head", "a" * 40, "--bundle", "b"], files={"b": data})
    assert r["status"] == "denied" and "signing.committer" in r["reason"]


def test_ls_remote_is_a_read_the_policy_judges(gw):
    _, r = gh(gw, ["git-ls-remote", "-R", "other/repo"])
    assert r["status"] == "denied"
    gw.mirror = lambda repo: type("M", (), {"remote_refs": lambda self: {"refs/heads/main": "c" * 40}})()
    w, r = gh(gw, ["git-ls-remote"], wait=5)
    assert r["status"] == "done" and w.text(D.F_OUT) == "c" * 40 + "\trefs/heads/main\n"


def test_push_that_hits_a_moved_branch_expires(gw):
    gw.store.insert({"status": "queued", "caller": "worker:a", "op": "git-push", "kind": "write", "repo": "owner/repo",
                     "facts": {"branch": "main"}, "preconditions": {"branch_tip": "a" * 40}, "exec_argv": []})
    rid = gw.store.rows(1)[0]["id"]
    gw.mirror = lambda repo: type("M", (), {"tip": lambda self, b: "b" * 40})()
    ok, why = gw.check_preconditions(gw.store.get(rid))
    assert not ok and "moved" in why
