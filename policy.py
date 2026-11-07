"""Classification of gh invocations for ghgate.

classify(argv, hints, stdin) -> Classification. Pure, no I/O except check_files().
decide(classification, policy)  -> ("run" | "approve" | "blocked", reason).
redact(argv) / stdin_sensitive(argv) -> what may be logged, shown and sent to Telegram.

Rule of the module: whatever it does not fully understand is denied. gh's parser (cobra)
accepts many spellings of one command; only the canonical spelling passes here:
flags after the subcommand, long flags as --flag or --flag=value, short flags as a lone
-x followed by a separate value, --repo given once.
"""
import os
import re
from dataclasses import dataclass, field

READ, WRITE, DENY, META = "read", "write", "deny", "meta"

SEG = r"[A-Za-z0-9_.-]+"
REPO_RE = re.compile(rf"^(?!\.\.?/){SEG}/(?!\.\.?$){SEG}$")
URL_RE = re.compile(rf"^(?:https?://)?(?:www\.)?github\.com/({SEG})/({SEG}?)(?:\.git)?(?:[/?#].*)?$")
BRANCH_RE = re.compile(r"^(?!-)(?!.*\.\.)(?!.*//)(?!.*@\{)[A-Za-z0-9_./+-]{1,200}$")
BUNDLED_RE = re.compile(r"^-[A-Za-z]\S+$")        # -xy, -Rowner/repo, -L10: ambiguous, refused
API_SEG_RE = re.compile(r"^[A-Za-z0-9_.~@:+-]+$")

# Command tree. A string is the class of that command; a dict lists subcommands,
# "*" being the fallback for unlisted subcommands. Unlisted commands are denied.
CMDS = {
    "api": "api",
    "auth": {"status": READ, "*": DENY},
    "browse": DENY,
    "cache": {"list": READ, "delete": WRITE},
    "codespace": DENY,
    "cs": DENY,
    "completion": READ,
    "config": DENY,
    "alias": DENY,
    "extension": DENY,
    "extensions": DENY,
    "ext": DENY,
    "gist": {"list": READ, "view": READ, "create": WRITE, "edit": WRITE,
             "delete": WRITE, "rename": WRITE, "clone": DENY},
    "gpg-key": DENY,
    "ssh-key": DENY,
    "help": READ,
    "issue": {"list": READ, "view": READ, "status": READ, "create": WRITE,
              "close": WRITE, "reopen": WRITE, "comment": WRITE, "edit": WRITE,
              "delete": WRITE, "pin": WRITE, "unpin": WRITE, "lock": WRITE,
              "unlock": WRITE, "transfer": WRITE, "develop": WRITE},
    "label": {"list": READ, "create": WRITE, "delete": WRITE, "edit": WRITE, "clone": WRITE},
    "org": {"list": READ},
    "pr": {"list": READ, "view": READ, "status": READ, "checks": READ, "diff": READ,
           "create": WRITE, "close": WRITE, "reopen": WRITE, "comment": WRITE,
           "edit": WRITE, "merge": WRITE, "ready": WRITE, "review": WRITE,
           "lock": WRITE, "unlock": WRITE, "update-branch": WRITE, "revert": WRITE,
           "checkout": DENY},
    "project": {"list": READ, "view": READ, "item-list": READ, "field-list": READ, "*": WRITE},
    "release": {"list": READ, "view": READ, "create": WRITE, "edit": WRITE,
                "delete": WRITE, "delete-asset": WRITE, "upload": DENY, "download": DENY},
    "repo": {"view": READ, "list": READ, "create": WRITE, "delete": DENY, "edit": WRITE,
             "fork": WRITE, "rename": WRITE, "archive": WRITE, "unarchive": WRITE,
             "clone": DENY, "sync": DENY, "set-default": DENY,
             "deploy-key": {"list": READ, "add": WRITE, "delete": WRITE},
             "autolink": {"list": READ, "view": READ, "create": WRITE, "delete": WRITE},
             "gitignore": READ, "license": READ},
    "ruleset": {"list": READ, "view": READ, "check": READ},
    "run": {"list": READ, "view": READ, "watch": READ, "download": DENY,
            "rerun": WRITE, "cancel": WRITE, "delete": WRITE},
    "search": READ,
    "secret": {"list": READ, "set": WRITE, "delete": WRITE},
    "variable": {"list": READ, "get": READ, "set": WRITE, "delete": WRITE},
    "status": READ,
    "workflow": {"list": READ, "view": READ, "run": WRITE, "enable": WRITE, "disable": WRITE},
    "attestation": DENY,
    "preview": DENY,
    "copilot": DENY,
    "agent-task": DENY,
    "ghgate": META,
}

# Flags that are denied outright: they need a browser, editor, or local git state
# on the gateway host, which does not exist there, or they would reveal the token.
DENY_FLAGS = {
    "*": {"--web": "opens a browser on the gateway host",
          "--editor": "opens an editor on the gateway host"},
    "pr create": {"--fill": "needs local commits", "-f": "needs local commits",
                  "--fill-first": "needs local commits", "--fill-verbose": "needs local commits",
                  "--recover": "reads a file on the gateway host"},
    "issue create": {"--recover": "reads a file on the gateway host"},
    "repo create": {"--source": "needs a local git repo", "-s": "needs a local git repo",
                    "--clone": "clones on the gateway host", "-c": "clones on the gateway host",
                    "--push": "needs a local git repo"},
    "repo fork": {"--clone": "clones on the gateway host", "-c": "clones on the gateway host"},
    "issue develop": {"--checkout": "needs a local git repo", "-c": "needs a local git repo"},
    "api": {"--hostname": "only github.com is served"},
}
# commands where -w means --web (for others, e.g. run list, -w takes a value)
WEB_SHORT_CMDS = {"pr", "issue", "repo", "release", "gist", "label", "browse", "workflow", "ruleset", "project"}
AUTH_STATUS_FLAGS = {"-a", "--active"}   # everything else (--json, --show-token, --hostname) is refused

# Value-taking flags per `repo` subcommand (positional detection must skip their values).
REPO_VALUE_FLAGS = {
    "create": {"-d", "--description", "-g", "--gitignore", "-h", "--homepage", "-l", "--license",
               "-p", "--template", "-t", "--team", "-r", "--remote", "-s", "--source"},
    "fork": {"--fork-name", "--org", "--remote-name"},
    "edit": {"-d", "--description", "-h", "--homepage", "--visibility", "--add-topic",
             "--remove-topic", "--default-branch"},
    "view": {"-b", "--branch", "--json", "-q", "--jq", "-t", "--template"},
    "list": {"-l", "--language", "-L", "--limit", "--topic", "--json", "-q", "--jq",
             "-t", "--template", "--visibility"},
    "rename": {"-R", "--repo"},
    "deploy-key": {"-R", "--repo", "-t", "--title"},
    "autolink": {"-R", "--repo"},
}
API_VALUE_FLAGS = {"-X", "--method", "-f", "--raw-field", "-F", "--field", "-H", "--header",
                   "-p", "--preview", "-q", "--jq", "-t", "--template", "--input",
                   "--hostname", "--cache"}
API_PARAM_FLAGS = {"-f", "--raw-field", "-F", "--field", "--input"}
API_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}

# REST writes that are never relayed: they change the account's own credentials or
# install things that outlive any repo policy. (Reads of them are plain unscoped reads.)
API_DENY_WRITE = [
    r"^user/keys", r"^user/gpg_keys", r"^user/ssh_signing_keys", r"^user/emails",
    r"^user/public_emails", r"^user/social_accounts", r"^authorizations", r"^applications",
    r"^app(/|$)", r"^installation(/|$)", r"^user/installations", r"^user/codespaces",
    r"^codespaces", r"^admin(/|$)", r"^enterprises", r"^orgs/[^/]+/personal-access-token",
    r"^orgs/[^/]+/credential-authorizations", r"^(.*/)?actions/runners",
]
# REST writes that run only after a human approved them, whatever the repo policy says:
# access, settings, history and account-level resources.
API_SENSITIVE_WRITE = [
    r"^repos/[^/]+/[^/]+$",
    r"^repos/[^/]+/[^/]+/(collaborators|invitations|keys|hooks|transfer|forks|topics|pages|"
    r"environments|rulesets|merges|merge-upstream|import|automated-security-fixes|"
    r"vulnerability-alerts|private-vulnerability-reporting|security-advisories|autolinks|"
    r"branches/[^/]+/protection|git/refs|pulls/[^/]+/merge|pulls/[^/]+/reviews|actions/secrets|"
    r"actions/variables|actions/permissions|actions/oidc|dependabot|codespaces|properties|"
    r"interaction-limits|code-scanning|secret-scanning|contents)(/|$)",
    r"^user(/|$)", r"^orgs(/|$)", r"^gists(/|$)", r"^teams(/|$)", r"^organizations(/|$)",
    r"^notifications(/|$)",
]
SECRET_KEY_RE = re.compile(r"secret|token|passw|private|encrypted_value|authorization|credential|api_key|apikey", re.I)


@dataclass
class Classification:
    kind: str                  # read | write | deny | meta
    op: str                    # e.g. "pr create", "api POST", "ghgate"
    repo: str | None = None    # owner/name the operation targets, if known
    reason: str = ""           # why denied / how repo was determined
    exec_argv: list = field(default_factory=list)   # argv to run (may add --head)
    detail: str = ""           # extra for humans (api endpoint, graphql summary)
    repos: list = field(default_factory=list)       # every repo the call touches (policy deny check)
    sensitive: str = ""        # non-empty: needs a human even where writes are automatic


def _norm_repo(val):
    """owner/repo from OWNER/REPO, github.com/OWNER/REPO or a github URL; None otherwise."""
    if not val:
        return None
    v = val.strip()
    m = URL_RE.match(v)
    if m:
        v = f"{m.group(1)}/{m.group(2)}"
    if v.endswith(".git"):
        v = v[:-4]
    return v if REPO_RE.match(v) else None


def _repo_flags(rest):
    """Values of every -R/--repo occurrence before '--' (None for a missing value)."""
    vals = []
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "--":
            break
        if t in ("-R", "--repo"):
            vals.append(rest[i + 1] if i + 1 < len(rest) else None)
            i += 2
            continue
        if t.startswith("--repo="):
            vals.append(t[len("--repo="):])
        i += 1
    return vals


def _positionals(rest, value_flags):
    out = []
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "--":
            out.extend(rest[i + 1:])
            break
        if t.startswith("-") and t != "-":
            if t in value_flags:
                i += 2
                continue
            i += 1
            continue
        out.append(t)
        i += 1
    return out


def _github_url_repos(rest):
    out = []
    for t in rest:
        if "github.com/" in t:
            r = _norm_repo(t)
            if r and r not in out:
                out.append(r)
    return out


def _gql_strip(q):
    """GraphQL document without string literals and comments (keywords only)."""
    q = re.sub(r'"""[\s\S]*?"""', '""', q)
    q = re.sub(r'"(?:\\.|[^"\\\n])*"', '""', q)
    return re.sub(r"#[^\n]*", "", q)


def _gql_repos(q, fields):
    """(repos, complete): every repository(owner:, name:) the document names."""
    repos, complete = [], True
    for args in re.findall(r"\brepository\s*\(([^)]*)\)", q):
        def val(key):
            m = re.search(rf"\b{key}\s*:\s*(?:\"([^\"]*)\"|\$([A-Za-z_][A-Za-z0-9_]*))", args)
            if not m:
                return None
            return m.group(1) if m.group(1) is not None else fields.get(m.group(2))
        o, n = val("owner"), val("name")
        r = f"{o}/{n}" if o and n else None
        if r and REPO_RE.match(r):
            if r not in repos:
                repos.append(r)
        else:
            complete = False
    return repos, complete


def _graphql_info(rest, stdin_text):
    """Return (is_mutation, repos, summary) for `gh api graphql`."""
    fields = {}
    query = None
    i = 0
    while i < len(rest):
        t = rest[i]
        val = None
        if t in ("-f", "--raw-field", "-F", "--field") and i + 1 < len(rest):
            val = rest[i + 1]
            i += 2
        elif t.startswith(("--raw-field=", "--field=")):
            val = t.split("=", 1)[1]
            i += 1
        elif t == "--input" or t.startswith("--input="):
            src = rest[i + 1] if t == "--input" and i + 1 < len(rest) else t.partition("=")[2]
            i += 2 if t == "--input" else 1
            if src == "-" and stdin_text is not None:
                try:
                    import json
                    body = json.loads(stdin_text)
                    query = body.get("query")
                    for k, v in (body.get("variables") or {}).items():
                        fields[k] = str(v)
                except Exception:
                    query = stdin_text
            continue
        else:
            i += 1
            continue
        if val is not None and "=" in val:
            k, v = val.split("=", 1)
            if v in ("@-", "-") and stdin_text is not None:
                v = stdin_text
            fields[k] = v
    if query is None:
        query = fields.get("query")
    if query is None:
        return True, [], "graphql (query not visible)"
    q = _gql_strip(query)
    # Any mutation anywhere in the document counts: operationName can select it.
    is_mutation = re.search(r"\b(mutation|subscription)\b", q) is not None
    if not is_mutation and not re.match(r"^\s*(query\b|\{|fragment\b)", q):
        is_mutation = True  # unknown shape: fail closed
    repos, complete = _gql_repos(query, fields)
    if not complete and not is_mutation:
        repos = repos + ["?/?"]
    summary = ("mutation " if is_mutation else "query ") + re.sub(r"\s+", " ", query.strip())[:300]
    return is_mutation, repos, summary


def _clean_endpoint(ep, hints):
    """(path, query) for an api.github.com endpoint, or (None, why)."""
    if "://" in ep:
        m = re.match(r"^https://api\.github\.com/(.*)$", ep)
        if not m:
            return None, "only https://api.github.com endpoints are served"
        ep = m.group(1)
    owner, _, name = (hints.get("repo") or "").partition("/")
    ep = ep.replace("{owner}", owner).replace("{repo}", name).replace("{branch}", hints.get("branch") or "")
    if "{" in ep or "}" in ep:
        return None, "endpoint placeholder without local git context"
    if "#" in ep or "\\" in ep or re.search(r"\s", ep):
        return None, "endpoint contains characters the gateway does not pass on"
    path, _, query = ep.lstrip("/").partition("?")
    if "%" in path:
        return None, "percent-encoded endpoint paths are not accepted"
    path = path.strip("/")
    segs = path.split("/") if path else []
    for s in segs:
        if not s or s in (".", "..") or not API_SEG_RE.match(s):
            return None, "endpoint path not understood"
    return ("/".join(segs), query), ""


def _classify_api(rest, hints, stdin_text):
    method = None
    has_params = False
    endpoint = None
    headers = []
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "--":
            if i + 1 < len(rest) and endpoint is None:
                endpoint = rest[i + 1]
            break
        if t in ("-X", "--method"):
            method = rest[i + 1] if i + 1 < len(rest) else None
            i += 2
            continue
        if t.startswith("--method="):
            method = t.split("=", 1)[1]
            i += 1
            continue
        if t in ("-H", "--header"):
            if i + 1 < len(rest):
                headers.append(rest[i + 1])
            i += 2
            continue
        if t.startswith("--header="):
            headers.append(t.split("=", 1)[1])
            i += 1
            continue
        if t in API_PARAM_FLAGS or t.startswith(("--raw-field=", "--field=", "--input=")):
            has_params = True
        if t in API_VALUE_FLAGS:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        if endpoint is None:
            endpoint = t
        i += 1
    for h in headers:
        if h.partition(":")[0].strip().lower() in ("authorization", "cookie", "host", "proxy-authorization"):
            return Classification(DENY, "api", reason=f"header {h.partition(':')[0].strip()!r} is not accepted")
    method = (method or ("POST" if has_params else "GET")).upper()
    if method not in API_METHODS:
        return Classification(DENY, "api", reason=f"method {method!r} not understood")
    kind = READ if method in ("GET", "HEAD") else WRITE
    if endpoint is None:
        return Classification(DENY, "api", reason="api: no endpoint given")
    clean, why = _clean_endpoint(endpoint, hints)
    if clean is None:
        return Classification(DENY, "api", reason=f"api: {why}")
    path, query = clean
    if path == "graphql":
        is_mut, repos, summary = _graphql_info(rest, stdin_text)
        if is_mut:
            return Classification(WRITE, "api graphql mutation", repo=None, repos=repos, detail=summary,
                                  reason="graphql mutation: unscoped (node ids can belong to any repository)",
                                  sensitive="graphql mutations always need a human")
        repo = repos[0] if repos and repos[0] != "?/?" else None
        return Classification(READ, "api graphql", repo=repo, repos=[r for r in repos if r != "?/?"],
                              detail=summary, reason="repo from query" if repo else "unscoped graphql")
    if re.match(r"^repositories(/|$)", path):
        return Classification(DENY, f"api {method}", reason="use repos/OWNER/NAME; numeric repository ids bypass the repo policy")
    if kind == WRITE:
        if re.match(r"^markdown(/|$)", path):
            kind = READ   # POST /markdown only renders text
        elif method == "DELETE" and re.match(r"^repos/[^/]+/[^/]+$", path):
            return Classification(DENY, "api DELETE", reason="repository deletion is never relayed")
        else:
            for pat in API_DENY_WRITE:
                if re.match(pat, path):
                    return Classification(DENY, f"api {method}", reason=f"{method} /{path}: account-level resource, not relayed")
    repo = None
    m = re.match(r"^repos/([^/]+)/([^/]+)(?:/|$)", path)
    if m:
        repo = f"{m.group(1)}/{m.group(2)}"
        if not REPO_RE.match(repo):
            return Classification(DENY, f"api {method}", reason="repository name in endpoint not understood")
    sensitive = ""
    if kind == WRITE:
        for pat in API_SENSITIVE_WRITE:
            if re.match(pat, path):
                sensitive = f"{method} /{path} changes access, settings, history or account data"
                break
    detail = f"{method} /{path}" + (f"?{query}" if query else "")
    return Classification(kind, f"api {method}", repo=repo, repos=[repo] if repo else [], detail=detail,
                          reason="repo from endpoint" if repo else "unscoped endpoint", sensitive=sensitive)


def classify(argv, hints=None, stdin_bytes=None):
    hints = dict(hints or {})
    stdin_text = None
    if stdin_bytes is not None:
        try:
            stdin_text = stdin_bytes.decode("utf-8", "replace")
        except Exception:
            stdin_text = None
    hint_repo = _norm_repo(hints.get("repo")) if hints.get("repo") else None
    hint_branch = hints.get("branch") if hints.get("branch") and BRANCH_RE.match(hints["branch"]) else None
    hints["repo"] = hint_repo or ""
    hints["branch"] = hint_branch or ""

    if not argv:
        return Classification(READ, "help", exec_argv=[])
    if argv[0].startswith("-"):
        if len(argv) == 1 and argv[0] in ("--help", "-h", "--version"):
            return Classification(READ, "help", exec_argv=list(argv))
        return Classification(DENY, argv[0], reason="global flags are not accepted")

    node = CMDS
    path = []
    i = 0
    while isinstance(node, dict) and i < len(argv) and not argv[i].startswith("-"):
        tok = argv[i]
        if tok in node:
            node = node[tok]
        elif "*" in node:
            node = node["*"]
        else:
            return Classification(DENY, " ".join(path + [tok]), reason="unknown or unsupported gh command")
        path.append(tok)
        i += 1
    rest = argv[i:]
    if isinstance(node, dict):
        # incomplete command: gh prints usage, unless flags hide a subcommand further right
        # (gh accepts `gh pr -R x merge 5`; the gateway does not)
        if rest and rest != ["--help"]:
            return Classification(DENY, " ".join(path), reason="flags before the subcommand are not accepted")
        return Classification(READ, "help", exec_argv=list(argv), detail=" ".join(path))
    op = " ".join(path)

    if node == META:
        return Classification(META, "ghgate", exec_argv=list(argv))
    if node == DENY:
        return Classification(DENY, op, reason="command not allowed through the gateway")
    if rest == ["--help"]:
        return Classification(READ, "help", exec_argv=list(argv), detail=op)
    if path[0] == "help":
        return Classification(READ, "help", exec_argv=list(argv), detail=op)

    for t in rest:
        if t == "--":
            break
        if BUNDLED_RE.match(t):
            return Classification(DENY, op, reason=f"{t!r}: short flags take a separate value (-R owner/repo), bundles are not accepted")
    for flag, why in {**DENY_FLAGS["*"], **DENY_FLAGS.get(op, {})}.items():
        for t in rest:
            if t == flag or t.startswith(flag + "="):
                return Classification(DENY, op, reason=f"{flag}: {why}")
    if path[0] in WEB_SHORT_CMDS and "-w" in rest:
        return Classification(DENY, op, reason="-w/--web: opens a browser on the gateway host")
    if op == "auth status" and any(t not in AUTH_STATUS_FLAGS for t in rest):
        return Classification(DENY, op, reason="auth status accepts only --active here")

    if node == "api":
        c = _classify_api(rest, hints, stdin_text)
        c.exec_argv = list(argv)
        return c

    kind = node
    repo = None
    how = ""
    flag_vals = _repo_flags(rest)
    if len(flag_vals) > 1:
        return Classification(DENY, op, reason="--repo given more than once")
    if flag_vals:
        repo = _norm_repo(flag_vals[0])
        if repo is None:
            return Classification(DENY, op, reason=f"--repo value {flag_vals[0]!r} not understood (github.com only)")
        how = "from --repo"
    url_repos = _github_url_repos(rest)
    if repo is None and url_repos:
        if len(url_repos) > 1:
            return Classification(DENY, op, reason="URL arguments name more than one repository")
        repo = url_repos[0]
        how = "from URL argument"
    elif repo and url_repos and any(u.lower() != repo.lower() for u in url_repos):
        return Classification(DENY, op, reason="--repo and URL argument name different repositories")
    if repo is None and path[0] == "repo" and len(path) > 1:
        vf = REPO_VALUE_FLAGS.get(path[1], set())
        pos = _positionals(rest, vf)
        if path[1] == "create":
            if pos:
                repo = _norm_repo(pos[0]) or (None if "/" in pos[0] else f"?/{pos[0]}")
                how = "from positional"
        elif path[1] in ("deploy-key", "autolink", "gitignore", "license"):
            pass
        else:
            for p in pos:
                r = _norm_repo(p)
                if r:
                    repo = r
                    how = "from positional"
                    break
    if repo is None and hint_repo and path[0] not in ("search", "org", "gist", "status", "completion", "help") \
            and op not in ("repo create", "repo list"):
        repo = hint_repo
        how = "from local git context"

    exec_argv = list(argv)
    if op == "pr create" and hint_branch and not any(
            t in ("-H", "--head") or t.startswith("--head=") for t in rest):
        exec_argv = exec_argv + ["--head", hint_branch]
    repos = [repo] if repo and not repo.startswith("?/") else []
    return Classification(kind, op, repo=repo, reason=how, exec_argv=exec_argv, repos=repos)


def check_files(argv, cwd):
    """Reject arguments that name an existing file/dir on this host. Only '-' (stdin) may be read."""
    for tok in argv:
        cands = [tok]
        if "=" in tok:
            cands.append(tok.split("=", 1)[1])
        for c in list(cands):
            if c.startswith("@"):
                cands.append(c[1:])
        for c in cands:
            if c in ("", "-", "--"):
                continue
            if c.startswith("~"):
                return f"argument {tok!r} looks like a home path on the gateway host"
            if c.startswith("/"):
                first = "/" + c.split("/")[1] if len(c) > 1 else "/"
                if os.path.isdir(first):
                    return f"argument {tok!r} is a path on the gateway host; only '-' (stdin) may be read"
            if os.path.lexists(os.path.join(cwd, c)):
                return f"argument {tok!r} names a file on the gateway host; only '-' (stdin) may be read"
    return None


def redact(argv):
    """argv with secret-looking values replaced; this is what gets logged, shown and sent."""
    out = list(argv)
    op2 = " ".join(argv[:2])
    i = 0
    while i < len(out):
        t = out[i]
        if op2 == "secret set":
            if t in ("-b", "--body") and i + 1 < len(out):
                out[i + 1] = "[redacted]"
                i += 2
                continue
            if t.startswith("--body="):
                out[i] = "--body=[redacted]"
        if argv[:1] == ["api"]:
            if t in ("-f", "-F", "--raw-field", "--field") and i + 1 < len(out):
                k, sep, _ = out[i + 1].partition("=")
                if sep and SECRET_KEY_RE.search(k):
                    out[i + 1] = f"{k}=[redacted]"
                i += 2
                continue
            if t.startswith(("--raw-field=", "--field=")):
                flag, _, kv = t.partition("=")
                k, sep, _ = kv.partition("=")
                if sep and SECRET_KEY_RE.search(k):
                    out[i] = f"{flag}={k}=[redacted]"
            if t in ("-H", "--header") and i + 1 < len(out):
                k = out[i + 1].partition(":")[0]
                if SECRET_KEY_RE.search(k):
                    out[i + 1] = f"{k}: [redacted]"
                i += 2
                continue
        i += 1
    return out


def stdin_sensitive(argv):
    """True when stdin of this call must not be stored or shown (secret values)."""
    if " ".join(argv[:2]) == "secret set":
        return True
    return argv[:1] == ["api"] and any(SECRET_KEY_RE.search(t) for t in argv[1:])


# ---- policy evaluation -------------------------------------------------------

MODES = ("auto", "approve", "deny")

DEFAULT_POLICY = {
    "default": {"reads": "auto", "writes": "approve"},
    "unscoped": {"reads": "auto", "writes": "approve"},
    "repos": {},
    "always_approve": ["pr merge", "pr review", "repo create", "repo fork", "repo edit", "repo rename",
                       "repo archive", "repo unarchive", "secret set", "secret delete", "variable set",
                       "variable delete", "release delete", "release delete-asset", "issue delete",
                       "issue transfer", "label delete", "run delete", "cache delete",
                       "repo deploy-key add", "repo deploy-key delete", "workflow enable",
                       "workflow disable", "gist create", "gist edit", "gist delete",
                       "api DELETE", "api PUT", "api graphql mutation"],
    "always_deny": ["repo delete"],
}


def validate_policy(p):
    if not isinstance(p, dict):
        raise ValueError("policy must be an object")
    out = {}
    for key in ("default", "unscoped"):
        m = p.get(key) or {}
        out[key] = {"reads": m.get("reads", "auto"), "writes": m.get("writes", "approve")}
        for k in ("reads", "writes"):
            if out[key][k] not in MODES:
                raise ValueError(f"{key}.{k}: must be one of {MODES}")
    if out["unscoped"]["writes"] == "auto":
        raise ValueError("unscoped.writes cannot be auto: unscoped writes are account-level (repo create, gists, org settings)")
    repos = {}
    seen = {}
    for name, m in (p.get("repos") or {}).items():
        if not REPO_RE.match(name):
            raise ValueError(f"bad repo name {name!r}")
        if name.lower() in seen:
            raise ValueError(f"repos {name!r} and {seen[name.lower()]!r} differ only by case")
        seen[name.lower()] = name
        m = m or {}
        entry = {"reads": m.get("reads", "auto"), "writes": m.get("writes", "approve")}
        for k in ("reads", "writes"):
            if entry[k] not in MODES:
                raise ValueError(f"repos.{name}.{k}: must be one of {MODES}")
        repos[name] = entry
    out["repos"] = repos
    for key in ("always_approve", "always_deny"):
        lst = p.get(key) or []
        if not isinstance(lst, list) or not all(isinstance(x, str) for x in lst):
            raise ValueError(f"{key}: must be a list of strings")
        out[key] = sorted(set(x.strip() for x in lst if x.strip()))
    return out


def decide(c, pol):
    """Return ("run"|"approve"|"blocked", reason) for a Classification under policy pol."""
    if c.kind == DENY:
        return "blocked", c.reason
    if c.kind == META:
        return "run", "meta"
    if c.op == "help":
        return "run", "help"
    if c.op in pol["always_deny"]:
        return "blocked", f"{c.op} is in always_deny"
    repos_lc = {k.lower(): v for k, v in pol["repos"].items()}
    fld = "reads" if c.kind == READ else "writes"
    for r in c.repos:   # every repository the call touches must be allowed
        m = repos_lc.get(r.lower())
        if m and m[fld] == "deny":
            return "blocked", f"{c.kind}s on {r}: denied by policy"
    if c.repo is None:
        mode, scope = pol["unscoped"], "unscoped"
    elif c.repo.lower() in repos_lc:
        mode, scope = repos_lc[c.repo.lower()], c.repo
    else:
        mode, scope = pol["default"], f"{c.repo} (not listed, default policy)"
    m = mode[fld]
    if m == "deny":
        return "blocked", f"{c.kind}s on {scope}: denied by policy"
    if m == "approve":
        return "approve", f"{c.kind}s on {scope} need approval"
    if c.op in pol["always_approve"]:
        return "approve", f"{c.op} is in always_approve"
    if c.sensitive:
        return "approve", c.sensitive
    return "run", f"{c.kind}s on {scope} are automatic"
