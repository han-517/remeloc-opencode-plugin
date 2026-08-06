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
- 只有当前任务执行 `commit_search` 并进一步 `commit_expand` 后，commit 才有资格在 post-run 阶段转换为 memory。
- `session.idle` hook 静默保存对话、tool trace、patch、commit 与 memory build audit，不创建额外对话。
- SQLite WAL + FTS5 存储，支持幂等 post-run 和 evidence usage 状态追踪。

## 环境要求

- Python 3.10+
- Git
- OpenCode 1.18.14 或兼容版本
- 推荐使用 [uv](https://docs.astral.sh/uv/)

## 安装

```bash
git clone git@github.com:han-517/remeloc-opencode-plugin.git
cd remeloc-opencode-plugin
uv tool install .
```

开发模式：

```bash
uv sync --extra dev
uv run remeloc --help
```

## 在项目中初始化

进入需要使用 memory 的 Git 仓库：

```bash
cd /path/to/your/repository
remeloc init
```

交互式 init 可以选择：

1. 构建 repository code graph；
2. 建立 commit candidate index；
3. 选择一个或多个 OpenCode Agent Task 转换为 memory；
4. 导入可获得的 Issue/PR evidence；
5. 安装项目级 `.opencode/plugins/remeloc.ts`。

非交互模式示例：

```bash
remeloc --repo . init \
  --components graph,commit-index,plugin \
  --non-interactive
```

## OpenCode 工具

| 工具 | 行为 |
| --- | --- |
| `remeloc_graph_search` | 搜索代码图谱，并返回节点关联的 Structural Memory |
| `remeloc_memory_search` | 检索 Historical Memory 和 evidence cases |
| `remeloc_commit_search` | 搜索 commit message/path，只记录 retrieved，不生成 memory |
| `remeloc_commit_expand` | 读取选定 commit 的完整 patch，标记为 expanded，转换仍延迟到 post-run |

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
remeloc --repo . graph-search --query ServiceClass
remeloc --repo . memory-search --query "add retry policy"
remeloc --repo . commit-search --query retry --session-id manual-check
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

完整的 PyPA sampleproject 冷启动、M3 改码提交和 silent post-run 结果见 [macOS + OpenCode + MiniMax M3 端到端测试](docs/e2e-sampleproject-macos-minimax-m3.zh-CN.md)。

更详细的边界、schema、Agent Task 分解和 hook 设计见 [中文工程设计](docs/opencode-plugin-design.zh-CN.md)。

## 隐私与数据边界

- 默认不抓取 GitHub 全量 Issues/PR。
- repository memory 保存在目标仓库的 `.remeloc/` 下。
- post-run 日志记录读取了哪些 evidence、生成了哪些 memory，不触发额外模型对话。
- 建议将 `.remeloc/` 视为本地 agent memory 数据，不提交到业务仓库。

## License

MIT
