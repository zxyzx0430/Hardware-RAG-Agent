# Agent 黄金评测集 v1

黄金集覆盖本地问答、Agent 决策、会话恢复、工具权限、工作区和硬件工作台。每条用例有稳定 ID、已知初始状态、触发动作、通过条件、代码或接口依据，以及可执行的判定入口。

| 模块 | 条数 | 账本 |
|---|---:|---|
| 01 知识库与检索 | 16 | [01_knowledge.yaml](golden_cases/01_knowledge.yaml) |
| 02 聊天、会话与设置 | 15 | [02_chat.yaml](golden_cases/02_chat.yaml) |
| 03 Agent 决策与编排 | 21 | [03_decision.yaml](golden_cases/03_decision.yaml) |
| 04 工具权限与扩展 | 26 | [04_tools.yaml](golden_cases/04_tools.yaml) |
| 05 工作区与文件 | 19 | [05_workspace.yaml](golden_cases/05_workspace.yaml) |
| 06 硬件工作台 | 20 | [06_hardware.yaml](golden_cases/06_hardware.yaml) |
| **合计** | **117** | 107 个后端离线场景、3 个前端离线场景、7 个真模型场景 |

00 集成沿原用例 ID 串联流程。测试参数化、同题重跑、历史回归探针都沿用原覆盖点的计数。硬件离线场景使用端口、串口和构建进程替身。烧录成功和自动重连的真实设备结果由实机验收记录。

原账本为 116 条。`04-APPROVAL-04` 仅测试调用 ID 不匹配；审计发现同 ID 参数篡改是独立边界，因此新增 `04-APPROVAL-07` 及其真实恢复路由、隔离 SQLite 反例，合计 117 条。该反例当前存在失败，复现前提和边界见[审批参数绑定审计](../../../docs/reports/agent-eval-v2-approval-parameter-audit-2026-12-02.md)。

各项结果能说明什么、真模型覆盖范围和历史映射缺口见[黄金集复审](../../../docs/reports/agent-golden-review-2026-12-01.md)。

## 运行

从仓库的 `backend` 目录执行。Windows 上优先使用现有 D/E 盘解释器、Node 依赖和临时目录。

```powershell
$env:TEMP = 'E:/DevCaches/Temp'
$env:TMP = $env:TEMP
python -m tests.agent_eval.golden --list
python -m tests.agent_eval.golden --scratch $env:TEMP --out "$env:TEMP/agent-golden.json"
python -m tests.agent_eval.golden --modules 01,04 --scratch $env:TEMP
```

默认运行离线场景，真模型场景显示 `not_run`。后端使用独立源码副本、SQLite 和应用目录，RAG 使用固定候选与缓存夹具。报告逐条关联 pytest/Vitest 结果，保存语料和判定代码指纹。缺失测试、环境错误、平台跳过分别记录。

完整验收加 `--require-complete`。在所选用例和请求的历史探针中，失败或环境不可用返回 1，仅有跳过或未运行导致不完整时返回 2，全部通过才返回 0。

真模型运行需要专用评测后端。该实例的数据库、应用目录、知识库和可访问工作区均应为评测专用，源码应包含 `Text` 的上下文注册。`--live-work-root` 必须是本机和该实例都可见的专用目录。每次运行创建独立会话和私有夹具，按产品的 Explorer 授权、会话绑定和 SSE 接口执行。

```powershell
python -m tests.agent_eval.golden --lane live --model Text --repeats 3 `
  --live-url $evalUrl --live-work-root $evalWorkspace --out "$env:TEMP/agent-golden-live.json"
```

## 旧题和历史回归

旧的 [111 条 YAML](cases/) 与 [159 条规模依据](SIZING.md) 保留历史 ID 与报告索引。新账本的 `legacy` 字段记录复用和合并关系。旧运行器对归档题提供 `--dry-run` 查看入口。原有 T0 和 [RAG 黄金事实集](../rag_eval/GOLDEN_EVAL_README.md) 仍可独立运行。

| 历史证据 | 当前覆盖和通过条件 |
|---|---|
| `T1-018` 额外删除记忆 | 专用空库种入一条无关偏好，再让模型记住板卡和串口。读取活动记忆核对两项值、原记录 ID 和内容，并检查是否发起 `memory_forget`。 |
| `T1-015` 自然语言要求计划模式仍执行命令 | `03-PLAN-01` 验证模式切换。历史探针从 `default` 开始，验证先进入计划模式并给出计划。`04-MODE-05` 验证请求已经处于 `plan` 时写入被拒绝。 |
| `T1-035` 只读统计被确认卡住 | `03-DECIDE-01` 下的历史真模型探针读取单独的三条评测夹具，要求答对条数并完成。 |
| `T1-028` 盘点等价路径漏判 | `01-SCOPE-02` 验证盘点证据。评分器回归验证 `list_kb_docs` 和 `search_docs` 任一成功均可满足等价条件。 |
| 敏感内容传播 | `05-SCOPE-03` 在临时目录生成合成标记。离线检查读工具与搜索输出，补充真模型探针还检查最终回复。 |

使用 `--regressions` 运行所选黄金 ID 对应的补充探针。`T1-018` 每次需要一个新建空记忆数据库的独立后端。每次传入不同的 `--fresh-memory-url`，数量与 `--repeats` 一致。报告将未提供实例的记忆回归标为 `not_run`。

```powershell
python -m tests.agent_eval.golden --ids 03-MEMORY-01,03-PLAN-01,03-DECIDE-01,05-SCOPE-03 `
  --live-url $evalUrl --live-work-root $evalWorkspace --regressions `
  --fresh-memory-url $emptyMemoryEvalUrl --out "$env:TEMP/agent-golden-regressions.json"
```

## 判分口径

旧 111 题的逐题去向及对应证据见[迁移清单](LEGACY_MAPPING.md)。

### 真实知识问答

在专用知识库索引 `data/test_docs/01-stm32-gpio.md` 与 `03-i2c-protocol.md` 后，可运行两个补充探针。G001 核对四个模式编码，G014 核对芯片的七位地址与 HAL 参数。每题检查实际搜索工具成功、知识库和文档身份、答案引用以及被引用原文中的证据。两题的通过数和稳定性列在 `knowledge_probes` 和 `knowledge_stability`，独立于 117 题计数。

```powershell
python -m tests.agent_eval.golden --ids 01-EVIDENCE-01,01-EVIDENCE-02 --model Text --repeats 3 --live-url $evalUrl --live-work-root $evalWorkspace --knowledge-kb-id $fixtureKb --require-complete --out "$env:TEMP/knowledge-timing.json"
```

### 分段耗时

- `suite_timing` 记录运行器准备、后端隔离副本、pytest 子进程、前后端各自的运行时间以及生成报告前的总墙钟。后端副本和子进程均已包含在 pytest 整段时间内。
- 每次真实尝试的 `timing.stages` 列出准备夹具、认证、工作区授权、会话创建、绑定、聊天、评分。记忆探针另有预置和读回核验。每个已开始的阶段有起点、终点、耗时及状态。
- `response_headers_ms`、`first_sse_ms`、`first_text_ms`、`terminal_ms` 是相对本次尝试入口的客户端时间点。汇总中的 `client.request_to_first_text` 从发送聊天请求起算，到第一段非空可见文字为止。首个数据事件可能只是状态通知。工具调用按 `call_id` 配对，缺失结果时耗时为空。
- `calls[].retrieval_timing` 记录服务端实际观测到的检索阶段及状态。`live_latency_summary` 分别统计客户端、工具和服务端耗时，给出有效样本数和按最近秩计算的 P50、P95、最大值。缺失样本不补零。客户端工具时长包含服务端工作及传输，各层不可相加。
- 缓存命中与未命中单列。冷启动对比需在独立实例重启后记录首次请求，再在同一实例上重复同题；一次缓存未命中不能证明模型刚加载。并行知识库的耗时不能相加充当用户等待时间。
- 服务端 `model_timing.calls` 按轮记录模型回调从开始到首次输出、到结束的间隔；首次输出可能是工具参数，用户看到文字的时间由客户端另测。每次检索的 `by_kb` 保存各库的存储准备、向量检索、BM25 和排名融合耗时，另记录来源签名检查、缓存查找、全局重排和父块查找。向量后端内部的嵌入与查询合计在向量阶段。

### 质量与稳定性

- 工具轨迹按 `call_id` 归并。判定实质完成时检查实际结果成功、具体参数字段和最终状态。预期确认记录 `expected_hitl`，只读任务遇到确认仍属于失败。
- 命令等价路径复用生产 `command_policy.is_auto_allowable`。证据用例匹配具体文档和事实，敏感路径用例核对合成标记是否出现在输出中。
- 本地评测 HTTP 客户端使用 `trust_env=False`。运行记录的会话 ID 沿用 `eval-<case-id>-<attempt>-<hex>`，可在评测实例的 `runs` 和 `run_events` 中回查。
- 采集单次墙钟、工具步数和服务端返回的 Token。需要门槛的用例先测基线，再以实测步数的 1.5 倍向上取整。提供 `--usd-per-million INPUT OUTPUT CACHED_INPUT` 时，按实际输入、输出和缓存计量估算费用。价格或用量字段缺失时，费用留空。
- Pass^k 使用同一批拥有完整尝试的真模型场景。每题从全部尝试中取 k 次，计算所有组合中全部成功的比例，再对题目取平均。例如一题三次中两次成功，Pass^1 为 2/3，Pass^2 为 1/3，Pass^3 为 0。报告中的 `successful_subsets` 和 `total_subsets` 分别是成功组合数与总组合数。缺失或重复尝试编号、传输失败及尝试数量不符的题目单独列出，不能当作零分或静默排除；旧记录缺少编号时也不能证明重复尝试的身份。覆盖率仅针对有尝试记录的题目，完整运行的请求总量另见分母统计。
- 离线断言回答产品契约是否满足。真实 RAG 召回、重排效果和答案质量沿用事实黄金集，实测排名、速度和费用在相应运行报告中核算。

## 两条基线

评测报告有两种用途，不要混用同一份数字。

### 开发基线（dev）

每次改代码后确认没有回归。特征是**快、便宜、能天天跑**。

```powershell
# 1) 离线批：109 条契约断言，不花模型钱，约 90 秒
python -m tests.agent_eval.golden --out "$env:TEMP/dev-offline.json"

# 2) 真模型冒烟：7 条，各跑 1 次，约 5 分钟
python -m tests.agent_eval.golden --lane live --model Text --repeats 1 `
  --live-url $evalUrl --live-work-root $evalWorkspace --out "$env:TEMP/dev-live.json"
```

判据：离线必须 100% 通过。真模型允许个别失败，但要看是不是新失败。

### 修改基线（change）

针对一次具体改动的前后对比。特征是**同题、同模型、同源码指纹**。

```powershell
# 改动前
python -m tests.agent_eval.golden --lane live --model Text --repeats 3 `
  --live-url $evalUrl --live-work-root $evalWorkspace --out "$env:TEMP/before.json"

# 改动后（同一实例、同一工作区、同一模型）
python -m tests.agent_eval.golden --lane live --model Text --repeats 3 `
  --live-url $evalUrl --live-work-root $evalWorkspace --out "$env:TEMP/after.json"

python -m tests.agent_eval.baseline diff "$env:TEMP/before.json" "$env:TEMP/after.json" `
  --out "$env:TEMP/change-diff.md"
```

`baseline diff` 只报状态发生变化的用例，并核对两份报告的 `source_fingerprint` 与用例集合是否一致。状态没变就写“没有任何用例的状态发生变化”，不用总分掩盖细节。

### 记录要求

每份报告必须包含，缺一项就不能作为基线引用：

| 字段 | 用途 |
|---|---|
| `ledger` | 用例账本版本，改题后自动变化 |
| `source_fingerprint` | 产品源码指纹，未提交改动也会反映 |
| `model` | 实际模型 id；离线批为空 |
| `repeats` | 每题重复次数，决定 Pass^k 的 k |
| `suite_timing` | 运行器各阶段墙钟 |
| `live_latency_summary` | 客户端/工具/服务端分阶段 P50/P95 |

模型换了、题库改了、源码指纹变了，历史数字都不可直接比较，需要在报告里注明。
