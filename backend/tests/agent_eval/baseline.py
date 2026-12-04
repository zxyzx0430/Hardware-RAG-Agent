"""Compare two golden reports and produce a baseline diff.

Usage::

    python -m tests.agent_eval.baseline diff dev.json change.json --out diff.md
    python -m tests.agent_eval.baseline summarize report.json --out baseline.md
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _counts(report: dict[str, Any]) -> dict[str, int]:
    return dict(Counter(case["status"] for case in report.get("cases", [])))


def summarize_markdown(report: dict[str, Any], title: str) -> str:
    counts = _counts(report)
    cases = report.get("cases", [])
    lines = [
        f"# {title}",
        "",
        f"- ledger：`{report.get('ledger')}`",
        f"- 源码指纹：`{report.get('source_fingerprint', '未记录')}`",
        f"- 模型：`{report.get('model') or '未使用（纯离线）'}`",
        f"- repeats：{report.get('repeats')}",
        f"- 结果：{counts}",
        "",
    ]
    stability = report.get("stability") or []
    if stability:
        lines += ["## 稳定性（Pass^k）", "", "| k | 完整用例数 | 全过组合 | 比率 | 未纳入题数 |", "|---:|---:|---:|---:|---:|"]
        for row in stability:
            rate = row.get("rate")
            # golden reports successful_subsets/total_subsets; older runners used passed/cases.
            passed = row.get("successful_subsets", row.get("passed", 0))
            total = row.get("total_subsets", row.get("cases", 0))
            lines.append(
                f"| {row.get('k')} | {row.get('cases', 0)} | {passed}/{total} | "
                f"{'—' if rate is None else f'{rate:.1%}'} | {row.get('excluded_cases', '—')} |"
            )
        excluded=stability[0].get("excluded")
        if excluded:
            lines.extend(["", "未纳入完整重复样本的用例："])
            for item in excluded:
                identity="；尝试编号缺失、重复或超出范围" if item.get("attempt_identity_verified") is False else ""
                lines.append(f"- {item['case_id']}：有效 {item['valid_attempts']} / 需要 {item['required_attempts']} 次，记录 {item['observed_attempts']} 次{identity}。")
        lines.append("")

    by_module: dict[str, Counter] = {}
    for case in cases:
        module = case.get("module") or str(case.get("id", "?"))[:2]
        by_module.setdefault(module, Counter())[case["status"]] += 1
    lines += ["## 分模块", "", "| 模块 | pass | fail | not_run | 其他 |", "|---|---:|---:|---:|---:|"]
    for module, counter in sorted(by_module.items()):
        other = sum(v for k, v in counter.items() if k not in {"pass", "fail", "not_run"})
        lines.append(
            f"| {module} | {counter.get('pass', 0)} | {counter.get('fail', 0)} | "
            f"{counter.get('not_run', 0)} | {other} |"
        )
    lines.append("")

    bad = [case for case in cases if case["status"] not in ("pass",)]
    if bad:
        lines += ["## 未通过用例", "", "| ID | 状态 | 说明 |", "|---|---|---|"]
        for case in bad:
            detail = str(case.get("detail") or "")[:80].replace("|", "\\|")
            lines.append(f"| {case['id']} | {case['status']} | {detail} |")
        lines.append("")
    return "\n".join(lines)


def diff_markdown(before: dict[str, Any], after: dict[str, Any]) -> str:
    before_map = {case["id"]: case["status"] for case in before.get("cases", [])}
    after_map = {case["id"]: case["status"] for case in after.get("cases", [])}
    ids = sorted(set(before_map) | set(after_map))
    changed = [
        (cid, before_map.get(cid, "—"), after_map.get(cid, "—"))
        for cid in ids
        if before_map.get(cid) != after_map.get(cid)
    ]
    before_counts = _counts(before)
    after_counts = _counts(after)
    lines = [
        "# 基线对比",
        "",
        f"- 基准：`{before.get('source_fingerprint', '?')}`，{before_counts}",
        f"- 当前：`{after.get('source_fingerprint', '?')}`，{after_counts}",
        f"- 用例集合是否一致：{'是' if set(before_map) == set(after_map) else '否'}",
        "",
    ]
    if changed:
        lines += ["## 状态变化", "", "| ID | 之前 | 现在 |", "|---|---|---|"]
        for cid, prev, cur in changed:
            lines.append(f"| {cid} | {prev} | {cur} |")
    else:
        lines.append("没有任何用例的状态发生变化。")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Golden baseline summarize/diff")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sum = sub.add_parser("summarize")
    p_sum.add_argument("report")
    p_sum.add_argument("--title", default="评测基线")
    p_sum.add_argument("--out")

    p_diff = sub.add_parser("diff")
    p_diff.add_argument("before")
    p_diff.add_argument("after")
    p_diff.add_argument("--out")

    args = parser.parse_args(argv)
    if args.command == "summarize":
        text = summarize_markdown(_load(Path(args.report)), args.title)
    else:
        text = diff_markdown(_load(Path(args.before)), _load(Path(args.after)))
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"written to {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
