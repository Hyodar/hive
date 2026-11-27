import os
import sys, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import policy as P

POL = P.validate_policy({**P.DEFAULT_POLICY, "repos": {"Hyodar/ghgate-test": {"reads": "auto", "writes": "auto"},
                                                        "Hyodar/tundra": {"reads": "auto", "writes": "approve"},
                                                        "Secret/repo": {"reads": "deny", "writes": "deny"}}})
H = {"repo": "Hyodar/ghgate-test", "branch": "feat/x"}
fails = 0

def t(argv, verdict, hints=H, stdin=None, repo="<any>", op=None, note=""):
    global fails
    c = P.classify(argv, hints, stdin)
    v, why = P.decide(c, POL)
    ok = v == verdict and (repo == "<any>" or c.repo == repo) and (op is None or c.op == op)
    if not ok:
        fails += 1
    print(("ok  " if ok else "FAIL"), f"{verdict:8}", "gh " + " ".join(argv), "->", v, f"[{c.op} repo={c.repo} {why}]", note)

# plain
t(["issue", "list", "-R", "Hyodar/ghgate-test"], "run", repo="Hyodar/ghgate-test")
t(["issue", "create", "-R", "Hyodar/ghgate-test", "-t", "x"], "run")
t(["issue", "create", "-R", "Hyodar/tundra", "-t", "x"], "approve")
t(["pr", "merge", "5", "-R", "Hyodar/ghgate-test"], "approve", note="always_approve")
t(["repo", "delete", "Hyodar/ghgate-test", "--yes"], "blocked")
t(["issue", "list"], "run", repo="Hyodar/ghgate-test", note="hint")
t(["issue", "list", "-R", "HYODAR/GHGATE-TEST"], "run", note="case")
t(["issue", "list", "-R", "secret/REPO"], "blocked", note="read deny, case")
t(["issue", "list", "-R", "Hyodar/ghgate-test.git"], "run", repo="Hyodar/ghgate-test")
# bypasses found in the audit
t(["pr", "-R", "Hyodar/tundra", "merge", "5"], "blocked", note="flags before subcommand")
t(["issue", "-R", "Hyodar/ghgate-test", "list"], "blocked")
t(["issue", "create", "-R", "Hyodar/tundra", "--title", "--help"], "approve", op="issue create", note="--help as value")
t(["pr", "create", "--help"], "run", op="help")
t(["pr", "create", "-R", "Hyodar/tundra", "--title", "x", "--help"], "approve", op="pr create")
t(["repo", "create", "myrepo", "-h", "https://x", "--public"], "approve", op="repo create", note="-h is --homepage")
t(["issue", "list", "-R", "Hyodar/ghgate-test", "-R", "Hyodar/tundra"], "blocked", note="-R twice")
t(["issue", "list", "--repo=Hyodar/ghgate-test", "-R", "Hyodar/tundra"], "blocked")
t(["issue", "list", "-RHyodar/tundra"], "blocked", note="attached short value")
t(["pr", "view", "1", "-wq", ".x"], "blocked", note="bundle")
t(["issue", "list", "-L", "10"], "run")
t(["issue", "list", "-L10"], "blocked")
t(["issue", "close", "https://github.com/Hyodar/tundra/issues/1", "-R", "Hyodar/ghgate-test"], "blocked", note="URL vs -R")
t(["issue", "close", "https://github.com/Hyodar/tundra/issues/1"], "approve", repo="Hyodar/tundra")
t(["auth", "status"], "run")
t(["auth", "status", "--json", "hosts"], "blocked")
t(["auth", "status", "--show-token"], "blocked")
t(["auth", "token"], "blocked")
t(["--repo", "Hyodar/tundra", "pr", "merge", "5"], "blocked", note="root flag")
t(["pr"], "run", op="help")
t(["help", "pr", "merge"], "run", op="help")
# api
t(["api", "user"], "run", repo=None)
t(["api", "repos/Hyodar/tundra/issues"], "run", repo="Hyodar/tundra")
t(["api", "repos/Hyodar/tundra/issues", "-f", "title=x"], "approve", op="api POST")
t(["api", "repos/Hyodar/ghgate-test/issues", "-f", "title=x"], "run", op="api POST")
t(["api", "repos/Hyodar/ghgate-test/issues", "-Ftitle=x"], "blocked", note="attached -F")
t(["api", "-X", "DELETE", "repos/Hyodar/ghgate-test/issues/comments/1"], "approve", note="api DELETE")
t(["api", "-X", "DELETE", "repos/Hyodar/ghgate-test"], "blocked", note="repo deletion")
t(["api", "--method=delete", "repos/Hyodar/ghgate-test"], "blocked")
t(["api", "repos/Hyodar/ghgate-test/../../users/x"], "blocked", note="dotdot")
t(["api", "repositories/123/issues"], "blocked")
t(["api", "repositories/123"], "blocked")
t(["api", "user/keys", "-f", "key=ssh-ed25519 AAA"], "blocked", note="account creds")
t(["api", "user/keys"], "run", note="read ok")
t(["api", "user/repos", "-f", "name=x"], "approve", note="sensitive unscoped")
t(["api", "-X", "PATCH", "repos/Hyodar/ghgate-test", "-f", "visibility=public"], "approve", note="repo settings sensitive")
t(["api", "-X", "PATCH", "repos/Hyodar/ghgate-test/git/refs/heads/main", "-f", "sha=abc", "-F", "force=true"], "approve", note="ref update")
t(["api", "repos/Hyodar/ghgate-test/hooks", "-f", "config[url]=http://evil"], "approve", note="hooks")
t(["api", "repos/Hyodar/ghgate-test/actions/runners/registration-token", "-X", "POST"], "blocked")
t(["api", "repos/Hyodar/ghgate-test/issues/1/comments", "-f", "body=hi"], "run", note="plain write auto repo")
t(["api", "https://api.github.com/repos/Hyodar/ghgate-test"], "run")
t(["api", "https://uploads.github.com/x"], "blocked")
t(["api", "http://api.github.com/user"], "blocked")
t(["api", "repos/{owner}/{repo}/issues"], "run", repo="Hyodar/ghgate-test")
t(["api", "repos/{owner}/{repo}/issues"], "blocked", hints={}, note="placeholder w/o context")
t(["api", "user", "-H", "Authorization: token x"], "blocked")
t(["api", "user", "--header=authorization: x"], "blocked")
t(["api", "user", "-H", "Accept: application/json"], "run")
t(["api", "markdown", "-f", "text=hi"], "run", op="api POST", note="markdown render is a read")
t(["api", "--hostname", "ghe.x", "user"], "blocked")
t(["api", "-X", "GET", "repos/Hyodar/ghgate-test/issues", "-f", "state=open"], "run", note="GET with params")
t(["api", "repos/Hyodar/ghgate-test/contents/x", "-X", "PUT", "-f", "content=a"], "approve")
t(["api", "repos/Hyodar/ghgate-test/pulls/1/merge", "-X", "PUT"], "approve")
# graphql
t(["api", "graphql", "-f", "query=query { viewer { login } }"], "run", op="api graphql")
t(["api", "graphql", "-f", "query={ viewer { login } }"], "run")
t(["api", "graphql", "-f", "query=mutation { addComment(input:{subjectId:\"x\", body:\"y\"}) { clientMutationId } }"], "approve", repo=None)
t(["api", "graphql", "-f", "query=query { repository(owner:\"Hyodar\", name:\"ghgate-test\") { id } } mutation M { deleteIssue(input:{issueId:\"x\"}) { clientMutationId } }", "-f", "operationName=M"], "approve", note="operationName decoy")
t(["api", "graphql", "-f", "query=query { repository(owner:\"Hyodar\", name:\"ghgate-test\") { id } }"], "run", repo="Hyodar/ghgate-test")
t(["api", "graphql", "-f", "query=query { a: repository(owner:\"Hyodar\", name:\"ghgate-test\") { id } b: repository(owner:\"Secret\", name:\"repo\") { id } }"], "blocked", note="touches a denied repo")
t(["api", "graphql", "-f", "query=query { repository(owner:\"Hyodar\", name:\"x\") { id } } # mutation"], "run", note="comment ignored")
t(["api", "graphql", "-f", "query=query { search(query:\"mutation\", type:ISSUE, first:1) { issueCount } }"], "run", note="string ignored")
t(["api", "graphql", "-F", "owner=Hyodar", "-F", "name=ghgate-test", "-f", "query=query($owner:String!,$name:String!){ repository(owner:$owner, name:$name){ id } }"], "run", repo="Hyodar/ghgate-test")
t(["api", "graphql", "--input", "-"], "approve", stdin=b'{"query":"mutation { x }"}', note="stdin mutation")
t(["api", "graphql", "--input", "-"], "run", stdin=b'{"query":"query { viewer { login } }"}')
t(["api", "graphql"], "approve", note="no query visible -> treated as mutation")
# files
assert P.check_files(["--body-file", "/etc/passwd"], "/nonexistent")
assert P.check_files(["-F", "f=@/proc/self/environ"], "/nonexistent")
assert P.check_files(["--notes-file", "~/x"], "/nonexistent")
assert P.check_files(["../../etc/passwd"], "/tmp") 
assert P.check_files(["-F", "f=@-"], "/nonexistent") is None
assert P.check_files(["--body-file", "-"], "/nonexistent") is None
assert P.check_files(["nonexistent-file"], "/nonexistent") is None
print("ok   check_files")
# redaction
print("ok   redact" if P.redact(["secret", "set", "X", "-b", "hunter2", "-R", "a/b"]) == ["secret", "set", "X", "-b", "[redacted]", "-R", "a/b"] else "FAIL redact1")
print("ok   redact" if P.redact(["api", "x", "-f", "encrypted_value=abc", "-f", "key_id=1"]) == ["api", "x", "-f", "encrypted_value=[redacted]", "-f", "key_id=1"] else "FAIL redact2")
print("ok   redact" if P.redact(["api", "x", "--field=token=abc"]) == ["api", "x", "--field=token=[redacted]"] else "FAIL redact3")
assert P.stdin_sensitive(["secret", "set", "X"]) and P.stdin_sensitive(["api", "repos/a/b/actions/secrets/X", "--input", "-"]) and not P.stdin_sensitive(["issue", "create", "--body-file", "-"])
print("ok   stdin_sensitive")
# policy validation
try:
    P.validate_policy({**P.DEFAULT_POLICY, "unscoped": {"reads": "auto", "writes": "auto"}}); print("FAIL unscoped auto accepted"); fails += 1
except ValueError as e: print("ok   unscoped auto rejected:", e)
try:
    P.validate_policy({**P.DEFAULT_POLICY, "repos": {"a/b": {}, "A/B": {}}}); print("FAIL case dup accepted"); fails += 1
except ValueError as e: print("ok   case dup rejected")
# audit 2026-11-07: what the classifier must keep getting right
t(["api", "graphql", "-f", 'query=query Q { viewer { login } }\n# """\nmutation M { x }\n# """', "-f", "operationName=M"], "approve", op="api graphql mutation", note="comment-wrapped mutation")
t(["api", "graphql", "-f", "query=query Q { viewer { login } } # c\rmutation M { x }"], "approve", op="api graphql mutation", note="CR ends a comment")
t(["api", "graphql", "-f", 'query={repository(owner:"Secr\\u0065t",name:"repo"){id}}'], "blocked", note="escaped owner decoded")
t(["api", "graphql", "-f", 'query={a:repository(owner:"Hyodar",name:"ghgate-test"){id} b:repository(owner:"Hyodar",name:"tundra"){id}}'], "run", note="reads: both auto")
t(["api", "graphql", "-f", 'query=mutation{a} query{b:repository(owner:"Hyodar",name:"ghgate-test"){id}}'], "approve", note="mutation anywhere")
t(["api", "graphql", "-f", 'query={repository(owner:"""Hyodar""",name:"x"){id}}'], "approve", note="unresolved repo needs a human")
t(["api", "graphql", "-f", "query={viewer{login}}", "-f", "query=mutation{x}"], "blocked", note="query twice")
t(["api", "markdown", "--field=text=@/etc/hostname"], "blocked", note="typed field reads a file")
t(["api", "markdown", "-F", "text=@-"], "run", note="stdin stays allowed")
assert P.check_files(["--field=text=@/etc/hostname"], "/nonexistent")
assert P.check_files(["../../etc/passwd#label"], "/tmp")
t(["api", "repos/Hyodar/ghgate-test", "--template", "--", "-XDELETE"], "blocked", note="-- refused")
t(["issue", "create", "--title", "--", "--repo", "Hyodar/tundra"], "blocked")
t(["release", "create", "v1", "./asset.tgz", "--notes", "x"], "blocked", note="release assets")
t(["release", "create", "v1", "--notes", "x"], "run", op="release create")
t(["project", "delete", "1", "--owner", "x"], "approve", repo=None, note="projects are unscoped")
t(["project", "unknown"], "blocked")
t(["secret", "set", "X", "--org", "other", "--body", "v"], "approve", repo=None, note="org scope unscoped")
t(["issue", "transfer", "1", "Secret/repo", "-R", "Hyodar/ghgate-test"], "blocked", note="destination checked")
t(["label", "clone", "Secret/repo", "-R", "Hyodar/ghgate-test"], "blocked", note="source checked")
t(["search", "code", "repo:Secret/repo token"], "blocked", note="repo: qualifier")
t(["search", "code", "repo:Hyodar/ghgate-test token"], "run", repo="Hyodar/ghgate-test")
t(["api", "search/code?q=repo:Secret/repo+token"], "blocked")
t(["api", "repos/Hyodar/ghgate-test/dispatches", "-f", "event_type=x"], "approve", note="dispatches sensitive")
t(["api", "repos/Hyodar/ghgate-test/Hooks", "-f", "name=web"], "approve", note="case-insensitive sensitive")
t(["api", "REPOS/Hyodar/ghgate-test"], "blocked", note="uppercase root")
t(["workflow", "run", "ci.yml"], "approve", note="workflow run sensitive")
relaxed = P.validate_policy({**POL, "always_approve": []})
v = P.decide(P.classify(["secret", "set", "X", "--body", "v"], H), relaxed)[0]
print("ok   sensitive ops are not configurable" if v == "approve" else "FAIL sensitive ops configurable"); fails += v != "approve"
v = P.redact(["api", "user", "--header=X-Token: abc"])
print("ok   redact --header=" if v == ["api", "user", "--header=X-Token: [redacted]"] else "FAIL redact --header="); fails += v != ["api", "user", "--header=X-Token: [redacted]"]
v = P.redact(["api", "graphql", "-f", 'query=mutation{ x(password:"hunter2") }'])[3]
print("ok   redact graphql literal" if "hunter2" not in v and "[redacted]" in v else "FAIL redact graphql literal"); fails += "hunter2" in v
assert P.stdin_sensitive(["api", "graphql", "--input", "-"], b'{"query":"mutation{ x(password:\\"h\\") }"}')
assert not P.stdin_sensitive(["api", "graphql", "--input", "-"], b'{"query":"{ viewer { login } }"}')
print("ok   stdin_sensitive graphql")
v = P.redact(["api", "repos/a/b", "-X", "PATCH", "-F", "private=false", "-f", "private_key=abc"])
print("ok   private=false stays visible, private_key does not" if v[5] == "private=false" and v[7] == "private_key=[redacted]" else f"FAIL redact private: {v}"); fails += v[5] != "private=false"



def test_all_checks_pass():
    assert fails == 0


if __name__ == "__main__":
    print("FAILS:", fails)
    sys.exit(1 if fails else 0)
