"""A-3: system prompt must steer exploration to file tools, not run_command.

The defect: the agent reached for ``run_command`` (pwd / Get-ChildItem / ls) to
explore the workspace even when list_files/glob/grep/read_file could do the
job, which bypasses diff preview, permission gating and the path guard, and
made A06/F07 fail. These checks pin the guidance that prevents the relapse.
"""
from __future__ import annotations

from src.agent import prompts


def test_prompt_forbids_shell_for_filesystem_exploration():
    body = prompts._SYSTEM_PROMPT_BODY
    assert "探查文件系统一律用文件工具" in body
    # Names the concrete tools the model should reach for instead.
    for tool in ("list_files", "glob", "grep", "read_file"):
        assert tool in body


def test_prompt_tells_model_to_edit_directly_without_shell_probe():
    body = prompts._SYSTEM_PROMPT_BODY
    assert "不要先跑 shell 去列目录或确认环境" in body
    # The existing write-via-file-tool rule must remain intact.
    assert "写文件必须用 write_file / edit_file" in body


def test_revised_task_uses_current_user_scope_without_changing_permission_mode():
    prompt = prompts.build_system_prompt()
    boundary = prompt.split("## 当前任务边界\n", 1)[1].split("\n## ", 1)[0]
    assert "只处理新改动" in boundary
    assert "旧提案的暂缓和授权都不沿用" in boundary
    assert "计划模式、文件范围和逐项确认约束，不自动切换模式" in boundary


def test_project_sources_and_output_contract_precede_optional_tools_and_style():
    prompt = prompts.build_system_prompt()
    boundary = prompt.split("## 当前任务边界\n", 1)[1].split("\n## ", 1)[0]
    assert "若足够完成任务，不额外查知识库、联网" in boundary
    assert "模拟数据不是通用硬件规格" in boundary
    assert "最终答案只交付请求的内容" in boundary
    assert "不得省略必要的安全提示、授权确认或事实不确定性" in boundary
    assert prompt.index("## 当前任务边界") < prompt.index("## 工具策略")
    assert "用户未要求只返回指定内容时，边做边说" in prompt


def test_git_automation_is_limited_to_confirmed_in_scope_repositories():
    prompt = prompts.build_system_prompt()
    git_policy = prompt.split("### Git 版本控制", 1)[1].split("\n### ", 1)[0]
    assert "仓库未确认时照常用文件工具完成编辑和读回，不调用 Git" in git_policy
    assert git_policy.index("已确认当前工作区属于相关 Git 仓库") < git_policy.index("git status --short --branch")
    assert "按路径提交" in git_policy
    assert "必须先征得用户明确同意" in git_policy
