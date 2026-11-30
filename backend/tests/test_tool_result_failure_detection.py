"""A tool result that reports failure must not become success=true.

Before this guard the router wrapped every non-raising result in
``success=True``, so ``read_file`` on a missing path returned
``{"output": "Error: file not found: ..."}`` as a success. The agent then
believed the read worked, which the 03-CHAIN-03 golden case exposed.
"""
from __future__ import annotations

import pytest

from src.agent.core.toolkit.tool_router import _result_reports_failure


@pytest.mark.parametrize(
    "result",
    [
        {"output": "Error: file not found: /tmp/x"},
        {"output": "Error: permission denied: /tmp/x"},
        {"output": "Error reading file: disk"},
        {"error": "fetch failed"},
        {"error": {"code": "TIMEOUT"}},
        {"success": False, "output": ""},
    ],
)
def test_failure_shapes_are_detected(result: dict):
    assert _result_reports_failure(result) is not None


@pytest.mark.parametrize(
    "result",
    [
        {"output": "file contents"},
        {"output": ""},
        {"output": "Error handling notes"},  # prose, not an error prefix
        {"success": True, "output": "ok"},
        {},
    ],
)
def test_success_shapes_are_not_flagged(result: dict):
    assert _result_reports_failure(result) is None


def test_error_string_is_preserved_in_code():
    assert _result_reports_failure({"output": "Error: file not found: a"}) == "file not found: a"
