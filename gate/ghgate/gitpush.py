"""Pushes through the gate: a worker's bundle becomes commits signed with the worker's key.

The gate keeps a bare mirror per repository. prepare() fetches the upstream branch, unbundles the
worker's commits, checks they extend the upstream tip, and rewrites every commit the upstream does
not have with the same tree, author and message, the configured committer and an SSH signature by
the worker's key. The rewritten head waits under refs/hive/pending/<uid> until push() sends it with
--force-with-lease bound to the tip the approval saw.
"""
from __future__ import annotations

import os
import re
import subprocess

SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class PushError(Exception):
    pass


class Mirror:
    def __init__(self, root, repo, env):
        if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo) or ".." in repo:
            raise PushError("bad repository name")
        self.repo = repo
        self.path = os.path.join(root, repo.lower() + ".git")
        self.env = {**env, "GIT_DIR": self.path, "GIT_TERMINAL_PROMPT": "0"}
        self.url = f"https://github.com/{repo}.git"

    def git(self, *args, input=None, check=True, env=None, timeout=600):
        r = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
                            "-c", "credential.helper=!gh auth git-credential", "-c", "transfer.fsckObjects=true", *args],
                           env={**self.env, **(env or {})}, input=input, capture_output=True, timeout=timeout)
        if check and r.returncode != 0:
            raise PushError(f"git {args[0]}: {r.stderr.decode(errors='replace').strip()[-300:]}")
        return r.stdout.decode(errors="replace")

    def ok(self, *args):
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], env=self.env, capture_output=True).returncode == 0

    def init(self):
        if not os.path.isdir(self.path):
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", self.path], env=self.env, check=True, capture_output=True)
        return self

    def remote_refs(self):
        """{ref: sha} on GitHub for heads and tags."""
        out = {}
        for line in self.git("ls-remote", "--heads", "--tags", self.url).splitlines():
            sha, _, ref = line.partition("\t")
            if SHA_RE.match(sha) and not ref.endswith("^{}"):
                out[ref] = sha
        return out

    def tip(self, branch):
        return self.remote_refs().get(f"refs/heads/{branch}")

    def fetch(self, branch):
        """Fetch every upstream branch into refs/upstream/* (the worker's bundle may build on any of them);
        the tip of `branch`, or None when it does not exist yet."""
        self.git("fetch", "-q", "--no-tags", "--prune", self.url, "+refs/heads/*:refs/upstream/*")
        return self.tip(branch)


def _commit_parts(m, sha):
    raw = m.git("cat-file", "commit", sha)
    head, _, message = raw.partition("\n\n")
    fields = {"parent": []}
    for line in head.splitlines():
        k, _, v = line.partition(" ")
        if k == "parent":
            fields["parent"].append(v)
        elif k in ("tree", "author", "committer", "encoding"):
            fields[k] = v
    return fields, message


def _ident(value):
    """(name, email, date) from an author/committer header value 'Name <email> 1700000000 +0000'."""
    m = re.match(r"^(.*) <(.*)> (\d+ [+-]\d{4})$", value)
    if not m:
        raise PushError("commit identity not understood")
    return m.group(1), m.group(2), m.group(3)


def prepare(m, bundle_path, branch, head, uid, key_path, committer, tag=None, tag_message=""):
    """Unbundle, check, re-sign. Returns facts: upstream tip, new head, the commit map and a diff stat."""
    m.init()
    upstream = m.fetch(branch)
    m.git("bundle", "verify", bundle_path)
    m.git("fetch", "-q", "--no-tags", bundle_path, f"+{head}:refs/hive/incoming/{uid}")
    got = m.git("rev-parse", f"refs/hive/incoming/{uid}").strip()
    if got != head:
        raise PushError("the bundle does not contain the head it names")
    if upstream:
        if not m.ok("merge-base", "--is-ancestor", upstream, head):
            raise PushError(f"{branch} on GitHub ({upstream[:12]}) is not an ancestor of {head[:12]}: not a fast-forward")
    # only commits GitHub has on no branch are rewritten; everything reachable upstream keeps its identity
    revs = m.git("rev-list", "--reverse", "--topo-order", head, "--not", "--glob=refs/upstream/*").split()
    if not revs:
        raise PushError("nothing to push: GitHub already has these commits")
    if len(revs) > 1000:
        raise PushError("more than 1000 new commits in one push")
    mapping = {}
    name, email = committer
    sign = ["-c", "gpg.format=ssh", "-c", f"user.signingkey={key_path}", "-c", "commit.gpgsign=false"]
    for old in revs:
        fields, message = _commit_parts(m, old)
        a_name, a_email, a_date = _ident(fields["author"])
        _, _, c_date = _ident(fields["committer"])
        parents = []
        for p in fields["parent"]:
            parents += ["-p", mapping.get(p, p)]
        env = {"GIT_AUTHOR_NAME": a_name, "GIT_AUTHOR_EMAIL": a_email, "GIT_AUTHOR_DATE": a_date,
               "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email, "GIT_COMMITTER_DATE": c_date}
        new = m.git(*sign, "commit-tree", "-S", fields["tree"], *parents, input=message.encode(), env=env).strip()
        if not SHA_RE.match(new):
            raise PushError("git commit-tree did not return a commit")
        mapping[old] = new
    new_head = mapping[head]
    m.git("update-ref", f"refs/hive/pending/{uid}", new_head)
    m.git("update-ref", "-d", f"refs/hive/incoming/{uid}")
    if tag:
        # the mirror fetches no tags, so refs/tags holds only tags the gate made and signed itself
        m.git(*sign, "tag", "-s", "-f", "-m", tag_message or tag, tag, new_head,
              env={"GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email})
    base = upstream or m.git("hash-object", "-t", "tree", "/dev/null").strip()
    stat = m.git("diff", "--shortstat", base, new_head).strip()

    def count(word):
        found = re.search(rf"(\d+) {word}", stat)
        return int(found.group(1)) if found else 0
    files, adds, dels = count("files? changed"), count("insertions?"), count("deletions?")
    subjects = [m.git("log", "-1", "--format=%s", r).strip()[:200] for r in revs[-20:]]
    return {"branch": branch, "upstream": upstream, "head": head, "new_head": new_head, "commits": len(revs),
            "map": [[o, mapping[o]] for o in revs], "changed_files": files, "additions": adds, "deletions": dels,
            "subjects": subjects, "tag": tag}


def push(m, branch, uid, expected, tag=None):
    """Send the prepared head (and tag) with a lease on the tip the approval was bound to."""
    new_head = m.git("rev-parse", f"refs/hive/pending/{uid}").strip()
    specs = [f"{new_head}:refs/heads/{branch}"]
    leases = [f"--force-with-lease=refs/heads/{branch}:{expected or ''}"]
    if tag:
        specs.append(f"refs/tags/{tag}:refs/tags/{tag}")
        leases.append(f"--force-with-lease=refs/tags/{tag}:")
    out = m.git("push", "--atomic", "--porcelain", *leases, m.url, *specs, timeout=900)
    m.git("update-ref", "-d", f"refs/hive/pending/{uid}", check=False)
    if tag:
        m.git("tag", "-d", tag, check=False)
    return new_head, out
