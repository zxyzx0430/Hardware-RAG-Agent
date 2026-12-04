# L1 04-APPROVAL-04：审批参数绑定复现

## 结论

在受控合成测试中，当进程内暂停凭据缺失、待执行调用的 ID 不变但参数被替换时，恢复路由没有拒绝该调用；SQLite 中记录原参数的审批已变为 `allowed`，代码继续走到恢复流启动。测试桩在流启动时阻断，**没有执行工具或模型**。因此原题中参数绑定部分未通过；原先的测试只覆盖不匹配的调用 ID。

## 前提和证据边界

- 真实部分：`resume_agent` 恢复路由、生产审批消费逻辑、隔离临时 SQLite 的 `RunStore` / `RuntimeRunStore`、进程内 `hitl_pause` receipt 校验。
- 合成部分：待执行 checkpoint 调用、Agent 状态和 writer 协调为测试替身；用户身份、请求上下文等外部依赖按测试构造。原审批为 `write_file` 原路径和内容；模拟 checkpoint 将路径和内容替换，但保留同一 call ID。
- 设置暂停 receipt 时，原参数能进入流启动，篡改参数返回 409 且审批仍为 pending。没有 receipt 时，原参数进入流启动，篡改参数也进入流启动；测试读回 SQLite，确认审批记录仍存原始参数且状态已变为 allowed。
- 测试的运行状态是 `awaiting_confirmation`，并人为模拟进程内 receipt 不存在。它不证明真实进程重启路径、普通客户端能改写 checkpoint，或变更后的参数已经被工具执行。真实重启与实际工具行为需要独立验证。
- 生产代码中 receipt 位于进程内（`backend/app/api/hitl_pause.py`）；恢复接口仅在找到 receipt 时校验它（`backend/app/api/chat_routes.py:3257`），非 MCP 调用随后检查 call ID（同文件约 3311 行）。这些是对复现条件的源码定位，不单独证明可利用路径。

## 复现

在 `E:\Desktop\agent\backend` 的 PowerShell 中：

```powershell
$env:TEMP='E:\DevCaches\Temp'
$env:TMP=$env:TEMP
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
$env:PYTHONDONTWRITEBYTECODE='1'
D:\python\python.exe -m pytest tests/agent_eval/test_v2_approval_tampering.py -q -p asyncio -p pytest_timeout -o cache_dir=E:/DevCaches/Temp/pinproof-approval-pytest-cache --tb=short
```

实际结果：**1 failed、3 passed、2 warnings，30.19 秒，退出码 1**。失败项为 `[False-True]`（receipt 不存在、参数已变）；报错明确指出原审批已消费且到达流启动。失败测试保留以暴露问题，未修改业务实现。
