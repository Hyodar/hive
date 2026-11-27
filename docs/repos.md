# Repo transfer

Repositories move between the manager and its workers as git bundles over ssh, through the scripts in `cli/repo/`. Sending is trusting: you hand a worker your branch. Fetching is not: what comes back was written by an agent with root on a machine you do not watch, so it lands in quarantine first and only becomes one of your branches when you accept it.

## Sending

`hive repo send <worker> [refspec]` bundles a local branch and applies it on the worker, cloning the repository there the first time. The refspec is `<local_branch>[:<repo_name>][@<remote_branch>]`; repositories are registered per worker by directory name, and a second checkout with the same name asks for a different one (`hive repo add <worker> <name>` registers ahead of time). hive remembers the commit it sent for each repository and branch, which `repo fetch` uses later.

```bash
hive repo send agent-vm-1 main              # main -> my-project@main on the worker
hive repo send agent-vm-1 main:myapp-v2@dev # main -> myapp-v2@dev on the worker
```

The worker's `~/.repo-transfer/config` sets where repositories live (`base_path=~/projects`, default `~`), and `-p <path>` overrides it for one transfer.

## Fetching into quarantine

`hive repo fetch <worker> [refspec]` asks the worker for a bundle of its branch, containing only commits you do not already have, and stores the result as `refs/hive/incoming/<worker>/<branch>`. Nothing else changes: no local branch moves, nothing is checked out, hooks and submodules are off, objects are checked on the way in, and bundles over `--max-size` (512 MiB by default) are refused. It then prints the commits and the diff stat against what you last sent, says whether the worker's branch still builds on that commit or rewrote history, and, when a gate is configured, which of the commits the gate has push receipts for.

## Accepting

`hive repo accept <worker> <branch> [--as <local_branch>]` integrates the quarantined branch. Without a local branch of that name it creates one; when the local branch is an ancestor it fast-forwards it (with `git merge --ff-only` if it is checked out, so uncommitted work is protected). When the two have diverged it creates `hive/<worker>/<branch>` instead and leaves the merge to you. Nothing is ever reset or force-moved.

## Commands

| Command | Description |
|---------|-------------|
| `hive repo add <worker> [name]` | Register the current repo on a worker |
| `hive repo ls [worker]` / `hive repo rm <worker> <name>` | List or remove registrations |
| `hive repo send <worker> [refspec] [-p path]` | Send a branch to a worker |
| `hive repo fetch <worker> [refspec] [-p path] [--max-size MiB]` | Fetch a branch into `refs/hive/incoming/<worker>/` |
| `hive repo accept <worker> <branch> [--as name]` | Fast-forward or create the local branch from it |
| `hive repo ssh <worker> [repo_name]` | ssh into the worker at the repository |
| `hive repo apply <bundle> <branch-spec> [-p path]` | Apply a bundle on the receiving side |
