"""Typed gh operations: the closed set of gh invocations the gate executes.

parse(argv, hints, files, stdin, shapes) -> Operation | Refusal. Pure: no I/O.

An invocation is accepted only when its command path names an operation in OPS, every flag is
one that operation lists (no aliases, no bundled or attached short flags, no `--`), every value has
the declared type and the positionals have the declared shape. The gate then runs the argv it
rebuilds from the parsed operation (`Operation.exec_argv`: long flags as --flag=value, the
repository always explicit), never the argv it received, so what was judged is what runs.
`gh api` passes only for the REST shapes and GraphQL documents the policy names (api_shapes).
The flag tables were taken from gh GH_VERSION's help output; check_gh_flags.py compares them
with an installed gh before the pin is moved.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

GH_VERSION = "2.87"          # gh release family the tables below were checked against
READ, WRITE, HELP = "read", "write", "help"

SEG = r"[A-Za-z0-9_.-]+"
REPO_RE = re.compile(rf"^(?!\.\.?/){SEG}/(?!\.\.?$){SEG}$")
REPO_URL_RE = re.compile(rf"^https://github\.com/({SEG})/({SEG})/(pull|issues)/([1-9][0-9]{{0,9}})/?$")
BRANCH_RE = re.compile(r"^(?!-)(?!.*\.\.)(?!.*//)(?!.*@\{)(?!.*\.lock$)[A-Za-z0-9_./+-]{1,200}$")
NUMBER_RE = re.compile(r"^[1-9][0-9]{0,9}$")
INT_RE = re.compile(r"^[0-9]{1,6}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
FIELDS_RE = re.compile(r"^[A-Za-z][A-Za-z,]{0,500}$")
LOGIN_RE = re.compile(r"^(@me|[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:/[A-Za-z0-9_.-]{1,100})?)$")
COLOR_RE = re.compile(r"^#?[0-9A-Fa-f]{6}$")
WORKFLOW_RE = re.compile(r"^[A-Za-z0-9_. -]{1,200}$")
MAX_TEXT = 65536
MAX_LINE = 1024


@dataclass(frozen=True)
class Flag:
    long: str
    short: str | None = None
    arg: str | None = None          # None: boolean; else a value type in VALUE_CHECKS, or "file"
    multi: bool = False
    choices: tuple = ()


@dataclass(frozen=True)
class Spec:
    name: str
    kind: str
    flags: tuple = ()
    pos: tuple = ()                 # positional value types, in order
    pos_min: int = 0
    pos_rest: str | None = None     # type of any further positionals (search terms)
    scope: str = "repo"             # repo | unscoped | search | pos-repo | create
    target: str | None = None       # "pr" or "issue": the first positional names it
    sensitive: str = ""             # non-empty: needs a human even where the policy allows writes
    out: bool = False               # accepts --json/--jq/--template
    runner: str = "gh"              # "gate": the gate carries it out itself (git pushes), not gh
    required: tuple = ()            # flags that must be given


@dataclass
class Operation:
    name: str
    kind: str
    repo: str | None
    repos: list
    params: dict                    # canonical long flag -> value / list of values / True
    positionals: list
    exec_argv: list
    target: dict = field(default_factory=dict)    # {"pr": 5} / {"issue": 3} / {"branch": ...}
    files: dict = field(default_factory=dict)     # "file:<sha256>" -> {"name", "size", "flag"}: contents the shim sent
    sensitive: str = ""
    detail: str = ""

    def content(self) -> dict:
        """What the call is, for digests: everything that decides what runs."""
        return {"op": self.name, "kind": self.kind, "repo": self.repo, "repos": sorted(self.repos),
                "params": self.params, "positionals": self.positionals, "exec_argv": self.exec_argv,
                "target": self.target, "files": sorted(self.files)}


@dataclass
class Refusal:
    name: str
    reason: str
    kind: str = "deny"


def _flags(*specs):
    return tuple(specs)


REPO_FLAG = Flag("--repo", "-R", "repo")
OUT_FLAGS = (Flag("--json", None, "fields"), Flag("--jq", "-q", "line"), Flag("--template", "-t", "line"))
STATE = ("open", "closed", "merged", "all")


def spec(name, kind, *flags, **kw):
    return Spec(name, kind, _flags(*flags), **kw)


OPS = {s.name: s for s in (
    # issues
    spec("issue list", READ, Flag("--state", "-s", "choice", choices=("open", "closed", "all")),
         Flag("--label", "-l", "line", multi=True), Flag("--assignee", "-a", "login"), Flag("--author", "-A", "login"),
         Flag("--milestone", "-m", "line"), Flag("--search", "-S", "line"), Flag("--limit", "-L", "int"),
         Flag("--mention", None, "login"), out=True),
    spec("issue view", READ, Flag("--comments", "-c"), pos=("number",), pos_min=1, target="issue", out=True),
    spec("issue status", READ, out=True),
    spec("issue create", WRITE, Flag("--title", "-t", "line"), Flag("--body", "-b", "text"), Flag("--body-file", "-F", "file"),
         Flag("--label", "-l", "line", multi=True), Flag("--assignee", "-a", "login", multi=True),
         Flag("--milestone", "-m", "line"), Flag("--project", "-p", "line", multi=True)),
    spec("issue comment", WRITE, Flag("--body", "-b", "text"), Flag("--body-file", "-F", "file"),
         pos=("number",), pos_min=1, target="issue"),
    spec("issue close", WRITE, Flag("--comment", "-c", "text"),
         Flag("--reason", "-r", "choice", choices=("completed", "not planned")), pos=("number",), pos_min=1, target="issue"),
    spec("issue reopen", WRITE, Flag("--comment", "-c", "text"), pos=("number",), pos_min=1, target="issue"),
    spec("issue edit", WRITE, Flag("--title", "-t", "line"), Flag("--body", "-b", "text"), Flag("--body-file", "-F", "file"),
         Flag("--add-label", None, "line", multi=True), Flag("--remove-label", None, "line", multi=True),
         Flag("--add-assignee", None, "login", multi=True), Flag("--remove-assignee", None, "login", multi=True),
         Flag("--milestone", "-m", "line"), Flag("--remove-milestone"), pos=("number",), pos_min=1, target="issue"),
    # pull requests
    spec("pr list", READ, Flag("--state", "-s", "choice", choices=STATE), Flag("--base", "-B", "branch"),
         Flag("--head", "-H", "branch"), Flag("--label", "-l", "line", multi=True), Flag("--author", "-A", "login"),
         Flag("--assignee", "-a", "login"), Flag("--search", "-S", "line"), Flag("--limit", "-L", "int"),
         Flag("--draft", "-d"), out=True),
    spec("pr view", READ, Flag("--comments", "-c"), pos=("pr-ref",), target="pr", out=True),
    spec("pr status", READ, Flag("--conflict-status", "-c"), out=True),
    spec("pr checks", READ, Flag("--required"), pos=("pr-ref",), target="pr", out=True),
    spec("pr diff", READ, Flag("--name-only"), Flag("--patch"), Flag("--color", None, "choice", choices=("always", "never", "auto")),
         pos=("pr-ref",), target="pr"),
    spec("pr create", WRITE, Flag("--title", "-t", "line"), Flag("--body", "-b", "text"), Flag("--body-file", "-F", "file"),
         Flag("--base", "-B", "branch"), Flag("--head", "-H", "branch"), Flag("--draft", "-d"),
         Flag("--label", "-l", "line", multi=True), Flag("--assignee", "-a", "login", multi=True),
         Flag("--reviewer", "-r", "login", multi=True), Flag("--milestone", "-m", "line"),
         Flag("--no-maintainer-edit")),
    spec("pr comment", WRITE, Flag("--body", "-b", "text"), Flag("--body-file", "-F", "file"),
         pos=("number",), pos_min=1, target="pr"),
    spec("pr close", WRITE, Flag("--comment", "-c", "text"), Flag("--delete-branch", "-d"), pos=("number",), pos_min=1, target="pr"),
    spec("pr reopen", WRITE, Flag("--comment", "-c", "text"), pos=("number",), pos_min=1, target="pr"),
    spec("pr edit", WRITE, Flag("--title", "-t", "line"), Flag("--body", "-b", "text"), Flag("--body-file", "-F", "file"),
         Flag("--base", "-B", "branch"), Flag("--add-label", None, "line", multi=True),
         Flag("--remove-label", None, "line", multi=True), Flag("--add-reviewer", None, "login", multi=True),
         Flag("--remove-reviewer", None, "login", multi=True), Flag("--add-assignee", None, "login", multi=True),
         Flag("--remove-assignee", None, "login", multi=True), Flag("--milestone", "-m", "line"),
         pos=("number",), pos_min=1, target="pr"),
    spec("pr ready", WRITE, Flag("--undo"), pos=("number",), pos_min=1, target="pr"),
    spec("pr review", WRITE, Flag("--approve", "-a"), Flag("--comment", "-c"), Flag("--request-changes", "-r"),
         Flag("--body", "-b", "text"), Flag("--body-file", "-F", "file"), pos=("number",), pos_min=1, target="pr",
         sensitive="a review can approve a pull request"),
    spec("pr merge", WRITE, Flag("--merge", "-m"), Flag("--squash", "-s"), Flag("--rebase", "-r"),
         Flag("--delete-branch", "-d"), Flag("--subject", "-t", "line"), Flag("--body", "-b", "text"),
         Flag("--body-file", "-F", "file"), Flag("--auto"), pos=("number",), pos_min=1, target="pr",
         sensitive="merging changes the default branch history"),
    # repositories
    spec("repo view", READ, Flag("--branch", "-b", "branch"), pos=("repo",), scope="pos-repo", out=True),
    spec("repo list", READ, Flag("--limit", "-L", "int"), Flag("--visibility", None, "choice", choices=("public", "private", "internal")),
         Flag("--archived"), Flag("--no-archived"), Flag("--fork"), Flag("--source"), Flag("--language", "-l", "line"),
         Flag("--topic", None, "line", multi=True), pos=("owner",), scope="unscoped", out=True),
    spec("repo create", WRITE, Flag("--private"), Flag("--public"), Flag("--internal"), Flag("--description", "-d", "line"),
         Flag("--homepage", "-h", "line"), Flag("--add-readme"), Flag("--license", "-l", "line"),
         Flag("--gitignore", "-g", "line"), Flag("--disable-issues"), Flag("--disable-wiki"), Flag("--team", "-t", "line"),
         pos=("new-repo",), pos_min=1, scope="create", sensitive="creates a repository"),
    spec("repo fork", WRITE, Flag("--org", None, "login"), Flag("--fork-name", None, "line"), Flag("--default-branch-only"),
         pos=("repo",), pos_min=1, scope="pos-repo", sensitive="creates a repository"),
    # releases
    spec("release list", READ, Flag("--limit", "-L", "int"), Flag("--exclude-drafts"), Flag("--exclude-pre-releases"), out=True),
    spec("release view", READ, pos=("tag",), pos_min=1, out=True),
    spec("release create", WRITE, Flag("--title", "-t", "line"), Flag("--notes", "-n", "text"), Flag("--notes-file", "-F", "file"),
         Flag("--generate-notes"), Flag("--draft", "-d"), Flag("--prerelease", "-p"), Flag("--target", None, "branch"),
         Flag("--latest"), Flag("--verify-tag"), pos=("tag",), pos_min=1),
    spec("release edit", WRITE, Flag("--title", "-t", "line"), Flag("--notes", "-n", "text"), Flag("--notes-file", "-F", "file"),
         Flag("--draft", None, "choice", choices=("true", "false")), Flag("--prerelease", None, "choice", choices=("true", "false")),
         Flag("--latest"), pos=("tag",), pos_min=1),
    spec("release delete", WRITE, Flag("--yes", "-y"), Flag("--cleanup-tag"), pos=("tag",), pos_min=1,
         sensitive="deletes a release"),
    # labels
    spec("label list", READ, Flag("--limit", "-L", "int"), Flag("--search", "-S", "line"), out=True),
    spec("label create", WRITE, Flag("--color", "-c", "color"), Flag("--description", "-d", "line"), pos=("label",), pos_min=1),
    spec("label edit", WRITE, Flag("--color", "-c", "color"), Flag("--description", "-d", "line"), Flag("--name", "-n", "label"),
         pos=("label",), pos_min=1),
    spec("label delete", WRITE, Flag("--yes"), pos=("label",), pos_min=1, sensitive="deletes a label"),
    # actions
    spec("run list", READ, Flag("--branch", "-b", "branch"), Flag("--commit", "-c", "sha"), Flag("--limit", "-L", "int"),
         Flag("--status", "-s", "line"), Flag("--workflow", "-w", "workflow"), Flag("--event", "-e", "line"), out=True),
    spec("run view", READ, Flag("--job", "-j", "int"), Flag("--log"), Flag("--log-failed"), Flag("--verbose", "-v"),
         Flag("--exit-status"), Flag("--attempt", "-a", "int"), pos=("run",), pos_min=1, out=True),
    spec("run rerun", WRITE, Flag("--failed"), Flag("--job", "-j", "int"), pos=("run",), pos_min=1),
    spec("run cancel", WRITE, pos=("run",), pos_min=1),
    spec("workflow list", READ, Flag("--all", "-a"), Flag("--limit", "-L", "int"), out=True),
    spec("workflow view", READ, Flag("--ref", "-r", "branch"), Flag("--yaml", "-y"), pos=("workflow",), pos_min=1),
    spec("workflow run", WRITE, Flag("--ref", "-r", "branch"), Flag("--raw-field", "-f", "kv", multi=True),
         pos=("workflow",), pos_min=1, sensitive="starts a workflow with the repository's secrets"),
    # search: every repository it names is judged; without one it is an unscoped read
    *(spec(f"search {what}", READ, Flag("--repo", "-R", "repo", multi=True), Flag("--owner", None, "login", multi=True),
           Flag("--limit", "-L", "int"), Flag("--state", None, "choice", choices=("open", "closed")),
           Flag("--label", None, "line", multi=True), Flag("--author", None, "login"),
           pos_rest="query", scope="search", out=True) for what in ("issues", "prs")),
    spec("search code", READ, Flag("--repo", "-R", "repo", multi=True), Flag("--owner", None, "login", multi=True),
         Flag("--limit", "-L", "int"), Flag("--language", None, "line"), Flag("--filename", None, "line"),
         Flag("--extension", None, "line"), pos_rest="query", scope="search", out=True),
    spec("search commits", READ, Flag("--repo", "-R", "repo", multi=True), Flag("--owner", None, "login", multi=True),
         Flag("--limit", "-L", "int"), Flag("--author", None, "login"), Flag("--hash", None, "sha"),
         pos_rest="query", scope="search", out=True),
    spec("auth status", READ, Flag("--active", "-a"), scope="unscoped"),
    # carried out by the gate itself: `gh ghgate push` on a worker sends these two
    spec("git-ls-remote", READ, runner="gate"),
    spec("git-push", WRITE, Flag("--branch", None, "branch"), Flag("--head", None, "sha"), Flag("--bundle", None, "file"),
         Flag("--tag", None, "branch"), Flag("--tag-message", None, "line"), runner="gate",
         required=("--branch", "--head", "--bundle")),
)}

# commands gh has that the gate never runs, with the reason it gives
NEVER = {
    "auth": "credentials stay on the gate", "config": "gh configuration is the gate's", "alias": "aliases change what a command means",
    "extension": "extensions run arbitrary code", "ext": "extensions run arbitrary code", "extensions": "extensions run arbitrary code",
    "codespace": "codespaces are not relayed", "cs": "codespaces are not relayed", "ssh-key": "account keys are not relayed",
    "gpg-key": "account keys are not relayed", "browse": "opens a browser on the gate", "secret": "secrets are not managed by agents",
    "variable": "variables are not managed by agents", "repo delete": "repository deletion is never relayed",
    "repo clone": "clones on the gate", "pr checkout": "checks out on the gate", "release upload": "assets are files on the gate",
    "release download": "downloads to the gate", "run download": "downloads to the gate", "gist": "gists are not relayed",
    "attestation": "not relayed", "copilot": "not relayed", "agent-task": "not relayed", "project": "projects are not relayed",
    "cache": "not relayed", "ruleset": "not relayed", "org": "not relayed", "status": "account-wide; use issue/pr status",
}


def norm_repo(val):
    """owner/name from OWNER/NAME, github.com/OWNER/NAME or an https URL to the repository; None otherwise."""
    if not isinstance(val, str):
        return None
    v = val.strip()
    m = re.match(rf"^(?:https://)?github\.com/({SEG})/({SEG})/?$", v)
    if m:
        v = f"{m.group(1)}/{m.group(2)}"
    if v.endswith(".git"):
        v = v[:-4]
    return v if REPO_RE.match(v) else None


def _check_value(kind, v, flag):
    if kind == "line":
        return None if len(v) <= MAX_LINE and "\n" not in v and "\r" not in v else "a single line of at most 1024 characters"
    if kind == "text":
        return None if len(v) <= MAX_TEXT else "at most 65536 characters"
    if kind == "int":
        return None if INT_RE.match(v) else "a number"
    if kind == "branch":
        return None if BRANCH_RE.match(v) else "a branch name"
    if kind == "sha":
        return None if SHA_RE.match(v) else "a commit sha"
    if kind == "fields":
        return None if FIELDS_RE.match(v) else "comma-separated field names"
    if kind == "login":
        return None if LOGIN_RE.match(v) else "a login, team or @me"
    if kind == "color":
        return None if COLOR_RE.match(v) else "a hex colour"
    if kind == "label":
        return None if 0 < len(v) <= 100 and "\n" not in v else "a label name"
    if kind == "workflow":
        return None if WORKFLOW_RE.match(v) else "a workflow name, id or file name"
    if kind == "repo":
        return None if norm_repo(v) else "owner/name"
    if kind == "kv":
        k, sep, _ = v.partition("=")
        return None if sep and re.match(r"^[A-Za-z_][A-Za-z0-9_-]{0,99}$", k) and len(v) <= MAX_LINE else "key=value"
    if kind == "choice":
        return None if v in flag.choices else "one of " + ", ".join(flag.choices)
    return "a value the gate does not understand"


def _check_pos(kind, v):
    """(normalized value, error)."""
    if v.startswith("-"):
        return None, "positional values may not start with '-'"
    if kind in ("number", "pr-ref"):
        if NUMBER_RE.match(v):
            return int(v), None
        m = REPO_URL_RE.match(v)
        if m:
            return {"repo": f"{m.group(1)}/{m.group(2)}", "number": int(m.group(4)), "kind": m.group(3)}, None
        if kind == "pr-ref" and BRANCH_RE.match(v):
            return {"branch": v}, None
        return None, "a number or a github.com URL to it"
    if kind == "repo":
        r = norm_repo(v)
        return (r, None) if r else (None, "owner/name")
    if kind == "new-repo":
        if REPO_RE.match(v) or re.match(rf"^{SEG}$", v):
            return v, None
        return None, "a repository name or owner/name"
    if kind == "owner":
        return (v, None) if LOGIN_RE.match(v) else (None, "an owner login")
    if kind == "tag":
        return (v, None) if BRANCH_RE.match(v) else (None, "a tag name")
    if kind == "run":
        return (v, None) if NUMBER_RE.match(v) else (None, "a run id")
    if kind == "label":
        return (v, None) if 0 < len(v) <= 100 and "\n" not in v else (None, "a label name")
    if kind == "workflow":
        return (v, None) if WORKFLOW_RE.match(v) else (None, "a workflow name, id or file name")
    if kind == "query":
        return (v, None) if len(v) <= MAX_LINE and "\n" not in v else (None, "a search term")
    return None, "not understood"


def _qualifier_repos(terms):
    """(repos named by repo: qualifiers, whether any qualifier widens the search to an owner)."""
    repos, wide = [], False
    for t in terms:
        for m in re.finditer(r"(?:^|\s)-?(repo|org|user|owner):(\S+)", t, re.I):
            if m.group(1).lower() == "repo":
                r = norm_repo(m.group(2).strip('"'))
                repos.append(r or "?/?")
            else:
                wide = True
    return repos, wide


def split_command(argv):
    """(command path tokens, rest)."""
    path = []
    for t in argv:
        if t.startswith("-") or len(path) == 2:
            break
        path.append(t)
    return path, argv[len(path):]


def parse(argv, hints=None, files=None, shapes=None):
    """An Operation when argv is a supported call in canonical form, else a Refusal."""
    hints = hints or {}
    files = files or {}
    if not argv:
        return Refusal("help", "no command")
    if argv[0] == "api":
        return parse_api(argv[1:], hints, shapes or {})
    if argv[0].startswith("-"):
        return Refusal(argv[0], "flags before the command are not accepted")
    if "--" in argv:
        return Refusal(argv[0], "'--' is not accepted")
    path, rest = split_command(argv)
    name = " ".join(path)
    sp = OPS.get(name)
    for key in (() if sp else (name, path[0])):
        if key in NEVER:
            return Refusal(name, f"{key}: {NEVER[key]}")
    if not sp:
        if len(path) == 1 and any(k.startswith(name + " ") for k in OPS):
            return Refusal(name, "incomplete command" if not rest else "flags before the subcommand are not accepted")
        return Refusal(name, "not a command the gate supports")
    if rest == ["--help"]:
        return Operation("help", HELP, None, [], {}, [], [*path, "--help"], detail=name)

    by_long = {f.long: f for f in sp.flags + (OUT_FLAGS if sp.out else ())}
    if sp.scope == "repo":
        by_long[REPO_FLAG.long] = REPO_FLAG
    by_short = {f.short: f for f in by_long.values() if f.short}
    params, pos, used = {}, [], {}
    i = 0
    while i < len(rest):
        t = rest[i]
        if t.startswith("--"):
            fname, eq, val = t.partition("=")
            f = by_long.get(fname)
            if not f:
                return Refusal(name, f"{fname}: not a flag the gate accepts for {name}")
        elif t.startswith("-") and len(t) > 1:
            if len(t) != 2:
                return Refusal(name, f"{t!r}: short flags stand alone with a separate value (-L 10), bundles and attached values are refused")
            f = by_short.get(t)
            if not f:
                return Refusal(name, f"{t}: not a flag the gate accepts for {name}")
            eq, val = "", ""
        else:
            pos.append(t)
            i += 1
            continue
        if f.arg is None:
            if eq:
                return Refusal(name, f"{f.long} takes no value")
            value = True
            i += 1
        else:
            if not eq:
                if i + 1 >= len(rest):
                    return Refusal(name, f"{f.long} needs a value")
                val = rest[i + 1]
                i += 2
            else:
                i += 1
            if f.arg == "file":
                if val not in files:
                    return Refusal(name, f"{f.long} {val!r}: the file was not sent with the call (the shim sends files it can read, and stdin for -)")
                value = "file:" + hashlib.sha256(files[val]).hexdigest()
                used[value] = {"name": val, "size": len(files[val]), "flag": f.long}
            else:
                err = _check_value(f.arg, val, f)
                if err:
                    return Refusal(name, f"{f.long}: expected {err}")
                value = norm_repo(val) if f.arg == "repo" else val
        if f.multi:
            params.setdefault(f.long, []).append(value)
        elif f.long in params:
            return Refusal(name, f"{f.long} given more than once")
        else:
            params[f.long] = value

    types = list(sp.pos)
    if len(pos) < sp.pos_min:
        return Refusal(name, f"{name} needs {sp.pos_min} positional argument{'s' if sp.pos_min > 1 else ''}")
    if len(pos) > len(types) and not sp.pos_rest:
        return Refusal(name, f"too many positional arguments for {name}")
    norm_pos, raw_pos = [], []
    for j, v in enumerate(pos):
        kind = types[j] if j < len(types) else sp.pos_rest
        nv, err = _check_pos(kind, v)
        if err:
            return Refusal(name, f"argument {j + 1}: expected {err}")
        norm_pos.append(nv)
        raw_pos.append(v)
    return _finish(sp, path, params, norm_pos, raw_pos, hints, used)


def _finish(sp, path, params, norm_pos, raw_pos, hints, used):
    name = sp.name
    repo, repos, target = None, [], {}
    flag_repo = params.pop("--repo", None) if sp.scope == "repo" else None
    if sp.target and norm_pos and isinstance(norm_pos[0], dict) and "repo" in norm_pos[0]:
        url = norm_pos[0]
        want = "pull" if sp.target == "pr" else "issues"
        if url["kind"] != want:
            return Refusal(name, f"the URL names a{'n issue' if want == 'pull' else ' pull request'}, not a {sp.target}")
        if flag_repo and flag_repo.lower() != url["repo"].lower():
            return Refusal(name, "--repo and the URL name different repositories")
        flag_repo = flag_repo or url["repo"]
        norm_pos[0] = url["number"]
        raw_pos[0] = str(url["number"])
    if sp.scope == "repo":
        repo = flag_repo or norm_repo(hints.get("repo") or "")
        if not repo:
            return Refusal(name, "no repository: run it inside a clone of a GitHub repository or pass -R owner/name")
        repos = [repo]
    elif sp.scope == "pos-repo":
        repo = norm_pos[0] if norm_pos else norm_repo(hints.get("repo") or "")
        if not repo:
            return Refusal(name, "no repository: pass owner/name")
        repos = [repo]
    elif sp.scope == "create":
        nm = norm_pos[0]
        repo = nm if "/" in nm else None
        if sum(1 for k in ("--private", "--public", "--internal") if params.get(k)) != 1:
            return Refusal(name, "say exactly one of --private, --public or --internal")
    elif sp.scope == "search":
        qrepos, wide = _qualifier_repos(raw_pos)
        repos = list(dict.fromkeys((params.get("--repo") or []) + qrepos))
        if "?/?" in repos:
            return Refusal(name, "a repo: qualifier the gate cannot read")
        if params.get("--owner") or wide:
            repos = []        # owner-wide: unscoped
        repo = repos[0] if len(repos) == 1 else None
    if sp.target and norm_pos:
        t = norm_pos[0]
        target = {sp.target: t} if isinstance(t, int) else {"branch": t["branch"]}
    missing = [f for f in sp.required if f not in params]
    if missing:
        return Refusal(name, f"{name} needs {', '.join(missing)}")
    if name == "git-push":
        if not re.match(r"^[0-9a-f]{40}$", params["--head"]):
            return Refusal(name, "--head must be a full commit sha")
        target = {"branch": params["--branch"]}
    if sp.kind == WRITE and sp.target and not isinstance(norm_pos[0] if norm_pos else None, int):
        return Refusal(name, f"name the {sp.target} by number for writes")
    if name == "pr create":
        head = params.get("--head") or hints.get("branch") or ""
        if not BRANCH_RE.match(head):
            return Refusal(name, "no head branch: pass --head <branch> or run it on a branch")
        params["--head"] = head
        if not (params.get("--title") and (params.get("--body") is not None or params.get("--body-file"))):
            return Refusal(name, "pr create needs --title and --body or --body-file (nothing is filled from local commits)")
    if name == "issue create" and not params.get("--title"):
        return Refusal(name, "issue create needs --title")
    if name == "pr merge" and sum(1 for k in ("--merge", "--squash", "--rebase") if params.get(k)) != 1:
        return Refusal(name, "say exactly one of --merge, --squash or --rebase")
    if name == "pr review" and sum(1 for k in ("--approve", "--comment", "--request-changes") if params.get(k)) != 1:
        return Refusal(name, "say exactly one of --approve, --comment or --request-changes")
    for k in ("--body", "--notes"):
        fk = k + "-file"
        if params.get(k) is not None and params.get(fk):
            return Refusal(name, f"{k} and {fk} together")
    exec_argv = rebuild(path, params, raw_pos, repo if sp.scope == "repo" else None)
    detail = " ".join([name] + raw_pos)
    return Operation(name, sp.kind, repo, repos, params, raw_pos, exec_argv, target=target, files=used,
                     sensitive=sp.sensitive, detail=detail)


def rebuild(path, params, positionals, repo):
    """The argv the gate runs: positionals, then long flags as --flag=value in sorted order, then --repo."""
    out = list(path) + list(positionals)
    for f in sorted(params):
        v = params[f]
        for one in (v if isinstance(v, list) else [v]):
            out.append(f if one is True else f"{f}={one}")
    if repo:
        out.append(f"--repo={repo}")
    return out


# ---- gh api: only the shapes the policy names ------------------------------------------------

PLACEHOLDERS = {
    "owner": r"[A-Za-z0-9_.-]+", "repo": r"[A-Za-z0-9_.-]+", "number": r"[1-9][0-9]{0,9}",
    "sha": r"[0-9a-f]{7,40}", "ref": r"[A-Za-z0-9_.+-]{1,200}", "name": r"[A-Za-z0-9_.-]{1,100}",
    "path": r"[A-Za-z0-9_./-]{1,500}",
}
API_FLAGS = {"-X": "--method", "-f": "--raw-field", "-F": "--field", "-q": "--jq", "-t": "--template",
             "--method": "--method", "--raw-field": "--raw-field", "--field": "--field", "--jq": "--jq",
             "--template": "--template", "--paginate": "--paginate", "--slurp": "--slurp", "--include": "--include",
             "-i": "--include", "--silent": "--silent"}
API_BOOL = {"--paginate", "--slurp", "--include", "--silent"}


def shape_regex(path):
    """Regex for a REST path pattern such as repos/{owner}/{repo}/pulls/{number}/comments."""
    out, pos = "", 0
    for m in re.finditer(r"\{(\w+)\}", path):
        out += re.escape(path[pos:m.start()])
        ph = m.group(1)
        if ph not in PLACEHOLDERS:
            raise ValueError(f"unknown placeholder {{{ph}}} in {path!r}")
        out += f"(?P<{ph}>{PLACEHOLDERS[ph]})"
        pos = m.end()
    out += re.escape(path[pos:])
    return re.compile("^" + out + "$")


def gql_normalize(q):
    """A GraphQL document with comments dropped and whitespace outside strings collapsed, for exact matching."""
    out, i, n = [], 0, len(q)
    while i < n:
        ch = q[i]
        if ch == "#":
            while i < n and q[i] not in "\r\n":
                i += 1
            continue
        if q.startswith('"""', i):
            j = q.find('"""', i + 3)
            j = n if j < 0 else j + 3
            out.append(q[i:j])
            i = j
            continue
        if ch == '"':
            j = i + 1
            while j < n and q[j] not in '"\r\n':
                j += 2 if q[j] == "\\" else 1
            out.append(q[i:j + 1])
            i = j + 1
            continue
        if ch in " \t\r\n,":
            if out and out[-1] != " ":
                out.append(" ")
            i += 1
            continue
        out.append(ch)
        i += 1
    return re.sub(r" ?([{}():!\[\]=$@]) ?", r"\1", "".join(out)).strip()


def gql_digest(q):
    return hashlib.sha256(gql_normalize(q).encode()).hexdigest()


def parse_api(rest, hints, shapes):
    method, fields, endpoint, opts = None, [], None, {}
    i = 0
    while i < len(rest):
        t = rest[i]
        fname, eq, val = t.partition("=") if t.startswith("--") else (t, "", "")
        if t.startswith("-") and t != "-":
            canon = API_FLAGS.get(fname)
            if not canon:
                return Refusal("api", f"{fname}: not a flag the gate accepts for gh api")
            if canon in API_BOOL:
                if eq:
                    return Refusal("api", f"{canon} takes no value")
                opts[canon] = True
                i += 1
                continue
            if not eq:
                if i + 1 >= len(rest):
                    return Refusal("api", f"{canon} needs a value")
                val = rest[i + 1]
                i += 2
            else:
                i += 1
            if canon == "--method":
                if method is not None:
                    return Refusal("api", "--method given more than once")
                method = val.upper()
            elif canon in ("--raw-field", "--field"):
                k, sep, v = val.partition("=")
                if not sep or not re.match(r"^[A-Za-z_][A-Za-z0-9_\[\]]{0,99}$", k):
                    return Refusal("api", f"{canon}: expected key=value")
                if canon == "--field" and v.startswith("@"):
                    return Refusal("api", "typed fields starting with '@' read files on the gate")
                fields.append((canon, k, v))
            else:
                if canon in opts:
                    return Refusal("api", f"{canon} given more than once")
                if "\n" in val or len(val) > MAX_LINE:
                    return Refusal("api", f"{canon}: a single line")
                opts[canon] = val
            continue
        if endpoint is not None:
            return Refusal("api", "more than one endpoint")
        endpoint = t
        i += 1
    if endpoint is None:
        return Refusal("api", "no endpoint")
    method = method or ("POST" if fields else "GET")
    if endpoint == "graphql":
        return _graphql(fields, opts, shapes.get("graphql") or {})
    if "://" in endpoint or endpoint.startswith("/") or "?" in endpoint or "%" in endpoint or "#" in endpoint:
        return Refusal("api", "endpoints are relative paths without query strings (repos/OWNER/NAME/...)")
    owner, _, name = (hints.get("repo") or "").partition("/")
    endpoint = endpoint.replace("{owner}", owner).replace("{repo}", name)
    for sh in shapes.get("rest") or []:
        if sh["method"] != method:
            continue
        m = shape_regex(sh["path"]).match(endpoint)
        if not m:
            continue
        allowed = set(sh.get("fields") or [])
        bad = [k for _, k, _ in fields if k not in allowed]
        if bad:
            return Refusal("api", f"field {bad[0]!r} is not one the policy allows for {method} {sh['path']}")
        if method != "GET" and opts.get("--paginate"):
            return Refusal("api", "--paginate only for GET")
        g = m.groupdict()
        repo = f"{g['owner']}/{g['repo']}" if "owner" in g and "repo" in g else None
        if repo and not REPO_RE.match(repo):
            return Refusal("api", "repository in the endpoint not understood")
        kind = READ if method == "GET" else WRITE
        params = {"method": method, "endpoint": endpoint, "fields": [[c, k, v] for c, k, v in sorted(fields)],
                  "opts": dict(sorted(opts.items()))}
        argv = ["api", endpoint, f"--method={method}"]
        for c, k, v in sorted(fields):
            argv.append(f"{c}={k}={v}")
        for o, v in sorted(opts.items()):
            argv.append(o if v is True else f"{o}={v}")
        return Operation(f"api {method} {sh['path']}", kind, repo, [repo] if repo else [], params, [], argv,
                         sensitive=sh.get("sensitive", "") if kind == WRITE else "", detail=f"{method} /{endpoint}")
    return Refusal("api", f"{method} /{endpoint} matches no API shape in the policy")


def _graphql(fields, opts, documents):
    query = [v for c, k, v in fields if k == "query"]
    if len(query) != 1:
        return Refusal("api graphql", "exactly one query field")
    digest = gql_digest(query[0])
    doc = next(((n, d) for n, d in documents.items() if gql_digest(d["query"]) == digest), None)
    if not doc:
        return Refusal("api graphql", f"the GraphQL document (sha256 {digest[:12]}) is not one the policy names")
    name, d = doc
    variables = {k: v for c, k, v in fields if k != "query"}
    declared = d.get("variables") or {}
    if set(variables) != set(declared):
        return Refusal("api graphql", f"{name}: variables must be exactly {sorted(declared)}")
    for k, typ in declared.items():
        v = variables[k]
        ok = {"owner": PLACEHOLDERS["owner"], "repo": PLACEHOLDERS["repo"], "number": PLACEHOLDERS["number"],
              "string": r"[^\n]{0,1024}", "sha": PLACEHOLDERS["sha"]}.get(typ)
        if not ok or not re.fullmatch(ok, v):
            return Refusal("api graphql", f"{name}: variable {k} must be a {typ}")
    owner = next((variables[k] for k, t in declared.items() if t == "owner"), None)
    rname = next((variables[k] for k, t in declared.items() if t == "repo"), None)
    repo = f"{owner}/{rname}" if owner and rname else None
    kind = WRITE if d.get("kind") == "write" else READ
    argv = ["api", "graphql", f"--raw-field=query={d['query']}"]
    for k in sorted(variables):
        typ = declared[k]
        argv.append(f"--{'field' if typ == 'number' else 'raw-field'}={k}={variables[k]}")
    for o, v in sorted(opts.items()):
        if o in ("--jq", "--template", "--paginate", "--slurp", "--silent", "--include"):
            argv.append(o if v is True else f"{o}={v}")
    return Operation(f"api graphql {name}", kind, repo, [repo] if repo else [],
                     {"document": name, "variables": dict(sorted(variables.items())), "opts": dict(sorted(opts.items()))},
                     [], argv, sensitive="GraphQL mutations always need a human" if kind == WRITE else "",
                     detail=f"graphql {name}")


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

