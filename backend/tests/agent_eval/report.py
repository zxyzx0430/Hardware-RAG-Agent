"""Render an agent-eval JSON report to Markdown.

Kept separate from ``runner.py`` so a saved report can be re-rendered without
touching the backend or the model.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def _pct(numerator: int, denominator: int) -> str:
    if not denominator:
        return "—"
    return f"{numerator / denominator * 100:.1f}%"


def render(report: dict[str, Any]) -> str:
    summary = report.get("summary", {})
    results = report.get("results", [])
    lines: list[str] = ["# Agent 评测报告", ""]

    runs = summary.get("runs", 0)
    passed = summary.get("passed", 0)
    lines += [
        "## 总览",
        "",
        f"- 用例数：{summary.get('cases', 0)}",
        f"- 运行次数：{runs}",
        f"- 通过：{passed}（{_pct(passed, runs)}）",
        "",
    ]

    pass_k = summary.get("pass_at_k") or []
    if pass_k:
        lines += ["## 稳定性（Pass^k）", "", "| k | 用例数 | 全过 | 比率 |", "|---:|---:|---:|---:|"]
        for row in pass_k:
            lines.append(
                f"| {row['k']} | {row['cases']} | {row['passed']} | "
                f"{_pct(row['passed'], row['cases'])} |"
            )
        lines.append("")

    by_category = summary.get("by_category") or {}
    if by_category:
        lines += ["## 分类通过率", "", "| 分类 | 运行 | 通过 | 比率 |", "|---|---:|---:|---:|"]
        for name, bucket in sorted(by_category.items()):
            lines.append(
                f"| {name} | {bucket['runs']} | {bucket['passed']} | "
                f"{_pct(bucket['passed'], bucket['runs'])} |"
            )
        lines.append("")

    failures = [row for row in results if not row.get("passed")]
    if failures:
        lines += ["## 失败用例", "", "| 用例 | 尝试 | 工具 | 耗时 | 原因 |", "|---|---:|---|---:|---|"]
        for row in failures:
            tools = ", ".join(row.get("tools_used") or []) or "—"
            reason = "; ".join(row.get("failures") or []) or row.get("error") or "—"
            lines.append(
                f"| {row['case_id']} | {row['attempt']} | {tools} | "
                f"{row['wall_ms']}ms | {reason} |"
            )
        lines.append("")

    slow = sorted(results, key=lambda row: row.get("wall_ms", 0), reverse=True)[:10]
    if slow:
        lines += ["## 最慢的 10 次运行", "", "| 用例 | 耗时 | 工具步数 |", "|---|---:|---:|"]
        for row in slow:
            lines.append(f"| {row['case_id']} | {row['wall_ms']}ms | {row.get('steps', 0)} |")
        lines.append("")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("usage: python -m tests.agent_eval.report <report.json>", file=sys.stderr)
        return 2
    path = Path(args[0])
    report = json.loads(path.read_text(encoding="utf-8"))
    text = render(report)
    out = path.with_suffix(".md")
    out.write_text(text, encoding="utf-8")
    print(text)
    print(f"\nwritten to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
