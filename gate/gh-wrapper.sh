#!/usr/bin/env bash
# gh shim on hive workers: every `gh` invocation runs on the gate.
# Env: GHGATE_HOST (ssh host alias, default hive-gate), GHGATE_WAIT (seconds to wait for approval, default 100),
# GHGATE_REQUEST_ID (reuse a request id to attach to an earlier call instead of sending it again).
# Files named by --body-file / --notes-file / -F travel with the call; the gate never reads paths of its own.
set -uo pipefail
host="${GHGATE_HOST:-hive-gate}"

repo="${GH_REPO:-}"
if [ -z "$repo" ]; then
  url=$(git remote get-url origin 2>/dev/null || true)
  case "$url" in
    https://github.com/*|http://github.com/*|git@github.com:*|ssh://git@github.com/*)
      repo=$(printf '%s' "$url" | sed -E 's#^(https?://github\.com/|git@github\.com:|ssh://git@github\.com/)##; s#\.git$##; s#/$##') ;;
    *:*/*)
      alias=${url%%:*}
      if [ "$(ssh -G "$alias" 2>/dev/null | awk '$1=="hostname"{print $2}')" = github.com ]; then
        repo=${url#*:}; repo=${repo%.git}
      fi ;;
  esac
fi
branch=$(git symbolic-ref --short -q HEAD 2>/dev/null || true)

# gh ghgate push: send the branch's new commits to the gate, which signs them with this worker's key,
# asks for approval when the policy says so and pushes them. Only commits GitHub lacks travel.
if [ "${1:-}" = ghgate ] && [ "${2:-}" = push ]; then
  shift 2
  push_branch="" push_tag="" push_msg=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --branch) push_branch="${2:?}"; shift 2 ;;
      --tag) push_tag="${2:?}"; shift 2 ;;
      --tag-message) push_msg="${2:?}"; shift 2 ;;
      -h|--help) echo "usage: gh ghgate push [--branch <branch>] [--tag <name> [--tag-message <text>]]"; exit 0 ;;
      *) echo "ghgate push: unknown argument $1" >&2; exit 64 ;;
    esac
  done
  push_branch="${push_branch:-$branch}"
  [ -n "$push_branch" ] || { echo "ghgate push: not on a branch; pass --branch" >&2; exit 64; }
  head=$(git rev-parse --verify -q "refs/heads/$push_branch^{commit}") || { echo "ghgate push: no local branch $push_branch" >&2; exit 64; }
  refs=$("$0" git-ls-remote) || exit $?
  exclude=()
  while read -r sha _; do
    [ -n "$sha" ] && git cat-file -e "$sha^{commit}" 2>/dev/null && exclude+=("^$sha")
  done <<<"$refs"
  pack=$(mktemp "${TMPDIR:-/tmp}/ghgate-push-XXXXXX")
  if ! git bundle create -q "$pack" "refs/heads/$push_branch" "${exclude[@]}" 2>/dev/null; then
    rm -f "$pack"
    echo "ghgate push: nothing to push (GitHub already has $push_branch at or past ${head:0:12})" >&2
    exit 1
  fi
  args=(git-push --branch "$push_branch" --head "$head" --bundle "$pack")
  [ -n "$push_tag" ] && args+=(--tag "$push_tag")
  [ -n "$push_msg" ] && args+=(--tag-message "$push_msg")
  rc=0
  "$0" "${args[@]}" || rc=$?
  rm -f "$pack"
  exit $rc
fi

want_stdin=0
if [ ! -t 0 ]; then
  for a in "$@"; do [ "$a" = - ] && want_stdin=1; done
fi

tty=0; cols=
if [ -t 1 ]; then tty=1; cols=$(tput cols 2>/dev/null || echo "${COLUMNS:-}"); fi

request_id="${GHGATE_REQUEST_ID:-$(python3 -I -c 'import uuid; print(uuid.uuid4())')}"
bundle=$(mktemp "${TMPDIR:-/tmp}/ghgate-XXXXXX")
trap 'rm -f "$bundle"' EXIT
# Files named by file flags and the caller's stdin go to the gate as one JSON bundle on the ssh channel
# (the command line only carries the small request); the bundle file also makes a retry replayable.
payload=$(GHGATE_REPO="$repo" GHGATE_BRANCH="$branch" GHGATE_TTY="$tty" GHGATE_COLS="$cols" GHGATE_STDIN="$want_stdin" \
  GHGATE_RID="$request_id" GHGATE_BUNDLE="$bundle" python3 -I -c '
import base64, json, os, socket, sys
LIMIT = 8 * 1024 * 1024
argv = sys.argv[1:]
h = {"repo": os.environ.get("GHGATE_REPO", ""), "branch": os.environ.get("GHGATE_BRANCH", ""),
     "cols": os.environ.get("GHGATE_COLS", ""), "tty": os.environ.get("GHGATE_TTY") == "1",
     "host": socket.gethostname()}
files, total = {}, 0
if argv[:1] != ["api"]:
    for i, t in enumerate(argv):
        name = None
        if t in ("-F", "--body-file", "--notes-file", "--bundle") and i + 1 < len(argv):
            name = argv[i + 1]
        elif t.startswith(("--body-file=", "--notes-file=", "--bundle=")):
            name = t.partition("=")[2]
        if name and name != "-" and name not in files and os.path.isfile(name):
            with open(name, "rb") as f:
                data = f.read(LIMIT + 1)
            total += len(data)
            if total > LIMIT:
                sys.exit("ghgate: files larger than 8 MiB in total")
            files[name] = base64.b64encode(data).decode()
stdin = None
if os.environ.get("GHGATE_STDIN") == "1":
    data = sys.stdin.buffer.read(LIMIT + 1)
    if len(data) > LIMIT:
        sys.exit("ghgate: stdin larger than 8 MiB")
    stdin = base64.b64encode(data).decode()
d = {"v": 1, "type": "gh", "argv": argv, "hints": h, "wait": int(os.environ.get("GHGATE_WAIT") or 100),
     "request_id": os.environ["GHGATE_RID"], "stdin": bool(files) or stdin is not None, "bundle": bool(files) or stdin is not None}
if d["bundle"]:
    with open(os.environ["GHGATE_BUNDLE"], "w") as f:
        json.dump({"files": files, "stdin": stdin}, f)
print(base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("="))
' "$@") || { echo "ghgate: failed to build request" >&2; exit 70; }

if [ -n "${HIVE_SESSION_DIR:-}" ] && [ -d "$HIVE_SESSION_DIR" ]; then
  python3 -I -c 'import json, sys, time
with open(sys.argv[1], "a") as f:
    f.write(json.dumps({"ts": time.time(), "source": "gh", "request_id": sys.argv[2], "argv": sys.argv[3:]}) + "\n")' \
    "$HIVE_SESSION_DIR/commands.jsonl" "$request_id" "$@" 2>/dev/null || true
fi

# ssh fails with 255 before or after the gate got the call; the same request id makes a retry attach
# to the request the gate already has instead of sending it twice.
rc=0
for attempt in 1 2 3; do
  rc=0
  if [ -s "$bundle" ]; then
    ssh -T -o BatchMode=yes "$host" "ghgate $payload" < "$bundle" || rc=$?
  else
    ssh -T -n -o BatchMode=yes "$host" "ghgate $payload" || rc=$?
  fi
  [ $rc = 255 ] || break
  [ $attempt -lt 3 ] && sleep $((attempt * 2))
done
[ $rc = 255 ] && echo "ghgate: ssh to $host failed (gate down, tailscale off, or key rejected); request id $request_id" >&2
exit $rc
