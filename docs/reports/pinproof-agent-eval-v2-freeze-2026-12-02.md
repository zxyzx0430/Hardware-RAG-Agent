# PinProof Agent Eval V2 范围冻结与首次运行准入

用户于 2026-12-02 要求停止非必要扩展，优先冻结范围并打通首次运行。此后不再以补充数量为目标；修复现有题的判定和运行链路仍属于准入工作。

## 冻结范围

- L1：117 条契约用例；其中 `04-APPROVAL-07` 是从原审批义务中拆出的同 ID 参数绑定检查。
- L2：70 项能力义务。
- L3：12 项综合任务。
- L4：18 类压力配置。
- 合计 217 项。这是评测设计清单，不是已取得的 Agent 成绩。

机器可读清单：`E:/DevCaches/Temp/pinproof-v2-inventory-candidate-20261202.json`。
候选冻结清单及各文件 SHA-256：`D:/PinProofEvalArtifacts/freeze-v2-sdk-final-20261202.json`。
当前候选总指纹：`e7e5c58d79ce7d6f1d7d140adc641aa0d661e99c78a127b0362ae9611f67e2f3`。任何范围内源码变化后必须重新计算。

## 首次全链路运行的真实状态

配置工具链后的 `full-check` 未通过，原始输出：`D:/PinProofEvalArtifacts/full-check-sdk-final-20261202.json`。最终源码复核输出：`D:/PinProofEvalArtifacts/full-check-verify-20261202.json`，结果一致：`ready_for_full_run=false`、`adapters_ready=false`、7 项环境阻塞，工具链不再报错。剩余环境障碍是持续独立后端、故障实例、知识库与 embedding、每次重复的隔离记忆实例及操作系统隔离。当前适配器状态：L1 117 partial、L2 30 full / 40 partial、L3 12 partial、L4 18 partial。L1 的 partial 包括未逐条审计，不表示每条现有测试均失败；full 是验收器建设状态，不是 Agent 分数。

缺口包括独立隔离后端、知识库和 embedding 配置、独立故障实例及每次重复的隔离记忆实例。未提供参数的检查只能证明本次未配置，不能推断全部相关服务在机器上不存在。

2026-12-02 已对当前候选指纹对应的隔离副本执行无模型后端预检，13 项检查通过，耗时 81.253 秒，输入指纹未变化。原始结果：`D:/PinProofEvalArtifacts/preflight-sdk-final-20261202.json`。最终源码复核再次通过 13/13，耗时 65.754 秒，`input_sha256=e7e5c58d…e2f3` 且 `input_unchanged=true`：`D:/PinProofEvalArtifacts/runtime-preflight-verify-20261202.json`。预检结束后关闭实例，合成 embedding 不证明模型质量，且未证明操作系统级隔离。

Docker Desktop Linux engine 在首次检查时返回 HTTP 500，之后已恢复响应；此机器上存在其他项目容器，因此未重启 Docker 或改动其他服务。重建后的独立镜像尚未完成，已通过下述固定镜像加锁定只读数据卷的工具链验证。

目标镜像的冻结快照校验及 2,124,912,640 字节归档校验已完成；Docker 加载构建上下文时客户端读取长时间无进展，且构建命令没有超时，故手动终止本次构建。中止不证明 Docker 的具体故障原因，镜像与 smoke 均未完成。记录：`E:/DevCaches/Temp/pinproof-firmware-build-manual-stop-20261202.txt`；归档保留在 `E:/DevCaches/pinproof-image-ijxrp1ui/context.tar`。

后续检查 BuildKit 缓存发现后台已创建复制 core 和安装依赖的层，但目标镜像尚未导出。复用归档重试时 E 盘剩余空间从约 7.0 GB 降至 5.1 GB，为避免影响其他服务而中止重试；未清理其他项目的 Docker 数据。缓存层的存在不构成成功构建或编译证据。

重试客户端退出后，Docker 后台导出了镜像 `sha256:aa10241294603a152a7c3ab55e477cdeb6395e792f314b80e9355b3b57436e5a`。无模型、无联网、无物理设备的编译夹具检查未通过：`/opt/platformio` 属于 root，平台及工具包目录为 `0700`，受限用户无法读取并触发 `HomeDirPermissionsError`，因此没有目标固件产物。需要在镜像构建时修正目录所有权并重新验证，不得通过将评测编译改为 root 绕过隔离。经 SHA-256 校验后，归档移至 `D:/PinProofEvalArtifacts/context-20261202.tar`，SHA-256 为 `7a39b74286f60d90f6cb8bebc6864e6a8c27fabd5ca385ded53a741cb5083729`；该路径取代上面的原归档路径。

镜像配方已加入 `COPY --chown=65534:65534`，对应框架测试 7 项通过。旧镜像不包含该修复，修正后镜像尚未构建和进行编译夹具复测。旧归档中仍含旧配方，不可作为新配方构建上下文直接复用。

正式环境准入现要求提供与本地镜像 ID 对应的无联网目标编译 smoke 回执，并逐项检查全部参考夹具及 C05 故障对照；回执不得放在候选工作区中。仅镜像存在不能满足此门槛。L1 回执还必须匹配冻结清单的 runner，防止将 live 用例伪装为离线用例以绕过重复次数。

独立后端的无模型合成知识库预检已有 13 项通过证据；持续合成夹具实例的 11 项正反例通过，但该实例明确拒绝 Agent 调用，且未证明操作系统隔离，不能作为正式跑分后端。ST17 MCP 进程故障与恢复证据已加强，整个 ST17 仍为 partial。

锁定工具链快照已复制到 `D:/PinProofEvalArtifacts/pinproof-v2-toolchain-snapshot-20261202` 并通过完整哈希校验；自动审批拒绝删除 E 盘原快照，返回 `blocked by policy`，没有给出更具体原因，原目录未删除。由于 E 盘可用空间低于既定构建余量，修正后镜像尚未重建。

为绕过 Windows 跨盘只读挂载的编译瓶颈，在磁盘余量监控下将锁定 core 复制到本任务专用 Docker 数据卷 `pinproof-eval-sdk-c2afdd38ef94`；受限用户已逐文件校验 15,135 个文件与锁定哈希，编译器可执行。运行器将镜像和数据卷作为不同身份记录，以只读卷、非 root 和断网执行，每次编译前后均复核完整快照。最终源码的四个参考工程目标编译全部通过，C05 初始故障编译失败、修复参考编译成功，总耗时 298.497 秒；回执 `D:/PinProofEvalArtifacts/sdk-smoke-final-20261202.json`，并已通过正式工具链准入校验。旧镜像只有配合经验证的数据卷才可使用，不能单独作为完整工具链。

各参考工程的完整观察耗时分别为 C01 47.699 秒、C04 63.279 秒、C05 30.417 秒、C12 42.933 秒；这些数值含编译前后两次快照校验。C05 的参考工程编译容器耗时 21.719 秒。跨盘只读挂载的同类实验在 1,200 秒后超时，未生成目标固件；两次结果分别保存在 `D:/PinProofEvalArtifacts/bind-core-experiment-long-20261202/result.json` 和上述 smoke 回执中，不将超时当作完成时间。

隔离框架回归最近一次记录为 634 passed、1 failed、1 skipped、29 warnings；失败为合成 checkpoint 条件下审批参数绑定检查，跳过为当前卷未生成真实 8.3 别名。原始日志：`E:/DevCaches/Temp/pinproof-v2-framework-iteration7-vn6v69n9/framework.log`。该次快照早于后续稳定性与镜像构建器变更，不代表最终源码全量回归。

当前候选源码的隔离框架全量回归为 **700 passed、1 failed、1 skipped、39 warnings**，耗时 401.49 秒；唯一失败仍为合成 checkpoint 审批参数绑定，跳过仍为本卷缺少真实 8.3 别名。原始日志：`D:/PinProofEvalArtifacts/temp/pinproof-framework-regression-uccctmx_/framework.log`。最终源码再次独立重跑结果一致：700 passed、1 failed、1 skipped、39 warnings，耗时 268.54 秒，日志 `D:/PinProofEvalArtifacts/temp/pinproof-framework-regression-uhs3v3t7/framework.log`。此前一次并发负载下的重跑在 `test_v2_undo_probe.py` 的真实 git 子进程处触发 120 秒超时，未产生测试结论，已由本次干净重跑取代。更早一轮因回归脚本将 pytest 临时路径放入源码副本产生 7 项路径守卫失败，已修正隔离脚本并完整重跑，记录未删除。

## 报告层已知缺陷（2026-12-02 对抗式审查，未修复）

在当前冻结指纹下静态审计确认以下问题。它们不影响 `full-check` 的准入判定，但会使正式全量报告丢失或错标指标。由于这些缺陷不阻碍首次运行启动，本轮未改源码，以免改变指纹并作废已验证的冻结、预检和回归；建议在补齐 L1 审计与外部环境前修复并重新冻结。

1. L1 指标被静默丢成 None：`eval_v2_report.py:8-11,26` 按 `latency/denominator/usage/...` 取值，而 L1 golden 回执字段是 `live_latency_summary/counts/cases/stability/suite_timing`（`golden.py:471-483`），且无缺失标记。L2–L4 的 `stability/suite_timing` 同样恒为 None。
2. 失败阶段归因为空：`eval_v2.py:188-190` 只读 `first_failure`；`eval_v2_memory_scope.py:111-114`、`eval_v2_history_probes.py:270-272`、`eval_v2_lifecycle_probes.py:289-292` 等失败时只写 `failures`，故 `first_failure_stage` 永久为空。
3. 畸形回执会让 `full` 崩溃且不写报告：`eval_v2_full.py:87` 对非 dict 回执调用 `.get`，`:189` 未捕获 `AttributeError`；resume 分支解析无保护。
4. `fixture-pairs` 报告丢失两次真实运行的 token/耗时/工具/失败：`summarize_live` 不展开 `normal/treatment`（`eval_v2_live.py:396-399`），且 pair 无 `full_agent_success`，指标全空并把 pass 计为未解决。
5. 直接调用 live lane 时，`probe_pass` 在未带 `--require-complete` 时可使退出码为 0（`eval_v2.py:711-714`），尽管 `strict_observed=0`；`full` 路径始终带该参数，不受影响。
6. `diagnostic` 将 partial adapter 的 `not_run/unavailable` 折叠为 `incomplete`（`eval_v2_diagnostic.py:38-48`）。
7. 压力探针只测到部分阶段时，已测时序被整体丢弃（`eval_v2_measurements.py:99-106`），无“证据不完整”标记。

未确认项：`combine_branches` 恒写 `full_agent_success=None`（`eval_v2_full.py:29`），在 L4 adapter 变为 ready 后可能使 ST04/ST06 计为 incomplete；当前 L4 全为 unavailable，未触发。

## 边界

尚未启动正式 L1–L4 Agent 基准、真实模型基线或实机烧录。`full` 入口在上述适配器与环境缺口存在时会拒绝启动；不应通过跳过准入或将 partial 算作 pass 来制造全量跑分。

`diagnostic` 是单独的诊断入口，保留全部 217 项及缺失状态，不生成正式分数。已在当前候选指纹下运行，结果见 `D:/PinProofEvalArtifacts/diagnostic-sdk-final-20261202.json`：L1 117 项均标为 incomplete，L2–L4 合计 100 项标为 unavailable；保留的探针失败为 `04-APPROVAL-07`。离线 L1 运行耗时 130.337 秒；这些结果不是 Agent 能力成绩。该诊断不替代正式全链路评测。

在 `E:/Desktop/agent/backend` 的 PowerShell 中，若后续要运行当前冻结版本的离线诊断：

```powershell
$env:TEMP='E:/DevCaches/Temp'
$env:TMP=$env:TEMP
D:/python/python.exe -B -m tests.agent_eval.eval_v2 diagnostic --scratch E:/DevCaches/Temp/pinproof-diagnostic --out E:/DevCaches/Temp/pinproof-diagnostic-first.json --frozen-sha256 e7e5c58d79ce7d6f1d7d140adc641aa0d661e99c78a127b0362ae9611f67e2f3
```

该命令运行离线 L1；当前未提供隔离运行实例，所以不会启动 L2–L4。若输出文件已存在，须换一个新文件名；如果源码发生变化，必须重新生成指纹。命令以退出码 2 表示诊断而非正式全量通过。

配置已验证工具链并检查当前完整准入（不会启动模型或正式评测）：

```powershell
$env:TEMP='D:/PinProofEvalArtifacts/temp'
$env:TMP=$env:TEMP
$env:PINPROOF_EVAL_FIRMWARE_IMAGE='sha256:aa10241294603a152a7c3ab55e477cdeb6395e792f314b80e9355b3b57436e5a'
$env:PINPROOF_EVAL_SDK_VOLUME='pinproof-eval-sdk-c2afdd38ef94'
$env:PINPROOF_EVAL_SDK_LOCK='D:/PinProofEvalArtifacts/pinproof-v2-toolchain-snapshot-20261202/pinproof-lock.json'
D:/python/python.exe -B -m tests.agent_eval.eval_v2 full-check --scratch D:/PinProofEvalArtifacts/temp --firmware-smoke-receipt D:/PinProofEvalArtifacts/sdk-smoke-final-20261202.json --out D:/PinProofEvalArtifacts/full-check-new.json
```

该命令应在 `E:/Desktop/agent/backend` 执行，输出文件必须是尚不存在的新文件；当前仍将因其余环境和验收器缺口返回退出码 2。
