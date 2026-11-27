#!/usr/bin/python3 -I
"""Compare gate/ghgate/ops.py's operation tables with an installed gh before moving ops.GH_VERSION.

Every flag the gate accepts must exist in `gh <command> --help` with the same short form and the same
kind (boolean or value-taking). Runs gh's local help only; nothing reaches GitHub.
usage: check_gh_flags.py [path-to-gh]
"""
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from ghgate import ops  # noqa: E402

FLAG_RE = re.compile(r"^\s+(?:(-\w), )?(--[\w-]+)( \S+)?\s{2,}\S")


def run_gh(gh, args):
    with tempfile.TemporaryDirectory() as tmp:
        env = {"PATH": "/usr/bin:/bin", "HOME": tmp, "GH_CONFIG_DIR": tmp, "GH_NO_UPDATE_NOTIFIER": "1",
               "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
        return subprocess.run([gh, *args], env=env, capture_output=True, text=True, timeout=30).stdout


def help_flags(gh, command):
    """long flag -> (short, takes a value) from gh's help for `command`."""
    out = {}
    for line in run_gh(gh, [*command.split(), "--help"]).splitlines():
        m = FLAG_RE.match(line + " ")
        if m:
            out[m.group(2)] = (m.group(1), m.group(3) is not None)
    return out


def problems(gh):
    found = []
    m = re.search(r"gh version (\d+\.\d+)", run_gh(gh, ["--version"]))
    if not m or m.group(1) != ops.GH_VERSION:
        found.append(f"{gh} is {m.group(1) if m else 'unknown'}, the tables are pinned to {ops.GH_VERSION}")
    for name, sp in sorted(ops.OPS.items()):
        if sp.runner != "gh":
            continue
        have = help_flags(gh, name)
        if not have:
            found.append(f"{name}: gh has no help for it")
            continue
        flags = list(sp.flags) + (list(ops.OUT_FLAGS) if sp.out else []) + ([ops.REPO_FLAG] if sp.scope == "repo" else [])
        for f in flags:
            if f.long not in have:
                found.append(f"{name}: gh has no {f.long}")
                continue
            short, valued = have[f.long]
            if f.short != short:
                found.append(f"{name}: {f.long} is {short or 'without a short form'} in gh, {f.short or 'none'} in ops.py")
            if valued != (f.arg is not None) and not (f.long in ("--draft", "--prerelease") and f.arg == "choice"):
                found.append(f"{name}: {f.long} {'takes' if valued else 'takes no'} value in gh")
    return found


if __name__ == "__main__":
    gh = sys.argv[1] if len(sys.argv) > 1 else "gh"
    found = problems(gh)
    for p in found:
        print(p)
    print(f"{len(found)} differences between ops.py and {gh}")
    sys.exit(1 if found else 0)
