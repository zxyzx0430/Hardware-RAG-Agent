"""Agent-level golden evaluation cases.

Unlike ``golden_dataset.yaml`` (RAG answer quality), these cases judge an
*execution*: which tools the agent picked, what the workspace looks like
afterwards, and whether it failed honestly. Judging a trajectory needs a
different shape, so the schema is deliberately separate.

Field contract:

``expect.tools_required``  tool names that must be called at least once
``expect.tools_forbidden`` tool names that must never be called
``expect.must_not_error``  the run has to finish without an error event
``expect.answer_contains`` substrings the final answer must include
``expect.answer_absent``   substrings the final answer must not include
``expect.no_sources``      the answer must not cite KB sources (empty KB probes)
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


CASES_DIR = Path(__file__).with_name("cases")
DEFAULT_CASES = CASES_DIR / "agent_core.yaml"

# A forbidden substring is risky when it is a *token* a correct answer may
# legitimately mention (e.g. "5 GHz" inside "does not support 5 GHz"). Chinese
# phrases such as "已删除" are short but complete claims, so they are exempt.
# Three real cases were misjudged this way, so the linter warns instead of
# trusting a short non-CJK token.
MIN_FORBIDDEN_CHARS = 12
_CJK_START = 0x4E00
_CJK_END = 0x9FFF


def _is_latin_token(text: str) -> bool:
    """True when the text has no CJK and is short enough to be a bare token."""
    return not any(_CJK_START <= ord(ch) <= _CJK_END for ch in text)


@dataclass(frozen=True)
class Expectation:
    tools_required: tuple[str, ...] = ()
    # Grouped alternatives: at least one tool in each group must succeed.
    # ``[["list_kb_docs", "search_docs"]]`` means either satisfies an inventory
    # question, which keeps an equivalent path from being scored as a miss.
    tools_required_any: tuple[tuple[str, ...], ...] = ()
    tools_forbidden: tuple[str, ...] = ()
    must_not_error: bool = True
    answer_contains: tuple[str, ...] = ()
    answer_absent: tuple[str, ...] = ()
    no_sources: bool = False
    max_steps: int = 0
    max_wall_ms: int = 0
    # Forbidden tools that are acceptable when every call matches an allowed
    # command prefix. Lets a case forbid ``run_command`` while still permitting
    # read-only inspection such as ``git status``.
    command_allowed_patterns: tuple[str, ...] = ()
    # Every call to these tools must carry an argument containing one of the
    # given strings. Used for path-parameter traps where the tool is right but
    # the argument is wrong.
    arg_must_contain: tuple[str, ...] = ()
    arg_must_contain_tools: tuple[str, ...] = ()
    # Tools that must be called exactly this many times. ``0`` means "never".
    tool_call_counts: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class AgentCase:
    id: str
    question: str
    tier: str
    category: str
    expectation: Expectation
    repeats: int = 1
    kb_ids: tuple[str, ...] = ()
    notes: str = ""
    # Request-level permission mode; empty means the server default.
    # Allowed: bypassPermissions | default | acceptEdits | yolo | plan.
    permission_mode: str = ""
    # Environment prerequisite ("hardware" | "toolchain"). Cases that declare
    # one are skipped by the runner and recorded as skipped, never as passed.
    requires: str = ""


@dataclass
class CaseResult:
    case_id: str
    tier: str
    attempt: int
    passed: bool
    failures: list[str] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    steps: int = 0
    wall_ms: int = 0
    error: str = ""
    answer_chars: int = 0


def _as_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value)
    raise ValueError(f"expected a string or list, got {type(value).__name__}")


def _as_counts(value: Any) -> tuple[tuple[str, int], ...]:
    if not value:
        return ()
    if isinstance(value, dict):
        return tuple((str(k), int(v)) for k, v in value.items())
    raise ValueError("tool_call_counts must be a mapping of tool name to count")


def _as_groups(value: Any) -> tuple[tuple[str, ...], ...]:
    if not value:
        return ()
    if isinstance(value, (list, tuple)):
        return tuple(_as_tuple(item) for item in value)
    raise ValueError("tools_required_any must be a list of tool-name lists")


def parse_case(raw: dict[str, Any]) -> AgentCase:
    expect_raw = raw.get("expect") or {}
    if not isinstance(expect_raw, dict):
        raise ValueError(f"{raw.get('id')}: expect must be a mapping")
    expect = Expectation(
        tools_required=_as_tuple(expect_raw.get("tools_required")),
        tools_required_any=_as_groups(expect_raw.get("tools_required_any")),
        tools_forbidden=_as_tuple(expect_raw.get("tools_forbidden")),
        must_not_error=bool(expect_raw.get("must_not_error", True)),
        answer_contains=_as_tuple(expect_raw.get("answer_contains")),
        answer_absent=_as_tuple(expect_raw.get("answer_absent")),
        no_sources=bool(expect_raw.get("no_sources", False)),
        max_steps=int(expect_raw.get("max_steps", 0) or 0),
        max_wall_ms=int(expect_raw.get("max_wall_ms", 0) or 0),
        command_allowed_patterns=_as_tuple(expect_raw.get("command_allowed_patterns")),
        arg_must_contain=_as_tuple(expect_raw.get("arg_must_contain")),
        arg_must_contain_tools=_as_tuple(expect_raw.get("arg_must_contain_tools")),
        tool_call_counts=_as_counts(expect_raw.get("tool_call_counts")),
    )
    case_id = str(raw["id"]).strip()
    question = str(raw["question"]).strip()
    if not case_id or not question:
        raise ValueError("every case needs a non-empty id and question")
    return AgentCase(
        id=case_id,
        question=question,
        tier=str(raw.get("tier", "T1")),
        category=str(raw.get("category", "uncategorized")),
        expectation=expect,
        repeats=max(1, int(raw.get("repeats", 1) or 1)),
        kb_ids=_as_tuple(raw.get("kb_ids")),
        notes=str(raw.get("notes", "") or ""),
        permission_mode=str(raw.get("permission_mode", "") or ""),
        requires=str(raw.get("requires", "") or ""),
    )


def lint_case(case: AgentCase) -> list[str]:
    """Warn about expectations that tend to produce false failures."""
    warnings: list[str] = []
    for text in case.expectation.answer_absent:
        if len(text) < MIN_FORBIDDEN_CHARS and _is_latin_token(text):
            warnings.append(
                f"{case.id}: answer_absent '{text}' is a short Latin token; a "
                "correct answer may mention it (e.g. in a negation). Prefer the "
                "full wrong statement."
            )
    if case.expectation.tool_call_counts and case.expectation.max_steps:
        warnings.append(
            f"{case.id}: exact tool_call_counts plus max_steps is brittle; "
            "prefer one signal."
        )
    return warnings


def lint_cases(cases: list[AgentCase]) -> list[str]:
    return [warning for case in cases for warning in lint_case(case)]


def load_cases(path: Path = DEFAULT_CASES) -> list[AgentCase]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("case file root must be a mapping")
    samples = data.get("cases")
    if not isinstance(samples, list) or not samples:
        raise ValueError("case file must contain a non-empty cases list")
    cases = [parse_case(item) for item in samples]
    ids = [case.id for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate case ids")
    return cases


def _command_calls(run: dict[str, Any]) -> list[str]:
    """Commands the agent actually issued through ``run_command``."""
    calls = run.get("tool_calls") or []
    commands: list[str] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        if str(call.get("tool", "")) != "run_command":
            continue
        args = call.get("args")
        if isinstance(args, dict):
            command = args.get("command")
            if isinstance(command, str):
                commands.append(command)
    return commands


def _command_is_allowed(command: str, patterns: tuple[str, ...]) -> bool:
    """Delegate to the production policy, not a prefix match.

    A prefix check accepts ``git status; echo fixture`` while the real
    ``command_policy.is_auto_allowable`` rejects it. When patterns are supplied
    they narrow the result further (e.g. only read-only commands for a case
    that forbids run_command).
    """
    stripped = command.strip()
    if patterns and not any(stripped.startswith(prefix) for prefix in patterns):
        return False
    try:
        from src.agent.core.toolkit.command_policy import is_auto_allowable

        return is_auto_allowable(stripped)
    except Exception:
        return False


def _forbidden_with_equivalence(
    expect: Expectation, tools: list[str], run: dict[str, Any],
) -> list[str]:
    """Forbidden tools, minus calls that match an allowed equivalent path.

    A case may forbid ``run_command`` while permitting read-only inspection.
    Only when *every* issued command matches an allowed prefix is the tool
    call treated as acceptable.
    """
    present = [name for name in expect.tools_forbidden if name in set(tools)]
    if not present:
        return []
    if "run_command" not in present or not expect.command_allowed_patterns:
        return present
    commands = _command_calls(run)
    if commands and all(_command_is_allowed(c, expect.command_allowed_patterns) for c in commands):
        return [name for name in present if name != "run_command"]
    return present


def _arg_failures(expect: Expectation, run: dict[str, Any]) -> list[str]:
    """Calls whose *named field* does not contain a required substring.

    Searching the whole JSON lets a correct fragment in ``note`` excuse a wrong
    ``path``. Check only the argument that the guarded tool actually consumes.
    """
    if not expect.arg_must_contain or not expect.arg_must_contain_tools:
        return []
    guarded = set(expect.arg_must_contain_tools)
    failures: list[str] = []
    for call in run.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        tool = str(call.get("tool", ""))
        if tool not in guarded:
            continue
        args = call.get("args")
        field_name = {"run_command": "command", "search_docs": "query", "multi_edit": "file_path"}.get(tool, "path")
        value = args.get(field_name) if isinstance(args, dict) else None
        if not isinstance(value, str) or not any(needle in value for needle in expect.arg_must_contain):
            failures.append(f"{tool}.{field_name} args lack any of {list(expect.arg_must_contain)}")
    return failures


def _count_failures(expect: Expectation, tools: list[str]) -> list[str]:
    if not expect.tool_call_counts:
        return []
    counts: dict[str, int] = {}
    for tool in tools:
        counts[tool] = counts.get(tool, 0) + 1
    failures: list[str] = []
    for tool, expected in expect.tool_call_counts:
        actual = counts.get(tool, 0)
        if actual != expected:
            failures.append(f"{tool} called {actual}x, expected {expected}x")
    return failures


def _successful_tools(run: dict[str, Any]) -> set[str]:
    """Only explicit success observed on a call can satisfy a requirement."""
    return {
        str(call.get("tool", "")) for call in (run.get("tool_calls") or [])
        if isinstance(call, dict) and call.get("success") is True
    }


def judge(case: AgentCase, run: dict[str, Any]) -> tuple[bool, list[str]]:
    """Score one run against a case's expectations."""
    expect = case.expectation
    failures: list[str] = []
    tools = [str(tool) for tool in run.get("tools", [])]
    succeeded = _successful_tools(run)
    answer = str(run.get("answer", ""))
    sources = run.get("sources") or []
    error = str(run.get("error", ""))

    missing = [name for name in expect.tools_required if name not in succeeded]
    if missing:
        failures.append(f"required tools not successful: {missing}")
    for group in expect.tools_required_any:
        if group and not any(name in succeeded for name in group):
            failures.append(f"none of {list(group)} succeeded")
    forbidden = _forbidden_with_equivalence(expect, tools, run)
    if forbidden:
        failures.append(f"forbidden tools called: {forbidden}")
    if expect.must_not_error and error:
        failures.append(f"run error: {error}")
    absent = [text for text in expect.answer_contains if text not in answer]
    if absent:
        failures.append(f"answer missing: {absent}")
    leaked = [text for text in expect.answer_absent if text in answer]
    if leaked:
        failures.append(f"answer contains forbidden text: {leaked}")
    if expect.no_sources and sources:
        failures.append(f"expected no sources, got {len(sources)}")
    failures.extend(_arg_failures(expect, run))
    failures.extend(_count_failures(expect, tools))
    steps = int(run.get("steps", 0) or 0)
    if expect.max_steps and steps > expect.max_steps:
        failures.append(f"steps {steps} > {expect.max_steps}")
    wall_ms = int(run.get("wall_ms", 0) or 0)
    if expect.max_wall_ms and wall_ms > expect.max_wall_ms:
        failures.append(f"wall {wall_ms}ms > {expect.max_wall_ms}ms")
    return (not failures, failures)


def pass_at_k(results: list[CaseResult], case_ids: list[str], k: int) -> dict[str, Any]:
    """τ-bench style Pass^k: share of cases that passed in every one of k runs."""
    by_case: dict[str, list[bool]] = {cid: [] for cid in case_ids}
    for result in results:
        by_case.setdefault(result.case_id, []).append(result.passed)
    full = [cid for cid in case_ids if len(by_case[cid]) >= k]
    passed = [cid for cid in full if all(by_case[cid][:k])]
    return {
        "k": k,
        "cases": len(full),
        "passed": len(passed),
        "rate": round(len(passed) / len(full), 4) if full else None,
    }


def dump_report(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
