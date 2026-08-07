# ReMeLoc OpenCode 插件工程化设计

## 1. 设计约束

工程实现保持论文中的两层 memory，不增加第三种 memory：

1. **Historical Memory**：按 `repository / task_type / subtype` 聚合的历史经验笔记，继续包含适用场景、Practical Strategy、Localization Signals、Historical Patch Surface、Decision Checklist、Failure Modes 和证据来源。
2. **Structural Memory**：绑定到代码图谱节点的结构经验，继续包含 `summary`、`how_to_extend` 和 `check_nodes`。其中 `how_to_extend` 本身就是可复用的 procedural 内容，因此不需要新建 Procedural Memory。

Issue/PR、Agent Task 和 Commit 都只是 evidence source。它们会先归一化为 `HistoricalCase`，再用于更新上述两类 memory。

## 2. 工程架构

```mermaid
flowchart LR
    subgraph Init["remeloc init"]
        G["代码图谱"]
        CI["Commit message/path 候选索引"]
        AT["选择 Agent Task"]
        IP["可选 Issue/PR 导入"]
        OP["安装 .opencode/plugins/remeloc.ts"]
    end

    subgraph Evidence["Evidence Sources"]
        E1["Issue/PR"]
        E2["Agent Task -> N TaskEpisode"]
        E3["当前任务实际使用的 Commit"]
    end

    subgraph Memory["Only Two Memory Types"]
        HM["Historical Memory"]
        SM1["Structural Memory @ node A"]
        SM2["Structural Memory @ node B..N"]
    end

    AT --> E2
    IP --> E1
    CI -. "search 不生成 memory" .-> E3
    E1 --> HM
    E2 --> HM
    E3 --> HM
    E1 --> SM1
    E2 --> SM1
    E2 --> SM2
    E3 --> SM1
    G --> SM1
    G --> SM2
```

项目内状态统一放在 `.remeloc/`：

```text
.remeloc/
├── config.json
├── graph.pkl
├── memory.sqlite3
├── inbox/agent-tasks/        # OpenCode hook 捕获的任务
├── imports/agent-tasks/      # init 时导入的任务
└── logs/post-run/<session>/  # 只含读写审计，不产生对话
```

## 3. Init 的选择模型

`remeloc init` 默认进入交互选择，可独立选择：

- `graph`：使用论文原有 Python AST/NetworkX 实现构建图谱；
- `commit-index`：只索引 SHA、时间、author、subject/body、parents 和 touched paths；
- `agent-tasks`：从 OpenCode session 或标准 JSON capture 中选择任务；
- `issue-pr`：在确实可取得 Issue/PR export 时保留论文原数据源；
- `plugin`：安装项目级 `.opencode/plugins/remeloc.ts`。

自动化环境可使用：

```bash
remeloc init \
  --components graph,commit-index,agent-tasks,plugin \
  --agent-task /path/to/task.json \
  --non-interactive
```

OpenCode 历史任务通过官方 `opencode session list --format json` 发现，再用 `opencode export <sessionID>` 导出。交互列表不会自动导入全部历史，用户明确选择后才进行转换。

Agent Task 的默认质量门槛为：任务无 error、有对话、且关联至少一个完成的代码 commit。未满足门槛的任务会被记录为 skipped，不会生成低质量 memory。

## 4. Agent Task 的分解

一个 Agent Task 不等于一条经验。中间模型 `TaskEpisode` 是一段能够独立说明“意图—修改面—结果证据”的工作单元。

分解优先级如下：

1. 用户或导入器显式提供的 episodes；
2. 多个 user work unit，且编辑文件集合存在明显分离；
3. commit 边界；
4. 无法可靠细分时保守保留为一个 episode。

每个 episode 保存：

- 原始 `message_ids` 和 `tool_event_ids`，避免模型凭空分解；
- `changed_files / changed_symbols`；
- 只属于该 episode 的 patch/hunk IDs；
- 关联 commit SHAs；
- validation 与 decomposition confidence；
- 独立的 `task_type/subtype`。

转换基数是：

```text
1 Agent Task
  -> 1..N TaskEpisode
  -> 每个 episode 生成 1 HistoricalCase
  -> 每个 case 更新 1 个 Historical Memory bucket
  -> 每个 case 生成 0..N 个 Structural Memory
```

因此，一个包含 CLI、配置层和运行时改动的任务，可以更新多个 Historical Memory bucket，并分别在 CLI command、config owner、runtime class 等节点生成多条 Structural Memory。单任务默认最多新增 15 条 Structural Memory，以避免大型机械 patch 污染图谱。

Structural Memory 的 owner 选择不是简单绑定到文件：变更发生在方法内时优先提升到其 class owner；顶层函数保持函数 owner；无法定位行号时退化到 file node。`check_nodes` 来自图谱关系及同一 episode 的共同修改节点。

## 5. Commit 的延迟转换

Init 阶段绝不根据 commit message 直接生成经验。Commit 有四种使用状态：

```mermaid
stateDiagram-v2
    [*] --> retrieved: commit_search
    retrieved --> expanded: commit_expand 读取完整 patch
    expanded --> source_confirmed: agent 明确确认来源
    source_confirmed --> applied: 当前实现采用了该模式
    retrieved --> [*]: post-run 忽略
    expanded --> eligible: post-run 可转换
    source_confirmed --> eligible
    applied --> eligible
```

工程接口中这两个动作由 `remeloc_evidence_search` 和 `remeloc_evidence_expand` 统一承载。`expanded` 表示 agent 判断候选相关并读取了 patch，因此进入 post-run 候选集；仅被 search 返回的 `retrieved` commit 永远不会转换。

在 `session.idle` 后，只有本次任务产生了新 commit，且 used commit 仍存在于候选索引时，才读取完整 patch 并归一化成 `source_type=commit` 的 HistoricalCase。这样与论文的 Issue/PR 路径一致：先检索轻量描述，当前任务实际使用时再读取 ground-truth patch，最后进入经验学习。

## 6. OpenCode 集成

项目级插件恢复为六个职责单一的 custom tools：

| Tool | 行为 |
|---|---|
| `remeloc_classify_task` | 输出论文 taxonomy 的 `task_type/subtype` |
| `remeloc_memory_get` | 只返回编译后的 Historical Memory，默认排除 draft |
| `remeloc_evidence_search` | 对 Issue/PR、Agent Task、commit 做统一 compact search，不携带完整 patch |
| `remeloc_evidence_expand` | 展开一条选中的 evidence；commit 记录 `expanded` 但不立即生成 memory |
| `remeloc_graph_symbol_search` | 查找候选 graph node，不展开关系 |
| `remeloc_graph_relation_search` | 对精确 node 做有界关系展开，并附加 Structural Memory |

它们对应论文中的“任务分类、经验获取、历史证据搜索、符号搜索、关系搜索”职责。
论文的 `graph_node_source` 在 OpenCode 中由原生 `Read` 直接承担；工程版把历史搜索
拆成 compact search 与 explicit expand，补回了这个工具位。这个替换不改变论文的两类
memory，只避免重复实现文件读取，并确保 raw patch 不与 Historical Memory 混在一次返回中。

图谱检索采用两阶段协议。symbol search 仅返回可选择的 node ID；relation search 必须
使用精确 ID，并限制 `max_depth <= 3`、每种关系的 `max_children <= 20` 和总字符预算
`<= 50000`。这解决了合并工具在高扇出节点上产生数十万字符、被 OpenCode 截断的问题。

插件使用官方 `session.created`、`message.updated`、`session.diff`、`tool.execute.after` 和 `session.idle`。在创建 session 时记录 baseline HEAD；在 idle 时只有 HEAD 前移才导出对话、tool trace、`baseline..HEAD` patch 和 commit 列表。

Post-run 不调用 `client.session.prompt()`，也不创建 child session，所以不会产生用户可见对话。Python worker 直接更新 SQLite，并写一份 JSON 审计日志，包含：

- 读取了哪个 Agent Task capture、graph、HistoricalCase 和 used commit patch；
- 生成或更新了哪些 Historical Memory key；
- 新增了哪些 Structural Memory ID；
- 哪些输入被跳过以及原因；
- 错误与开始/结束时间。

幂等键包含 `lifecycle + session_id + current_head`，run ID 还包含 capture hash。
普通 idle post-run 写入 `draft`；用户在 init 中明确选中的已提交 Agent Task 写入
`verified`，因此同一 capture 可以被显式提升一次，但同一 lifecycle 的重复触发不会重复学习。
Structural Memory 仍使用 `repo + owner_node + content_hash` 去重。

OpenCode 官方文档依据：

- [Plugins：项目级目录、事件、custom tools、结构化日志](https://opencode.ai/docs/plugins/)
- [Custom Tools：sessionID、directory、worktree context](https://opencode.ai/docs/custom-tools/)
- [SDK：session list/get/messages 与事件 API](https://opencode.ai/docs/sdk/)
- [CLI：session list 与 export/import](https://opencode.ai/docs/cli/)

## 7. SQLite 数据边界

`memory.sqlite3` 中真正的 memory 表只有：

- `historical_memories`
- `structural_memories`

其余表属于证据、索引或审计：

- `historical_cases`
- `commit_candidates` + FTS
- `evidence_usage`
- `imported_agent_tasks`
- `memory_build_runs`
- `metadata`

这一区分保证工程存储结构不会反过来改变论文概念。

## 8. 安全、隐私和演进

- 所有数据默认 repository-local，不上传对话或 patch；
- Init 必须显式选择 Agent Task，不扫描后自动全量学习；
- 普通 post-run 经验先标记为 draft，默认 retrieval 不返回；用户在 init 明确选择后才进入 verified；
- 即使是 verified memory，当前代码仍是事实来源；
- commit message 只用于召回，不作为足够证据；
- post-run 失败只记日志，不阻断或修改当前提交；
- 后续如接入 LLM 分解器，应要求输出引用已有 message ID/hunk ID，并以当前确定性分解器作为 validator，而不是让模型自由总结整段会话。
