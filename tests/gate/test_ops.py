"""The typed operation parser: what passes, what it rebuilds, and every bypass found in earlier audits."""
import hashlib

import pytest

from gatekit import GATE, load_script
from ghgate import ops
from ghgate import policy as P

H = {"repo": "Hyodar/ghgate-test", "branch": "feat/x"}
SHAPES = P.validate_policy({**P.DEFAULT_POLICY, "api_shapes": {
    "rest": [*P.DEFAULT_SHAPES["rest"], {"method": "POST", "path": "repos/{owner}/{repo}/issues/{number}/comments", "fields": ["body"]}],
    "graphql": {"pr-threads": {"query": "query($owner:String!,$repo:String!,$n:Int!){ repository(owner:$owner,name:$repo){ pullRequest(number:$n){ id } } }",
                               "variables": {"owner": "owner", "repo": "repo", "n": "number"}},
                "close": {"query": "mutation($id:ID!){ closeIssue(input:{issueId:$id}){ clientMutationId } }",
                          "variables": {"id": "string"}}}}})["api_shapes"]


def parse(argv, hints=H, files=None):
    return ops.parse(argv, hints, files or {}, SHAPES)


ACCEPTED = [
    (["issue", "list"], "issue list", "Hyodar/ghgate-test", ["issue", "list", "--repo=Hyodar/ghgate-test"]),
    (["issue", "list", "-R", "Hyodar/tundra", "-L", "10", "--state", "open"], "issue list", "Hyodar/tundra",
     ["issue", "list", "--limit=10", "--state=open", "--repo=Hyodar/tundra"]),
    (["issue", "list", "--repo=HYODAR/TUNDRA.git"], "issue list", "HYODAR/TUNDRA", None),
    (["pr", "view", "5", "--json", "title,state"], "pr view", "Hyodar/ghgate-test", None),
    (["pr", "view"], "pr view", "Hyodar/ghgate-test", None),
    (["pr", "merge", "5", "--squash"], "pr merge", "Hyodar/ghgate-test", ["pr", "merge", "5", "--squash", "--repo=Hyodar/ghgate-test"]),
    (["pr", "comment", "https://github.com/Hyodar/tundra/pull/7", "-b", "hi"], "pr comment", "Hyodar/tundra",
     ["pr", "comment", "7", "--body=hi", "--repo=Hyodar/tundra"]),
    (["issue", "create", "-R", "Hyodar/tundra", "--title", "--help"], "issue create", "Hyodar/tundra",
     ["issue", "create", "--title=--help", "--repo=Hyodar/tundra"]),
    (["repo", "create", "myrepo", "-h", "https://x", "--public"], "repo create", None,
     ["repo", "create", "myrepo", "--homepage=https://x", "--public"]),
    (["repo", "view", "Hyodar/tundra"], "repo view", "Hyodar/tundra", ["repo", "view", "Hyodar/tundra"]),
    (["release", "create", "v1", "--notes", "x"], "release create", "Hyodar/ghgate-test", None),
    (["workflow", "run", "ci.yml", "-f", "target=prod"], "workflow run", "Hyodar/ghgate-test", None),
    (["auth", "status"], "auth status", None, ["auth", "status"]),
    (["search", "code", "repo:Hyodar/tundra token"], "search code", "Hyodar/tundra", ["search", "code", "repo:Hyodar/tundra token"]),
    (["api", "repos/Hyodar/tundra/pulls/3/comments"], "api GET repos/{owner}/{repo}/pulls/{number}/comments", "Hyodar/tundra",
     ["api", "repos/Hyodar/tundra/pulls/3/comments", "--method=GET"]),
    (["api", "repos/{owner}/{repo}/issues/3/comments", "-f", "body=thanks"], "api POST repos/{owner}/{repo}/issues/{number}/comments",
     "Hyodar/ghgate-test", ["api", "repos/Hyodar/ghgate-test/issues/3/comments", "--method=POST", "--raw-field=body=thanks"]),
]


@pytest.mark.parametrize("argv,name,repo,exec_argv", ACCEPTED, ids=[" ".join(a[0])[:60] for a in ACCEPTED])
def test_accepted(argv, name, repo, exec_argv):
    op = parse(argv)
    assert isinstance(op, ops.Operation), op.reason
    assert op.name == name and op.repo == repo
    if exec_argv is not None:
        assert op.exec_argv == exec_argv


REFUSED = [
    (["pr", "-R", "Hyodar/tundra", "merge", "5"], "before the subcommand"),
    (["issue", "-R", "Hyodar/ghgate-test", "list"], "before the subcommand"),
    (["--repo", "Hyodar/tundra", "pr", "merge", "5"], "before the command"),
    (["issue", "list", "-R", "Hyodar/ghgate-test", "-R", "Hyodar/tundra"], "more than once"),
    (["issue", "list", "--repo=Hyodar/ghgate-test", "-R", "Hyodar/tundra"], "more than once"),
    (["issue", "list", "-RHyodar/tundra"], "stand alone"),
    (["pr", "view", "1", "-wq", ".x"], "stand alone"),
    (["issue", "list", "-L10"], "stand alone"),
    (["issue", "list", "--web"], "not a flag"),
    (["pr", "create", "--title", "t", "--body", "b", "--fill"], "not a flag"),
    (["pr", "create", "--title", "t", "--body", "b", "--dry-run"], "not a flag"),
    (["pr", "merge", "5", "--squash", "--admin"], "not a flag"),
    (["issue", "close", "https://github.com/Hyodar/tundra/issues/1", "-R", "Hyodar/ghgate-test"], "different repositories"),
    (["pr", "comment", "https://github.com/Hyodar/tundra/issues/1", "-b", "x"], "names an issue"),
    (["auth", "status", "--json", "hosts"], "not a flag"),
    (["auth", "status", "--show-token"], "not a flag"),
    (["auth", "token"], "credentials"),
    (["issue", "create", "--title", "--", "--repo", "Hyodar/tundra"], "'--'"),
    (["release", "create", "v1", "./asset.tgz", "--notes", "x"], "too many"),
    (["repo", "delete", "Hyodar/ghgate-test", "--yes"], "never relayed"),
    (["secret", "set", "X", "--body", "v"], "secrets"),
    (["extension", "install", "x/y"], "extensions"),
    (["alias", "set", "co", "pr checkout"], "aliases"),
    (["issue", "transfer", "1", "Secret/repo"], "not a command"),
    (["label", "clone", "Secret/repo"], "not a command"),
    (["pr", "comment", "-b", "x"], "positional"),
    (["pr", "comment", "feat/x", "-b", "x"], "expected a number"),
    (["pr", "create", "--title", "t"], "--body"),
    (["pr", "merge", "5"], "exactly one"),
    (["repo", "create", "x"], "exactly one"),
    (["issue", "create", "--title", "x", "--body-file", "/etc/passwd"], "not sent"),
    (["issue", "list", "-R", "../etc"], "owner/name"),
    (["issue", "create", "--title", "a\nb"], "single line"),
    (["search", "code", "repo:\"bad token"], "cannot read"),
    (["api", "repos/Hyodar/ghgate-test/issues", "-Ftitle=x"], "not a flag"),
    (["api", "repos/Hyodar/tundra/pulls/1/comments", "-H", "Authorization: x"], "not a flag"),
    (["api", "repos/Hyodar/tundra/pulls/1/comments", "--hostname", "evil.example"], "not a flag"),
    (["api", "-X", "DELETE", "repos/Hyodar/ghgate-test"], "matches no API shape"),
    (["api", "repositories/123/issues"], "matches no API shape"),
    (["api", "REPOS/Hyodar/tundra/pulls/1/comments"], "matches no API shape"),
    (["api", "repos/Hyodar/tundra/pulls/1/comments?per_page=100"], "query strings"),
    (["api", "https://api.github.com/user"], "relative paths"),
    (["api", "repos/a/b/issues/3/comments", "-f", "body=x", "-f", "title=y"], "field 'title'"),
    (["api", "repos/a/b/issues/3/comments", "-F", "body=@/etc/passwd"], "read files"),
    (["api", "graphql", "-f", "query=mutation{ deleteRepository(input:{}){ x } }"], "not one the policy names"),
    (["api", "graphql", "-f", "query=query($owner:String!,$repo:String!,$n:Int!){ repository(owner:$owner,name:$repo){ pullRequest(number:$n){ id } } }",
      "-f", "owner=a"], "variables must be exactly"),
]


@pytest.mark.parametrize("argv,why", REFUSED, ids=[" ".join(a[0])[:60] for a in REFUSED])
def test_refused(argv, why):
    r = parse(argv)
    assert isinstance(r, ops.Refusal), f"accepted: {r.exec_argv}"
    assert why in r.reason


def test_rebuilt_argv_never_carries_a_flag_the_parser_did_not_see():
    op = parse(["pr", "create", "--title", "t", "-b", "body", "-l", "a", "-l", "b", "-H", "topic"])
    assert op.exec_argv == ["pr", "create", "--body=body", "--head=topic", "--label=a", "--label=b", "--title=t",
                            "--repo=Hyodar/ghgate-test"]


def test_pr_create_takes_the_head_from_the_branch_hint():
    op = parse(["pr", "create", "--title", "t", "--body", "b"])
    assert op.params["--head"] == "feat/x"


def test_files_are_content_addressed():
    data = b"line one\n<script>"
    sha = hashlib.sha256(data).hexdigest()
    op = parse(["issue", "create", "--title", "x", "--body-file", "notes.md"], files={"notes.md": data})
    assert op.params["--body-file"] == f"file:{sha}" and f"--body-file=file:{sha}" in op.exec_argv
    assert op.files == {f"file:{sha}": {"name": "notes.md", "size": len(data), "flag": "--body-file"}}
    other = parse(["issue", "create", "--title", "x", "--body-file", "notes.md"], files={"notes.md": data + b"!"})
    assert op.content() != other.content(), "a different file is a different request"


def test_stdin_is_a_file_named_dash():
    op = parse(["pr", "comment", "5", "--body-file", "-"], files={"-": b"from stdin"})
    assert op.params["--body-file"].startswith("file:")


def test_search_qualifiers_are_read_whatever_their_case():
    assert parse(["search", "code", "REPO:Secret/repo token"]).repos == ["Secret/repo"]
    assert parse(["search", "issues", "Org:secret bug"]).repos == []


def test_search_scopes():
    assert parse(["search", "issues", "bug", "--repo", "a/b", "--repo", "c/d"]).repos == ["a/b", "c/d"]
    assert parse(["search", "issues", "bug", "--owner", "a"]).repos == []
    assert parse(["search", "issues", "org:a bug"]).repos == []
    assert parse(["search", "issues", "bug"]).repos == []


def test_graphql_documents_match_by_normalized_text():
    q = "# fetch the id\nquery ($owner: String!, $repo: String!, $n: Int!) {\n  repository(owner: $owner, name: $repo) {\n    pullRequest(number: $n) { id }\n  }\n}"
    op = parse(["api", "graphql", "-f", f"query={q}", "-f", "owner=Hyodar", "-f", "repo=tundra", "-F", "n=4"])
    assert op.name == "api graphql pr-threads" and op.repo == "Hyodar/tundra" and op.kind == ops.READ
    assert parse(["api", "graphql", "-f", "query=" + q.replace("id }", "id title }")]).reason.startswith("the GraphQL document")
    m = parse(["api", "graphql", "-f", "query=mutation($id:ID!){ closeIssue(input:{issueId:$id}){ clientMutationId } }", "-f", "id=I_1"])
    assert m.kind == ops.WRITE and m.sensitive and m.repos == []


def test_help_is_local():
    op = parse(["pr", "create", "--help"])
    assert op.kind == ops.HELP and op.exec_argv == ["pr", "create", "--help"]


def test_every_spec_is_consistent():
    for name, sp in ops.OPS.items():
        shorts = [f.short for f in sp.flags if f.short] + (["-q", "-t"] if sp.out else [])
        longs = [f.long for f in sp.flags]
        assert len(longs) == len(set(longs)), name
        if sp.scope == "repo":
            shorts.append("-R")
        assert len(shorts) == len(set(shorts)), f"{name}: duplicate short flags"
        for f in sp.flags:
            assert f.arg in (None, "file", "choice") or f.arg in ("line", "text", "int", "branch", "sha", "fields", "login",
                                                                  "color", "label", "workflow", "repo", "kv"), (name, f)


@pytest.mark.local_gh
def test_tables_match_the_pinned_gh_release():
    import os
    check_gh_flags = load_script("check_gh_flags", os.path.join(GATE, "bin", "check_gh_flags.py"))
    gh = "/usr/bin/gh"
    if not os.path.exists(gh):
        pytest.skip("no gh installed")
    if ops.GH_VERSION not in check_gh_flags.run_gh(gh, ["--version"]):
        pytest.skip("installed gh is not the pinned release")
    assert check_gh_flags.problems(gh) == []
