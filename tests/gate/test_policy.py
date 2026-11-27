"""Policy evaluation and validation."""
import pytest

from ghgate import ops
from ghgate import policy as P

H = {"repo": "Hyodar/tundra", "branch": "feat/x"}


def pol(**kw):
    return P.validate_policy({**P.DEFAULT_POLICY, **kw})


def decide(argv, worker="alpha", policy=None, hints=H):
    policy = policy or BASE
    op = ops.parse(argv, hints, {}, policy["api_shapes"])
    return P.decide(op, worker, policy)[0]


BASE = pol(repos={"Hyodar/tundra": {"reads": "auto", "writes": "approve"},
                  "Hyodar/ghgate-test": {"reads": "auto", "writes": "auto"},
                  "Secret/repo": {"reads": "deny", "writes": "deny"}},
           workers={"beta": {"repos": {"Hyodar/ghgate-test": {"reads": "auto", "writes": "auto"}}}},
           rules=[{"worker": "*", "repo": "Hyodar/*", "op": "release delete", "outcome": "deny", "note": "keep releases"},
                  {"worker": "alpha", "repo": "Hyodar/ghgate-test", "op": "pr create", "params": {"--base": "main"}, "outcome": "approve"}],
           always_approve=["label create"], always_deny=["run cancel"])

CASES = [
    (["issue", "list"], "alpha", "allow", "global repos table"),
    (["issue", "create", "--title", "x"], "alpha", "approve", "repo writes approve"),
    (["issue", "create", "--title", "x", "-R", "Hyodar/ghgate-test"], "alpha", "allow", "auto writes"),
    (["issue", "list", "-R", "secret/REPO"], "alpha", "deny", "denied repo, case-insensitive"),
    (["issue", "list", "-R", "Other/repo"], "alpha", "deny", "default denies unlisted reads"),
    (["issue", "list", "-R", "Hyodar/tundra"], "beta", "deny", "reads are capabilities: not in beta's list"),
    (["issue", "list", "-R", "Hyodar/ghgate-test"], "beta", "allow", "in beta's list"),
    (["release", "delete", "v1", "-R", "Hyodar/ghgate-test"], "alpha", "deny", "first matching rule"),
    (["pr", "create", "--title", "t", "-b", "b", "-B", "main", "-R", "Hyodar/ghgate-test"], "alpha", "approve", "rule with params"),
    (["pr", "create", "--title", "t", "-b", "b", "-B", "dev", "-R", "Hyodar/ghgate-test"], "alpha", "allow", "params differ"),
    (["pr", "merge", "5", "--squash", "-R", "Hyodar/ghgate-test"], "alpha", "approve", "sensitive floor"),
    (["workflow", "run", "ci.yml", "-R", "Hyodar/ghgate-test"], "alpha", "approve", "sensitive floor"),
    (["label", "create", "bug", "-R", "Hyodar/ghgate-test"], "alpha", "approve", "always_approve floor"),
    (["run", "cancel", "12", "-R", "Hyodar/ghgate-test"], "alpha", "deny", "always_deny"),
    (["repo", "create", "x", "--private"], "alpha", "approve", "unscoped writes"),
    (["search", "issues", "x", "--repo", "Hyodar/ghgate-test", "--repo", "Secret/repo"], "alpha", "deny", "strictest repo wins"),
    (["search", "issues", "x"], "alpha", "approve", "unscoped read"),
    (["auth", "status"], "alpha", "approve", "unscoped read"),
    (["pr", "create", "--help"], "alpha", "allow", "help"),
    (["secret", "list"], "alpha", "deny", "refused by the parser"),
    (["api", "repos/Hyodar/tundra/pulls/1/comments"], "alpha", "allow", "api shape read"),
    (["api", "repos/Hyodar/tundra/pulls/1"], "alpha", "deny", "unlisted api shape"),
]


@pytest.mark.parametrize("argv,worker,want,note", CASES, ids=[c[3] + ": " + " ".join(c[0])[:40] for c in CASES])
def test_decide(argv, worker, want, note):
    assert decide(argv, worker) == want


def test_rule_cannot_lower_the_sensitive_floor():
    p = pol(repos={"a/b": {"reads": "auto", "writes": "auto"}}, rules=[{"op": "pr merge", "repo": "a/b", "outcome": "allow"}])
    assert decide(["pr", "merge", "1", "--squash", "-R", "a/b"], policy=p) == "approve"


def test_rule_for_calls_without_a_repository():
    p = pol(rules=[{"repo": "", "op": "auth status", "outcome": "allow"}])
    assert decide(["auth", "status"], policy=p) == "allow"
    assert decide(["search", "issues", "x"], policy=p) == "approve"


def test_unscoped_write_is_never_automatic():
    p = pol(rules=[{"repo": "", "op": "repo create", "outcome": "allow"}])
    assert decide(["repo", "create", "x", "--private"], policy=p) == "approve"


@pytest.mark.parametrize("bad,why", [
    ({"surprise": 1}, "unknown policy keys"),
    ({"unscoped": {"reads": "auto", "writes": "auto"}}, "unscoped.writes"),
    ({"repos": {"a/b": {}, "A/B": {}}}, "differ only by case"),
    ({"repos": {"a/b": {"reads": "maybe"}}}, "must be one of"),
    ({"workers": {"Bad Name": {"repos": {}}}}, "workers."),
    ({"rules": [{"op": "pr merge", "outcome": "sure"}]}, "outcome"),
    ({"rules": [{"op": "pr merge", "outcome": "allow", "when": "always"}]}, "keys"),
    ({"api_shapes": {"rest": [{"method": "GET", "path": "repos/{owner}/{nope}"}]}}, "unknown placeholder"),
    ({"api_shapes": {"rest": [{"method": "GET", "path": "/user"}]}}, "relative path"),
    ({"api_shapes": {"graphql": {"x": {"query": "mutation{ a }", "kind": "read"}}}}, "mutation is a write"),
])
def test_validate_rejects(bad, why):
    with pytest.raises(ValueError, match=why):
        P.validate_policy({**P.DEFAULT_POLICY, **bad})


def test_old_policy_files_still_load():
    old = {"default": {"reads": "auto", "writes": "approve"}, "unscoped": {"reads": "auto", "writes": "approve"},
           "repos": {"a/b": {"reads": "auto", "writes": "approve"}}, "always_approve": ["pr merge"], "always_deny": ["repo delete"]}
    p = P.validate_policy(old)
    assert p["workers"] == {} and p["rules"] == [] and p["api_shapes"]["rest"]


def test_policy_version_names_the_content():
    a = P.policy_version(BASE)
    assert a == P.policy_version(P.validate_policy(BASE))
    assert a != P.policy_version(pol(always_deny=["x"]))


def test_redact():
    assert P.redact(["api", "x", "-f", "token=abc", "--raw-field=password=p", "-f", "private=false"]) == \
        ["api", "x", "-f", "token=[redacted]", "--raw-field=password=[redacted]", "-f", "private=false"]
