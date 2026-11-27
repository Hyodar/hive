# hive

hive turns fresh Ubuntu VMs into machines where AI coding agents (Claude Code, Codex, Amp) run with every permission, while the GitHub token lives on a single machine the agents cannot reach.

There are three roles. The **manager** is your laptop: it keeps the worker registry, provisions workers and moves repositories to and from them. The **gate** is one dedicated VM holding the only GitHub token; every `gh` call a worker makes is relayed there, checked against policy and, for writes, approved by you on Telegram or in the gate's web UI. **Workers** run the agents and hold no GitHub or Telegram credentials.

## Quick start

```bash
sudo ./hive init                                    # manager
hive worker setup root@<ip> --name <name>           # worker (add --desktop for a GUI)
hive repo send <name> && hive repo fetch <name>     # from inside a repository
```

The gate is set up from [gate/SETUP.md](gate/SETUP.md). Details: [workers](docs/workers.md), [repositories](tools/repo/README.md), [gate](gate/README.md).
