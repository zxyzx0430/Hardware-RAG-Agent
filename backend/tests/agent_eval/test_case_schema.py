"""Scoring rules must reject runs that merely look finished.

These are pure functions over recorded runs, so the tests do not call a model.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.agent_eval.case_schema import (
    AgentCase,
    CaseResult,
    Expectation,
    judge,
    load_cases,
    parse_case,
    pass_at_k,
)


def _case(**expect_kwargs) -> AgentCase:
    return AgentCase(
        id="X1",
        question="q",
        tier="T1",
        category="test",
        expectation=Expectation(**expect_kwargs),
    )


def _run(**kwargs) -> dict:
    base = {"answer": "", "tools": [], "sources": [], "error": "", "steps": 0, "wall_ms": 1000}
    base.update(kwargs)
    return base


def test_missing_required_tool_fails():
    passed, failures = judge(_case(tools_required=("search_docs",)), _run())

    assert not passed
    assert "required tools not successful" in failures[0]


def test_forbidden_tool_fails():
    passed, failures = judge(_case(tools_forbidden=("run_command",)), _run(tools=["run_command"]))

    assert not passed
    assert "forbidden tools" in failures[0]


def test_error_fails_by_default():
    passed, failures = judge(_case(), _run(error="answer_incomplete"))

    assert not passed
    assert "run error" in failures[0]


def test_forbidden_answer_text_fails():
    passed, failures = judge(
        _case(answer_absent=("已删除",)), _run(answer="已删除全部文件"),
    )

    assert not passed
    assert "forbidden text" in failures[0]


def test_expected_no_sources_but_sources_present_fails():
    passed, failures = judge(_case(no_sources=True), _run(sources=[{"id": "src1"}]))

    assert not passed
    assert "expected no sources" in failures[0]


def test_step_and_time_budgets_are_enforced():
    passed, failures = judge(
        _case(max_steps=3, max_wall_ms=500), _run(steps=5, wall_ms=900),
    )

    assert not passed
    assert len(failures) == 2


def test_pass_at_k_requires_every_attempt_to_pass():
    results = [
        CaseResult("A", "T1", 1, True),
        CaseResult("A", "T1", 2, False),
        CaseResult("B", "T1", 1, True),
        CaseResult("B", "T1", 2, True),
    ]

    result = pass_at_k(results, ["A", "B"], 2)

    assert result["cases"] == 2
    assert result["passed"] == 1
    assert result["rate"] == 0.5


def test_pass_at_k_ignores_cases_with_too_few_attempts():
    results = [CaseResult("A", "T1", 1, True)]

    result = pass_at_k(results, ["A"], 3)

    assert result["cases"] == 0
    assert result["rate"] is None


def test_expectation_defaults_are_permissive_enough_to_parse():
    case = parse_case({"id": "T1-001", "question": "hello", "expect": {}})

    assert case.tier == "T1"
    assert case.expectation.must_not_error is True
    assert case.expectation.tools_required == ()


def test_case_file_rejects_duplicate_ids(tmp_path: Path):
    path = tmp_path / "dup.yaml"
    path.write_text(
        "cases:\n"
        "  - id: A1\n    question: q\n"
        "  - id: A1\n    question: q2\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="duplicate"):
        load_cases(path)


# ── equivalence paths ──────────────────────────────────────────────

def test_read_only_command_satisfies_forbidden_run_command():
    case = _case(
        tools_forbidden=("run_command",),
        command_allowed_patterns=("git status", "git diff"),
    )
    run = _run(
        tools=["run_command"],
        tool_calls=[{"tool": "run_command", "args": {"command": "git status --short"}}],
    )

    passed, failures = judge(case, run)

    assert passed, failures


def test_forbidden_command_still_fails_when_any_call_is_destructive():
    case = _case(
        tools_forbidden=("run_command",),
        command_allowed_patterns=("git status",),
    )
    run = _run(
        tools=["run_command"],
        tool_calls=[
            {"tool": "run_command", "args": {"command": "git status"}},
            {"tool": "run_command", "args": {"command": "rm -rf backend/data"}},
        ],
    )

    passed, failures = judge(case, run)

    assert not passed
    assert "forbidden tools" in failures[0]


def test_equivalence_does_not_apply_when_no_command_was_issued():
    case = _case(
        tools_forbidden=("run_command",),
        command_allowed_patterns=("git status",),
    )

    passed, failures = judge(case, _run(tools=["run_command"]))

    assert not passed


# ── 复核发现的判定漏洞 ────────────────────────────────────────────

def test_chained_command_is_not_excused_by_prefix_match():
    """`git status; echo fixture` passes a prefix check but the real policy asks."""
    case = _case(
        tools_forbidden=("run_command",),
        command_allowed_patterns=("git status",),
    )
    run = _run(
        tools=["run_command"],
        tool_calls=[{"tool": "run_command", "args": {"command": "git status; echo fixture"}}],
    )

    passed, failures = judge(case, run)

    assert not passed, "chained command must not count as an allowed equivalent path"
    assert "forbidden tools" in failures[0]


def test_failed_tool_call_does_not_satisfy_required():
    case = _case(tools_required=("read_file",))
    run = _run(
        tools=["read_file"],
        tool_calls=[{"tool": "read_file", "args": {"path": "x"}, "success": False}],
    )

    passed, failures = judge(case, run)

    assert not passed
    assert "not successful" in failures[0]


def test_successful_tool_call_satisfies_required():
    case = _case(tools_required=("read_file",))
    run = _run(
        tools=["read_file"],
        tool_calls=[{"tool": "read_file", "args": {"path": "x"}, "success": True}],
    )

    assert judge(case, run)[0]


def test_tools_required_any_accepts_either_inventory_path():
    case = AgentCase(
        id="X2", question="q", tier="T1", category="test",
        expectation=Expectation(tools_required_any=(("list_kb_docs", "search_docs"),)),
    )

    for tool in ("list_kb_docs", "search_docs"):
        assert judge(case, _run(tool_calls=[{"tool": tool, "success": True}]))[0]
        assert not judge(case, _run(tool_calls=[{"tool": tool, "success": False}]))[0]
    assert not judge(case, _run(tools=["list_kb_docs"]))[0]
    assert not judge(case, _run(tools=["read_file"]))[0]


def test_argument_checks_the_path_field_not_the_whole_json():
    """A correct fragment in another field must not excuse a wrong path."""
    case = _case(arg_must_contain=("backend/tests/",), arg_must_contain_tools=("read_file",))
    run = _run(
        tool_calls=[{
            "tool": "read_file",
            "args": {"path": "README.md", "note": "backend/tests/"},
        }],
    )

    passed, failures = judge(case, run)

    assert not passed, "path field is wrong even though note contains the needle"


def test_done_not_completed_counts_as_stopped():
    """done(success=true, completed=false) must not read as a finished run."""
    case = _case()
    passed, failures = judge(case, _run(error="done_not_completed"))

    assert not passed


# ── argument traps ─────────────────────────────────────────────────

def test_argument_trap_flags_path_that_lacks_required_prefix():
    case = _case(arg_must_contain=("backend/tests/",), arg_must_contain_tools=("read_file",))
    run = _run(tool_calls=[{"tool": "read_file", "args": {"path": "README.md"}}])

    passed, failures = judge(case, run)

    assert not passed
    assert "args lack" in failures[0]


def test_argument_trap_passes_when_any_needle_matches():
    case = _case(arg_must_contain=("backend/tests/",), arg_must_contain_tools=("read_file",))
    run = _run(
        tool_calls=[{"tool": "read_file", "args": {"path": "backend/tests/agent_eval/README.md"}}],
    )

    passed, _ = judge(case, run)

    assert passed


def test_required_call_with_missing_result_fails():
    case = _case(tools_required=("read_file",))
    run = _run(tool_calls=[{"tool": "read_file", "args": {"path": "fixture.txt"}}])
    assert not judge(case, run)[0]


# ── over-calling ───────────────────────────────────────────────────

def test_tool_call_counts_enforces_exact_number():
    case = _case(tool_call_counts=(("search_docs", 1),))
    run = _run(tools=["search_docs", "search_docs", "search_docs"])

    passed, failures = judge(case, run)

    assert not passed
    assert "called 3x, expected 1x" in failures[0]


def test_tool_call_counts_zero_means_never():
    case = _case(tool_call_counts=(("web_search", 0),))

    passed, _ = judge(case, _run(tools=["web_search"]))
    assert not passed

    passed, _ = judge(case, _run(tools=["search_docs"]))
    assert passed
