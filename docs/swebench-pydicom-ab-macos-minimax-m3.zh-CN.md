# ReMeLoc × OpenCode × MiniMax M3 真实 Issue A/B 试验

> 历史记录：本报告运行于 2026-08-06 的 legacy 四工具构建；当前版本已恢复为 README 所列六工具。下文保留当时真实调用与结果，不做追溯改写。

> 试验日期：2026-08-06
>
> 正式计分 run：`remeloc-swebench-pilot-20260806-run8`
>
> 结论：baseline 解决 2/3，ReMeLoc 解决 2/3，绝对解决率变化为 **0 个百分点**。

## 结论先行

这次试验验证了 ReMeLoc 的 OpenCode 插件加载、四类检索工具、`session.idle`
静默 post-run、Agent Task 转换以及“被展开的 commit 才生成 memory”的完整链路。
但在这 3 个真实 issue 上，没有观察到解决率提升：双方都解决了 2 个，且三个
case 的双方最终 patch 分别相同或语义相同。

结果不能证明 ReMeLoc 无效，也不能证明它有效。样本只有 3 个、只运行一次、
且 treatment prompt 为了确认工具链生效而明确要求调用四个 ReMeLoc 工具；因此
这是一个带 instrumentation 的工程 pilot，不是具有统计意义的论文复现实验。

## 使用了什么仓库和 issue

仓库为 [`pydicom/pydicom`](https://github.com/pydicom/pydicom)。样本来自
[`SWE-bench/SWE-bench_Lite` 的 `dev` split](https://huggingface.co/datasets/SWE-bench/SWE-bench_Lite)，
选择其中全部 3 个 pydicom instance，便于在同一仓库内顺序积累 memory。

| SWE-bench instance | GitHub issue | 参考 PR | base commit | FAIL_TO_PASS | PASS_TO_PASS |
| --- | --- | --- | --- | ---: | ---: |
| `pydicom__pydicom-1139` | [#1103 Make PersonName3 iterable](https://github.com/pydicom/pydicom/issues/1103) | [#1139](https://github.com/pydicom/pydicom/pull/1139) | `b9fb05c177b6` | 3 | 38 |
| `pydicom__pydicom-1256` | [#1254 BulkDataURI in SQ](https://github.com/pydicom/pydicom/issues/1254) | [#1256](https://github.com/pydicom/pydicom/pull/1256) | `49a3da4a3d9c` | 1 | 22 |
| `pydicom__pydicom-1694` | [#1693 suppress_invalid_tags](https://github.com/pydicom/pydicom/issues/1693) | [#1694](https://github.com/pydicom/pydicom/pull/1694) | `f8cf45b6c121` | 1 | 26 |

## 环境与控制条件

- MacBook Pro `MacBookPro18,3`，Apple M1 Pro，16 GB；macOS 26.5.2。
- OpenCode 1.18.14。
- 模型：`minimax-cn-coding-plan/MiniMax-M3`。
- 每个 checkout 使用 Python 3.10.18、pytest 7.4.4、numpy 1.23.5、
  setuptools 68.2.2。
- 两个 arm 使用同一 issue 正文、同一 base commit、同一模型、同一生产代码修改
  约束和同一可见测试命令；每个 arm 都必须完成 Git commit。
- baseline 不安装 ReMeLoc；treatment 执行 `remeloc init`，安装项目级
  `.opencode/plugins/remeloc.ts`，并明确要求调用 memory、graph、commit search
  和相关 commit expand。这一额外指令是本 pilot 的混杂因素。
- inference 期间禁用网络；gold patch 和 test patch 不进入 prompt。controller
  等 OpenCode session idle 和 post-run 完成后，才应用隐藏 test patch。
- checkout 后删除 branch、tag、remote refs 并清空 reflog，`git for-each-ref`
  必须为 0，避免模型通过 `git log --all` 找到目标未来修复。祖先 commit 仍可检索。
- 计分要求 SWE-bench 的全部 `FAIL_TO_PASS` 与 `PASS_TO_PASS` 同时通过。该 run
  使用原生 macOS evaluator，而不是 SWE-bench 官方 Docker harness。
- treatment memory bank 按 issue 顺序传递；只有隐藏测试通过的 Agent Task 才由
  外部 evaluator 放入下一题的 bank。这是 evaluator 的安全门，不是当前插件自身
  已具备的 CI promotion 机制。

## 逐 issue 结果

| Issue | baseline | ReMeLoc | 观察 |
| --- | --- | --- | --- |
| #1103 | 未解决；F2P 2/3，P2P 38/38 | 未解决；F2P 2/3，P2P 38/38 | 双方都只增加返回字符串 iterator 的 `__iter__`；遗漏 gold 行为中的有状态 `__next__`，因此 `next(PersonName(...))` 的异常类型不符合测试。失败 Agent Task 的 memory 未传给下一题。 |
| #1254 | 解决；F2P 1/1，P2P 22/22 | 解决；F2P 1/1，P2P 22/22 | 双方得到相同 patch：在 SQ 递归反序列化时把 `bulk_data_element_handler` 继续传给 `DataElement.from_json`。 |
| #1693 | 解决；F2P 1/1，P2P 26/26 | 解决；F2P 1/1，P2P 26/26 | 双方得到相同 patch：把 `data_element = self[key]` 移入现有 `try`。ReMeLoc 额外找到并展开了相关祖先 commit `5ab9bb0a06...`，但 baseline 在 issue 已给出修复思路的情况下同样解决。 |

汇总：baseline `2/3 = 66.7%`，ReMeLoc `2/3 = 66.7%`，绝对变化
`0.0%`。在这个 run 中没有解决率提升。

## 构建了哪些 memory

ReMeLoc 仍只有论文中的两类核心 memory。下面的 Agent Task 与 commit 是 evidence
source，不是第三种 memory 类型。

### #1103：失败任务产生的隔离 draft

post-run 从已提交的错误 patch 产生：

- Historical Memory `07060da28ec955589c3be7c5:bug_fix:general`，状态 `draft`；
- Structural Memory `structural:a06ec399dffa5819c9a9`，owner 为
  `pydicom/valuerep.py:PersonName`；
- evidence 为 Agent Task `agent_task:episode:1b27cf065e82d94d91ac`。

定位是正确的，但 patch 没通过隐藏语义测试。当前插件只知道“会话完成、产生 commit
和可见测试执行”，仍给该 evidence `0.95` 质量分；正式 evaluator 通过外部规则没有
把这份数据库复制到下一题。这暴露出工程实现还需要自己的验证与 promotion 生命周期。

### #1254：第一个进入共享 bank 的成功 Agent Task

隐藏测试通过后，bank 中包含：

- Historical case `agent_task:episode:168a4cdad0454129142a`，来源是完整任务对话、
  OpenCode tool trace、提交 `2ac34f41b86...` 及 `pydicom/jsonrep.py` patch；
- Historical Memory `07060da28ec955589c3be7c5:test:general`，状态 `draft`；
- Structural Memory `structural:ba9f85118e0bd610ebfd`，owner 为
  `pydicom/jsonrep.py:JsonDataElementConverter`，并给出四个方法、模块和
  `pydicom/dataelem.py` 作为 `check_nodes`。

Historical Memory 的策略包括从 `pydicom/jsonrep.py` 定位、检查调用方/配置/测试、
核对共享入口和公共 API；但没有提炼出本次最有价值的具体规则——“递归处理 SQ 时
必须继续透传 bulk-data handler”。同时它保留了过长的原始任务和 evaluator 指令，
信噪比偏低。

### #1693：使用已有 Agent Task，并按需把 commit 转成 memory

会话开始前已有上面的 #1254 memory。实际工具轨迹为：

1. `remeloc_memory_search` 用 `taskType=bugfix, subtype=issue` 查询；由于已有
   Historical Memory 被误标为 `test/general`，`historical_memories` 返回空数组，
   但 lexical fallback 返回了 #1254 的原始 Agent Task evidence。
2. `remeloc_graph_search("Dataset.to_json_dict")` 命中
   `pydicom/dataset.py:Dataset.to_json_dict`；深度 3 的结果膨胀到约 565 KB，OpenCode
   截断了输出，说明 graph context budget 仍需收紧。
3. `remeloc_commit_search` 只检索 commit 元数据；模型随后展开祖先 commit
   `5ab9bb0a06fd8a1c7e75fbdda6f6b9093f65b8c6`，主题为
   “Add option to suppress exception and continue serialization (#1332)”。
4. silent post-run 才把该 expanded commit 与本次成功 Agent Task 转成 memory。

最终共享 bank 为 3 个 Historical cases、1 个聚合 Historical Memory、4 个
Structural Memories：

| 类型 | ID / owner | evidence source |
| --- | --- | --- |
| Historical case | `agent_task:episode:168a4cdad0454129142a` | #1254 Agent Task + commit + patch |
| Historical case | `agent_task:episode:fbd4220e7692277f6dda` | #1693 Agent Task + commit + patch |
| Historical case | `commit:5006a6e36e4fafc5dbe2` | expanded commit `5ab9bb0a06...` |
| Historical Memory | `07060da28ec955589c3be7c5:test:general` | 聚合上述 3 个 cases |
| Structural Memory | `pydicom/jsonrep.py:JsonDataElementConverter` | #1254 Agent Task |
| Structural Memory | `pydicom/dataset.py:Dataset` | #1693 Agent Task |
| Structural Memory | `pydicom/dataset.py:Dataset` | expanded commit |
| Structural Memory | `pydicom/tests/test_json.py:TestDataSetToJson` | expanded commit |

这验证了用户提出的两个关键语义：一个 Agent Task 能产生多条 memory；commit message
在 init 时只作为 candidate，只有当前任务真正 `search` 后选择并 `expand` 的 commit
才会在 post-run 进入 Historical/Structural Memory。

## Memory 质量评估

下面是针对本 run 的人工 rubric，不是通用 benchmark 分数。

| 维度 | 分数 | 依据 |
| --- | ---: | --- |
| provenance 可追溯性 | 2/2 | case、session、episode、commit SHA、patch、source、build run 均可追溯。 |
| 任务语义分类 | 0/2 | 两个成功 bug fix 被标成 `test/general`；精确 filter 导致 Historical Memory 没被检索出来，且不同问题被聚合到同一条 memory。 |
| Structural 定位 | 2/2 | 三个生产代码 owner 均落在正确类，expanded commit 还关联到对应测试类。 |
| Historical 可执行性 | 1/2 | 有文件、patch surface 和检查清单，但策略模板化，没有抽取 handler 透传或异常边界这类具体经验，且混入 evaluator prompt。 |
| 验证与生命周期安全 | 0/2 | 失败任务仍生成 `draft` memory 并获得 0.95 evidence quality；插件自身还没有 CI/merge/user-confirmed promotion gate。 |

合计 **5/10（中低）**：存储与 provenance 已经能用，Structural localization 也较准；
当前主要短板是分类、经验提炼、检索 filter 容错和验证安全。因此现阶段适合把 memory
视为可追溯 evidence，不适合默认当作高置信答案。

## 下一步工程优化

1. 在不新增 memory 类型的前提下，为 evidence/memory 增加
   `draft -> quarantined -> verified` 生命周期；只有 CI 通过、合并 commit、用户确认
   或后续回放验证通过，才默认进入检索。失败或未知任务保留日志但降低排序。
2. 统一 taxonomy 与别名，例如 `bugfix`/`bug_fix`；分类同时参考用户意图、diff、
   changed symbols 和验证结果。检索时把 task type/subtype 当加权信号，而不是导致
   全量漏召回的硬过滤条件。
3. Agent Task 预处理时去掉运行器指令和重复 prompt，仅保留 intent、diagnosis、
   constraints、changed symbols、patch、验证结果和失败模式；从 patch 提炼具体
   procedural guidance，再写入对应 Historical/Structural Memory。
4. Structural Memory 对同一 owner 的多来源内容做 provenance-preserving merge；
   `check_nodes` 按调用/被调、同测试覆盖和变更共现排序，而不是只列邻接节点。
5. 对 graph search 设置节点数、边数和字符预算；本次约 565 KB 的单次结果应在插件
   侧摘要，而不是依赖 OpenCode 截断。
6. 下一轮使用至少 30 个跨仓库 case、多个随机种子、相同通用 prompt（不强制工具
   调用）、随机化 arm 顺序，并用官方 Docker harness 复核，才能讨论统计意义上的提升。

## 复现

脚本：[`scripts/eval_swebench_pydicom_macos.py`](../scripts/eval_swebench_pydicom_macos.py)

```bash
uv sync --extra dev
uv run python scripts/eval_swebench_pydicom_macos.py \
  --workspace /private/tmp/remeloc-swebench-pilot-$(date +%Y%m%d-%H%M%S) \
  --plugin-repo "$PWD" \
  --keep-worktrees
```

脚本会先验证 base 确实失败且 gold patch 确实通过，再运行两个 arm；若 oracle 不成立
会 fail fast。计分产物包含 `summary.json`、每个 arm 的 `candidate.patch`、测试日志、
OpenCode `messages.json`、`memory-before.json`、`memory-after.json` 和最终 memory 快照。
本次结果的精简机器可读记录见
[`docs/evaluations/swebench-pydicom-ab-run8-summary.json`](evaluations/swebench-pydicom-ab-run8-summary.json)。

## 局限

- `N=3`，单模型、单次采样，差异没有统计意义。
- 原生 macOS 依赖环境不是 SWE-bench 官方 Docker image；不过每个 case 的 base/gold
  oracle 与精确测试节点都已通过校验。
- treatment 多了强制使用 ReMeLoc 工具的 prompt，可能增加上下文和推理时长。
- #1693 的 issue 正文本身已经明确建议把一行移入 `try`，形成明显 ceiling effect。
- 当前只评价 pass@1 解决率和 memory 内容，没有评价 token、时延和长期跨任务收益。
