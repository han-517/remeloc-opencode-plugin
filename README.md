# ReMeLoc OpenCode Plugin

ReMeLoc is a repository-local Memory and code-localization plugin for
[OpenCode](https://opencode.ai/). It preserves the paper design's two Memory
layers:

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
- OpenCode
- `uv` is recommended for installation

## Install

Install the current GitHub version as a standalone command:

```bash
uv tool install git+https://github.com/han-517/remeloc-opencode-plugin.git
```

Upgrade an existing installation:

```bash
uv tool upgrade remeloc
```

For a local checkout:

```bash
uv tool install .
```

## Initialize a repository

Run initialization from the Git repository in which OpenCode will work:

```bash
cd /path/to/repository
remeloc init
```

Interactive initialization can select:

- code graph construction;
- commit-message/path indexing;
- completed OpenCode Agent Tasks to convert into Memory;
- available issue/PR exports;
- project-level OpenCode plugin installation.

A reproducible non-interactive setup is:

```bash
remeloc init \
  --components graph,commit-index,agent-tasks,plugin \
  --non-interactive
```

To initialize selected exported tasks or issue/PR records explicitly:

```bash
remeloc init \
  --components graph,commit-index,agent-tasks,issue-pr,plugin \
  --agent-task /path/to/completed-task.json \
  --issue-pr-file /path/to/issues-and-prs.jsonl \
  --non-interactive
```

Initialization writes only repository-local state:

```text
.remeloc/                    graph, index, Memory database, and audit logs
.opencode/plugins/remeloc.ts OpenCode project plugin
```

Both directories should remain untracked in the target repository.

## Use in OpenCode

Start OpenCode in the initialized repository:

```bash
opencode
```

The plugin exposes the six paper-aligned localization capabilities plus two
lazy commit-history tools:

- `remeloc_classify_task`
- `remeloc_get_experience`
- `remeloc_historical_search`
- `remeloc_graph_symbol_search`
- `remeloc_graph_relation_search`
- `remeloc_graph_node_source`
- `remeloc_commit_search`
- `remeloc_commit_expand`

The intended retrieval sequence is kept explicit: classify the task, retrieve
Historical Memory before broad source exploration, use source search to find a
concrete candidate, then inspect graph relations before the first edit. Graph
results are repository-relative hints; current source remains authoritative.

Useful command-line diagnostics:

```bash
remeloc status
remeloc graph-symbol-search --query 'Index.build'
remeloc graph-relation-search --symbol 'src/pages/Index.ets:Index.build'
remeloc memory-search --query 'refresh state after import'
```

## Memory sources and lifecycle

Completed Agent Tasks may contain several subproblems. ReMeLoc decomposes one
selected task into reusable cases, then generates one or more Historical Memory
updates and up to five Structural Memories attached to concrete graph owners.
The conversation and committed patch provide evidence; generic transcript text
is not treated as a separate Memory layer.

The silent post-run hook does not add a chat message. It records what evidence
was read, what candidates were produced, and the resulting audit identifiers.
Normal post-run output is a draft candidate. Only externally verified or
explicitly selected initialization evidence is published as validated Memory;
rejected candidates remain unavailable to runtime retrieval.

Commit handling stays lazy:

1. `init` stores commit metadata and touched paths only.
2. `remeloc_commit_search` finds candidates relevant to the current task.
3. `remeloc_commit_expand` reads the selected patch.
4. A completed, validated post-run may convert that evidence into Memory.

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

After OpenCode write/edit/patch operations, the plugin queues an incremental
update. Only changed files are reparsed; relations are relinked from persisted
per-file analysis. Session idle performs a final hash reconciliation for
renames, deletions, or edits that were not reported by a tool hook.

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
