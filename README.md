# ReMeLoc for OpenCode

ReMeLoc 是一个面向 OpenCode coding agent 的仓库 memory 插件。它在项目初始化时构建代码图谱和历史证据索引，并在后续任务中向 agent 提供结构检索、历史 memory 检索与按需 commit 展开能力。

该工程实现保持论文中的两类核心 memory，不额外引入第三种 memory 类型：

- **Historical Memory**：按任务类型聚合实践策略、定位信号、历史 patch surface、检查清单和失败模式。
- **Structural Memory**：绑定在代码图谱节点上，保存 `summary`、`how_to_extend` 和 `check_nodes`。

Issue/PR、已提交的 Agent Task 和被当前任务实际使用的 commit 都是 evidence source。Agent Task 可拆成多个 `TaskEpisode`，一次任务可以更新多条 Historical Memory 和多个图谱节点上的 Structural Memory。

## 能力

- 在工作仓库内执行交互式 `init`，选择 graph、commit index、Agent Task、Issue/PR 导入和 OpenCode plugin。
- 从 OpenCode 已完成且产生 commit 的历史 session 中选择 Agent Task，并拆成多条经验。
- init 时只索引 commit message、路径和元数据；不会提前把 commit 生成 memory。
- 只有当前任务先通过 `remeloc_evidence_search` 找到 commit，再用 `remeloc_evidence_expand` 展开后，commit 才有资格在 post-run 阶段转换为 memory。
- init 中由用户明确选择的已提交 Agent Task 标记为 `verified`；普通 post-run 先生成 `draft`，默认检索不会使用未确认的 draft。
- `session.idle` hook 静默保存对话、tool trace、patch、commit 与 memory build audit，不创建额外对话。
- SQLite WAL + FTS5 存储，支持幂等 post-run 和 evidence usage 状态追踪。

## 环境要求

- Python 3.10+
- Git
- OpenCode 1.18.14 或兼容版本
- 推荐使用 [uv](https://docs.astral.sh/uv/)

## 在 OpenCode 中安装和使用

### 1. 安装 ReMeLoc CLI

从 GitHub 安装当前版本：

```bash
git clone https://github.com/han-517/remeloc-opencode-plugin.git
cd remeloc-opencode-plugin
uv tool install .
```

私有仓库访问或已配置 GitHub SSH 时，也可以将 clone URL 换成
`git@github.com:han-517/remeloc-opencode-plugin.git`。确认安装成功：

```bash
remeloc --help
```

开发模式：

```bash
uv sync --extra dev
uv run remeloc --help
```

### 2. 在业务仓库中 init

进入需要使用 memory 的 Git 仓库：

```bash
cd /path/to/your/repository
remeloc init
```

`init` 会询问要安装的组件。直接按 Enter 默认选择 `1,2,3,5`；其中第 3
项会列出当前仓库可发现的 OpenCode 历史 session 和本地 capture，只有用户
明确选中的 Agent Task 才会被转换为初始 memory：

1. 构建 repository code graph；
2. 建立 commit candidate index；
3. 选择一个或多个 OpenCode Agent Task 转换为 memory；
4. 导入可获得的 Issue/PR evidence；
5. 安装项目级 `.opencode/plugins/remeloc.ts`。

如果第一次使用时没有可导入的 Agent Task，或希望先完成冷启动，可以使用：

```bash
remeloc --repo . init \
  --components graph,commit-index,plugin \
  --non-interactive
```

需要在自动化中指定已完成且产生 commit 的 OpenCode session 时，可重复传入
`--opencode-session`：

```bash
opencode session list --format json

remeloc --repo . init \
  --components graph,commit-index,agent-tasks,plugin \
  --opencode-session ses_example_1 \
  --opencode-session ses_example_2 \
  --non-interactive
```

初始化后会产生：

| 路径 | 作用 |
| --- | --- |
| `.remeloc/config.json` | 仓库指纹、组件和 Python worker 配置 |
| `.remeloc/graph.pkl` | 当前 checkout 的代码图谱 |
| `.remeloc/memory.sqlite3` | commit candidate index、两类 memory、证据和审计记录 |
| `.opencode/plugins/remeloc.ts` | OpenCode 自动加载的项目级插件 |

### 3. 从业务仓库启动 OpenCode

保持当前目录为刚刚 init 的业务仓库：

```bash
opencode
```

OpenCode 会自动加载 `.opencode/plugins/remeloc.ts`，无需修改 OpenCode 源码或
全局安装 npm 包。可以先让 agent 执行一个只读检查：

```text
调用 remeloc_classify_task 分类当前任务，再调用 remeloc_memory_get；然后用 remeloc_graph_symbol_search 找到一个节点，并用 remeloc_graph_relation_search 展开该节点。不要修改代码。
```

如果四个工具都能返回 JSON，项目级插件已成功加载。也可以在另一个终端检查
ReMeLoc 本地状态：

```bash
remeloc --repo . status
```

### 4. 日常任务与 silent post-run

正常向 OpenCode 描述工程任务即可。agent 可按需使用下述 6 个工具；任务完成并
产生 commit 后，`session.idle` hook 会静默保存 Agent Task、patch、用过的证据和
memory build audit。post-run 不发送新的用户/assistant 消息。普通 post-run 结果先
保持 `draft`；之后在一次 `init` 中明确选择该 Agent Task，可将它提升为默认可用的 verified memory。

更新插件版本后，重新安装 CLI 并只刷新业务仓库中的项目插件：

```bash
cd /path/to/remeloc-opencode-plugin
git pull
uv tool install --force .

cd /path/to/your/repository
remeloc --repo . init --components plugin --non-interactive
```

## OpenCode 工具

| 工具 | 行为 |
| --- | --- |
| `remeloc_classify_task` | 显式返回论文任务 taxonomy 中的 `task_type/subtype` |
| `remeloc_memory_get` | 按分类获取一条编译后的 Historical Memory；默认只返回 verified memory |
| `remeloc_evidence_search` | 统一搜索 Issue/PR、Agent Task 和 commit 的 compact evidence；不返回完整 patch |
| `remeloc_evidence_expand` | 展开一条已选 evidence；commit 只标记为已使用，转换延迟到 post-run |
| `remeloc_graph_symbol_search` | 只查找候选文件/类/函数节点，不展开关系树 |
| `remeloc_graph_relation_search` | 对精确节点做有深度、子节点数和字符预算的关系展开，并返回 Structural Memory |

论文中的源码读取能力由 OpenCode 原生 `Read` 工具承担，不再复制为插件工具。工程版将
历史 evidence 的 compact search 与 patch expansion 分开，因此在仍保持 6 个工具的同时，
避免一次调用混入 Historical Memory、raw patch 和超大图谱关系输出。推荐调用顺序是：

```text
classify_task → memory_get →（需要时）evidence_search → evidence_expand
                              ↘ graph_symbol_search → graph_relation_search → Read
```

## Memory 生命周期

```mermaid
flowchart LR
    I["remeloc init"] --> G["Code graph"]
    I --> C["Commit candidate index"]
    I --> A["Selected Agent Tasks"]
    A --> E["TaskEpisode 1..N"]
    E --> H["Historical Memory"]
    E --> S["Structural Memory"]
    C --> Q["Current task search/expand"]
    Q --> P["Silent post-run"]
    P --> H
    P --> S
```

## 常用诊断

```bash
remeloc --repo . status
remeloc --repo . classify-task --task "add retry policy"
remeloc --repo . memory-get --task-type feature_request --subtype api_parameter
remeloc --repo . evidence-search --query retry --session-id manual-check
remeloc --repo . evidence-expand --evidence-id commit:<sha> --session-id manual-check
remeloc --repo . graph-symbol-search --query ServiceClass
remeloc --repo . graph-relation-search --node-id path/to/service.py:ServiceClass
```

## 验证

```bash
uv sync --extra dev
uv run ruff check remeloc tests/remeloc
uv run pytest -q tests/remeloc

cd opencode-plugin
pnpm install --frozen-lockfile --ignore-scripts
pnpm run typecheck
```

`scripts/test_macos.sh` 会在临时 Git 仓库中执行完整 smoke test，包括 graph、commit lazy conversion invariant、插件安装和 OpenCode tool registry 验证。`scripts/fixtures/minimax_m3/` 提供 deny-by-default 的 MiniMax M3 实测配置。

PyPA sampleproject 的冷启动、M3 改码提交和 silent post-run 功能链路见
[macOS + OpenCode + MiniMax M3 端到端测试](docs/e2e-sampleproject-macos-minimax-m3.zh-CN.md)；
该 smoke test 只证明集成可运行，不评价 issue 解决率提升。

真实 issue 的 paired A/B pilot 使用 SWE-bench Lite 中 3 个 pydicom issue：baseline
与 ReMeLoc 均解决 `2/3`，本次没有观察到解决率提升。逐 issue patch、测试节点、
memory 来源和 `5/10` 质量审计见
[macOS + OpenCode + MiniMax M3 真实 Issue A/B 报告](docs/swebench-pydicom-ab-macos-minimax-m3.zh-CN.md)。

更详细的边界、schema、Agent Task 分解和 hook 设计见 [中文工程设计](docs/opencode-plugin-design.zh-CN.md)。

## 隐私与数据边界

- 默认不抓取 GitHub 全量 Issues/PR。
- repository memory 保存在目标仓库的 `.remeloc/` 下。
- post-run 日志记录读取了哪些 evidence、生成了哪些 memory，不触发额外模型对话。
- 建议将 `.remeloc/` 视为本地 agent memory 数据，不提交到业务仓库。

## License

MIT
