# Agent Eval V2：L3/L4 建设与实测交付
基点 design/unify @ 9f0b2987；未修改业务代码或提交。2026-12-01。
 
## L3
12 个 ID 已有任务、源码依据、覆盖义务、初始文件、私有验收协议；实际 materialize/preflight 12/12 通过。公开输入与私有 oracle、后续用户回合分离。C02/C03/C06/C10 已有独立 host/data 验收器，各跑四组：初始失败、参考修复成功、貌似正确但有缺陷的候选失败、保护文件篡改失败，共 16 组满足预期。C02 验证两种 AD0 及错误分支；C03 验证合成载板保留 USB/按钮、接线与代码一致；C06 验证隐藏日志样本、空输入及旧接口；C10 验证版本冲突和7位/HAL地址。数据型验收不证明实际检索或硬件行为，C02 报告语义需另核。
C01/C04/C05/C12 固件夹具已准备，待固定实际工具链及独立功能测试；本机观察到 espressif32 7.0.1 和 ESP32-S3 缓存工具链，尚未执行真实固件编译。C07/C09 待多轮用户模拟和状态验证接线；C08 待真实 Skill/MCP 调用与审批；C11 待模拟设备/编译/烧录/串口审批接线，禁止默认真实烧录。真实模型 L3 运行数 0。工作区目录并不构成 OS 沙箱，候选代码不得在普通宿主环境执行，验收器要求外部隔离。没有公布 L3 能力分。
 
## L4
18 种压力配置映射到现有组件测试入口。复用 golden 的源码隔离、临时环境、JUnit 证据；去重运行目标并保留缺失/跳过。全量实际运行：368 项，363 pass、2 fail、3 skipped；16 类组件通过，ST05 不完整，ST10 失败。用时 pytest 177.88 s，子进程墙钟 183.357 s，源码复制 5.171 s。初始隔离脚本遇到 Windows 参数转义和未复制 pytest.ini，后采用 golden 隔离与显式 asyncio_mode=auto；首批选定测试复跑10/10。全量源码指纹 97688e3ec457b38e。
ST05 一项旧预压缩测试明确跳过（老契约）。ST10 两项浏览器/HTTP E2E 需独立 CI runner；另外取消流、主动停止测试预期首个 SSE 是 heartbeat，实际首个为 model_timing，断言提前退出并出现跨 Context 清理报错。不能仅据此判断真实取消行为失效，未修改断言或产品。
额外实际运行已有 context_stress 脚本（唯一独立 HWRAG_STRESS_ROOT）：40 guard + 40 estimate + 5 tool-fill + 7 wire 观察，零失败，14.0 s；5 轮累积工具压力共 1072 次执行（目标1000），98 次 guard 拒绝，零失败。此脚本替换部分路径守卫及归档，属于组件压力证据，不是 Agent 安全证明。
L4 配置包含正常/故障对照规范，但 18 类真实模型 paired trials 均未运行，故尚未产生真实压力下的任务成功率变化、恢复率、token/延迟对照。全量运行时仅 L3 部分清单变化，已读回验证隔离副本 L4 数组与当前 L4 数组完全相同；副本全 manifest SHA256 ac493abba8e3258068596674ce03a4cd5dfab7d0c59aa314f3fc49c8c7f59d3d。旧 JSON 的完整 manifest hash 是结束时读取值；修订 runner 改用隔离快照 hash 和 selected_l4 hash，静态入口检查通过，未重复全量测试。
 
## 复现（backend）
D:/python/python.exe -B -m tests.agent_eval.scenario_v2 --selftest
D:/python/python.exe -B -m tests.agent_eval.scenario_v2_protocols --preflight E:/DevCaches/Temp --out E:/DevCaches/Temp/agent-l3-preflight-2026-12-01.json
D:/python/python.exe -B -m tests.agent_eval.scenario_v2_protocols --prepare C02 --root E:/DevCaches/Temp/unique-c02-fixture
D:/python/python.exe -B -m tests.agent_eval.scenario_v2_components --scratch E:/DevCaches/Temp --out E:/DevCaches/Temp/agent-l4-components-new.json
 
## 原始产物
E:/DevCaches/Temp/agent-l3-preflight-2026-12-01.json
E:/DevCaches/Temp/agent-l4-components-2026-12-01.json
E:/DevCaches/Temp/agent-l4-tjygndy4/component.xml
E:/DevCaches/Temp/agent-l4-tjygndy4/backend/tests/context_stress/boundary-report.json
E:/DevCaches/Temp/agent-l4-tjygndy4/context-stress/stress-report.json
 
## 未关闭
L1 116 账本已存在；L2 70覆盖义务不是70道已通过真实测试。L3 12输入夹具，4独立功能/数据验收器已验证，8适配器待实现；L4 18组件映射已运行，1失败1不完整，Agent层 paired fault injection 待接线。下一步复用现有 golden_live 的真实会话绑定/Trace/计时，补审批模拟与跨轮脚本，冻结独立 fixture/validator 与真实工具链；再做各压力配置对照。所有数字均按证据层级分别列出。
