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

## Install ReMeLoc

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

Run initialization from the Git repository in which the agent will work:

```bash
cd /path/to/repository

# OpenCode (backward-compatible default)
remeloc init --host opencode

# DevEco Code
remeloc init --host deveco

# Install for both hosts
remeloc init --host both
```

Interactive initialization can select:

- code graph construction;
- commit-message/path indexing;
- completed OpenCode or DevEco Code Agent Tasks to convert into Memory;
- available issue/PR exports;
- project-level agent plugin installation.

A reproducible non-interactive DevEco Code setup is:

```bash
remeloc init \
  --host deveco \
  --components graph,commit-index,agent-tasks,plugin \
  --non-interactive
```

To import an already completed DevEco Code task by session ID:

```bash
remeloc init --host deveco --agent-session deveco ses_example
```

`--agent-session` accepts `opencode` or `deveco`; the legacy
`--opencode-session` option remains accepted.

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
.opencode/plugins/remeloc.ts OpenCode project plugin (when selected)
.deveco/plugins/remeloc.ts   DevEco Code project plugin (when selected)
```

These generated host/state directories should remain untracked in the target
repository.

## Use in OpenCode or DevEco Code

Start the selected host in the initialized repository:

```bash
opencode
# or
deveco
```

The plugin exposes the six paper-aligned localization capabilities plus three
lazy commit-history tools:

- `remeloc_classify_task`
- `remeloc_get_experience`
- `remeloc_historical_search`
- `remeloc_graph_symbol_search`
- `remeloc_graph_relation_search`
- `remeloc_graph_node_source`
- `remeloc_commit_search`
- `remeloc_commit_expand`
- `remeloc_commit_confirm`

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
remeloc memory-rebuild --session-file .remeloc/inbox/agent-tasks/<capture>.json
```

`remeloc status` includes the installed package version, memory-pipeline version,
and a build ID computed from the runtime files that affect memory generation.
This makes it possible to prove which installed build produced a post-run log.


## Memory sources and lifecycle

Completed Agent Tasks may contain several subproblems. ReMeLoc decomposes one
selected task into reusable cases, then generates one or more Historical Memory
updates and up to five Structural Memories attached to concrete graph owners.
The conversation and committed patch provide evidence; generic transcript text
is not treated as a separate Memory layer.

The silent post-run hook does not add a chat message. It records what evidence
was read, what candidates were produced, and the resulting audit identifiers in
`.remeloc/logs/post-run/<session-id>/`. A successful task with a commit, no
assistant error, and a non-empty patch passes the default quality gate and is
automatically published as validated Memory. Failed or evidence-free tasks are
skipped. Tasks selected during `init` retain an explicit `user-selected-init`
review record.

The JSON log distinguishes `historical_memory_candidates` from
`historical_memories`: the latter contains only projections that were actually
published and are available to normal retrieval. `structural_memories` contains
the concrete graph-owned records generated by this run. Existing validated
evidence is never downgraded by `memory-rebuild`; only draft/rejected artifacts
for the same session are cleaned before recompilation.

Commit handling stays lazy:

1. `init` stores commit metadata and touched paths only.
2. `remeloc_commit_search` finds candidates relevant to the current task.
3. `remeloc_commit_expand` reads at most one selected patch per session; reading
   does not mark it as used.
4. The agent calls `remeloc_commit_confirm` only when that patch materially
   informed the final solution.
5. A completed, validated post-run may convert only the confirmed commit into
   Memory. The current Agent Task remains a separate evidence case within the
   same Historical/Structural Memory layers.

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

The published repository contains runtime/plugin code and focused regression tests:

```text
remeloc/          CLI, Memory engine, OpenCode hook, and packaged plugin asset
utils/graph/      language adapters and incremental code graph
utils/retrieval/  graph relation rendering used by runtime retrieval
tests/remeloc/    post-run Memory and OpenCode plugin contract regression tests
pyproject.toml    package and command definition
uv.lock           reproducible Python dependency lock
```

No benchmark datasets, test fixtures, generated sessions, evaluation results,
or experiment reports are included in the published tree.

## License

MIT
