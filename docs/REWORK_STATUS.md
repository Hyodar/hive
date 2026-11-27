# Rework status

Branch `rework/gate`, started from `master` at 7c0a1e3 (PR #27) after a fast-forward of 12 commits from origin. Nothing is pushed.

## Phase 0: restructure

ghgate's full history (3 commits) is imported under `gate/` with `git subtree add`, so `git log -- gate/` and blame reach the original commits; `~/ghgate` itself was only read. The ralph2 loop, `prd` and their skills are gone from `tools/` and from worker setup. Worker setup is CLI-only unless `--desktop` is passed, which replaces the old `--no-desktop`. The README now describes the three roles in about 150 words, with worker details moved to `docs/workers.md`. The two ghgate test scripts gained a pytest entry point so `python3 -m pytest gate/` runs them.

## Decisions

- The README already describes workers without Telegram credentials; that becomes true in Phase 1, which removes the shared bot from workers.
- ghgate's own README and SETUP describe bob as it is deployed today and stay as they are until Phase 1 rewrites the gate docs.
