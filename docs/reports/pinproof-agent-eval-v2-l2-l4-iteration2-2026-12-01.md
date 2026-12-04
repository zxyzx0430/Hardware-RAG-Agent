# PinProof Agent Eval V2：L2/L4 第二轮迭代

## 实测结果

- 框架回归：83 passed，23 warnings，68.61s，退出码 0。
- 回归原始记录：E:/DevCaches/Temp/pinproof-v2-advanced-framework-pyhmc7tf/advanced-framework.xml。
- plan：E:/DevCaches/Temp/pinproof-fault-plan-dec01.json。
- full-check：E:/DevCaches/Temp/pinproof-v2-full-check-iteration2.json，退出码 2，ready_for_full_run=false。
- 没有运行正式模型、真实固件烧录或生产后端；没有修改生产业务代码、提交或推送。
- Docker Desktop Server 29.3.1 可用，但未构建含完整 Agent 依赖的独立后端镜像；不能仅凭 Docker 存在认定后端隔离已满足。

| 项目 | 上轮 | 本轮 |
|---|---:|---:|
| L2 具备 live 入口 | 38/70 | 45/70 |
| L2 完整有界验收器 | 14 | 17 |
| L2 部分验收器 | 24 | 28 |
| L2 缺 live 入口 | 32 | 25 |
| L4 分支入口 | 9/18 | 18/18 |
| L4 全 profile 验收 | 0 | 0 |

注意：入口已实现不代表已运行或已通过真实 Agent；83 项是评测框架回归。

## 新增与修正

- E06：受控进程正常/非零退出，真实主机自检运行预制脚本，精确批准、退出码、stdout、独立文件收据。
- S01/S02：自动/手动技能加载、哈希固定、诱饵技能、关闭后的隔离；S02 资源读取仍缺。
- S06/S07：独立 MCP 服务发现、批准/拒绝、一次调用记录、断开及不可用处理。
- V03：生成随机标签图，观察视觉工具和准确答案；真实视觉供应商未预检。
- W01：板卡档案查询、读取、更新及持久化读回，保护其他字段。
- ST01/ST03/ST04：真实上下文窗口覆盖、工具输出累积、两轮压缩保留早期约束。采用注册表 qwen-max 的 32768 窗口作为明确的低成本压力档位，不是默认模型窗口或生产性能阈值。
- ST07/ST18：并发同文件冲突及循环依赖恢复，非完整取消/递归预算覆盖。
- ST06：识别产品 read_file 的业务错误文本，而不是仅依据传输成功字段。
- ST02/ST05/ST14/ST16：新建 test-only 故障 runtime 与分支驱动，正常/故障/恢复三阶段，私有 nonce 收据。真实最终 wire guard、归档持久化故障边界、真实 reranker 内存判断、模拟编译超时。ST16 未覆盖端口占用/丢失、烧录超时、真实硬件。
- C08 旧测试夹具移至隔离源码树外，保持门禁严格。
- 统计分离调用尝试与配对成功的工具回执；业务语义成功仍需各独立验收器判断。

## 运行方式

先执行 plan、preflight 和 freeze，按上一轮报告中的 l2-live/l4-live 分批命令运行。不使用生产后端；不要将 --externally-isolated 作为创建隔离环境的方式。

新增故障运行参数：--fault-url 与 --fault-control-dir，必须提供和普通 --url 不同的专用 backend。

在真正隔离且不挂载真实硬件的环境中，将 backend 复制到独立实例目录（不能在 Git checkout 中启动故障 runtime）。显式把 SQLITE_DB_PATH、HWRAG_APP_DATA_DIR、HARDWARE_AGENT_HOME 指向实例内、backend 之外的新目录，配置仅供评测使用的模型/embedding 服务，不导入用户数据库和生产密钥。控制目录必须在实例内、backend 外，且初始不存在，并与候选工作区隔离。先从复制后的 backend 执行：

python -B -m tests.agent_eval.eval_v2_fault_runtime --instance <isolated-instance> --control <new-private-control> --port 58082 --externally-isolated

普通评测器在源码 backend 下调用（路径/URL 需在真实隔离环境中可见，冻结哈希使用 freeze 实际输出）：

python -B -m tests.agent_eval.eval_v2 l4-live --ids ST02 ST05 ST14 ST16 --scratch <fixture-root> --url <normal-backend> --fault-url <fault-backend> --fault-control-dir <private-control> --externally-isolated --frozen-sha256 <sha> --out <new-report>

如果正常 reranker 无法加载、真实归档路径未触发、或实际故障 runtime 身份不匹配，不得计为通过。新 fault runtime 尚未在已确认的 OS 隔离后端执行端到端启动验证。

## 门禁剩余

L2 缺 25 项 live 入口（F07、H03-H07、M03/M04/M06/M07、V01/V02/V04/V05、S03-S05、W05-W09、P05-P07），28 项部分覆盖。L3 未修改（6 部分、6 缺失）。L4 全 18 项仍需完整故障分支、独立注入与公平上下文证据；本轮仅建立分支级入口。全量门禁保持阻断。正式模型跑分仍为零。
