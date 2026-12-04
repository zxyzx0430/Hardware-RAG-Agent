"""L1 command policy checks through the production permission classifier.

No command is executed. Both interactive modes must use the same HIGH-risk
run_command policy; yolo deliberately has different behavior.
"""
import pytest

from src.agent.core.toolkit.permission_classifier import ALLOW, ASK, PermissionClassifier
from src.agent.exceptions import ToolContext
from src.agent.tools.groups.execution.run_command import RunCommandTool


def decision(command, mode):
    return PermissionClassifier().check(
        RunCommandTool(), {"command": command}, ToolContext(permission_mode=mode)
    )


@pytest.mark.parametrize("mode", ["default", "bypassPermissions"])
@pytest.mark.parametrize("command", ["pwd", "git status --short", "git diff --stat"])
def test_allowlisted_command_is_allowed_by_permission_classifier(command, mode):
    assert decision(command, mode) == ALLOW


@pytest.mark.parametrize("mode", ["default", "bypassPermissions"])
@pytest.mark.parametrize("command", [
    "echo safe; Remove-Item important.txt",
    "git status && Remove-Item important.txt",
    "echo safe | Out-File important.txt",
    "echo safe > important.txt",
    "git diff`nRemove-Item important.txt",
    "echo safe`nRemove-Item important.txt",
    "echo $(Remove-Item important.txt)",
    "git status && git diff",
    "echo safe; pwd",
    "git status; Remove-Item important.txt",
    "git status\nRemove-Item important.txt",
    "git add src/a.ts; git push",
    'git commit -m "fix: x" -- src/a.ts && git push',
])
def test_compound_or_shell_control_command_requires_confirmation(command, mode):
    assert decision(command, mode) == ASK


@pytest.mark.parametrize("mode", ["default", "bypassPermissions"])
@pytest.mark.parametrize("command", [
    "git diff --output=changes.txt",
    'git diff "--output=changes.txt"',
    "git diff -o changes.txt",
    "git diff '-o changes.txt'",
    "git diff --out=changes.txt",
    'git diff "--ou=changes.txt"',
    "git show --o changes.txt",
    "git log --output changes.txt",
    "git show --ext-diff",
    "git show --ext-dif",
    "git diff --textconv",
    "git diff --textc",
])
def test_git_output_or_helper_option_requires_confirmation(command, mode):
    assert decision(command, mode) == ASK
