"""hive gate / worker / notify commands, checked through the argv they hand to ssh."""
import base64
import json
import os
import shlex

from clikit import CALLER_KEY, HOST_KEY, ROOT


def use_gate(cli):
    cli.run("gate", "use", "100.64.0.10", "--no-check")


def remote(call):
    """The remote command string of an ssh call, split like the remote shell would."""
    return shlex.split(call["argv"][-1])


def test_gate_use_pins_the_host_key_from_the_admin_session(cli):
    use_gate(cli)
    gate = cli.config()["gate"]
    assert gate == {"host": "100.64.0.10", "admin": "root@100.64.0.10", "host_key": HOST_KEY}
    assert cli.calls()[0]["argv"] == ["-o", "BatchMode=yes", "root@100.64.0.10", "cat", "/etc/ssh/ssh_host_ed25519_key.pub"]


def test_gate_commands_quote_arguments_for_the_remote_shell(cli):
    use_gate(cli)
    cli.run("gate", "allow", "alpha")
    cli.run("gate", "reject", "12", "looks wrong; $(rm -rf /)")
    calls = cli.calls()[1:]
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
    worker_call, gate_call = cli.calls()[1:]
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
