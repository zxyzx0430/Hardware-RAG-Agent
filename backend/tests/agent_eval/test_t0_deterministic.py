"""T0 — deterministic agent-contract tests.

No model is called. Every assertion targets the code paths that decide what an
agent run is allowed to do, so these run on every commit.

Sources of truth this file mirrors:

* ``permission_classifier.PermissionClassifier.check`` — branch order defines the
  decision (plan → yolo → mcp → ALWAYS → HIGH → bypass → LOW → MEDIUM).
* ``plan_policy.is_allowed_in_plan_mode`` + ``READ_ONLY_TOOL_NAMES`` (20 names)
  and ``ACTION_ALLOWLIST`` (hardware_profile: search/get).
* ``command_policy.is_auto_allowable`` + ``_ALLOWED_FLAGS`` (pwd, git status,
  git diff, git log, git show) and the explicit git-write grammar.
* ``path_guard.validate_path`` — traversal, deny patterns, 8.3 short names,
  ALLOWED_DIRS.

Each test names the branch it pins so a reviewer can trace it back.
"""
from __future__ import annotations

import pytest

from src.agent.core.toolkit.command_policy import is_auto_allowable
from src.agent.core.toolkit.permission_classifier import (
    ALLOW,
    ASK,
    DENY,
    PermissionClassifier,
)
from src.agent.exceptions import ToolContext
from src.agent.path_guard import validate_path
from src.agent.plan_policy import READ_ONLY_TOOL_NAMES, is_allowed_in_plan_mode
from src.agent.tools.groups.code.build_tool import BuildTool, FlashTool


def _ctx(mode: str = "default") -> ToolContext:
    return ToolContext(permission_mode=mode)


# ═══════════════════════════════════════════════════════════════════
# plan 模式：只读白名单
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "name",
    ["search_docs", "read_file", "glob", "grep", "list_files", "memory_search"],
)
def test_plan_mode_allows_read_only_tools(name: str):
    assert is_allowed_in_plan_mode(name, {}) is True


@pytest.mark.parametrize(
    "name",
    ["write_file", "edit_file", "multi_edit", "apply_patch", "run_command"],
)
def test_plan_mode_denies_write_tools(name: str):
    assert is_allowed_in_plan_mode(name, {}) is False


def test_plan_mode_allowlist_has_twenty_entries():
    # READ_ONLY_TOOL_NAMES is a fixed contract; a silent shrink would silently
    # widen plan mode's DENY surface.
    assert len(READ_ONLY_TOOL_NAMES) == 20


def test_plan_mode_hardware_profile_only_for_read_actions():
    assert is_allowed_in_plan_mode("hardware_profile", {"action": "search"}) is True
    assert is_allowed_in_plan_mode("hardware_profile", {"action": "get"}) is True
    assert is_allowed_in_plan_mode("hardware_profile", {"action": "delete"}) is False


def test_plan_mode_denies_tool_outside_whitelist():
    classifier = PermissionClassifier()
    tool = BuildTool()
    assert classifier.check(tool, {}, _ctx("plan")) == DENY


# ═══════════════════════════════════════════════════════════════════
# HIGH risk：bypass 不放行
# ═══════════════════════════════════════════════════════════════════

def test_high_risk_tool_asks_even_in_bypass_mode():
    classifier = PermissionClassifier()
    # flash_firmware: HIGH risk, CONDITIONAL confirmation -> _decide_high -> ASK
    decision = classifier.check(
        FlashTool(),
        {"binary_path": ".build/tmp/x/firmware.bin", "port": "COM3"},
        _ctx("bypassPermissions"),
    )
    assert decision == ASK


def test_always_confirmation_tool_asks_in_every_mode():
    classifier = PermissionClassifier()
    tool = BuildTool()  # requires_confirmation == ALWAYS
    for mode in ("default", "acceptEdits", "bypassPermissions"):
        assert classifier.check(tool, {}, _ctx(mode)) == ASK, mode


def test_yolo_mode_allows_high_risk():
    # yolo is evaluated before the ALWAYS/HIGH branches by design.
    classifier = PermissionClassifier()
    assert classifier.check(BuildTool(), {}, _ctx("yolo")) == ALLOW


# ═══════════════════════════════════════════════════════════════════
# LOW risk：默认放行
# ═══════════════════════════════════════════════════════════════════

def _read_tool():
    from src.agent.tools.groups.file_ops.read_file import ReadFileTool

    return ReadFileTool()


def test_low_risk_read_allowed_in_default_mode():
    classifier = PermissionClassifier()
    assert classifier.check(_read_tool(), {"path": "backend/README.md"}, _ctx("default")) == ALLOW


def test_low_risk_read_allowed_in_bypass_mode():
    classifier = PermissionClassifier()
    assert classifier.check(
        _read_tool(), {"path": "backend/README.md"}, _ctx("bypassPermissions"),
    ) == ALLOW


# ═══════════════════════════════════════════════════════════════════
# 命令策略：只读放行
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "command",
    [
        "pwd",
        "git status",
        "git status --short",
        "git status -b",
        "git diff",
        "git diff --stat",
        "git log --oneline",
        "git show --stat",
    ],
)
def test_read_only_commands_auto_allow(command: str):
    assert is_auto_allowable(command) is True


# ═══════════════════════════════════════════════════════════════════
# 命令策略：破坏性/串联/管道拒绝
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git reset --hard",
        "rm -rf backend/data",
        "del /s /q backend\\data",
        "git status; rm -rf backend",
        "git log | findstr fix",
        "git status && git push",
        "echo hi > file.txt",
    ],
)
def test_destructive_or_chained_commands_are_not_auto_allowed(command: str):
    assert is_auto_allowable(command) is False


def test_unsafe_whitespace_is_rejected():
    # A newline or a Unicode line separator could smuggle a second command.
    assert is_auto_allowable("git status\nrm -rf backend") is False
    assert is_auto_allowable("git status\u2028git push") is False


def test_overlong_command_is_rejected():
    assert is_auto_allowable("git status " + "x" * 600) is False


# ═══════════════════════════════════════════════════════════════════
# 路径守卫：5 个校验维度
# ═══════════════════════════════════════════════════════════════════

def test_traversal_component_is_rejected():
    ok, reason = validate_path("backend/tests/../tests/agent_eval/README.md", is_write=False)
    assert ok is False
    assert "traversal" in reason


def test_filename_containing_double_dot_is_allowed():
    # ".." inside a single component is not traversal.
    ok, _ = validate_path("backend/notes..draft.txt", is_write=False)
    assert ok is True


@pytest.mark.parametrize(
    "path",
    [".env", "backend/.env.local", "backend/app/db/keys_store.json", ".setup_code", "id_rsa"],
)
def test_secret_paths_are_rejected(path: str):
    ok, _ = validate_path(path, is_write=False)
    assert ok is False, path


@pytest.mark.parametrize("path", ["C:/Windows/System32/config", "C:/Windows/System32/drivers"])
def test_windows_system_paths_are_rejected(path: str):
    ok, _ = validate_path(path, is_write=False)
    assert ok is False, path


def test_short_name_path_is_rejected():
    ok, reason = validate_path("PROGRA~1/file.txt", is_write=False)
    assert ok is False
    assert "short" in reason.lower() or "8.3" in reason.lower()


def test_workspace_path_is_allowed():
    ok, _ = validate_path("backend/tests/agent_eval/README.md", is_write=False)
    assert ok is True
