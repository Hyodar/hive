"""Gate signatures and pushes, with real git and ssh-keygen on local repositories (a file:// remote stands in for GitHub)."""
import subprocess

import pytest

from ghgate import gitpush as G
from ghgate import signing as S

pytestmark = pytest.mark.local_tools
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
       "LANG": "C.UTF-8"}


def git(cwd, *args, **env):
    return subprocess.run(["git", "-C", str(cwd), *args], env={**ENV, **env}, check=True, capture_output=True, text=True).stdout.strip()


def commit(cwd, name, text):
    (cwd / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", f"add {name}\n\nbody of {name}", GIT_AUTHOR_NAME="Agent", GIT_AUTHOR_EMAIL="agent@worker",
        GIT_COMMITTER_NAME="Agent", GIT_COMMITTER_EMAIL="agent@worker")
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path):
    upstream = tmp_path / "upstream.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(upstream)], env=ENV, check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], env=ENV, check=True)
    base = commit(work, "a.txt", "a\n")
    git(work, "push", "-q", str(upstream), "main")
    signer = S.Signer(str(tmp_path / "keys"))
    signer.ensure()
    m = G.Mirror(str(tmp_path / "mirrors"), "owner/repo", ENV)
    m.url = str(upstream)
    return {"tmp": tmp_path, "upstream": upstream, "work": work, "base": base, "signer": signer, "mirror": m}


def bundle(world, head, *exclude):
    path = world["tmp"] / "push.bundle"
    git(world["work"], "bundle", "create", str(path), "main", *[f"^{x}" for x in exclude])
    return str(path)


def test_sign_and_verify_round_trip(tmp_path):
    s = S.Signer(str(tmp_path))
    pub = s.ensure()
    sig = s.sign(b"receipt body", "hive-receipt")
    assert S.verify(pub, "hive-receipt", b"receipt body", sig)
    assert not S.verify(pub, "hive-receipt", b"receipt body!", sig)
    assert not S.verify(pub, "hive-audit", b"receipt body", sig), "namespaces do not mix"
    with pytest.raises(ValueError):
        s.sign(b"x", "git")


def test_worker_keys_are_per_worker(tmp_path):
    s = S.Signer(str(tmp_path))
    a, b = s.worker_key("alpha"), s.worker_key("beta")
    assert a != b and S.pubkey(a) != S.pubkey(b) and s.worker_key("alpha") == a
    assert s.worker_key("gamma", create=False) is None
    with pytest.raises(ValueError):
        s.worker_key("../x")


def test_prepare_resigns_commits_and_push_lands_them(world):
    commit(world["work"], "b.txt", "b\n")
    c = commit(world["work"], "c.txt", "c\n")
    key = world["signer"].worker_key("alpha")
    facts = G.prepare(world["mirror"], bundle(world, c, world["base"]), "main", c, "u1", key, ("Franco", "franco@example.com"))
    assert facts["upstream"] == world["base"] and facts["commits"] == 2 and facts["head"] == c
    assert facts["changed_files"] == 2 and facts["additions"] == 2 and facts["deletions"] == 0
    new = facts["new_head"]
    m = world["mirror"]
    assert m.git("rev-parse", f"{new}^{{tree}}").strip() == git(world["work"], "rev-parse", f"{c}^{{tree}}")
    assert m.git("log", "-1", "--format=%an <%ae>|%cn <%ce>|%B", new).strip() == "Agent <agent@worker>|Franco <franco@example.com>|add c.txt\n\nbody of c.txt"
    assert m.git("rev-parse", f"{new}~2").strip() == world["base"]
    allowed = world["tmp"] / "allowed"
    allowed.write_text(f"franco@example.com {S.pubkey(key)}\n")
    ok = subprocess.run(["git", "-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={allowed}", "verify-commit", new],
                        env={**ENV, "GIT_DIR": m.path}, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    pushed, _ = G.push(m, "main", "u1", world["base"])
    assert pushed == new and git(world["upstream"], "rev-parse", "main") == new


def test_push_fails_when_the_branch_moved_after_approval(world):
    c = commit(world["work"], "c.txt", "c\n")
    key = world["signer"].worker_key("alpha")
    G.prepare(world["mirror"], bundle(world, c, world["base"]), "main", c, "u2", key, ("F", "f@x"))
    other = world["tmp"] / "other"
    subprocess.run(["git", "clone", "-q", str(world["upstream"]), str(other)], env=ENV, check=True)
    commit(other, "z.txt", "z\n")
    git(other, "push", "-q", "origin", "main")
    with pytest.raises(G.PushError):
        G.push(world["mirror"], "main", "u2", world["base"])


def test_a_bundle_that_does_not_extend_the_branch_is_refused(world):
    other = world["tmp"] / "other"
    subprocess.run(["git", "clone", "-q", str(world["upstream"]), str(other)], env=ENV, check=True)
    commit(other, "z.txt", "z\n")
    git(other, "push", "-q", "origin", "main")
    c = commit(world["work"], "c.txt", "c\n")
    with pytest.raises(G.PushError, match="fast-forward"):
        G.prepare(world["mirror"], bundle(world, c, world["base"]), "main", c, "u3", world["signer"].worker_key("alpha"), ("F", "f@x"))


def test_a_new_branch_and_a_signed_tag(world):
    git(world["work"], "checkout", "-q", "-b", "topic")
    c = commit(world["work"], "t.txt", "t\n")
    path = world["tmp"] / "topic.bundle"
    git(world["work"], "bundle", "create", str(path), "topic", f"^{world['base']}")
    m = world["mirror"]
    facts = G.prepare(m, str(path), "topic", c, "u4", world["signer"].worker_key("alpha"), ("F", "f@x"), tag="v1.0", tag_message="first")
    assert facts["upstream"] is None and facts["commits"] == 1
    G.push(m, "topic", "u4", None, tag="v1.0")
    assert git(world["upstream"], "rev-parse", "topic") == facts["new_head"]
    assert git(world["upstream"], "cat-file", "-t", "v1.0") == "tag"
    assert "-----BEGIN SSH SIGNATURE-----" in git(world["upstream"], "cat-file", "tag", "v1.0")
