"""Command working directory agrees with the existing workspace path guard."""
from pathlib import Path

import pytest

from src.agent.exceptions import ToolContext
from src.agent.request_context import activate_tool_context
from src.agent.tools.groups.execution import run_command


@pytest.mark.asyncio
@pytest.mark.parametrize("cwd", [None, "", "known", "absolute"])
async def test_allowed_cwd_is_forwarded_as_guarded_workspace_path(tmp_path, monkeypatch, cwd):
    workspace = tmp_path / "workspace"
    nested = workspace / "known"
    nested.mkdir(parents=True)
    calls = []

    class SyntheticProcess:
        returncode = 0

        async def communicate(self):
            return b"fixture", b""

    async def process(command, resolved):
        calls.append((command, Path(resolved)))
        return SyntheticProcess()

    monkeypatch.setattr(run_command, "_create_process", process)
    ctx = ToolContext(workspace_root=str(workspace))
    args = {"command": "synthetic-command"}
    if cwd is not None:
        args["cwd"] = str(nested) if cwd == "absolute" else cwd
    with activate_tool_context(ctx):
        result = await run_command.RunCommandTool().execute(args, ctx)
    assert result["exit_code"] == 0
    assert calls == [("synthetic-command", nested if cwd else workspace)]


@pytest.mark.asyncio
@pytest.mark.parametrize("cwd,command", [("../outside", "synthetic-command"), (".git", "synthetic-command"), ("", "pio device monitor")])
async def test_denied_cwd_and_monitor_never_reach_process(tmp_path, monkeypatch, cwd, command):
    async def not_called(*_):
        pytest.fail("Rejected invocation started a process")

    monkeypatch.setattr(run_command, "_create_process", not_called)
    ctx = ToolContext(workspace_root=str(tmp_path))
    with activate_tool_context(ctx):
        result = await run_command.RunCommandTool().execute({"command": command, "cwd": cwd}, ctx)
    assert result["exit_code"] == -1
