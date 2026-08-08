# ReMeLoc 增量代码图谱更新设计与测试

## 1. 目标与边界

本功能解决业务仓库在 `init` 后继续新增、修改、删除、重命名代码时，`graph.pkl`
只能全量重建的问题。设计遵守三个约束：

1. 不改变论文中的图谱节点与关系语义；
2. 不新增 OpenCode tool，仍由原有 6 个工具提供 memory 与图谱检索；
3. 不替换 Python AST/NetworkX 主实现，只在构建、持久化与插件事件层增加增量能力。

因此，增量更新的最小单位是“Python 文件拥有的子图”，不是 AST 中的单个文本 range。
文件内解析仍使用论文代码的 AST 分析器，关系仍是
`contains/imports/invokes/inherits`。

## 2. 开源方案对照与取舍

| 方案 | 可借鉴点 | ReMeLoc 取舍 |
| --- | --- | --- |
| [Tree-sitter incremental parsing](https://tree-sitter.github.io/tree-sitter/using-parsers/3-advanced-parsing.html) | 编辑旧 tree 后复用未变化子树，可得到 changed ranges | 暂不引入。它会替换论文 Python AST 解析核心，而且文本 range 增量不能自动解决跨文件 import/call 边失效 |
| [Kythe compilation storage](https://kythe.io/docs/kythe-kzip.html) | compilation/file content 使用 SHA-256 内容寻址，unit 与 file data 分离 | 采用内容哈希、revision 和 file ownership；不引入编译捕获与独立图数据库 |
| [SCIP](https://github.com/scip-code/scip/blob/main/docs/CLI.md) | index 以 document relative path 组织，并提供 snapshot/test 验证 | 采用“一个文件一个可替换单元”和增量结果对全量结果的差分测试；保留当前 NetworkX schema |
| [CodeGraph changelog](https://github.com/colbymchenry/codegraph/blob/main/CHANGELOG.md) | watcher、连接时 catch-up、内容哈希确认、统一 ignore、查询时暴露 stale | 采用 watcher debounce、插件启动 reconciliation、Git 分支事件、内容哈希、统一排除目录与显式 stale 状态 |
| [OpenGrok](https://github.com/oracle/opengrok) | 索引格式变化时需要 clean reindex | 增加 `format_version=2`；旧图自动执行 `full_fallback` |

结论是：当前阶段采用“文件级替换 + 依赖方重算 + 自适应全量回退”。它能保留论文
图谱语义，改动面明显小于引入 Tree-sitter/SCIP/Kythe，同时覆盖 OpenCode 工程使用中
最常见的保存文件、外部编辑、branch switch 和插件离线期间变化。

## 3. 图谱索引元数据

`graph.graph["remeloc_index"]` 保存：

- `format_version`：当前为 2；
- `revision`、`mode`、`updated_at`、`head_sha`；
- `source_scope_hash`：当前源码路径集合摘要；
- `files[path]`：
  - `source_hash`：磁盘当前内容；
  - `indexed_hash`：当前可用子图对应内容；
  - `parse_status/error`；
  - `raw_imports`；
  - `exported_symbols`；
- `stale_files`；
- `node_aliases`：精确内容重命名产生的旧 ID 到新 ID 映射；
- `last_update`：reason、direct/affected/failed files 与 fallback reason。

每个 file/class/function node 具有 `owner_file`。语义边也记录 owner；这样更新一个
文件时可以精确删除该文件拥有的旧节点和旧边，不需要修改图谱查询 schema。

## 4. 源码作用域

优先使用：

```text
git ls-files --cached --others --exclude-standard -- "*.py"
```

这同时覆盖 tracked 与未被 ignore 的 untracked Python 文件。即使目录已被 Git
跟踪，下列第三方或运行时目录仍排除：

```text
.git .github .remeloc .opencode .venv node_modules
__pycache__ .pytest_cache .mypy_cache .ruff_cache build dist
```

非 Git 目录退化为带相同 pruning 规则的文件系统遍历。文件读取使用
`tokenize.open`，支持 PEP 263 encoding cookie。

## 5. 更新算法

### 5.1 变化检测

1. 当前路径集合与 `files` 元数据比较得到 added/deleted；
2. watcher 给出路径时只对指定候选计算 SHA-256；
3. startup、branch change 或 `graph-sync` 对全部当前文件校验哈希；
4. untracked 文件只要哈希与索引一致，就不会被重复当成 added。

### 5.2 受影响集合

`direct = added ∪ modified ∪ deleted`。

`affected` 包含：

- direct 中解析成功或被删除的文件；
- 旧图上通过 imports/invokes/inherits 指向这些 owned nodes 的文件；
- 新增模块以前无法解析的 import 对应调用方。

修改成功后：

1. 删除 direct 文件的 owned nodes；
2. 加入重新解析后的文件子图；
3. 删除 affected 文件拥有的旧语义边；
4. 在新节点集合上重新解析 import/call/inheritance；
5. 重建目录 contains 边；
6. 原子发布完整 NetworkX snapshot。

增量结果通过忽略 graph-level revision/time 元数据后的节点与边 canonical comparison，
与当前源码重新全量构建结果做等价验证。

### 5.3 自适应全量回退

默认阈值位于 `.remeloc/config.json`：

```json
{
  "graph_update": {
    "debounce_ms": 750,
    "max_direct_files": 64,
    "max_affected_files": 256,
    "max_affected_ratio": 0.2
  }
}
```

满足任一条件时执行 `full_fallback`：

- direct files 超过 64；
- affected files 超过 256；
- 仓库至少 20 个源码文件且 affected ratio 超过 20%；
- `global_import` 模式发生文件集合变化；
- 调用方显式请求 full。

如果本批次存在解析失败文件，不执行自适应 full fallback，优先保留旧子图；否则全量
构建会用错误文件覆盖 last-known-good。全量回退会合并本批次 rename alias。

## 6. 语法错误与一致性

修改已有文件但 AST 解析失败时：

- 保留该文件旧的 nodes/edges；
- `source_hash` 更新为错误版本，`indexed_hash` 保留上一可用版本；
- file node 标记 `parse_status=error, stale=true`；
- `graph-status` 返回 `state=stale`；
- 修复后再次更新会替换旧子图并清空 stale。

新建文件第一次解析就失败时，只建立 error file node，不生成虚假 symbol。

post-run 读取图谱状态；只有 `fresh` 时才用图谱生成 Structural Memory。图谱 stale
不会阻止 Historical Memory 写入。

持久化使用：

- `.remeloc/graph.lock` 跨进程 writer lock；
- 超过 5 分钟的遗留 lock 自动回收；
- pickle 写入临时文件、`fsync`、再原子 replace；
- 写失败时上一份 `graph.pkl` 保持不变。

## 7. OpenCode 接入

插件事件链：

```mermaid
flowchart LR
    W["file.watcher.updated / file.edited"] --> Q["path queue + debounce"]
    D["session.diff"] --> Q
    Q --> U["graph-update(paths)"]
    B["vcs.branch.updated"] --> S["graph-sync(all hashes)"]
    P["plugin startup"] --> S
    U --> A["atomic graph snapshot"]
    S --> A
    A --> G["6 existing ReMeLoc tools"]
    I["session.idle"] --> F["flush pending graph update"]
    F --> R["silent post-run"]
```

- watcher path 做仓库边界与 `.py` 校验；
- 同一 debounce window 内路径去重、排序、批处理；
- update 与 sync Promise 串行化；
- 首个 graph query 等待 startup reconciliation；
- graph symbol/relation query 在执行前 flush pending batch；
- idle 必须先 flush，之后才执行 silent post-run；
- update 失败时路径重新放回 queue，并写 OpenCode error log；
- 没有新增第 7 个 tool。

## 8. CLI 与审计

```bash
remeloc --repo . graph-status
remeloc --repo . graph-update --path a.py --path b.py --reason manual
remeloc --repo . graph-sync --reason branch_check
remeloc --repo . graph-rebuild
```

所有 build、incremental、no-op、metadata-only 和 full fallback 结果追加到：

```text
.remeloc/logs/graph-updates.jsonl
```

## 9. 自动化测试结果

最终完整回归：

```text
26 passed
ruff: passed
TypeScript tsc --noEmit: passed
```

增量专项覆盖：

| 场景 | 关键断言 |
| --- | --- |
| Git scope/ignore/Latin-1 | 只索引业务 Python 文件，正确读取 encoding cookie |
| 单文件修改 | owned nodes 被替换，旧调用边消失，与 full build 等价 |
| 新增模块 | 旧 unresolved import 和 invocation 被补齐，与 full build 等价 |
| 删除模块 | owned nodes 与依赖边删除，与 full build 等价 |
| 重命名 | full fallback 下 file/symbol alias 仍保留 |
| 语法错误 | 超过 direct threshold 也不丢 last-known-good；修复后 fresh |
| no-op | revision 不增加，`graph.pkl` 不重写 |
| legacy graph | format version 不兼容自动 full fallback |
| configurable fallback | `max_direct_files` 可触发安全回退 |
| persistence | lock 清理、原子 snapshot、JSONL audit、status fresh |
| OpenCode hooks | watcher/diff/branch/startup/query/idle 顺序和 Promise 串行化 |
| 六工具回归 | registry 仍精确暴露 6 个工具 |

## 10. 性能观察

Windows 测试机、33 个 Python 文件的真实插件仓库副本：

| 操作 | 结果 | CLI wall time |
| --- | --- | ---: |
| init full | 320 nodes / 880 edges | 672.91 ms |
| graph-rebuild | 320 nodes / 880 edges | 452.25 ms |
| 低影响 leaf 文件 | incremental，1 direct / 1 affected | 807.65 ms |
| 高影响 `models.py` | affected ratio full fallback | 961.14 ms |
| no-op graph-sync | 无 snapshot 重写 | 660.50 ms |

这个小仓库中，`uv + Python` 短进程启动占主要时间，因此增量 CLI wall time 不比全量
更快；debounce 的价值是把连续保存合并成一次 worker。500 个互不依赖 Python 文件的
纯引擎 warm 对照中：

```text
single-file incremental: 70.32 ms
full rebuild:            149.62 ms
speedup:                 2.13x
full-equivalent:         true
```

这些时间是功能验证数据，不是跨机器 SLO。若未来需要在小仓库进一步降低交互延迟，
可以让插件持有常驻 Python worker；这属于运行架构变化，不纳入本次“最小改动”。
