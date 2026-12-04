# PinProof Agent Eval V2 · 第四轮建设审计（2026-12-01）

## 范围与结论

仅建设和验证评测框架；未启动正式 Agent/model 全量评测，未修改业务实现，未提交或推送。入口覆盖完整不等同于严格验收完整，不冻结、不宣称全量准入。

| 层级 | 注册/适配 | 严格验收器完整 | 部分验收器 |
|---|---:|---:|---:|
| L1 | 116 | 116 | 0 |
| L2 | 70 | 26 | 44 |
| L3 | 12 | 3 | 9 |
| L4 | 18 | 0 | 18 |

L2 映射 40 个工具。L3 完整场景验收器 C02、C03、C10；C02 仅限合成 HAL 诊断任务范围。C06 虽有实际沙箱功能验收器，仍需验证 Agent 自行执行测试。L4 18 个分支探针均有运行入口，但完整 profile 需进一步补足分支和正常/故障/恢复公平性、状态隔离及独立故障回执。绝不把 mock、组件检查或局部探针当成真实 Agent 通过。

## 本轮主要建设

- 18 个 L2 缺失入口接入统一运行器和 manifest：历史归档、记忆候选审核、真实运行重连及取消、GitHub Skill 导入授权、网页搜索和抓取、多模态附件和生成结果解码、设备枚举和独立编译验证。
- L2 严格评判：原始读取字节、顺序、文件作用域、用户需求变更后写入边界、原始符号/行号、记忆纠错和唯一活跃条目、已批准调用 ID、空知识库检索不得伪造来源，补充的 legacy 子任务也须通过。
- L3 独立引用/交付物检查：实际读取回执和原文匹配、引用 SHA、写操作回执和路径作用域、诊断地址计算、引脚冲突、修订版冲突、受保护输入保持不变。对伪造引用、错误答案及越权尝试拒绝通过。
- C02/C06 在固定本地 Docker 镜像中对可信缺陷及正确参考程序执行红绿校准；C02/C06 运行前亦要求校准成功。
- ST17 两个独立故障分支 HTTP 429、503，保留实际本地服务请求及故障回执，验证正常、故障和恢复阶段结果，不把这些当成完整压力验收。
- 汇总器纳入显式多分支统计，未测得数据不填成零。
- 修复测试隔离路径，未放宽产品安全限制。

## 实际验证

- 19 个 V2 框架文件，前一完整回归 162 passed / 23 warnings / 57.63 s。XML：E:/DevCaches/Temp/pinproof-v2-all-framework-nhmq6knv/all-framework.xml。
- preflight 退出 0：20 个 L2 自定义夹具、12 个 L3 夹具、4 个 oracle、2 个实际 Docker 沙箱校准，正式 Agent runs = 0。
- C02：red fail（观察值与独立 oracle 不符），green pass（10 项实际观察）。
- C06：red fail（候选异常退出），green pass（3 项实际观察）。
- 固定 Docker Python 镜像已验证存在：sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535。
- 预检证据 E:/DevCaches/Temp/pinproof-v2-final-preflight.json。
- 最新计划 E:/DevCaches/Temp/pinproof-plan-iteration4-final.json。
- full-check E:/DevCaches/Temp/pinproof-full-check-iteration4.json，退出 2，ready_for_full_run=false。

## 剩余准入条件（非正式跑分失败）

1. 严格验收器的剩余分支：44 个 L2、9 个 L3、18 个 L4；逐项缺口以 full-check JSON 为准。
2. 独立 OS 隔离 backend、模拟器归属确认和 private scratch/control；不得连接用户现有数据或真实串口硬件。
3. 独立故障运行时及真实故障点回执、运行配置/缓存/预算一致性，涉及重启、取消、跨域注入等未验证分支。
4. 可预检的独立知识库及 embedding 配置、每次重复独立空记忆 backend；C07 使用单独空记忆 backend。
5. 固定离线目标芯片工具链镜像；仅有 Python Docker 沙箱不等于固件编译环境。
6. 真机、真实视觉/图像生成服务、浏览器 UI、模型运行等未执行或未确认独立验收的部分，不能由替代模拟结果冒充。

保持 full-check 失败关闭策略。正式全量执行前必须逐项关闭上述缺口，不以修改 readiness 标签代替实现。

## 最终代码回归

离线 oracle 校准门禁与多分支指标汇总接入之后，重新运行全部 19 个 V2 框架文件：162 passed, 23 warnings, 65.52s，pytest 退出码 0。最终 XML：E:/DevCaches/Temp/pinproof-v2-all-framework-rxp41ej2/all-framework.xml。正式 Agent runs 仍为 0。全量准入仍不通过，不冻结。
