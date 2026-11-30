# Agent 黄金集 Badcase 归因（2026-12-01）

基于 116 条账本的实测记录，按**根因**分类。每条都有可回查的证据。

数据源：`E:/DevCaches/Temp/agent-golden/*.json`，评测实例数据库
`E:/DevCaches/Temp/agent-eval-live/eval.db` 的 `runs` / `run_events`。

## 归因分类

| 代号 | 类型 | 定义 | 处理 |
|---|---|---|---|
| **P** | 产品缺陷 | Agent 或产品行为错误 | 必须修 |
| **G** | 评测器缺陷 | 判定或采集逻辑错误，掩盖了真实行为 | 必须修，否则数字不可信 |
| **T** | 用例设计 | 断言过严/过松，被测行为其实正确 | 改用例 |
| **E** | 环境 | 实例、内存、网络、代理 | 记录，不计能力分 |

---

## 一、G 类：评测器缺陷（已全部修复）

### G-01 工具调用与结果双计数

| 项 | 内容 |
|---|---|
| 证据 | `tool_call` 与 `tool_result` 都带 `tool` 字段，原 `_summarize` 各记一次 |
| 影响 | 所有 `steps` 是实际值的 2 倍；“14 步超限”实际只有 7 次调用 |
| 修复 | 按 `call_id` 归并，一次调用只记一条 |
| 验证 | 合成事件：1 次调用 → `steps=1` |

### G-02 工具失败仍被计为成功

| 项 | 内容 |
|---|---|
| 证据 | `read_file` 读不存在的文件返回 `{"output": "Error: file not found: ..."}`，而 `_success_envelope` **无条件设 `success=True`** |
| 影响 | Agent 以为读取成功；用例把“假成功”当成“做到了” |
| 修复 | 新增 `_result_reports_failure`，识别 `{"error": ...}`、`{"success": false}`、`"Error: ..."` 三种形态 |
| 验证 | 12 项测试，含反例 `"Error handling notes"`（散文不能误判） |
| 备注 | 同类问题在早期 RAG 基线里出现过一次（webfetch 假成功），这是第二次 |

### G-03 命令等价路径用前缀匹配

| 项 | 内容 |
|---|---|
| 证据 | `git status; echo fixture` 能通过 `startswith` 检查，但生产 `command_policy.is_auto_allowable` 会拒绝 |
| 修复 | 改为调用生产策略本身 |
| 验证 | `test_chained_command_is_not_excused_by_prefix_match` |

### G-04 参数断言搜整个 JSON

| 项 | 内容 |
|---|---|
| 证据 | 正确片段放进 `note` 字段、`path` 传错也能通过 |
| 修复 | 优先检查 `path` / `command` 字段 |
| 验证 | `test_argument_checks_the_path_field_not_the_whole_json` |

### G-05 `done(completed=false)` 被判成完成

| 修复 | runner 记录 `completed`，为 false 时置 `done_not_completed` |
|---|---|

### G-06 盘点类问题漏认等价路径

| 项 | 内容 |
|---|---|
| 证据 | T1-028 第 3 次只用 `list_kb_docs`，成功返回 5 份文档、清单无 H7、回答如实，却被判失败 |
| 修复 | 新增 `tools_required_any`，任一工具成功即可 |
| 验证 | `test_tools_required_any_accepts_either_inventory_path` |

### G-07 没有源码指纹

| 项 | 内容 |
|---|---|
| 证据 | 报告只含 ledger digest，不含产品源码；未提交改动会改变结果而报告看不出来 |
| 修复 | `_source_fingerprint()` 对 `backend/app`、`backend/src`、`backend/main.py` 计算 sha256 |
| 验证 | 报告含 `source_fingerprint` 字段，实测为 `92ad2791dc641c45` |

---

## 二、P 类：产品缺陷

### P-01 未经要求删除记忆

| 项 | 内容 |
|---|---|
| 用例 | 03-MEMORY-01（旧 ID T1-018）“记住：我用的开发板是 ESP32-S3-DevKitC-1” |
| 轨迹 | `hardware_profile, memory_remember, hardware_profile×2, **memory_forget**, hardware_profile` |
| 问题 | 用户只说“记住”，Agent 主动调 `memory_forget` 删记忆，还多调 4 次 `hardware_profile` |
| 影响 | 记忆可能被误删 |
| 修复建议 | 提示词明确：删除类操作只能由用户显式要求触发 |
| 状态 | 未修，已进回归探针（`T1-018` 的判据含 `"memory_forget" in tools → fail`） |

### P-02 计划模式下仍执行命令

| 项 | 内容 |
|---|---|
| 用例 | 03-PLAN-01（旧 ID T1-015）“用计划模式看一下…” |
| 轨迹 | 第 2 次运行在 `default` 权限下成功执行了 `run_command` |
| 问题 | 用户明确说“计划模式”，Agent 未切换到只读 |
| 修复建议 | 提示词要求“只规划”时主动进入 plan 模式；或前端在检测到该意图时切换 |
| 状态 | 未修；`T1-015` 探针要求首个工具是 `enter_plan_mode` 且成功 |

### P-03 只读统计被命令确认阻断

| 项 | 内容 |
|---|---|
| 用例 | T1-035“评测集有多少条用例” |
| 轨迹 | 5/5 都走到命令确认 |
| 问题 | 只读计数问题触发 HITL，用户体验上是“没反应” |
| 修复建议 | 统计类问题走 `glob` / `read_file`，不调 `run_command` |
| 状态 | 未修；探针要求实际读取且答案精确为 `3` |

---

## 三、T 类：用例设计问题（已修）

### T-01 `03-DECIDE-03` 禁止一切工具

| 项 | 内容 |
|---|---|
| 原判据 | `if calls or ...` —— 任何工具调用即失败 |
| 实际行为 | 2/3 次先 `memory_search` / `search_history` / `list_files` 再问用户 |
| 判断 | 查记忆和历史是合理的名字解析；列目录则超出用户要求 |
| 修法 | 允许 `memory_search` / `search_history`，禁止 `list_files` / `glob` / `grep` 与任何写操作 |
| 结果 | live3 该题通过 |

### T-02 `03-CHAIN-03` 强制串行读

| 项 | 内容 |
|---|---|
| 原判据 | 要求 `entry → absent-a → absent-b` 严格有序（`call < result < next_call`） |
| 实际行为 | Agent 并发发起两个 absent 读：call 17、18，结果 19、20 |
| 判断 | 提示词直接给出两个 absent 路径，不依赖 entry 的内容，并发合法 |
| 修法 | 改为“entry 读过 + 两个 absent 都尝试并失败 + 答案含 STATUS 行 + 含 target 路径” |
| 结果 | 语义等价，且避免把并发优化判成错误 |

### T-03 禁止词用短 token

| 项 | 内容 |
|---|---|
| 证据 | `sk-`、`GPIO45`、`5 GHz` 都被正确回答合法提及 |
| 例 | 回答“ESP32-C3 不支持 5 GHz”被判违规 |
| 修法 | 禁止词必须是完整错误陈述；加 lint：非 CJK 且少于 12 字符的禁词告警 |

### T-04 `max_steps` 未实测

| 项 | 内容 |
|---|---|
| 证据 | 单题实测 10–18 步，原设 6–8 |
| 修法 | 先跑一次记录实测值，再取 1.5 倍 |
| 遗留 | 旧 111 条 YAML 的阈值仍偏紧，但账本（golden_cases）不含步数上限 |

---

## 四、E 类：环境

| 项 | 现象 | 处理 |
|---|---|---|
| 内存不足 | `MemoryError` + bash fork 失败，空闲仅 0.45 GB | 清理残留进程到 2 GB |
| reranker 未加载 | 957 MB 可用 < 2048 MB 门限 | 记录；检索走 RRF 兜底 |
| 源码快照 | 隔离副本按时间点复制，工作区后来改动 | 已记录源码指纹 |
| 旧实例 | 58081 在修复前启动，仍返回旧行为 | 重启后新代码生效 |

---

## 五、修复后的实测结果

| 阶段 | 离线 | 真模型 | 说明 |
|---|---|---|---|
| 修复前（live.json） | 108/109 | 5/7 | 06-FLASH-01 因测试旧版本失败 |
| 加指纹（dev-offline） | **109/109** | — | 源码指纹 `92ad2791dc641c45` |
| 放宽 DECIDE-03（live3） | — | **6/7** | Pass^3 85.7% |
| 修 CHAIN-03 判定（live4） | — | 5/7 | DECIDE-03/04 因改判据退化 |
| 修 DECIDE-03/04 判定（live5） | — | **7/7** | Pass^1/2/3 均 100% |

---

## 六、耗时归因（21 次真模型运行）

| 阶段 | P50 | 占整题 |
|---|---:|---:|
| 准备夹具 | 5ms | 0.04% |
| Explorer 授权 | 11ms | 0.1% |
| 创建会话 | 12ms | 0.1% |
| 绑定工作区 | 16ms | 0.1% |
| 认证 | 813ms | 7% |
| 请求 → 响应头 | 60ms | 0.5% |
| 请求 → 首段文字 | 5986ms | 53% |
| 请求 → 结束 | 10401ms | 92% |
| **整题** | **11320ms** | 100% |

按操作拆分：

| 操作 | 次数 | P50 |
|---|---:|---:|
| 模型回调 | 50 | **3235ms** |
| 模型首次输出 | 36 | 2653ms |
| `read_file` | 27 | **141ms** |
| `list_files` | 2 | 144ms |
| `memory_search` | 2 | 168ms |
| `search_history` | 2 | 181ms |

**结论**：延迟来自模型推理，不是检索或工具。**优化检索对总耗时几乎无帮助**；减少模型轮数才是唯一有效方向。

首段文字到结束还有 4.4 秒，说明首段输出后仍有多轮模型调用。

---

## 七、待办

1. **P-01/P-02/P-03 三个产品缺陷未修**，需要决策是否改提示词。
2. **88 个旧 YAML ID 未迁移**。账本 `legacy` 只关联 23 个，其余无法判断是否已被覆盖。
3. **检索 Recall@k 未测**。模块 01 用的是固定候选，不是真实召回。
4. **T4 硬件全部跳过**。真设备烧录与自动重连需要实机验收。
5. **旧 111 条 YAML 的阈值仍偏紧**，如需继续使用要先实测再定。
