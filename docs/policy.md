# Gate policy

The gate runs a call only when two independent checks agree. The operation parser in `gate/ghgate/ops.py` turns the argv a worker sent into one of a closed set of typed operations, or refuses it; the policy in `/var/lib/ghgate/policy.json` then decides whether that operation, from that worker, on that repository, runs automatically, waits for your approval or is denied. Anything the parser does not recognise never reaches the policy, so the policy never has to anticipate a spelling of a command it has not seen.

## Typed operations

The parser accepts each supported `gh` command only in canonical form: the command path first, then flags the operation lists (long flags as `--flag value` or `--flag=value`, short ones only on their own with a separate value), then positionals of the declared kind. Unknown flags, aliases, extensions, bundled or attached short flags, `--`, flags before the subcommand and repeated single-value flags are refused, and so is every gh command outside the table below. The gate never runs the argv it received. It rebuilds one from the parsed operation, with values as `--flag=value`, the repository named explicitly and file inputs replaced by content digests, and that rebuilt argv is what the approver sees and what executes. File flags (`--body-file`, `--notes-file`) carry the contents the shim read on the worker, and stdin travels the same way as the file `-`, so gh on the gate never opens a path the worker chose.

`gh api` is open only for shapes the policy names. A REST shape is a method and a path pattern with typed placeholders (`{owner}`, `{repo}`, `{number}`, `{sha}`, `{ref}`, `{name}`, `{path}`) plus the field names it may carry; query strings, headers, `--input`, typed fields reading files and other hosts are refused. A GraphQL entry is a named document matched after comments and whitespace are normalised, with its variables declared by type; any other document is refused, and a document containing a mutation is a write that always needs a human.

The tables were taken from gh's own help for the release in `ops.GH_VERSION` (2.87). The daemon refuses every operation when the gate's gh is another release, because a newer gh may accept spellings the tables do not know. Before moving the pin, run `gate/bin/check_gh_flags.py <gh>`, which compares every accepted flag, its short form and whether it takes a value with that gh's help.

## Evaluation

The policy is evaluated the same way every time, top to bottom. An operation in `always_deny` never runs. Otherwise `rules` are tried in order, and the first rule whose `worker`, `repo` and `op` globs and `params` all match gives the outcome for that repository: `allow`, `approve` or `deny`. A rule's `repo` of `""` matches only calls that name no repository, `*` matches any. Without a matching rule the repository's mode decides. When the policy has an entry for the worker under `workers`, its own repository list is the only one that counts and every repository missing from it is denied, reads included; a worker without an entry falls back to the global `repos` table and then `default`. Calls that name no repository (`repo create`, unqualified search, `auth status`) use the worker's or the global `unscoped` modes.

A few floors sit under every outcome. A write that would be allowed still waits for approval when its operation is in `always_approve`, when the operation is sensitive (merges, reviews, deletions, starting workflows, creating repositories) or when it names no repository, and no rule can lower that. A call that touches several repositories, such as a search with two `--repo` flags, gets the strictest outcome among them. Modes accept `auto` as a synonym of `allow`, so policy files from before typed operations still load.

## Format

```json
{
  "default":  {"reads": "deny", "writes": "deny"},
  "unscoped": {"reads": "approve", "writes": "approve"},
  "repos": {"Hyodar/tundra": {"reads": "auto", "writes": "approve"}},
  "workers": {
    "alpha": {"repos": {"Hyodar/tundra": {"reads": "allow", "writes": "approve"}}}
  },
  "rules": [
    {"worker": "*", "repo": "Hyodar/*", "op": "release delete", "outcome": "deny", "note": "releases stay"},
    {"worker": "alpha", "repo": "Hyodar/tundra", "op": "pr create", "params": {"--base": "main"}, "outcome": "approve"}
  ],
  "always_approve": ["label create"],
  "always_deny": ["run cancel"],
  "api_shapes": {
    "rest": [
      {"method": "GET", "path": "repos/{owner}/{repo}/pulls/{number}/comments"},
      {"method": "POST", "path": "repos/{owner}/{repo}/issues/{number}/comments", "fields": ["body"]}
    ],
    "graphql": {
      "pr-id": {"query": "query($owner:String!,$repo:String!,$n:Int!){ repository(owner:$owner,name:$repo){ pullRequest(number:$n){ id } } }",
                "variables": {"owner": "owner", "repo": "repo", "n": "number"}}
    }
  }
}
```

`ghgatectl policy edit` (or `hive gate policy edit`) validates the file before applying it, and every request records the sha256 of the policy that judged it. `tests/gate/test_policy.py` holds the regression cases: add one for every rule you rely on.

## Supported operations

Every operation also accepts `-R/--repo` unless its repository is a positional (`repo view`, `repo fork`) or it has none. `pr` and `issue` writes must name their target by number or URL.

| operation | kind | flags | positionals |
|---|---|---|---|
| `issue list` | read | `--state` `--label` `--assignee` `--author` `--milestone` `--search` `--limit` `--mention` `--json` `--jq` `--template` | – |
| `issue view` | read | `--comments` `--json` `--jq` `--template` | number |
| `issue status` | read | `--json` `--jq` `--template` | – |
| `issue create` | write | `--title` `--body` `--body-file` `--label` `--assignee` `--milestone` `--project` | – |
| `issue comment` | write | `--body` `--body-file` | number |
| `issue close` | write | `--comment` `--reason` | number |
| `issue reopen` | write | `--comment` | number |
| `issue edit` | write | `--title` `--body` `--body-file` `--add-label` `--remove-label` `--add-assignee` `--remove-assignee` `--milestone` `--remove-milestone` | number |
| `pr list` | read | `--state` `--base` `--head` `--label` `--author` `--assignee` `--search` `--limit` `--draft` `--json` `--jq` `--template` | – |
| `pr view` | read | `--comments` `--json` `--jq` `--template` | pr-ref |
| `pr status` | read | `--conflict-status` `--json` `--jq` `--template` | – |
| `pr checks` | read | `--required` `--json` `--jq` `--template` | pr-ref |
| `pr diff` | read | `--name-only` `--patch` `--color` | pr-ref |
| `pr create` | write | `--title` `--body` `--body-file` `--base` `--head` `--draft` `--label` `--assignee` `--reviewer` `--milestone` `--no-maintainer-edit` | – |
| `pr comment` | write | `--body` `--body-file` | number |
| `pr close` | write | `--comment` `--delete-branch` | number |
| `pr reopen` | write | `--comment` | number |
| `pr edit` | write | `--title` `--body` `--body-file` `--base` `--add-label` `--remove-label` `--add-reviewer` `--remove-reviewer` `--add-assignee` `--remove-assignee` `--milestone` | number |
| `pr ready` | write | `--undo` | number |
| `pr review` | write (sensitive) | `--approve` `--comment` `--request-changes` `--body` `--body-file` | number |
| `pr merge` | write (sensitive) | `--merge` `--squash` `--rebase` `--delete-branch` `--subject` `--body` `--body-file` `--auto` | number |
| `repo view` | read | `--branch` `--json` `--jq` `--template` | repo |
| `repo list` | read | `--limit` `--visibility` `--archived` `--no-archived` `--fork` `--source` `--language` `--topic` `--json` `--jq` `--template` | owner |
| `repo create` | write (sensitive) | `--private` `--public` `--internal` `--description` `--homepage` `--add-readme` `--license` `--gitignore` `--disable-issues` `--disable-wiki` `--team` | new-repo |
| `repo fork` | write (sensitive) | `--org` `--fork-name` `--default-branch-only` | repo |
| `release list` | read | `--limit` `--exclude-drafts` `--exclude-pre-releases` `--json` `--jq` `--template` | – |
| `release view` | read | `--json` `--jq` `--template` | tag |
| `release create` | write | `--title` `--notes` `--notes-file` `--generate-notes` `--draft` `--prerelease` `--target` `--latest` `--verify-tag` | tag |
| `release edit` | write | `--title` `--notes` `--notes-file` `--draft` `--prerelease` `--latest` | tag |
| `release delete` | write (sensitive) | `--yes` `--cleanup-tag` | tag |
| `label list` | read | `--limit` `--search` `--json` `--jq` `--template` | – |
| `label create` | write | `--color` `--description` | label |
| `label edit` | write | `--color` `--description` `--name` | label |
| `label delete` | write (sensitive) | `--yes` | label |
| `run list` | read | `--branch` `--commit` `--limit` `--status` `--workflow` `--event` `--json` `--jq` `--template` | – |
| `run view` | read | `--job` `--log` `--log-failed` `--verbose` `--exit-status` `--attempt` `--json` `--jq` `--template` | run |
| `run rerun` | write | `--failed` `--job` | run |
| `run cancel` | write | – | run |
| `workflow list` | read | `--all` `--limit` `--json` `--jq` `--template` | – |
| `workflow view` | read | `--ref` `--yaml` | workflow |
| `workflow run` | write (sensitive) | `--ref` `--raw-field` | workflow |
| `search issues` | read | `--repo` `--owner` `--limit` `--state` `--label` `--author` `--json` `--jq` `--template` | query… |
| `search prs` | read | `--repo` `--owner` `--limit` `--state` `--label` `--author` `--json` `--jq` `--template` | query… |
| `search code` | read | `--repo` `--owner` `--limit` `--language` `--filename` `--extension` `--json` `--jq` `--template` | query… |
| `search commits` | read | `--repo` `--owner` `--limit` `--author` `--hash` `--json` `--jq` `--template` | query… |
| `auth status` | read | `--active` | – |
