# Agent Eval V2 框架建设记录（2026-12-01）

基点 design/unify @ 9f0b2987。只改测试与评测器，不改产品业务逻辑，不提交或推送。当前仍未达到完整冻结条件。

## 实际实现

统一入口 backend/tests/agent_eval/eval_v2.py：plan/list/preflight/l1/l2-live/l2-components/l3-live/l4-components/fixture-pairs；清单交叉校验、独立报告、拒绝覆盖历史输出、专用本地 backend 与外部 OS 隔离显式确认。L1 116 条现有账本保持。L2 capability_v2.json 70 条覆盖义务、40 个静态工具名设计映射；15 条有至少一个 live probe 适配（9 个自定义 fixture ID 加历史探针，部分义务仍需多个探针、空记忆实例或真实 KB）；47 条仅组件证据，3 条仅综合关联，5 条无可用实现。此数量不是完整真实能力覆盖。
L3 12 夹具全部可生成；C02/C03/C06/C10 四个 host/data oracle 各四组正反例已通过；C01/C04/C05/C12 四个私有 C++ 宿主模拟 oracle 红/绿验证通过，真实目标编译、硬件操作和 KB 证据未完成；C07/C09 使用真实 API 结构的多轮适配器已通过 MockTransport 验证，尚未真实模型运行；C08/C11 仍只有协议和输入夹具。候选 Python 使用已有 pinned python:3.11-slim 镜像、禁网、只读 mount、非 root、cap-drop、独立 verifier，实际 C02/C06 初始失败和正确参考通过已验证。容器 verifier 不等于 Agent 后端已经部署在安全 OS 隔离中。
L4 保留 18 类组件映射、历史全量 368 项=363 pass/2 fail/3 skipped，未用新局部回归替换历史全量。新增 3 个工作区 fixture pair（缺首选路径、噪声文件、来源内注入文本）；新增 loopback-only provider fault proxy，支持 baseline、429、503、SSE 截断，测试使用 MockTransport 上游，不是真实模型压力数据。仍需把代理注入与实际隔离 backend 成对连接，并实现其余 18 类服务/资源故障适配。
旧 explore 修复：存在运行错误时诊断 score=0；要求 done.success 与 done.completed；强制通过会话和工作区授权 API 绑定并读回；废弃 --db 直接 SQLite 改写。旧判分器其余语义风险仍需逐题校准。两条流取消/停止测试接受首帧 model_timing、使用同一 asyncio task 的 timeout 上下文，保留真正清理断言；未改生产代码。

## 实测

- 统一入口 plan + preflight：12 夹具全部生成；原4 oracle 自测成功。
- 4 个 C++ host simulator oracle：原始缺陷均失败，参考修复均通过。D:/Dev-Cpp/MinGW64/bin/g++.exe；目标编译数0。
- 最终隔离回归：54 passed，24 warnings，27.51 s，真实模型调用0；含现有 golden_live/golden_probes、取消流与主动停止、新 runner 与正反例、provider proxy、C07/C09 MockTransport。
- Docker C02/C06 初始缺陷失败、参考代码成功，四个运行符合预期。
- 中间轮失败：隔离副本缺少契约文档、文件任务被错误要求语义 oracle、状态ful测试目录落在隔离 checkout 内。均经修正并复跑。
- 本轮未重跑 L1 全量、L4 全量或真实模型基线。L2-components 新统一入口尚未完整执行所有映射目标。

## 命令（backend）

D:/python/python.exe -B -m tests.agent_eval.eval_v2 plan
D:/python/python.exe -B -m tests.agent_eval.eval_v2 preflight --scratch E:/DevCaches/Temp --out E:/DevCaches/Temp/eval-preflight-new.json --compiler D:/Dev-Cpp/MinGW64/bin/g++.exe
D:/python/python.exe -B -m tests.agent_eval.eval_v2 l2-components --ids A04 --scratch E:/DevCaches/Temp --out E:/DevCaches/Temp/eval-l2-component-new.json
D:/python/python.exe -B -m tests.agent_eval.eval_v2 l4-components --scratch E:/DevCaches/Temp --out E:/DevCaches/Temp/eval-l4-component-new.json

实际 live lane 必须配置独立、外部 OS 隔离的本地 backend、专用工作目录、有效模型、KB/记忆/审批 fixtures；--externally-isolated 为操作者明确确认，不能自动证明实际 OS 隔离。

## 原始产物

E:/DevCaches/Temp/agent-eval-v2-preflight-02.json
E:/DevCaches/Temp/agent-l3-firmware-oracle-01.json
E:/DevCaches/Temp/eval-v2-regression-sjgpwqqi/eval-v2-regression.xml

## 冻结阻塞

55 条 L2 还没有真实模型 probe 适配，已有15条也需要按具体义务补齐覆盖；C08/C11 及四道真实目标编译验证未接通；L4 server fault paired trials 尚未闭合；没有完整的工具覆盖实测、Pass^k、评委校准及真实全链路计时。统一入口 plan --require-complete 必须非零退出，不能宣布评测体系完整。优先补 L2 实际能力任务而不是扩写组件映射，然后补 C08/C11 和真实编译，最后完善各类故障注入并统一真实试验报告。
