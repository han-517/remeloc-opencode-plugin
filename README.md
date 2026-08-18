# ReMeLoc OpenCode / DevEco Code Plugin

ReMeLoc is a repository-local Memory and code-localization plugin for
[OpenCode](https://opencode.ai/) and
[DevEco Code](https://gitcode.com/openharmony-sig/deveco-code). It preserves the
paper design's two Memory layers:

- **Historical Memory**: reusable experience learned from completed repository
  tasks.
- **Structural Memory**: short, actionable knowledge attached to concrete code
  graph nodes.

Issue/PR records, selected completed Agent Tasks, and repository changes are
evidence sources for those two layers; they are not additional Memory types.
Commit messages and touched paths are indexed during initialization, while the
patch for a commit is expanded and converted only when a current task actually
uses that commit.

## Requirements

- Python 3.10 or newer
- Git
- OpenCode and/or DevEco Code
- `uv` is recommended for installation

DevEco Code requires Node.js 22 or newer and can be installed with:

```bash
npm install -g @deveco/deveco-code
deveco --version
```

## Install ReMeLoc globally

Install the Python runtime once, then install the same packaged plugin and slash
commands into both user configuration directories:

```bash
uv tool install git+https://github.com/han-517/remeloc-opencode-plugin.git
remeloc plugin install --global --host both
remeloc plugin status --global --host both
```

The installer writes only ReMeLoc-owned files and a checksum manifest:

```text
~/.config/opencode/plugins/remeloc.ts
~/.config/opencode/commands/remeloc-*.md
~/.config/opencode/remeloc-install.json

~/.config/deveco/plugins/remeloc.ts
~/.config/deveco/commands/remeloc-*.md
~/.config/deveco/remeloc-install.json
```

`XDG_CONFIG_HOME`, `OPENCODE_CONFIG_DIR`, and `DEVECO_CONFIG_DIR` are respected.
Restart OpenCode/DevEco after the first install; DevEco requires a restart after
extension changes. Upgrade and uninstall are explicit and checksum-safe:

```bash
uv tool upgrade remeloc
remeloc plugin install --global --host both
remeloc plugin uninstall --global --host both
```

The current plugin asset targets the tested OpenCode 1.x/DevEco plugin API. The
installer rejects an incompatible OpenCode 2.x runtime instead of silently loading
a V1 plugin into it.

## Initialize each repository with a slash command

Start OpenCode or DevEco in a new Git repository and run:

```text
/remeloc-init
```

The command calls the deterministic `remeloc_admin` tool. It builds the graph,
indexes commit messages/SHAs/touched paths without reading commit patches, and
discovers OpenCode and DevEco Agent Tasks associated with the current repository.
It then asks which task IDs to import; selecting none is valid. Issue/PR exports
are not imported by default, and no project-level plugin is created.

Initialization writes repository-local runtime state only:

```text
.remeloc/  graph, commit metadata, Memory database, imports, backups, and logs
```

ReMeLoc adds `/.remeloc/` to the local `.git/info/exclude`; it does not modify the
tracked `.gitignore`. If an old project-local ReMeLoc plugin is found, it is moved
to `.remeloc/backups/legacy-plugins/` and the host reports that one restart is
required.

Available global commands are:

| Command | Purpose |
| --- | --- |
| `/remeloc-init` | Build graph/commit index and select Agent Tasks |
| `/remeloc-status` | Show initialization, graph, sources, and Memory counts |
| `/remeloc-update` | Incrementally reconcile graph and refresh metadata |
| `/remeloc-graph status\|update\|rebuild` | Control the graph lifecycle |
| `/remeloc-tasks list\|import` | Discover or import selected Agent Tasks |
| `/remeloc-sources ...` | Refresh commits or import explicit Issue/PR files |
| `/remeloc-post-run status\|on\|off` | Control silent post-run learning |

The existing CLI remains available for automation. Its default components are now
`graph,commit-index,agent-tasks`; project-local `plugin` initialization remains a
deprecated compatibility option.

## Runtime behavior

The global plugin can load in every directory. Before `.remeloc/config.json` and
the Memory database exist, only `remeloc_admin` is operational: the plugin does not
inject the retrieval protocol, intercept repository tools, update a graph, or run
Post-run. The eight visible paper-aligned retrieval tools return a structured
`not_initialized` result. Initialization activates the full runtime dynamically.

The paper-aligned tools remain unchanged:

- `remeloc_classify_task`
- `remeloc_get_experience`
- `remeloc_historical_search`
- `remeloc_graph_symbol_search`
- `remeloc_graph_relation_search`
- `remeloc_graph_node_source`
- `remeloc_commit_search`
- `remeloc_commit_expand`

`remeloc_admin` is a separate engineering control tool. It accepts a fixed action
enum and validated paths/IDs; it cannot execute arbitrary shell commands.

The intended retrieval sequence remains: classify the task, retrieve Historical
Memory once, locate a concrete candidate in current source, then inspect graph
relations before the first edit. Current source remains authoritative.

## Memory sources and lifecycle

Completed Agent Tasks may contain several subproblems. ReMeLoc decomposes one
selected task into reusable cases, then generates one or more Historical Memory
updates and up to five Structural Memories attached to concrete graph owners.
The conversation and committed patch provide evidence; generic transcript text
is not treated as a separate Memory layer.

The silent post-run hook does not add a chat message. It records what evidence
was read, what candidates were produced, the publication basis, and resulting
Memory IDs. The default direct policy stages draft records internally and publishes
them in the same run only when the task completed without an Assistant error,
belongs to the current repository, has a non-empty conversation, and created a
non-empty code commit. Disabled, failed, empty-patch, or cross-repository runs do
not become runtime-visible Memory.

Commit handling stays lazy:

1. `init` stores commit metadata and touched paths only.
2. `remeloc_commit_search` finds candidates relevant to the current task.
3. `remeloc_commit_expand` reads the selected patch.
4. An eligible completed direct Post-run may convert that used evidence into Memory.

## Incremental code graph

The graph supports Python, JavaScript, TypeScript, TSX, ArkTS, and mixed-language
repositories. Core node and relation semantics remain language-independent:
file/class/function nodes with contains, imports, invokes, and inherits edges.
Every source node also records its language and parser diagnostics.

ArkTS support includes `.ets`, `.d.ets`, `.ts`, and `.d.ts`, ArkUI
components, builders, lifecycle methods, Harmony descriptors, relative modules,
and local `file:` package aliases. `.ts`/`.d.ts` use the TypeScript
grammar. `.ets` uses the ArkTS grammar and falls back to TypeScript only for
clean non-ArkUI syntax, so ArkUI structure is not replaced by a misleading
TypeScript tree.

After OpenCode or DevEco Code write/edit/patch operations, the plugin queues an
incremental update. Only changed files are reparsed; relations are relinked from
persisted per-file analysis. Session idle performs a final hash reconciliation for
renames, deletions, or edits that were not reported by a tool hook.

Graph discovery ignores generated dependency/build directories and every file or
directory whose repository-relative path contains a segment beginning with `.`.
The source/config allowlist is applied after this exclusion, so hidden source files
and hidden tool state never enter either full or incremental graph updates.

Manual reconciliation is also available:

```bash
remeloc graph-update --path entry/src/main/ets/pages/Index.ets
remeloc graph-update
```

Generated dependency/build directories such as `node_modules`, `oh_modules`,
`miniprogram_npm`, `.hvigor`, `build`, `intermediates`, and `outputs`
are excluded from graph construction.

## Repository contents

The published repository intentionally contains only runtime/plugin code:

```text
remeloc/          CLI, Memory engine, OpenCode hook, and packaged plugin asset
utils/graph/      language adapters and incremental code graph
utils/retrieval/  graph relation rendering used by runtime retrieval
pyproject.toml    package and command definition
uv.lock           reproducible Python dependency lock
```

No benchmark datasets, test fixtures, generated sessions, evaluation results,
or experiment reports are included in the published tree.

## License

MIT
