# hive

hive turns fresh Ubuntu VMs into machines where AI coding agents (Claude Code, Codex, Amp) run with every permission, while the GitHub token lives on a single machine the agents cannot reach.

There are three roles. The **manager** is your laptop: it keeps the worker registry, provisions workers and moves repositories to and from them. The **gate** is one dedicated VM holding the only GitHub token; every `gh` call a worker makes is relayed there, checked against policy and, for writes, approved by you on Telegram or in the gate's web UI. **Workers** run the agents and hold no GitHub or Telegram credentials.

## Quick start

```bash
sudo ./hive gate init                               # on the gate VM
sudo ./hive init && hive gate use <gate-address>    # on the manager
hive worker setup root@<ip> --name <name>           # worker (add --desktop for a GUI)
hive gate allow <name>                              # let the worker's gh calls through
hive repo send <name>                               # from inside a repository
```

The tree follows the roles: `hive` and `cli/` run on the manager, `gate/` is installed on the gate and `worker/` on each worker, with `tests/` beside them. Details: [gate](docs/gate.md), [workers](docs/workers.md), [repositories](docs/repos.md).
