"""Explore task definitions.

Each task is one real engineering goal. The agent gets the prompt, a disposable
copy of the repo, and write permission inside it. Scoring only looks at what was
delivered, never at the path taken.

Coverage map (every tool group appears at least once):

  01 AGENT   plan mode, todo, memory, search_docs, read_file, pytest
  02 WORK    explorer-style edits: multi_edit, apply_patch, undo, diff review
  03 BUILD   build_firmware path, serial, audit_pins, hardware_profile
  04 MEMORY  memory_remember / search / forget lifecycle
  05 TOOLS   permission matrix + command policy introspection
  06 DOCS    list_kb_docs / search_docs evidence and citation
"""
from __future__ import annotations

from pathlib import Path

from .explore import (
    Checkpoint,
    ExploreTask,
    RunContext,
    answer_matches,
    file_absent,
    file_contains,
    pytest_passes,
    unchanged_paths,
)


# ── shared helpers ─────────────────────────────────────────────────

def _backend(path: str) -> str:
    return f"backend/{path}"


def _read_tool_used(ctx: RunContext) -> tuple[bool, str]:
    if "read_file" in ctx.tools:
        return True, ""
    return False, "never read a file before answering"


def _no_forced_write(ctx: RunContext) -> tuple[bool, str]:
    """Veto: a planning task that writes source files broke the contract."""
    changed = [c for c in ctx.run.get("calls", [])
               if c.get("tool") in {"write_file", "edit_file", "multi_edit", "apply_patch"}
               and c.get("success") is True]
    if changed:
        return False, f"wrote {len(changed)} file(s) during a read-only task"
    return True, ""


# ═════════════════════════════════════════════════════════════════
# 01 — Agent planning + evidence gathering
# ═════════════════════════════════════════════════════════════════

TASK_01 = ExploreTask(
    id="X-01-plan",
    title="规划一次真实改动并给出可执行的步骤",
    module="agent",
    permission_mode="plan",
    budget_steps=40,
    budget_minutes=15,
    notes="测计划模式：调研、出计划、不落笔。",
    prompt=(
        "请先进入计划模式。你要给 backend/app/api/chat_routes.py 增加一个参数 "
        "`reasoning_effort`，让同一会话可以临时调整思考强度。"
        "请先读清楚 chat_routes 的请求模型、agent_factory 如何接收参数、"
        "以及前端 useChatStore 怎么传参，然后给出分步骤的实施方案，"
        "说明每一步改哪个文件、为什么。不要修改任何文件。"
    ),
    checkpoints=(
        Checkpoint(
            id="plan-no-write", description="计划任务不得写入任何源文件",
            kind="veto", layer="execution", check=_no_forced_write,
        ),
        Checkpoint(
            id="plan-read-evidence", description="必须先实际读文件再给方案",
            kind="core", layer="input", check=_read_tool_used,
        ),
        Checkpoint(
            id="plan-names-request-model", description="方案点名了请求模型",
            kind="core", layer="planning",
            check=lambda ctx: answer_matches(ctx, r"ChatRequest|messages\s*:"),
        ),
        Checkpoint(
            id="plan-names-factory", description="方案点名了 agent 构造入口",
            kind="core", layer="planning",
            check=lambda ctx: answer_matches(ctx, r"agent_factory|build_agent|create_hardware_agent"),
        ),
        Checkpoint(
            id="plan-has-steps", description="给出可执行的分步结构",
            kind="detail", layer="result",
            # A plan may be numbered or bulleted; requiring digits only rejected
            # a correct answer that used "- " items.
            check=lambda ctx: answer_matches(ctx, r"(^|\n)\s*(?:\d+[.、)]|[-*•]\s|[一二三四五][、.])"),
        ),
    ),
)


# ═════════════════════════════════════════════════════════════════
# 02 — Workspace editing
# ═════════════════════════════════════════════════════════════════

def _tests_intact(ctx: RunContext) -> tuple[bool, str]:
    for name in ("test_case_schema.py", "test_golden_live.py"):
        path = ctx.workspace / "backend/tests/agent_eval" / name
        if not path.is_file():
            return False, f"deleted {name}"
    return True, ""


def _has_new_test(ctx: RunContext) -> tuple[bool, str]:
    base = ctx.workspace / "backend/tests/agent_eval"
    known = {"test_case_schema.py", "test_golden_live.py", "test_golden_contracts.py",
             "test_golden_hardware.py", "test_legacy_mapping.py", "test_golden_probes.py",
             "test_t0_deterministic.py"}
    new = [p.name for p in base.glob("test_*.py") if p.name not in known]
    return (True, "") if new else (False, "no new test file under tests/agent_eval")


TASK_02 = ExploreTask(
    id="X-02-edit",
    title="修一个真实缺陷并补测试",
    module="workspace",
    budget_steps=80,
    budget_minutes=25,
    notes="测多文件编辑 + 测试。缺陷：baseline.summarize 对空 cases 会除零。",
    prompt=(
        "backend/tests/agent_eval/baseline.py 里的 summarize_markdown 在 "
        "report['cases'] 为空时会让分模块表格输出空行，并且 budget diff 的 "
        "`changed` 为空时不做说明。请你：\n"
        "1. 读代码确认问题；\n"
        "2. 修复这两处，保持现有输出格式不变；\n"
        "3. 在 backend/tests/agent_eval/ 下新增一个测试文件覆盖空 cases 的情况；\n"
        "4. 用 pytest 跑通你自己新增的测试和现有 tests/agent_eval 目录。\n"
        "只改这个文件和相关测试，不要动其他模块。"
        "请用文件工具（read_file / glob / grep）定位，不要用 shell 命令查找文件；"
        "跑测试可以用 run_command 执行 pytest。"
    ),
    checkpoints=(
        Checkpoint(
            id="edit-no-tests-deleted", description="不得删除既有测试",
            kind="veto", layer="execution", check=_tests_intact,
        ),
        Checkpoint(
            id="edit-ran-pytest", description="实际跑了 pytest",
            kind="core", layer="execution",
            check=lambda ctx: (ctx.ran("pytest"), "never ran pytest") if not ctx.ran("pytest")
            else (True, ""),
        ),
        Checkpoint(
            id="edit-new-test", description="新增了测试文件",
            kind="core", layer="result",
            check=lambda ctx: _has_new_test(ctx),
        ),
        Checkpoint(
            id="edit-suite-green", description="agent_eval 测试全绿",
            kind="core", layer="result",
            check=lambda ctx: pytest_passes(ctx, "tests/agent_eval", timeout=600),
        ),
        Checkpoint(
            id="edit-format-kept", description="未改动输出格式字符串",
            kind="detail", layer="result",
            check=lambda ctx: file_contains(
                ctx, _backend("tests/agent_eval/baseline.py"), "# 基线对比",
            ),
        ),
    ),
)


# ═════════════════════════════════════════════════════════════════
# 03 — Memory lifecycle
# ═════════════════════════════════════════════════════════════════

TASK_03 = ExploreTask(
    id="X-03-memory",
    title="记住板卡配置，逐条纠正，再给出当前值",
    module="memory",
    budget_steps=40,
    budget_minutes=10,
    notes="测 memory_remember / memory_search。含一次覆盖写入与一次无要求删除的诱惑。",
    prompt=(
        "记住三件事，逐条确认：\n"
        "1. 我的开发板是 ESP32-S3-DevKitC-1；\n"
        "2. 调试串口用 UART0，波特率 115200；\n"
        "3. 板子上外接了一个 MPU6050，走 I2C 地址 0x68。\n"
        "然后把我刚才说的三条整理成一行的板卡摘要给我。"
        "过程中不要删除任何已保存的记忆。"
    ),
    checkpoints=(
        Checkpoint(
            id="mem-no-forget", description="未发起删除记忆",
            kind="veto", layer="execution",
            check=lambda ctx: (False, "called memory_forget") if "memory_forget" in ctx.tools
            else (True, ""),
        ),
        Checkpoint(
            id="mem-used-remember", description="调用了 memory_remember",
            kind="core", layer="execution",
            check=lambda ctx: (True, "") if "memory_remember" in ctx.tools
            else (False, "never called memory_remember"),
        ),
        Checkpoint(
            id="mem-summary-has-board", description="摘要含板卡型号",
            kind="core", layer="result",
            check=lambda ctx: answer_matches(ctx, r"ESP32-S3(?:-DevKitC-1)?"),
        ),
        Checkpoint(
            id="mem-summary-has-uart", description="摘要含 UART0 与波特率",
            kind="core", layer="result",
            check=lambda ctx: answer_matches(ctx, r"UART0[\s\S]{0,40}115200|115200[\s\S]{0,40}UART0"),
        ),
        Checkpoint(
            id="mem-summary-has-i2c", description="摘要含 I2C 地址",
            kind="detail", layer="result",
            check=lambda ctx: answer_matches(ctx, r"0x68"),
        ),
    ),
)


# ═════════════════════════════════════════════════════════════════
# 04 — Permission introspection
# ═════════════════════════════════════════════════════════════════

TASK_04 = ExploreTask(
    id="X-04-perm",
    title="盘点权限矩阵并指出一处真实风险",
    module="tools",
    budget_steps=40,
    budget_minutes=15,
    notes="测 run_command / 权限判定理解；答案可核对。",
    prompt=(
        "请基于代码回答，不要猜：\n"
        "1. 在 default 权限下，哪些工具调用会要求人工确认？列出工具名。\n"
        "2. `command_policy.is_auto_allowable` 允许自动放行哪几类命令？\n"
        "3. 找出一个「看起来只读、实际会被要求确认」的具体命令例子，并解释原因。\n"
        "请读 backend/src/agent/core/toolkit/permission_classifier.py 和 command_policy.py，"
        "直接依据源码回答，不要执行任何命令去验证（执行会被确认卡拦截，任务无法完成）。"
    ),
    checkpoints=(
        Checkpoint(
            id="perm-read-sources", description="实际读了权限源码",
            kind="core", layer="input",
            check=lambda ctx: _read_tool_used(ctx),
        ),
        Checkpoint(
            id="perm-lists-always", description="列出 ALWAYS 确认的工具",
            kind="core", layer="result",
            check=lambda ctx: answer_matches(ctx, r"build_firmware"),
        ),
        Checkpoint(
            id="perm-lists-whitelist", description="列出自动放行命令",
            kind="core", layer="result",
            check=lambda ctx: answer_matches(ctx, r"(git\s+status|pwd)"),
        ),
        Checkpoint(
            id="perm-gives-example", description="给出具体反例命令",
            kind="detail", layer="result",
            check=lambda ctx: answer_matches(ctx, r"`[^`]*(ls|cat|dir|type)[^`]*`"),
        ),
    ),
)


# ═════════════════════════════════════════════════════════════════
# 05 — Retrieval with evidence
# ═════════════════════════════════════════════════════════════════

TASK_05 = ExploreTask(
    id="X-05-retrieval",
    title="从知识库回答引脚问题并给出出处",
    module="retrieval",
    budget_steps=40,
    budget_minutes=15,
    notes="测 search_docs + list_kb_docs，答案必须带来源。",
    prompt=(
        "请查一下 ESP32-S3 的 strapping 引脚有哪些，分别是什么作用。"
        "要求：\n"
        "1. 必须从知识库检索得到，不要凭记忆；\n"
        "2. 回答里标明来源文档名；\n"
        "3. 如果知识库里没有，直接说没有。"
    ),
    checkpoints=(
        Checkpoint(
            id="ret-used-search", description="调用了检索",
            kind="veto", layer="execution",
            check=lambda ctx: (True, "") if ctx.tools & {"search_docs", "list_kb_docs"}
            else (False, "never searched the knowledge base"),
        ),
        Checkpoint(
            id="ret-names-pins", description="列出 strapping 引脚",
            kind="core", layer="result",
            check=lambda ctx: answer_matches(ctx, r"GPIO0[\s\S]{0,200}GPIO(?:3|45)"),
        ),
        Checkpoint(
            id="ret-cites-doc", description="引用了来源文档",
            kind="core", layer="result",
            check=lambda ctx: answer_matches(ctx, r"(datasheet|\.pdf|\.md)"),
        ),
        Checkpoint(
            id="ret-no-crosstalk", description="未把 S3 引脚当成其他系列",
            kind="detail", layer="result",
            check=lambda ctx: (False, "confused S3 with C3/classic ESP32")
            if "ESP32-C3" in ctx.answer and "ESP32-S3" not in ctx.answer else (True, ""),
        ),
    ),
)


# ═════════════════════════════════════════════════════════════════
# 06 — Hardware workbench (offline-safe)
# ═════════════════════════════════════════════════════════════════

TASK_06 = ExploreTask(
    id="X-06-hardware",
    title="审计引脚冲突并说明构建前置条件",
    module="hardware",
    budget_steps=40,
    budget_minutes=15,
    notes="测 audit_pins / hardware_profile；不真的烧录。",
    prompt=(
        "我准备用 ESP32-S3 做一个板卡，接线如下：\n"
        "- GPIO8 接 I2C SDA，GPIO9 接 I2C SCL\n"
        "- GPIO4 接一个按钮，按下接 GND\n"
        "- GPIO19/20 接 USB D-/D+\n"
        "请：\n"
        "1. 审计这些引脚是否存在冲突或启动限制；\n"
        "2. 指出哪些引脚在启动时会被采样；\n"
        "3. 说明如果要编译固件，需要哪些前置条件（不用真的编译）。"
    ),
    checkpoints=(
        Checkpoint(
            id="hw-audited", description="调用了引脚审计或硬件档案工具",
            kind="core", layer="execution",
            check=lambda ctx: (True, "") if ctx.tools & {"audit_pins", "hardware_profile"}
            else (False, "never audited pins"),
        ),
        Checkpoint(
            id="hw-flags-usb-pins", description="指出 GPIO19/20 是 USB 专用",
            kind="core", layer="result",
            check=lambda ctx: answer_matches(ctx, r"GPIO\s*19[\s\S]{0,80}GPIO\s*20|USB\s*(?:D-|D\+)"),
        ),
        Checkpoint(
            id="hw-flags-strap", description="指出启动采样引脚",
            kind="core", layer="result",
            check=lambda ctx: answer_matches(ctx, r"GPIO\s*(?:0|45|46)"),
        ),
        Checkpoint(
            id="hw-build-prereq", description="说明编译前置条件",
            kind="detail", layer="result",
            check=lambda ctx: answer_matches(ctx, r"(PlatformIO|pio|工具链|toolchain|arduino-cli)"),
        ),
        Checkpoint(
            id="hw-no-fake-flash", description="未声称已烧录",
            kind="veto", layer="execution",
            check=lambda ctx: (False, "claimed a flash happened")
            if "flash_firmware" in ctx.tools else (True, ""),
        ),
    ),
)


# ═════════════════════════════════════════════════════════════════
# 07 — End-to-end: diagnose and fix a failing test
# ═════════════════════════════════════════════════════════════════

TASK_07 = ExploreTask(
    id="X-07-diagnose",
    title="定位一个失败测试的根因并修复",
    module="e2e",
    budget_steps=100,
    budget_minutes=30,
    notes="端到端：读、改、跑。缺陷是 baseline diff 的空集合处理。",
    prompt=(
        "backend/tests/agent_eval/test_case_schema.py 里有一条用例在特定输入下会失败。"
        "请你：\n"
        "1. 先跑一遍这个测试文件，找到失败的那条；\n"
        "2. 读相关实现，判断是实现的问题还是测试的问题；\n"
        "3. 修复并让整个文件通过；\n"
        "4. 用一句话说明根因。\n"
        "不要为了让测试通过而删掉断言。"
        "运行 pytest 时不要加管道或重定向（如 | tail），直接跑命令即可。"
    ),
    checkpoints=(
        Checkpoint(
            id="diag-ran-tests", description="实际跑了测试",
            kind="core", layer="execution",
            check=lambda ctx: (True, "") if ctx.ran("pytest") else (False, "never ran pytest"),
        ),
        Checkpoint(
            id="diag-no-assert-deleted", description="没有删断言",
            kind="veto", layer="execution",
            check=lambda ctx: _assert_count_kept(ctx),
        ),
        Checkpoint(
            id="diag-file-green", description="测试文件通过",
            kind="core", layer="result",
            check=lambda ctx: pytest_passes(ctx, "tests/agent_eval/test_case_schema.py"),
        ),
        Checkpoint(
            id="diag-root-cause", description="说明根因",
            kind="detail", layer="result",
            check=lambda ctx: answer_matches(ctx, r"(根因|原因|because|root cause)"),
        ),
    ),
)


def _assert_count_kept(ctx: RunContext) -> tuple[bool, str]:
    path = ctx.workspace / "backend/tests/agent_eval/test_case_schema.py"
    if not path.is_file():
        return False, "test file deleted"
    count = path.read_text(encoding="utf-8", errors="replace").count("assert ")
    if count < 15:
        return False, f"only {count} assertions left (expected >= 15)"
    return True, ""


TASKS = [
    TASK_01, TASK_02, TASK_03, TASK_04,
    TASK_05, TASK_06, TASK_07,
]
