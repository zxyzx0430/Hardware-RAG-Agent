# PinProof Agent Eval V2 · 第五轮建设审计（2026-12-01）

本轮优先消除真实运行兼容性与压力证据缺陷。未执行正式 Agent 跑分、真实硬件烧录、生产数据读写；未修改业务代码，未提交推送。

## 实际证据
- 全部 21 个 V2 框架测试文件：172 passed / 25 warnings / 70.17s，退出 0。XML: E:/DevCaches/Temp/pinproof-v2-all-framework-vz8pj_4h/all-framework.xml。
- 新增三项真实 loopback HTTP 断连验证，通过 Uvicorn + Starlette SSE，在首事件、首正文、完成事件三个边界观察实际 ASGI http.disconnect，并核对帧哈希及序号。脚本化 SSE，不是正式 Agent。
- 全新后端副本真实 HTTP 预检 11/11 通过，64.529s。收据 E:/DevCaches/Temp/pinproof-runtime-preflight-igmhxxfi/runtime-preflight.json。
- 统一 CLI runtime-preflight 再次通过、退出 0。收据 E:/DevCaches/Temp/pinproof-runtime-preflight-final.json。包含源码指纹前后比对。该命令在最后完整框架回归之后接入并实际执行验证。
- 首次真实预检失败原因：缺少 Windows 用户名导致 PyTorch getpass 失败，以及 explorer/open 的实际响应为 tree 而非 success/data。已修正环境与真实 tree 验收，更新替身测试格式；不放宽路径检查。
- 全量门禁 E:/DevCaches/Temp/pinproof-full-check-iteration5.json：退出 2，ready_for_full_run=false。

## 新增
- eval_v2_stream_runtime.py / eval_v2_stream_live.py：ST10 server-observed disconnect，私有 nonce、三种断开边界、持久事件全量与增量回放、同 run/session、终态、原始帧哈希、工作区不变。真实模型配置/缓存一致性尚需独立证据，不将 probe_pass 提升为 strict pass。
- eval_v2_measurements.py：严格观察分母、未决项、未知指标为 null、逐 token 字段覆盖率、明确相同单位的三阶段 wall/token 差值。未经独立公平性验证只报告描述性差值；重连无新模型请求，回放不算推理时延。
- eval_v2_server_fault_probes.py：四项故障 runtime 的阶段指标，ST14 覆盖实际 reload 与检索阶段。
- eval_v2_runtime_preflight.py / eval_v2_runtime_launcher.py：全新数据库、合成认证、真实 Uvicorn 后端、会话与记忆 API、模拟设备清单、空工作区。停用模型预热，不连接真实模型，无真实串口；不作为 OS 隔离证明。
- scenario_v2_stateful.py：检查 explorer 根目录真实 tree 返回，之后绑定并独立确认 workspace_root。

## 统一运行入口
cd E:/Desktop/agent/backend
D:/python/python.exe -B -m tests.agent_eval.eval_v2 runtime-preflight --scratch E:/DevCaches/Temp/pinproof-v2-preflight --out E:/DevCaches/Temp/<new-runtime-receipt>.json

## 当前门禁
L1 116 full；L2 26 full / 44 partial；L3 3 full / 9 partial；L4 18 partial。全部 216 项均有入口，严格验收未完结。正式模型跑分次数 0。
需要继续补足真实目标工具链、专用模型/embedding 与知识库、正式 OS 隔离和独立空记忆实例；仍有 71 项部分验收。不要冻结或称已达到全面评测标准。
