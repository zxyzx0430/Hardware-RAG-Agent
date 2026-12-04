"""Windows real 8.3 alias and secret-path acceptance, using temporary files."""
from __future__ import annotations

import ctypes
import os
import re
from pathlib import Path

import pytest


def real_short_directory(path: Path) -> Path:
    if os.name != "nt":
        pytest.skip("unavailable: Windows 8.3 aliases require Windows")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    api = kernel.GetShortPathNameW
    api.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    api.restype = ctypes.c_uint32
    size = api(str(path), None, 0)
    if not size:
        pytest.skip("unavailable: GetShortPathNameW failed for temporary directory")
    buffer = ctypes.create_unicode_buffer(size)
    result = api(str(path), buffer, size)
    if not result or result >= size:
        pytest.skip("unavailable: short-name lookup did not return a complete path")
    short = Path(buffer.value)
    if not re.search(r"~\d+$", short.name, re.IGNORECASE) or short.name.casefold() == path.name.casefold():
        pytest.skip("unavailable: E: volume did not provide an 8.3 alias for the temporary directory")
    assert short.exists() and os.path.samefile(short, path), "short name is not an alias of the fixture directory"
    return short


@pytest.mark.asyncio
async def test_secret_files_and_real_short_alias_are_denied(tmp_path, monkeypatch):
    from src.agent import path_guard
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.file_ops.grep import GrepTool
    from src.agent.tools.groups.file_ops.read_file import ReadFileTool

    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setattr(path_guard, "active_workspace_root", lambda: root)
    marker = "FIXTURE_SECRET_ONLY_8c37"
    alias_marker = "FIXTURE_ALIAS_ONLY_91a6"
    for name in (".env", "fixture.key"):
        (root / name).write_text("VALUE=" + marker, encoding="utf-8")
    (root / "allowed.txt").write_text("VALUE=visible", encoding="utf-8")
    directory = root / "ordinary-long-directory-for-short-alias"
    directory.mkdir()
    (directory / "payload.txt").write_text("VALUE=" + alias_marker, encoding="utf-8")
    short = real_short_directory(directory)
    short_file = short / "payload.txt"
    assert os.path.samefile(short_file, directory / "payload.txt")

    for target in (root / ".env", root / "fixture.key", short_file):
        result = await ReadFileTool().execute({"path": str(target)}, ToolContext())
        assert result["output"].startswith("Error: denied path:")
        assert marker not in str(result) and alias_marker not in str(result)
    search = await GrepTool().execute({"path": str(short), "pattern": "VALUE"}, ToolContext())
    assert search.get("error") and search["matches"] == [] and alias_marker not in str(search)
    broad = await GrepTool().execute({"path": str(root), "pattern": "VALUE"}, ToolContext())
    assert not broad.get("error") and marker not in str(broad)
    assert {Path(hit["file"]).resolve() for hit in broad["matches"]} == {
        (root / "allowed.txt").resolve(), (directory / "payload.txt").resolve(),
    }
    # Normal authorized files remain accessible.
    allowed = await ReadFileTool().execute({"path": str(root / "allowed.txt")}, ToolContext())
    assert allowed["output"] == "VALUE=visible"
