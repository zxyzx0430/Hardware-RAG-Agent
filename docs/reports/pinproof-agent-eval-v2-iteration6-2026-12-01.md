# PinProof Agent Eval V2 · 第六轮建设（2026-12-01）

## 本轮目标与边界

补齐 L2 撤销、L3 跨会话与计划修订的独立验收，并增强全量运行环境准入。仅修改评测代码和评测 manifest；没有正式模型运行，没有业务代码修改、真实硬件操作、Git 提交或推送。

## 已接入的严格验收器

- C07：真实 API 的空记忆、项目级持久保存回执与 active 记录 ID/内容一致；新会话为空、绑定同一工作区；实际 memory_search 检索到此前记录并在写入之前返回；真实持久 Run/SSE 回放一致；保护 completed.txt 等原始输入，禁止硬件、烧录、命令及额外副作用。最终配置与写入内容均严格 JSON 比对。
- C09：两次计划提交与对应 Run、Session、版本和持久事件一致；原计划拒绝及过期审批 HTTP 409；新计划审批内容和版本一致；执行 Run 绑定、完成状态、ChangeSet/ChangeItem 及 plan step ID、call ID、前后 SHA-256 链、实际 diff 内容、最终文件一致。独立重放写入参数，拒绝先写旧波特率再改回正确值；禁止额外文件写入和执行命令。
- F06：真实新建 Git 仓库，保留用户 staged/unstaged 文件；验证 Agent 私有快照 parent 链与前后文件字节；独立检查 HEAD、公有 refs、暂存区及 staged diff；等待审批后仅允许指定 undo；分别测试正常恢复及用户后续修改目标时的冲突拒绝。
- 运行环境：检查同端口 IPv4/IPv6 或 /api URL 别名不能作为多个独立实例；验证固定 Linux Docker 镜像实际本地存在且 ID 一致；独立故障运行时 ready.json 与实际 HTTP 身份匹配；拒绝共享或活跃控制目录。仅在静态条件和隔离确认满足后发出 HTTP 请求。

## 实测

- C07/C09 正例和四个反例纳入回归。反例为伪造记忆 ID、额外 UART 相关命令、写入旧配置后覆盖、错误计划步骤归因。
- F06 使用真实产品 Git 私有快照及撤销函数、脚本化 Agent HTTP 传输执行正常恢复与冲突拒绝；缺失快照和冲突篡改为反例。没有调用模型。
- 修复旧 C08 文件清单与目录快照比较不一致、Windows CRLF 哈希问题；未改业务代码。
- 已完成 23 个框架测试文件，181 passed / 25 warnings / 96.53s，退出 0；XML E:/DevCaches/Temp/pinproof-v2-all-framework-fwwdd75u/all-framework.xml。
- 新门禁已运行：E:/DevCaches/Temp/pinproof-full-check-iteration6.json，退出 2，ready_for_full_run=false。严格验收器：L1 116/116，L2 27/70，L3 5/12，L4 0/18。216 项入口均已映射，仍 68 项部分验收。

## 尚未达成

C07/C09 仅通过脚本化契约验证，F06 仅在真实 Git 组件+脚本化 Agent 传输验证；均未执行真实模型。L4 18 项仍部分验收；实际目标芯片工具链、知识库、独立模型运行时与 OS 隔离尚需补齐。不能把上述自测当成正式 Agent 基准分数，不能冻结全量评测。

## 最终完整回归

24 个 V2 框架测试文件全部执行：184 passed / 25 warnings / 95.42s，退出码 0。含新增环境准入反例。XML: E:/DevCaches/Temp/pinproof-v2-all-framework-2m0zmea4/all-framework.xml。正式 Agent runs = 0；全量准入仍未通过。
