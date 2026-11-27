"""Policy for the gate: who may run which typed operation on which repository.

decide(op, worker, policy) -> (outcome, reason) with outcome "allow" | "approve" | "deny".
validate_policy(obj) checks and normalises a policy.json; policy_version() names a policy.
redact(argv) is what may be logged, shown and sent.

The policy is a small table, evaluated the same way every time (docs/policy.md):

1. always_deny names operations that never run.
2. rules are tried in order; the first whose worker, repo, op and params all match decides
   for that repository. Patterns are shell globs; repo "" means a call that names no repository.
3. Otherwise the repository's mode decides: the worker's own repo list when the policy has an
   entry for that worker (a repository it does not list is denied, reads included), else the
   global repos table, else default. Calls without a repository use unscoped.
4. Floors: a write that would be allowed still needs approval when it is in always_approve or the
   operation is sensitive, and an unscoped write is never allowed without a human.
5. A call that names several repositories gets the strictest outcome among them.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import re

from . import ops

MODES = {"auto": "allow", "allow": "allow", "approve": "approve", "deny": "deny"}
RANK = {"allow": 0, "approve": 1, "deny": 2}
WORKER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
RULE_KEYS = {"worker", "repo", "op", "params", "outcome", "note"}
GQL_TYPES = {"owner", "repo", "number", "string", "sha"}
SECRET_KEY_RE = re.compile(r"secret|token|passw|private_?key|encrypted_value|authorization|credential|api_?key", re.I)

DEFAULT_SHAPES = {
    "rest": [
        {"method": "GET", "path": "repos/{owner}/{repo}/pulls/{number}/comments"},
        {"method": "GET", "path": "repos/{owner}/{repo}/pulls/{number}/reviews"},
        {"method": "GET", "path": "repos/{owner}/{repo}/pulls/{number}/files"},
        {"method": "GET", "path": "repos/{owner}/{repo}/issues/{number}/comments"},
        {"method": "GET", "path": "repos/{owner}/{repo}/commits/{sha}/check-runs"},
        {"method": "GET", "path": "repos/{owner}/{repo}/actions/runs/{number}/jobs"},
    ],
    "graphql": {},
}

DEFAULT_POLICY = {
    "default": {"reads": "deny", "writes": "deny"},
    "unscoped": {"reads": "approve", "writes": "approve"},
    "repos": {},
    "workers": {},
    "rules": [],
    "always_approve": [],
    "always_deny": [],
    "api_shapes": DEFAULT_SHAPES,
}


def _modes(m, where, writes_default="approve", reads_default="approve"):
    m = m or {}
    if not isinstance(m, dict):
        raise ValueError(f"{where}: must be an object with reads and writes")
    out = {"reads": m.get("reads", reads_default), "writes": m.get("writes", writes_default)}
    for k in ("reads", "writes"):
        if out[k] not in MODES:
            raise ValueError(f"{where}.{k}: must be one of auto, allow, approve, deny")
    return out


def _repos(table, where):
    out, seen = {}, {}
    for name, m in (table or {}).items():
        if not ops.REPO_RE.match(name):
            raise ValueError(f"{where}: bad repo name {name!r}")
        if name.lower() in seen:
            raise ValueError(f"{where}: {name!r} and {seen[name.lower()]!r} differ only by case")
        seen[name.lower()] = name
        out[name] = _modes(m, f"{where}.{name}", reads_default="auto")
    return out


def _shapes(sh):
    sh = sh if sh is not None else DEFAULT_SHAPES
    if not isinstance(sh, dict):
        raise ValueError("api_shapes: must be an object with rest and graphql")
    rest = []
    for i, s in enumerate(sh.get("rest") or []):
        if not isinstance(s, dict) or set(s) - {"method", "path", "fields", "sensitive", "note"}:
            raise ValueError(f"api_shapes.rest[{i}]: keys are method, path, fields, sensitive, note")
        method = str(s.get("method", "")).upper()
        if method not in ("GET", "POST", "PATCH", "PUT", "DELETE"):
            raise ValueError(f"api_shapes.rest[{i}].method: GET, POST, PATCH, PUT or DELETE")
        path = s.get("path")
        if not isinstance(path, str) or path.startswith("/") or "?" in path:
            raise ValueError(f"api_shapes.rest[{i}].path: a relative path pattern")
        try:
            ops.shape_regex(path)
        except (ValueError, re.error) as e:
            raise ValueError(f"api_shapes.rest[{i}].path: {e}") from None
        fields = s.get("fields") or []
        if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
            raise ValueError(f"api_shapes.rest[{i}].fields: a list of field names")
        entry = {"method": method, "path": path, "fields": sorted(set(fields))}
        if method in ("PUT", "DELETE") or s.get("sensitive"):
            entry["sensitive"] = str(s.get("sensitive") or f"{method} requests always need a human")
        rest.append(entry)
    gql = {}
    for name, d in (sh.get("graphql") or {}).items():
        if not re.match(r"^[a-z0-9][a-z0-9-]{0,62}$", name) or not isinstance(d, dict) or not isinstance(d.get("query"), str):
            raise ValueError(f"api_shapes.graphql.{name}: a lowercase name with a query string")
        variables = d.get("variables") or {}
        if not isinstance(variables, dict) or not all(t in GQL_TYPES for t in variables.values()):
            raise ValueError(f"api_shapes.graphql.{name}.variables: types are {sorted(GQL_TYPES)}")
        mutation = re.search(r"\b(mutation|subscription)\b", ops.gql_normalize(d["query"])) is not None
        kind = d.get("kind", "write" if mutation else "read")
        if kind not in ("read", "write") or (mutation and kind != "write"):
            raise ValueError(f"api_shapes.graphql.{name}.kind: a document with a mutation is a write")
        gql[name] = {"query": d["query"], "variables": dict(sorted(variables.items())), "kind": kind}
    return {"rest": rest, "graphql": gql}


def validate_policy(p):
    if not isinstance(p, dict):
        raise ValueError("policy must be an object")
    unknown = set(p) - set(DEFAULT_POLICY)
    if unknown:
        raise ValueError(f"unknown policy keys: {sorted(unknown)}")
    out = {"default": _modes(p.get("default"), "default", writes_default="deny", reads_default="deny"),
           "unscoped": _modes(p.get("unscoped"), "unscoped")}
    if MODES[out["unscoped"]["writes"]] == "allow":
        raise ValueError("unscoped.writes cannot allow: unscoped writes are account-level (repo create, forks)")
    out["repos"] = _repos(p.get("repos"), "repos")
    workers = {}
    for name, w in (p.get("workers") or {}).items():
        if not WORKER_RE.match(name) or not isinstance(w, dict) or set(w) - {"repos", "unscoped", "note"}:
            raise ValueError(f"workers.{name}: a worker name with repos and optionally unscoped")
        entry = {"repos": _repos(w.get("repos"), f"workers.{name}.repos")}
        if "unscoped" in w:
            entry["unscoped"] = _modes(w["unscoped"], f"workers.{name}.unscoped")
            if MODES[entry["unscoped"]["writes"]] == "allow":
                raise ValueError(f"workers.{name}.unscoped.writes cannot allow")
        workers[name] = entry
    out["workers"] = workers
    rules = []
    for i, r in enumerate(p.get("rules") or []):
        if not isinstance(r, dict) or set(r) - RULE_KEYS or r.get("outcome") not in ("allow", "approve", "deny"):
            raise ValueError(f"rules[{i}]: keys {sorted(RULE_KEYS)}, outcome allow|approve|deny")
        for k in ("worker", "repo", "op"):
            if not isinstance(r.get(k, "*"), str):
                raise ValueError(f"rules[{i}].{k}: a glob string")
        params = r.get("params") or {}
        if not isinstance(params, dict) or not all(isinstance(v, (str, bool)) for v in params.values()):
            raise ValueError(f"rules[{i}].params: flag -> exact value")
        rules.append({"worker": r.get("worker", "*"), "repo": r.get("repo", "*"), "op": r.get("op", "*"),
                      "params": params, "outcome": r["outcome"], **({"note": str(r["note"])} if "note" in r else {})})
    out["rules"] = rules
    for key in ("always_approve", "always_deny"):
        lst = p.get(key) or []
        if not isinstance(lst, list) or not all(isinstance(x, str) for x in lst):
            raise ValueError(f"{key}: must be a list of operation names")
        out[key] = sorted(set(x.strip() for x in lst if x.strip()))
    out["api_shapes"] = _shapes(p.get("api_shapes"))
    return out


def policy_version(pol):
    """sha256 over the normalised policy: receipts and requests name the policy that judged them."""
    return hashlib.sha256(json.dumps(pol, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _rule_matches(r, worker, repo, op):
    if not fnmatch.fnmatchcase(worker, r["worker"]):
        return False
    if repo == "":
        if r["repo"] not in ("", "*"):
            return False
    elif not fnmatch.fnmatchcase(repo.lower(), r["repo"].lower()):
        return False
    if not fnmatch.fnmatchcase(op.name, r["op"]):
        return False
    for k, want in r["params"].items():
        have = op.params.get(k)
        if isinstance(have, list):
            if want not in have:
                return False
        elif have != want:
            return False
    return True


def _mode(pol, worker, repo, field):
    entry = pol["workers"].get(worker)
    if repo == "":
        modes = (entry or {}).get("unscoped") or pol["unscoped"]
        return MODES[modes[field]], "calls without a repository"
    if entry is not None:
        lc = {k.lower(): (k, v) for k, v in entry["repos"].items()}
        if repo.lower() in lc:
            return MODES[lc[repo.lower()][1][field]], f"{repo} in worker {worker}'s list"
        return "deny", f"{repo} is not in worker {worker}'s list"
    lc = {k.lower(): (k, v) for k, v in pol["repos"].items()}
    if repo.lower() in lc:
        return MODES[lc[repo.lower()][1][field]], repo
    return MODES[pol["default"][field]], f"{repo} (not listed, default)"


def decide(op, worker, pol):
    """(outcome, reason) for a typed operation from `worker` under the normalised policy `pol`."""
    if isinstance(op, ops.Refusal):
        return "deny", op.reason
    if op.kind == ops.HELP:
        return "allow", "help"
    if op.name in pol["always_deny"] or op.name.split(" ")[0] + " *" in pol["always_deny"]:
        return "deny", f"{op.name} is in always_deny"
    field = "reads" if op.kind == ops.READ else "writes"
    verdicts = []
    for repo in (op.repos or [""]):
        rule = next((r for r in pol["rules"] if _rule_matches(r, worker, repo, op)), None)
        if rule:
            why = f"rule {rule['worker']}/{rule['repo'] or '(no repo)'}/{rule['op']}" + (f" ({rule['note']})" if rule.get("note") else "")
            verdicts.append((rule["outcome"], why))
        else:
            mode, where = _mode(pol, worker, repo, field)
            verdicts.append((mode, f"{field} on {where}"))
    outcome, why = max(verdicts, key=lambda v: RANK[v[0]])
    if outcome == "allow" and op.kind == ops.WRITE:
        if op.name in pol["always_approve"]:
            return "approve", f"{op.name} is in always_approve"
        if op.sensitive:
            return "approve", op.sensitive
        if not op.repos:
            return "approve", "writes without a repository always need a human"
    word = {"allow": "allowed", "approve": "needs approval", "deny": "denied"}[outcome]
    return outcome, f"{why}: {word}"


def redact(argv):
    """argv with secret-looking field values replaced; this is what gets logged, shown and sent."""
    out = list(argv)
    i = 0
    while i < len(out):
        t = out[i]
        if t in ("-f", "-F", "--raw-field", "--field") and i + 1 < len(out):
            k, sep, _ = out[i + 1].partition("=")
            if sep and SECRET_KEY_RE.search(k):
                out[i + 1] = f"{k}=[redacted]"
            i += 2
            continue
        if t.startswith(("--raw-field=", "--field=", "-f=", "-F=")):
            flag, _, kv = t.partition("=")
            k, sep, _ = kv.partition("=")
            if sep and SECRET_KEY_RE.search(k):
                out[i] = f"{flag}={k}=[redacted]"
        i += 1
    return out
