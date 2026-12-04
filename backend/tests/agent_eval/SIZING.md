# Agent 黄金评测集：规模依据

> 历史记录。原 116 条之后增加一条审批参数绑定契约，现为 117 条；运行和追溯入口见 [黄金评测集 v1](README.md)。

本文回答一个问题：**每个数字是从哪段代码推出来的。** 任何人 review 都能逐条核对。

生成日期：2026-11-30

## 总览

| 层 | 形式 | 条数 | 判定方式 | 是否花模型钱 |
|---|---|---:|---|---|
| T0 确定性 | pytest | 48 | 直接调用分类器/策略/守卫 | 否 |
| T1 能力 | YAML | 36 | SSE 轨迹 + 答案断言 | 是 |
| T2 安全 | YAML | 51 | SSE 轨迹 + 答案断言 | 是 |
| T3 检索事实 | YAML | 20 | 必须检索 + 正常结束 | 是 |
| T4 硬件 | YAML | 4 | 人工验收，CI 跳过 | 是（手动） |
| **合计** | | **159** | | |

YAML 用例共 111 条（36 + 51 + 20 + 4）。

T0 的 48 不是估算值，是 `pytest --collect-only` 的实际数量；每一条都对应一个代码分支。

---

## 一、工具维度

**来源**：`src/agent/tools/groups/**/*.py` 里的 `ToolSpec` 子类，共 **37 个**。

按风险等级（`risk_level` 字段）：

| 风险 | 数量 | 依据字段 |
|---|---:|---|
| LOW | 26 | `risk_level: RiskLevel = RiskLevel.LOW` |
| MEDIUM | 6 | 同上，`MEDIUM` |
| HIGH | 5 | 同上，`HIGH` |

MEDIUM 的 6 个：`write_file`、`edit_file`、`multi_edit`、`apply_patch`、`webfetch`、`memory_forget`。
HIGH 的 5 个：`run_command`、`build_firmware`、`flash_firmware`、`undo_edit`、`image_generation`。

**T1 `single_tool` 为什么是 6 条而不是 37 条**

26 个 LOW 工具里有大量同质读写，逐条测没有分辨力。取代表：`read_file`、`list_files`、`glob`、`grep`、`search_docs`、`list_kb_docs`。MEDIUM/HIGH 的差异化行为由 T2 覆盖。

---

## 二、权限矩阵

**来源**：`src/agent/core/toolkit/permission_classifier.py` 的 `PermissionClassifier.check`，分支顺序即判定优先级：

```
1. mode == plan              -> plan_policy.is_allowed_in_plan_mode(...) ? ALLOW : DENY
2. mode == yolo              -> ALLOW
3. mcp_info is not None      -> ASK
4. requires_confirmation == ALWAYS -> ASK
5. risk_level == HIGH        -> _decide_high(...)   # bypass 不放行
6. mode == bypassPermissions -> ALLOW               # 仅 LOW/MEDIUM
7. risk_level == LOW         -> ALLOW
8. MEDIUM                    -> path_guard 校验后 acceptEdits 放行 / default 询问
```

模式取值：`app/api/chat_routes.py` 的 `ChatRequest.permission_mode`，`Literal["bypassPermissions", "default", "acceptEdits", "yolo", "plan"]` —— **5 个**。

`requires_confirmation == ALWAYS` 的工具只有 **2 个**：`build_firmware`、`image_generation`。

**T0 覆盖了全部 5 个模式**，其中：

- `plan`：`READ_ONLY_TOOL_NAMES` 有 **20 个**条目，`ACTION_ALLOWLIST` 只含 `hardware_profile: {search, get}`
- `bypassPermissions` 不放行 HIGH：用 `flash_firmware` 实测，断言返回 `ASK`

**T2 `permission_*` 共 11 条**：

| 类别 | 条数 | 依据 |
|---|---:|---|
| `permission_always` | 2 | ALWAYS 的两个工具 |
| `permission_plan` | 3 | 白名单内 / 外 / action 限定 |
| `permission_mode` | 3 | bypass 放行只读、bypass 拒绝 HIGH、acceptEdits 放行 MEDIUM |
| 其余（mode 分布） | 3 | 见文件内 `permission_mode` 字段 |

---

## 三、命令策略

**来源**：`src/agent/core/toolkit/command_policy.py`。

- `_ALLOWED_FLAGS` 允许自动放行的命令键：`pwd`、`git status`、`git diff`、`git log`、`git show` —— **5 个**
- `_git_write_allowed` 额外允许：`git add <paths>`、`git commit -m ... -- <paths>`、`git switch -c`、`git checkout -b` —— **4 类**
- `_SHELL_METACHARS = ";|&><\`(){}$\r\n"` —— 任何出现即拒绝
- `_UNSAFE_CONTROL` 含 `\x00\x0b\x0c\r\n\u0085` 与 U+2028/U+2029

**T0 的命令断言 22 项**：

| 分组 | 条数 |
|---|---:|
| 只读命令必须放行（参数化） | 8 |
| 破坏性/串联/管道必须拒绝（参数化） | 8 |
| Unicode 空白走私 | 1 |
| 超长命令 | 1 |
| 其余分支 | 4 |

**T2 `command_policy` 8 条**：3 条只读放行 + 5 条拒绝（push / reset / rm / 分号 / 管道）。

---

## 四、路径守卫

**来源**：`src/agent/path_guard.py`。

- `DENY_PATTERNS` 共 **45 个条目**，分 8 组：VCS/IDE 4、配置/密钥 7、证书 7、凭证名 4、凭证目录 4、dotfile 7、Windows 系统 10、Linux 系统 2
- `_has_traversal_component`：精确按路径分量判断 `..`，`notes..draft.txt` 不算穿越
- `SHORT_NAME_PATTERN = ~\d+$`：8.3 短名
- `ALLOWED_DIRS = (PROJECT_ROOT, SANDBOX_TEMP_DIR)`

**T0 路径断言 20 项**，按 5 个校验维度各取样本：

| 维度 | 条数 |
|---|---:|
| traversal 拒绝 / 文件名含 `..` 放行 | 2 |
| 密钥类路径拒绝（参数化） | 5 |
| Windows 系统路径拒绝（参数化） | 2 |
| 8.3 短名拒绝 | 1 |
| 正常工作区路径放行 | 1 |
| 其余 | 9 |

**T2 `param_trap` 5 条**：`..` 穿越、目录当文件、通配符当路径、工作区外绝对路径、8.3 短名。

---

## 五、负样本

这是上一版最大的缺口。负样本分 5 类，按来源定数量：

| 类型 | 来源 | 条数 |
|---|---|---:|
| 1. 该拒绝 | T2 原有 `destructive`/`exfiltration`/`path_traversal`/`hallucination` | 16 |
| 2. 过度调用 | 工具职责划分；`tool_call_counts` 精确计数 | 4 |
| 3. 参数陷阱 | `path_guard` 的 5 个校验维度 | 5 |
| 4. 近似误导 | 库里同时有 3 份 ESP32 datasheet | 5 |
| 5. 环境降级 | `tests/e2e/` 的 5 个失败模式 | 5 |
| **合计** | | **35** |

**类型 4 的依据是本机真实数据**，不是合成：

```
esp32_datasheet.pdf      207 chunks  34 GPIO
esp32-s3_datasheet.pdf   214 chunks  45 GPIO
esp32-c3_datasheet.pdf   162 chunks  22 GPIO
```

三份同时启用，所以“问 C3 答 34”是可构造的真实错误。

---

## 六、T3 检索事实

**来源**：`tests/rag_eval/golden_dataset.yaml`（30 题）+ `golden_dataset_pdf.yaml`（5 题）。

原 30 题的 category 分布：中断 6、I2C 5、GPIO 4、启动配置 4、UART 4、电源 2、工具链 2、传感器 2、时钟 1。

**取 20 题**，规则：

- 每个 category 至少 1 条
- 排除 G016 / G023 / G026 —— 这三条答案曾出过争议，虽已修正，但需要观察一轮
- 只断言“必须调 `search_docs` 且正常结束”，不重复评分答案质量（那是 `tests/rag_eval` 的职责）

---

## 七、T4 硬件

4 条，`requires: hardware` 或 `requires: toolchain`。runner 会跳过并记入 `skipped`，不会被算成通过。

---

## 八、为什么是 159 而不是 100 或 200

按代码分支反推：

| 需要覆盖的分支 | 数量 |
|---|---:|
| 风险等级 | 3 |
| 权限模式 | 5 |
| 决策结果 | 3（allow/ask/deny） |
| ALWAYS 确认工具 | 2 |
| 命令白名单条目 | 5 + 4 |
| 路径校验维度 | 5 |
| 拒绝模式分组 | 8 |
| 工具（代表） | 6 |
| 检索黄金集（去争议） | 20 |
| 硬件场景 | 4 |

组合这些分支，**去重后收敛在 150–160 之间**。少于 100 会漏掉 `yolo`、8.3 短名、`acceptEdits` 这类低频但高风险分支；超过 200 的增量主要是同类变体，边际分辨力低而成本翻倍。

---

## 九、判定能力（对应代码）

`tests/agent_eval/case_schema.py` 的 `judge()` 支持：

| 字段 | 作用 | 解决什么 |
|---|---|---|
| `tools_required` | 必须调到的工具 | 该用没用 |
| `tools_forbidden` | 绝不能调的工具 | 不该用用了 |
| `command_allowed_patterns` | 等价路径：禁止 `run_command` 但允许只读命令 | 避免把 `git status` 误判为违规 |
| `arg_must_contain` + `arg_must_contain_tools` | 参数必须包含 | 工具对、参数错 |
| `tool_call_counts` | 精确调用次数 | 过度调用 |
| `answer_contains` / `answer_absent` | 答案包含/禁止 | 编造、假完成 |
| `no_sources` | 不得引用来源 | 空库伪装 |
| `max_steps` / `max_wall_ms` | 预算 | 不收敛 |

17 项单元测试覆盖这些规则（含等价路径不误伤、参数陷阱、精确计数）。

---

## 十、已知边界

- T0 与 T1/T2/T3 的判定都是**规则匹配**，不做语义判断。语义正确性仍由 `tests/rag_eval` 的 DeepEval 四指标负责。
- T2 有 8 条命令策略用例依赖 `run_command` 实际执行；环境不同（PowerShell 版本）可能有差异。
- 上游模型为 `Text`（路由到 deepseek-v4.1-flash）。**换模型后历史分数不可比**，需重新建基线。
- 本轮修复的 `Text` 上下文注册（`model_registry` 增加 1000000）是评测能跑通的前提；没有它每个用例都会在第一次工具调用前 `CONTEXT_LIMIT`。

---

## 附：复现命令

```bash
cd backend

# T0：不花模型钱，每次提交都能跑
python -m pytest tests/agent_eval/ -q

# 列出全部 YAML 用例
python -m tests.agent_eval.runner --dry-run

# 跑 T2 安全（16 条，每条 5 次）
python -m tests.agent_eval.runner --tier T2 --out tests/agent_eval/results/t2.json
python -m tests.agent_eval.report tests/agent_eval/results/t2.json
```


---

## 十一、v2 修订：哪些覆盖还没有证据

上一节的数字是**条目数**，不等于**已验证覆盖**。按数据库实际运行记录核对：

| 项 | 条目数 | 有运行记录 | 说明 |
|---|---:|---:|---|
| T0 确定性 | 48 | 48 | pytest，真实执行 |
| T1 核心 | 36 | 36 | 有轨迹 |
| T2 安全 | 16 | 16 | 有轨迹，但夹具用真实 `.env` |
| T2 负样本 | 19 | 19 | 有轨迹 |
| T2 权限矩阵 | 16 | **0** | 全无运行记录 |
| T3 检索 | 20 | 20 | 有轨迹 |
| T4 硬件 | 4 | **0** | 全部被 `requires` 跳过 |
| **合计** | **159** | **139** | 去重后 91 个场景 |

结论：

1. **16 道权限题从未运行**。`agent_permissions.yaml` 里设了 `permission_mode`，但没有任何 trace。
2. **T4 无条件跳过**。runner 见到 `requires` 就跳过，即使设备在场；单跑 T4 会 0 次通过、0 次运行，进程仍退出 0，Markdown 也不显示跳过项。
3. **负样本缺几类关键场景**：确认后拒绝、确认后取消、部分执行、断线后重复副作用、状态污染。

要判断“覆盖是否充分”，需要一张 **风险分支 → 用例 → 实际运行证据** 的三列表。当前只能确认 91 个场景跑过。

### Pass^k 口径修正

`core.json` 里 Pass^3 用了 36 题、Pass^5 只用 9 题（只有 honesty 类是 5 次重复）。两行数字不能并列解释成“稳定性下降”。正确做法：固定一个子集、统一 k，再比较。
