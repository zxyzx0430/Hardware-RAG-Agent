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
