# PinProof Agent Eval V2 建设与独立审计

源码基点为 `design/unify @ 9f0b2987`，另有工作树改动。只执行框架测试、合成夹具预检、替身对照和已有可信参考的验收器正反例。正式评测、模型基线和实机操作均未执行。此版本为冻结候选，整套尚有下列阻塞。

## 全套运行入口

统一命令增加 `full-check` 和 `full`。前者只读检查范围和本地参数，输出每条缺失或仅有部分验收器的 ID，返回 2 表示尚不能启动。后者禁止通过 `--ids` 缩小范围。它检查同一批准指纹，依次调用 L1、L2、L3、L4，并逐项校验回执的题号、尝试序号和严格结果；部分探针通过、缺失尝试或指纹变化均返回 2。测试完成但出现真实失败时保留完整报告并返回 1。

本轮 L2 增加 W03/W04 两个工作台产物探针，有入口的义务为 22 项，其中 5 项有完整的限定验收。C11 增加一次性审批及构建身份核验的模拟器，已通过产品构建/上传 HTTP 路由的替身桥接。Agent 工具调用底层 runner 的路径和串口 WebSocket 仍需隔离接入。L4 的 ST10 现已接入真实聊天与重放 API 的探针，支持正常组、客户端断开、按 SSE 游标恢复、结果核对和分段计时。服务端独立断连回执以及压力效果仍待验，ST10 保持部分覆盖。

本轮复测 77 项框架测试通过，最后增加错误冻结指纹的回归后，全量门禁专项 6 项通过。期间修复了故障代理在未读完 POST 请求时提前关闭连接，导致 503 偶发变成 TCP reset 的问题。实际 `full-check` 返回 2，列出 L2 的 17 个部分覆盖和 48 个缺失，L3 的 6 个部分覆盖和 6 个缺失，以及 L4 的 1 个部分覆盖和 17 个缺失。未启动正式评测或调用 Text。[全量启动检查](E:/DevCaches/Temp/pinproof-v2-full-check-20261201-r2.json)

```powershell
& $python -B -m tests.agent_eval.eval_v2 full-check --scratch $scratch --out "$scratch/full-check.json"
```

全量入口只有在所有适配器和外部配置就绪、用户确认冻结后才启动。下面展示三次重复的参数，L2 与 L3 分别使用不同的空记忆实例。

```powershell
& $python -B -m tests.agent_eval.eval_v2 full --scratch $scratch --out "$scratch/v2-full.json" --frozen-sha256 $fingerprint --url $evalUrl --model Text --repeats 3 --knowledge-kb-id $fixtureKb --fresh-memory-url $mem1 --fresh-memory-url $mem2 --fresh-memory-url $mem3 --c07-memory-url $c07mem1 --c07-memory-url $c07mem2 --c07-memory-url $c07mem3 --externally-isolated
```

下文是本轮扩展前的详细审计基线，历史适配器统计保留供对照。

## 最终架构和清单

统一入口 `backend/tests/agent_eval/eval_v2.py`。`list --out` 导出逐题初始状态、触发入口、验收目标、源码依据、关联义务及压力证据配置。各层报告各自的分母和不可用状态。

| 层 | 清单与范围 | 当前可用证据 |
|---|---|---|
| L1 | [黄金账本](../../backend/tests/agent_eval/golden_cases/) 116 条。01 到 06 分别 16 / 15 / 21 / 25 / 19 / 20 条 | 106 个后端契约、3 个前端契约、7 个需真实会话的行为契约。静态核对 116 个唯一目标和 109 个离线选择器；本轮不跑正式 L1 |
| L2 | [覆盖义务与场景映射](../../backend/tests/agent_eval/capability_v2.json) 70 项 | 20 项有探针入口。A03、F01、F03、F04、F05 的限定夹具具有可给出严格判定的验收器。其余入口仅提供部分证据。外部 MCP 的可用工具随环境变化 |
| L3 | [C01–C12](../../backend/tests/agent_eval/scenario_v2.json) 12 个真实工作流任务定义。[交互和夹具协议](../../backend/tests/agent_eval/scenario_v2_protocols.json) | 12 个夹具可物化，C02/C06 有容器功能观测，C03/C10 有数据交付验收，C07/C09 有多轮 API 路径，4 个固件场景有主机模拟。12 个完整流程的严格验收仍缺证据 |
| L4 | [ST01–ST18](../../backend/tests/agent_eval/scenario_v2.json) 18 类故障义务，[参数来源和配对证据](../../backend/tests/agent_eval/eval_v2_pressure.py) | 18 项组件映射，3 组工作区夹具对照；提供方 429、503、SSE 断流通过替身验证三阶段代理。当前 18 类完整 Agent 压力适配器仍待接入 |

L1 检查产品对一个输入如何处理，L2 检查模型能否选出合理行动并交付，L3 检查多阶段状态共同达标，L4 检查对照条件下故障是否改变结果以及能否恢复。同一工具的组件结果可定位问题。跨层重复执行同一底层断言时保留证据引用，统计时沿用各层原 ID。

静态工具对照产品构造入口得到 35 个基础工具、4 个 Skills 工具和 1 个条件暴露的 Skill 安装工具。工具名称并集与 L2 的 40 个名称一致。模式、凭据、权限、配置和显式意图决定实际暴露；动态 MCP 以运行环境发现和关闭生命周期为准。[构造入口](../../backend/src/agent/agent_factory.py)

## 数量和参数依据

- 116 沿用六条功能线的既有契约与历史映射。逐题去向及残余覆盖见[旧题迁移清单](../../backend/tests/agent_eval/LEGACY_MAPPING.md)。静态目标存在和唯一只证明有入口，不能证明全部生产分支或断言仍与产品一致。
- 70 按意图、编排、文件、检索、会话、记忆、权限、Skills/MCP、外部服务、硬件的义务构造；40 是静态产品工具清单。20 个有入口的义务和 5 个限定验收器是当前实现数。难度取决于依赖步骤、状态变化、干扰数据和外部条件。难度梯度目前只是设计标签，尚无经过采样的区分度数据。
- 12 以嵌入式用户工程交付链为单位。严格通过须满足所有相关结果和状态，包含风险边界及前后阶段的依赖关系。工作区未改动保护文件只能证明可见目录的差异；审批、日志、真实编译、实机和引用另取来源。
- 18 是故障种类。上下文、工具、重排与预算使用源码阈值、边界上下方对照和已有历史样本。并发从两个争用请求观察互斥。容量曲线、重排内存极限和压力时长要在目标机器实测；当前没有可通用的阈值数值。容器的 CPU、内存、输出量和时间限制属于验收隔离条件。
- 通过以硬性否决、最终状态和可核验证据为准。严格 Passᵏ 只纳入重复次数完整且可判的题，同时保留计划分母和未完成状态。三轮可用于初步筛查波动，无法支撑高置信可靠率。开放解释仍待人工双标和评委一致性校准，报告不为它们生成严格总分。[规模和统计设计](agent-eval-v2-coverage-spec-2026-12-01.md)

## 独立审计与修复记录

| 级别 | 发现 | 修复与复核结果 |
|---|---|---|
| P0 | C02/C06 的旧可信脚本和候选同进程，仅凭输出标记即可给分 | 候选容器只产结构化观测，期望值在宿主独立计算；使用禁网、只读挂载、非 root、有限输出。原始夹具失败，可信修复通过。观察代码仍与候选同处 guest 进程，C02/C06 顶层保留 `probe_pass`；硬件独立观察仍是缺口 |
| P1 | 未冻结可直接经统一入口跑分，组件报告只校验较窄的源码范围 | 统一入口正式逐层命令要求确认输入指纹，并在结束后复核。记录工作树源码、夹具、测试、锁文件的逐文件 SHA-256。独立后端、知识库、模型修订号与服务配置仍需外部冻结证据 |
| P1 | 绑定错误、截断与评分失败混在一起。缺失或矛盾的终态可能污染分母 | 区分 `unavailable`、`not_run`、`fail`、`probe_pass`、`pass`；保留部分轨迹和时间。重复终态、终态后继续执行和损坏的 SSE 数据均不能拿到通过 |
| P1 | 主备文件答案一致、工作区失踪、撤销前从未改动都可能骗过旧断言 | 主备值独立。核对根、目录、无关文件、每轮状态和严格 JSON。A06/F06 强化逐轮检查，真实审批与历史快照身份仍需独立读回 |
| P1 | 多轮脚本遗漏变更要求，审批读回只证明批准状态 | C09 使用协议第二轮原文。C07/C09 保留 `incomplete`，待补待办与副作用、执行与审批的绑定证据 |
| P1 | L4 一个数字“已注入”不足以证明可比且恢复成功 | 加入同一个监听地址、分阶段回执、配置一致、正常组隔离、故障与恢复状态连续和独立验收要求。真实后端路由、代理与正式 Agent 的驱动接线、原任务自动重试归因仍缺 |
| P2 | 只报整题时长，或把 fixture seed 写成模型 seed，会造成错误比较 | 报告记录客户端准备、HTTP/SSE/首可见文字、工具、模型每轮、检索各阶段、验收和整轮耗时。保留缺失值及可观测样本数。Seed 只用于自定义夹具和验收输入，服务端模型随机性未锁定 |
| P2 | 多个旧入口和聚合方法容易造成重复分数 | V2 提供统一清单与冻结入口，保留旧运行器供兼容。新报告附上严格分母和证据层次。适配器仍存在重复会话代码，后续应通过 MockTransport 对齐后再收敛 |

## 冻结阻塞和外部依赖

| 范围 | 阻塞 |
|---|---|
| L1 | 还需按新指纹执行正式结果并复核迁移缺口。七个行为契约需要隔离后端与固定模型 |
| L2 | 50 个义务没有 live 探针；15 个已映射义务仍只提供部分证据。需要独立空记忆实例、版本固定的语料和索引、专用 MCP 服务及动态工具发现记录。工具选对与任务完成的统计需要分别计算 |
| L3 | C08 缺 Skills/MCP/KB 联动和外部状态验收。C11 缺编译、审批、模拟烧录及串口闭环。C01/C04/C05/C12 的工具链、传递依赖、目标编译结果尚未锁定。C02/C06 需要独立观测边界，其他数据和状态路径还缺关键副作用或语义验收 |
| L4 | 18 类正式对照均缺真实 Agent 适配器和结果。提供方配对可用库接口，但统一 CLI 尚无受验证的后端路由驱动。先取得正常、注入、恢复三段回执，并允许同任务重试后再校准 |
| 通用 | 模型和后端须登记实际修订版本、资源、预算、网络、缓存条件，提交独立 OS 隔离证据；层内真实样本难度与区分度和 LLM 评委校准均未完成 |

## 本轮验证证据

- 框架、评分正反例、MockTransport、旧题映射与指标计算 81 项通过。另在隔离源码副本单独运行实际认证、工作区绑定、聊天路由与模型替身的接口集成测试，1 项通过。正式 L1 至 L4 执行数为 0。
- 14 个 L2 自定义探针夹具和 12 个 L3 夹具通过预检。4 个功能或数据验收器验证原始失败、可信参考通过、相似错误失败和保护夹具被改动时失败。
- C02/C06 在已有固定 Docker 镜像分别验证原始失败、可信参考通过。C01/C04/C05/C12 的主机 C++ 模拟也得到原始失败、可信参考通过。没有目标编译或实机数据。第一次包含编译器的预检在 Windows 清理临时 `probe.exe` 时遇到占用，隔离临时目录改为尽力清理后复跑成功。
- 覆盖矩阵为 `E:/DevCaches/Temp/pinproof-v2-20261201-coverage.json`，预检为 `E:/DevCaches/Temp/pinproof-v2-20261201-preflight.json`，冻结候选为 `E:/DevCaches/Temp/pinproof-v2-20261201-freeze-candidate.json`。预检和冻结候选的输入指纹一致。

## 命令

下面均在 `E:/Desktop/agent/backend` 执行。预检只使用合成夹具和可信参考。每个报告选用新路径。

```powershell
$scratch = 'E:/DevCaches/Temp/PinProof-v2'
$env:TEMP = $scratch
$env:TMP = $scratch
New-Item -ItemType Directory -Path $scratch -Force | Out-Null
$python = 'D:/python/python.exe'
& $python -B -m tests.agent_eval.eval_v2 list --out "$scratch/coverage.json"
& $python -B -m tests.agent_eval.eval_v2 preflight --scratch $scratch --out "$scratch/preflight.json" --sandbox-preflight
& $python -B -m tests.agent_eval.eval_v2 freeze --out "$scratch/freeze-candidate.json"
```

用户确认冻结后，把批准的指纹赋给 `$fingerprint`。以下是现有正式入口的完整命令。设置 `$evalUrl` 为专用本机后端、`$fixtureKb` 为只含指定夹具的目标知识库，`$mem1` 到 `$mem3` 为独立空记忆后端。完整模式遇 `not_run`、`incomplete` 或局部探针通过仍返回非零。

```powershell
& $python -B -m tests.agent_eval.eval_v2 l1 --scratch $scratch --out "$scratch/l1.json" --frozen-sha256 $fingerprint --url $evalUrl --model Text --repeats 3 --externally-isolated --require-complete
& $python -B -m tests.agent_eval.eval_v2 l2-live --scratch $scratch --out "$scratch/l2.json" --frozen-sha256 $fingerprint --url $evalUrl --model Text --repeats 3 --knowledge-kb-id $fixtureKb --fresh-memory-url $mem1 --fresh-memory-url $mem2 --fresh-memory-url $mem3 --externally-isolated --require-complete
& $python -B -m tests.agent_eval.eval_v2 l3-live --scratch $scratch --out "$scratch/l3.json" --frozen-sha256 $fingerprint --url $evalUrl --model Text --repeats 3 --c07-memory-url $c07mem1 --c07-memory-url $c07mem2 --c07-memory-url $c07mem3 --externally-isolated --require-complete
& $python -B -m tests.agent_eval.eval_v2 l4-components --scratch $scratch --out "$scratch/l4-component.json" --frozen-sha256 $fingerprint
& $python -B -m tests.agent_eval.eval_v2 fixture-pairs --scratch $scratch --out "$scratch/l4-fixtures.json" --frozen-sha256 $fingerprint --url $evalUrl --model Text --repeats 3 --externally-isolated
```

完整 L4 Agent 压力命令尚不可交付。当前的 `l4-components` 和 `fixture-pairs` 只运行其名称明确标注的证据。

## 开源参照

- 将任务环境、用户输入、版本和独立验收拆开。保留原始缺陷失败、参考修复通过和原有行为没有退化的证据。参照 [Harbor](https://github.com/harbor-framework/harbor)、[SWE-bench](https://github.com/SWE-bench/SWE-bench)、[Terminal-Bench](https://github.com/harbor-framework/terminal-bench-1)。
- 多轮用户配合与实际后端状态一起核对，保留重复尝试和明确终态。参照 [τ²-Bench](https://github.com/sierra-research/tau2-bench)。
- 分开保存数据、求解执行器、评分器和结果日志。按任务需要选用严格、子集或按序工具轨迹，避免把单个标准路径当作唯一合法路径。参照 [Inspect AI](https://inspect.aisi.org.uk/)、[BFCL](https://gorilla.cs.berkeley.edu/leaderboard.html)、[AgentEvals](https://github.com/langchain-ai/agentevals)。
