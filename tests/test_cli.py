"""hive gate / worker / notify commands, checked through the argv they hand to ssh."""
import base64
import json
import os
import shlex
import shutil
import subprocess

from clikit import CALLER_KEY, HOST_KEY, ROOT


def use_gate(cli):
    cli.run("gate", "use", "100.64.0.10", "--no-check")


def remote(call):
    """The remote command string of an ssh call, split like the remote shell would."""
    return shlex.split(call["argv"][-1])


def test_gate_use_pins_the_host_key_from_the_admin_session(cli):
    use_gate(cli)
    gate = cli.config()["gate"]
    assert gate == {"host": "100.64.0.10", "admin": "root@100.64.0.10", "host_key": HOST_KEY,
                    "signing_key": "ssh-ed25519 AAAAgatesigningkey"}
    assert cli.calls()[0]["argv"] == ["-o", "BatchMode=yes", "root@100.64.0.10", "cat", "/etc/ssh/ssh_host_ed25519_key.pub"]


def test_gate_commands_quote_arguments_for_the_remote_shell(cli):
    use_gate(cli)
    cli.run("gate", "allow", "alpha")
    cli.run("gate", "reject", "12", "looks wrong; $(rm -rf /)")
    calls = cli.calls()[2:]
    assert remote(calls[0]) == ["ghgatectl", "allow-client", "alpha"]
    assert remote(calls[1]) == ["ghgatectl", "deny", "12", "looks wrong; $(rm -rf /)"]
    assert all(c["argv"][-2] == "root@100.64.0.10" for c in calls)


def test_gate_commands_need_a_configured_gate(cli):
    r = cli.run("gate", "status", check=False)
    assert r.returncode != 0 and "hive gate use" in r.stderr


def test_worker_enroll_pins_the_gate_and_registers_the_key(cli):
    use_gate(cli)
    cli.add_worker("alpha")
    cli.run("worker", "enroll", "alpha")
    worker_call, gate_call = cli.calls()[2:]
    assert worker_call["argv"][-2] == "worker@alpha"
    assert remote(worker_call) == ["sudo", "bash", "-s", "--", "100.64.0.10", HOST_KEY]
    assert "Host hive-gate" in worker_call["stdin"] and 'printf' in worker_call["stdin"]
    assert remote(gate_call) == ["ghgatectl", "enroll", "alpha", CALLER_KEY]


def test_worker_rm_revokes_on_the_gate(cli):
    use_gate(cli)
    cli.add_worker("alpha")
    cli.run("worker", "rm", "alpha")
    assert remote(cli.calls()[-1]) == ["ghgatectl", "revoke", "alpha"]
    assert "alpha" not in json.loads((cli.hive_dir / "workers.json").read_text())["workers"]


def test_worker_rm_still_removes_when_the_gate_is_unreachable(cli):
    use_gate(cli)
    cli.add_worker("alpha")
    cli.env["FAKE_SSH_EXIT"] = "255"
    r = cli.run("worker", "rm", "alpha")
    assert "Could not revoke" in r.stderr


def decode(call):
    cmd = call["argv"][-1]
    assert cmd.startswith("ghgate ")
    b64 = cmd.split(" ", 1)[1]
    return json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))


def test_alertme_sends_a_notify_request_to_the_gate(cli):
    exe = os.path.join(ROOT, "tools/notify/notify")
    link = cli.bin / "alertme"
    link.symlink_to(exe)
    cli.run("--title", "Build done", "-d", "all <green>", "-s", "success", exe=str(link))
    msg = decode(cli.calls()[-1])
    assert msg == {"v": 1, "type": "notify", "kind": "alert", "title": "Build done", "description": "all <green>",
                   "codeblock": "", "status": "success", "timeout": 300}
    assert cli.calls()[-1]["argv"][:4] == ["-T", "-n", "-o", "BatchMode=yes"] and "hive-gate" in cli.calls()[-1]["argv"]


def test_promptme_passes_the_timeout_and_exit_code(cli):
    exe = os.path.join(ROOT, "tools/notify/notify")
    link = cli.bin / "promptme"
    link.symlink_to(exe)
    cli.env["FAKE_SSH_EXIT"] = "2"
    r = cli.run("-t", "Which db?", "-T", "60", exe=str(link), check=False)
    assert r.returncode == 2
    msg = decode(cli.calls()[-1])
    assert msg["kind"] == "prompt" and msg["timeout"] == 60


def test_alertme_rejects_bad_status_before_calling_ssh(cli):
    exe = os.path.join(ROOT, "tools/notify/notify")
    link = cli.bin / "alertme"
    link.symlink_to(exe)
    r = cli.run("-t", "x", "-s", "loud", exe=str(link), check=False)
    assert r.returncode == 64 and not cli.calls()


def test_gh_shim_sends_argv_and_hints(cli):
    exe = os.path.join(ROOT, "gate/gh-wrapper.sh")
    cli.run("pr", "view", "5", "--json", "title", exe=exe)
    msg = decode(cli.calls()[-1])
    assert msg["type"] == "gh" and msg["argv"] == ["pr", "view", "5", "--json", "title"]
    assert "hive-gate" in cli.calls()[-1]["argv"]


def test_worker_suspend_contains_on_the_gate_first_then_the_worker(cli):
    use_gate(cli)
    cli.add_worker("alpha")
    cli.run("worker", "suspend", "alpha")
    gate_call, worker_call = cli.calls()[2:]
    assert remote(gate_call) == ["ghgatectl", "suspend", "alpha"]
    assert worker_call["argv"][-2:] == ["worker@alpha", "sudo hive-egress suspend"]
    assert json.loads((cli.hive_dir / "workers.json").read_text())["workers"]["alpha"]["state"] == "suspended"
    cli.run("worker", "resume", "alpha")
    assert remote(cli.calls()[-2]) == ["ghgatectl", "resume", "alpha"]
    assert json.loads((cli.hive_dir / "workers.json").read_text())["workers"]["alpha"]["state"] == "active"


def test_worker_egress_pushes_the_manager_allowlist(cli):
    cli.add_worker("alpha")
    cli.run("worker", "egress", "alpha")
    push, apply = cli.calls()
    assert "registry.npmjs.org" in push["stdin"] and "install -m 644 /dev/stdin /etc/hive/egress-allow.txt" in push["argv"][-1]
    assert apply["argv"][-1] == "sudo hive-egress apply"
    assert (cli.hive_dir / "egress-allow.txt").exists()


def test_gate_reconcile_and_retry(cli):
    use_gate(cli)
    cli.run("gate", "reconcile", "7", "done", "comment is there")
    cli.run("gate", "retry", "8")
    assert remote(cli.calls()[-2]) == ["ghgatectl", "reconcile", "7", "done", "comment is there"]
    assert remote(cli.calls()[-1]) == ["ghgatectl", "retry", "8"]


def test_gh_shim_sends_a_request_id_and_the_files_it_names(cli):
    exe = os.path.join(ROOT, "gate/gh-wrapper.sh")
    (cli.tmp / "notes.md").write_text("# release notes\n")
    cli.run("release", "create", "v1", "--notes-file", "notes.md", exe=exe)
    call = cli.calls()[-1]
    msg = decode(call)
    assert len(msg["request_id"]) == 36 and msg["bundle"] and msg["stdin"]
    bundle = json.loads(call["stdin"])
    assert base64.b64decode(bundle["files"]["notes.md"]) == b"# release notes\n" and bundle["stdin"] is None
    assert "-n" not in call["argv"]


def test_gh_shim_bundles_stdin_and_replays_it_on_retry(cli):
    exe = os.path.join(ROOT, "gate/gh-wrapper.sh")
    cli.env["FAKE_SSH_EXIT"] = "255"
    r = cli.run("pr", "comment", "5", "--body-file", "-", exe=exe, input="from stdin", check=False)
    assert r.returncode == 255 and len(cli.calls()) == 3
    for call in cli.calls():
        assert base64.b64decode(json.loads(call["stdin"])["stdin"]) == b"from stdin"


def test_gh_shim_retries_a_dropped_connection_with_the_same_request_id(cli):
    exe = os.path.join(ROOT, "gate/gh-wrapper.sh")
    cli.env["FAKE_SSH_EXIT"] = "255"
    cli.env["GHGATE_REQUEST_ID"] = "fixed-id-0001"
    r = cli.run("issue", "list", exe=exe, check=False)
    assert r.returncode == 255 and "fixed-id-0001" in r.stderr
    ids = {decode(c)["request_id"] for c in cli.calls()}
    assert len(cli.calls()) == 3 and ids == {"fixed-id-0001"}


def test_egress_ruleset_lists_the_allowlist(tmp_path):
    allow = tmp_path / "allow.txt"
    allow.write_text("# comment\n10.1.2.0/24\n2001:db8::1\n192.0.2.7\nnot valid!\n")
    r = subprocess.run([os.path.join(ROOT, "tools/egress/hive-egress"), "print"], env={**os.environ, "HIVE_EGRESS_ALLOW": str(allow)},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "elements = { 10.1.2.0/24,192.0.2.7 }" in r.stdout and "elements = { 2001:db8::1 }" in r.stdout
    assert "policy drop" in r.stdout and "skipping unreadable entry" in r.stderr
    if shutil.which("nft"):
        chk = subprocess.run(["nft", "-c", "-f", "-"], input=r.stdout, capture_output=True, text=True)
        assert "syntax error" not in chk.stderr, chk.stderr


GIT_ENV = {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@x",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def sh_git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], env={**os.environ, **GIT_ENV}, check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(cwd, name):
    (cwd / name).write_text(name)
    sh_git(cwd, "add", name)
    sh_git(cwd, "commit", "-q", "-m", f"add {name}")
    return sh_git(cwd, "rev-parse", "HEAD")


def test_repo_fetch_quarantines_and_accept_integrates(cli):
    home = cli.tmp / "workerhome"
    home.mkdir()
    cli.env.update({**GIT_ENV, "FAKE_SSH_LOCAL": "1", "FAKE_REMOTE_HOME": str(home)})
    proj = cli.tmp / "proj"
    subprocess.run(["git", "init", "-q", "-b", "main", str(proj)], check=True)
    a = commit(proj, "a")
    cli.add_worker("alpha")

    def hive(*args, check=True):
        r = subprocess.run([os.path.join(ROOT, "hive"), *args], env=cli.env, cwd=proj, capture_output=True, text=True, timeout=60)
        if check:
            assert r.returncode == 0, r.stdout + r.stderr
        return r
    hive("repo", "send", "alpha", "main")
    sent = json.loads((cli.hive_dir / "workers.json").read_text())["workers"]["alpha"]["sent"]
    assert sent == {"proj": {"main": a}}
    b = commit(home / "proj", "b")
    out = hive("repo", "fetch", "alpha", "main").stdout
    assert sh_git(proj, "rev-parse", "refs/hive/incoming/alpha/main") == b
    assert sh_git(proj, "rev-parse", "main") == a, "fetch never moves a local branch"
    assert "builds on what you last sent" in out and "add b" in out and "hive repo accept alpha main" in out
    assert "Fast-forwarded main" in hive("repo", "accept", "alpha", "main").stdout
    assert sh_git(proj, "rev-parse", "main") == b and (proj / "b").exists()
    # diverged: the local branch moved too, so accept makes a side branch
    commit(proj, "c")
    d = commit(home / "proj", "d")
    hive("repo", "fetch", "alpha", "main")
    out = hive("repo", "accept", "alpha", "main").stdout
    assert "created hive/alpha/main" in out
    assert sh_git(proj, "rev-parse", "hive/alpha/main") == d and sh_git(proj, "log", "-1", "--format=%s", "main") == "add c"
    assert "nothing new" in hive("repo", "fetch", "alpha", "main").stdout


def test_repo_fetch_refuses_oversized_bundles(cli):
    home = cli.tmp / "workerhome"
    home.mkdir()
    cli.env.update({**GIT_ENV, "FAKE_SSH_LOCAL": "1", "FAKE_REMOTE_HOME": str(home)})
    proj = cli.tmp / "proj"
    subprocess.run(["git", "init", "-q", "-b", "main", str(proj)], check=True)
    commit(proj, "a")
    cli.add_worker("alpha")
    r = subprocess.run([os.path.join(ROOT, "hive"), "repo", "send", "alpha", "main"], env=cli.env, cwd=proj, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    big = home / "proj" / "big.bin"
    big.write_bytes(os.urandom(2 * 1024 * 1024))
    sh_git(home / "proj", "add", "big.bin")
    sh_git(home / "proj", "commit", "-q", "-m", "big")
    r = subprocess.run([os.path.join(ROOT, "hive"), "repo", "fetch", "alpha", "main", "--max-size", "1"], env=cli.env, cwd=proj,
                       capture_output=True, text=True)
    assert r.returncode == 1 and "over --max-size" in r.stderr
    assert subprocess.run(["git", "-C", str(proj), "rev-parse", "-q", "--verify", "refs/hive/incoming/alpha/main"],
                          capture_output=True).returncode != 0


def test_gh_ghgate_push_bundles_only_what_github_lacks(cli):
    repo = cli.tmp / "w"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    a = commit(repo, "a")
    b = commit(repo, "b")
    cli.env.update(GIT_ENV)
    cli.env["FAKE_LS_REMOTE"] = f"{a}\trefs/heads/main\n{'f' * 40}\trefs/heads/unknown-here\n"
    r = subprocess.run([os.path.join(ROOT, "gate/gh-wrapper.sh"), "ghgate", "push"], env=cli.env, cwd=repo,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    ls, push = cli.calls()
    assert decode(ls)["argv"] == ["git-ls-remote"]
    msg = decode(push)
    assert msg["argv"][:5] == ["git-push", "--branch", "main", "--head", b] and msg["argv"][5] == "--bundle"
    data = base64.b64decode(json.loads(push["stdin"])["files"][msg["argv"][6]])
    bundle = cli.tmp / "got.bundle"
    bundle.write_bytes(data)
    heads = subprocess.run(["git", "bundle", "list-heads", str(bundle)], capture_output=True, text=True, check=True).stdout
    assert heads.split() == [b, "refs/heads/main"]
    assert f"-{a}" in bundle.read_bytes().decode(errors="replace"), "the commit GitHub has is a prerequisite, not content"
    assert not os.path.exists(msg["argv"][6]), "the temporary bundle is removed"


def test_gh_ghgate_push_with_nothing_new(cli):
    repo = cli.tmp / "w"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    a = commit(repo, "a")
    cli.env.update(GIT_ENV)
    cli.env["FAKE_LS_REMOTE"] = f"{a}\trefs/heads/main\n"
    r = subprocess.run([os.path.join(ROOT, "gate/gh-wrapper.sh"), "ghgate", "push"], env=cli.env, cwd=repo,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and "nothing to push" in r.stderr and len(cli.calls()) == 1
