#!/usr/bin/env bash
# gh shim on hive workers: every `gh` invocation runs on the gate.
# Env: GHGATE_HOST (ssh host alias, default hive-gate), GHGATE_WAIT (seconds to wait for approval, default 100).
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

want_stdin=0
if [ ! -t 0 ]; then
  for a in "$@"; do case "$a" in -|@-|*=@-|*=-) want_stdin=1 ;; esac; done
  case "${1:-} ${2:-}" in
    "secret set"|"variable set")
      has_body=0
      for a in "$@"; do case "$a" in -b|--body|--body=*|-f|--env-file|--env-file=*) has_body=1 ;; esac; done
      [ $has_body = 0 ] && want_stdin=1 ;;
    "workflow run")
      for a in "$@"; do [ "$a" = --json ] && want_stdin=1; done ;;
  esac
fi

tty=0; cols=
if [ -t 1 ]; then tty=1; cols=$(tput cols 2>/dev/null || echo "${COLUMNS:-}"); fi

payload=$(GHGATE_REPO="$repo" GHGATE_BRANCH="$branch" GHGATE_TTY="$tty" GHGATE_COLS="$cols" GHGATE_STDIN="$want_stdin" \
  python3 -I -c '
import base64, json, os, socket, sys
h = {"repo": os.environ.get("GHGATE_REPO", ""), "branch": os.environ.get("GHGATE_BRANCH", ""),
     "cols": os.environ.get("GHGATE_COLS", ""), "tty": os.environ.get("GHGATE_TTY") == "1",
     "host": socket.gethostname()}
d = {"v": 1, "type": "gh", "argv": sys.argv[1:], "hints": h, "stdin": os.environ.get("GHGATE_STDIN") == "1",
     "wait": int(os.environ.get("GHGATE_WAIT") or 100)}
print(base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("="))
' "$@") || { echo "ghgate: failed to build request" >&2; exit 70; }

rc=0
if [ $want_stdin = 1 ]; then
  ssh -T -o BatchMode=yes "$host" "ghgate $payload" || rc=$?
else
  ssh -T -n -o BatchMode=yes "$host" "ghgate $payload" || rc=$?
fi
[ $rc = 255 ] && echo "ghgate: ssh to $host failed (gate down, tailscale off, or key rejected)" >&2
exit $rc
