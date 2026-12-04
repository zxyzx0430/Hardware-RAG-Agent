"""A-2: a project's own settings.json must be usable, secrets must stay blocked.

The defect: ``settings.json`` was a blanket deny pattern in both the agent path
guard and the explorer security list, so a legitimate workspace file (baud
config, tool options) was hidden from read/write/glob/grep. The backend keeps
its own credentials in .env / keys_store / .enc_key, and IDE-owned copies are
still blocked via the .vscode / .idea directory patterns, so the bare name is
safe to allow.
"""
from __future__ import annotations

import pytest

from src.agent import path_guard
from src.agent.path_guard import is_path_allowed_for_tree, validate_path
from src.explorer import security as explorer_security


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    """Bind a temp dir as the active workspace root + only allowed dir."""
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setattr(path_guard, "active_workspace_root", lambda: root)
    monkeypatch.setattr(path_guard, "ALLOWED_DIRS", (root,))
    return root


def test_project_settings_json_is_readable_and_writable(workspace):
    target = workspace / "settings.json"
    target.write_text('{"baud": 9600}', encoding="utf-8")
    assert validate_path(str(target), is_write=False)[0] is True
    assert validate_path(str(target), is_write=True)[0] is True
    assert is_path_allowed_for_tree(str(target)) is True


def test_ide_owned_settings_json_is_still_blocked(workspace):
    vscode = workspace / ".vscode"
    vscode.mkdir()
    target = vscode / "settings.json"
    target.write_text("{}", encoding="utf-8")
    ok, reason = validate_path(str(target), is_write=False)
    assert ok is False
    assert "deny pattern" in reason


@pytest.mark.parametrize(
    "name",
    [".env", ".env.local", ".enc_key", "keys_store.json", "server.key", "id_rsa"],
)
def test_real_secrets_remain_denied(workspace, name):
    target = workspace / name
    target.write_text("secret", encoding="utf-8")
    ok, reason = validate_path(str(target), is_write=False)
    assert ok is False
    assert "deny pattern" in reason


def test_explorer_allows_project_settings_but_blocks_ide_copy():
    # Explorer matching works on path components; settings.json is no longer
    # denied by name, while .vscode remains a denied component.
    assert explorer_security.is_denied_component("settings.json") is False
    assert explorer_security.is_denied_component(".vscode") is True
    assert explorer_security.is_denied_component(".env.local") is True
