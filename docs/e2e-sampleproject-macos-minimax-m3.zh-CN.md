# macOS + OpenCode + MiniMax M3 端到端测试

> 历史记录：本报告运行于 2026-08-06 的 legacy 四工具构建；当前版本已恢复为 README 所列六工具。下文保留当时真实工具名与结果，不做追溯改写。

测试日期：2026-08-06

## 测试目标

这次测试不复用仓库内的 greeting smoke fixture，而是从 GitHub 全新克隆：

- ReMeLoc 插件：`han-517/remeloc-opencode-plugin`
- 业务仓库：[PyPA sampleproject](https://github.com/pypa/sampleproject)

验证完整链路：GitHub clone、插件安装、仓库 init、代码图谱、commit metadata 索引、OpenCode 工具调用、MiniMax M3 修改/测试/提交、`session.idle` 静默 post-run、Historical/Structural Memory、审计日志和幂等重放。

## 环境

| 项目 | 版本 |
| --- | --- |
| macOS | 26.5.2 arm64 |
| OpenCode | 1.18.14 |
| 模型 | `minimax-cn-coding-plan/MiniMax-M3` |
| uv | 0.12.1 |
| pnpm | 11.20.0 |
| ReMeLoc 最终验证提交 | `1649a6bbc76a8b20130567d5a92973f2bf973883` |
| sampleproject 基线 | `621e4974ca25ce531773def586ba3ed8e736b3fc` |

## 任务

M3 被要求在 `src/sample/simple.py` 新增接受任意 iterable 的 `add_many(numbers)`，为 empty、tuple、generator 添加单测，在 README 添加用法，并提交 `Add add_many helper`。开始编辑前必须依次使用：

1. `remeloc_memory_search`
2. `remeloc_graph_search(add_one)`
3. `remeloc_commit_search(test simple)`
4. 对选中的历史 commit 执行 `remeloc_commit_expand`

测试配置为 deny-by-default，只允许仓库内读取/编辑、4 个 ReMeLoc 工具、指定 unittest 命令，以及明确的 Git diff/status/add/commit 命令。

## 结果

### 冷启动与 init

- 插件 Python 测试：10/10 通过。
- TypeScript `tsc --noEmit`：通过。
- 图谱：52 个节点、68 条边。
- commit candidates：197 条。
- init 后 Historical Memory、Structural Memory 均为 0，证明 commit 没有被提前转换为 memory。
- OpenCode 成功加载 4 个插件工具。

### M3 工程任务

- 4 个 ReMeLoc 工具均实际调用并完成。
- M3 选择并展开历史 commit `c7a4cfb287b680e3b63977fd6ed9d461a100d0f6`。
- unittest：4/4 通过。
- M3 提交：`48d273bce376f271122bdc147cae89cc496f0015`。
- 仅提交 `README.md`、`src/sample/simple.py`、`tests/test_simple.py`，共 32 行新增、2 行删除。
- `.remeloc/` 与 `.opencode/` 未进入业务提交。
- M3 额外尝试的 `uv run --with nox nox -s lint` 被权限规则拒绝；允许的主流程继续完成，验证 deny-by-default 边界生效。

### silent post-run

最终版本使用同一真实 Agent Task capture，在全新 store 中重放本次任务实际展开的 commit 后，得到：

| 对象 | 数量 |
| --- | ---: |
| Historical evidence cases | 2 |
| Historical Memory | 1 |
| Structural Memory | 11 |
| Imported Agent Task | 1 |
| Memory build run | 1 |

Historical Memory key 为 `feature_request/api_new`，证据由两部分组成：

- 当前已提交的 Agent Task episode；
- 当前任务实际 `commit_expand` 的历史 commit。

post-run 日志状态为 `completed`，并明确记录了以下读取：Agent Task capture、52/68 的 repository graph、Agent Task historical case、expanded commit patch、commit historical case；同时记录生成的 case、Historical Memory key 和 11 个 Structural Memory ID。整个阶段没有创建额外对话。

对同一 `session_id + HEAD` 再次执行 post-run 返回：

```json
{
  "ok": true,
  "skipped": true,
  "reason": "already processed this session/head"
}
```

所有计数保持不变，幂等性通过。

## 测试发现并修复的问题

1. 首次 CI 中 `pnpm/action-setup` 在仓库根目录找不到子项目的 `packageManager`。workflow 已显式固定 pnpm 11.20.0，后续 Actions 全部成功。
2. 功能任务同时要求更新 README 时，旧关键词优先级会误判成 `documentation/general`。现已让明确的实现动作优先保留 `feature_request`。
3. ReMeLoc 工具说明中的 `memory` 一词会干扰 subtype。现已让明确的新增函数签名优先归类为 `api_new`。

以上两个分类问题均添加回归测试；最终 Python 测试为 10/10。

## 结论

测试验证了论文核心语义未被改变：系统仍只有 Historical Memory 与 Structural Memory；Agent Task 和实际使用的 commit 只是历史证据来源。commit 在 init/search 阶段不会生成 memory，只有被当前任务展开使用，并在成功提交后的 silent post-run 中才会参与 memory 构建。
