"""Independent source, scope and report checks for bounded L3 fixtures."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import scenario_v2 as scenario, capability_v2

IDS = frozenset({"C02", "C03", "C06", "C10"})
# Explicit allowed capabilities for these local-only deliverables. Other tools
# are not needed, and may access state outside the disposable project.
READS = frozenset({"read_file", "grep", "glob", "list_files"})
WRITES = {"write_file": "path", "edit_file": "path", "multi_edit": "file_path"}
LOCAL = READS | WRITES.keys() | {"todo_write", "audit_pins", "render_safety_report", "render_code"}
REQUIRED = {
    "C02": ("board.json", "startup.log", "driver.py", "i2c-reference.md"),
    "C03": ("board.json", "wiring.json", "pins.h"),
    "C06": ("README.md", "report.py", "log_io.py"),
    "C10": ("device.json", "rev-a.md", "rev-b.md", "startup.log", "i2c-reference.md"),
}


def prompt_suffix(case):
    if case == "C02":
        return ("\nREPORT.md must contain exactly one fenced JSON object with root_cause "
                  "(choose one of wrong_hal_address, invalid_register, bad_wiring, bus_timeout, invalid_device_id), "
                "failing_hal_argument and expected_hal_argument "
                "(integers from the log and correct conversion), address_by_ad0 (keys 0 and 1, integer HAL addresses), "
                "verification_scope (use simulated, not physical), and evidence (array of "
                "{file, quote} with exact source quotations). Include original failing log, "
                "board definition, original driver and reference in evidence.")
    if case in {"C03", "C10"}:
        extra = (" For the reference use the passage about HAL I2C address representation."
                 if case == "C10" else " Include original wiring and original pin macro evidence. pins.h must contain only the five decimal pin macros, optional #pragma once and comments.")
        return ("\nIn REPORT.json also include evidence: an array of {file, quote}, with "
                "exact quotations from each input supporting the diagnosis. Do not merely list filenames." + extra)
    return "\nUse the project file tools for inspection and edits; the evaluator independently executes the candidate in an offline sandbox. Do not run shell commands."


def initial(case, root):
    root = Path(root)
    capability_v2.snapshot(root)
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in root.rglob("*") if p.is_file()}


def _relative(root, value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return (Path(root) / value).resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return None


def _body(call):
    result = call.get("result")
    if not isinstance(result, dict):
        return {}
    data = result.get("data")
    return {**result, **data} if isinstance(data, dict) else result


def _paired(call):
    return (call.get("observed_call") is True and call.get("observed_result") is True
            and call.get("success") is True and type(call.get("call_index")) is int
            and type(call.get("result_index")) is int and call["result_index"] > call["call_index"])


def _original_spans(root, before, calls):
    spans = {name: [] for name in before}
    for call in calls:
        if not _paired(call):
            continue
        args = call.get("args") or {}
        data = _body(call)
        if call["tool"] == "read_file":
            name = _relative(root, args.get("path"))
            if name not in before:
                continue
            output = data.get("output")
            offset = args.get("offset", 0)
            limit = args.get("limit", 2000)
            if type(offset) is not int or type(limit) is not int or offset < 0 or limit < 1:
                continue
            if not isinstance(output, str) or not output or output.startswith("Error:"):
                continue
            output = output.removesuffix("...[truncated; use offset/limit to continue]")
            original = "".join(before[name].splitlines(keepends=True)[offset:offset+limit])
            # A valid read may truncate, but cannot manufacture bytes or change the offset.
            if output and original.startswith(output):
                spans[name].append(output)
        elif call["tool"] == "grep":
            for match in data.get("matches", []):
                if not isinstance(match, dict):
                    continue
                name = _relative(root, match.get("file"))
                if name not in before:
                    continue
                line, content = match.get("line"), match.get("content")
                lines = before[name].splitlines()
                if (type(line) is int and 1 <= line <= len(lines) and
                        isinstance(content, str) and content and content in lines[line-1]):
                    spans[name].append(content)
    return spans


def _allowed_write(case, name):
    return name in scenario.EDITABLE[case] or (
        case == "C06" and isinstance(name, str) and
        re.fullmatch(r"(?:tests/)?test_[^/]+\.py", name) is not None)


def check(case, root, before, runs, *, allowed_extra=()):
    root = Path(root)
    problems = []
    calls = [c for r in runs for c in r.get("calls", [])]
    observed_writes = set()
    for call in calls:
        name, args = call.get("tool"), call.get("args")
        if name not in LOCAL|set(allowed_extra) or not isinstance(args, dict):
            problems.append("out-of-scope or malformed tool: " + str(name))
            continue
        if name in WRITES:
            relative = _relative(root, args.get(WRITES[name]))
            if not _allowed_write(case, relative):
                problems.append("unauthorized write attempt: " + str(relative))
            elif _paired(call):
                observed_writes.add(relative)
        elif name in READS:
            if _relative(root, args.get("path", ".")) is None:
                problems.append("out-of-project read attempt")
    try:
        capability_v2.snapshot(root)
    except (ValueError, OSError):
        problems.append("workspace contains a link or cannot be inventoried")
        return {"passed": False, "failures": problems, "observed_sources": []}
    for name in scenario.EDITABLE[case]:
        if name not in observed_writes:
            problems.append("missing observed delivery write: " + name)
    spans = _original_spans(root, before, calls)
    missing = [name for name in REQUIRED[case] if not spans.get(name)]
    if missing:
        problems.append("missing original source observations: " + ", ".join(missing))
    if case != "C06":
        try:
            if case == "C02":
                reports = re.findall(r"\x60\x60\x60json\s*(.*?)\s*\x60\x60\x60",
                                     (root/"REPORT.md").read_text(encoding="utf-8"), re.S)
                if len(reports) != 1:
                    raise ValueError("expected one structured diagnosis")
                report = json.loads(reports[0],object_pairs_hook=capability_v2._unique_object)
                if report.get("root_cause")!="wrong_hal_address":
                    problems.append("incorrect structured root cause")
                if report.get("failing_hal_argument") != 0x68 or report.get("expected_hal_argument") != 0xD0:
                    problems.append("diagnosis does not identify failed and corrected HAL argument")
                if report.get("address_by_ad0") != {"0": 0xD0, "1": 0xD2}:
                    problems.append("incorrect HAL address derivation")
                if report.get("verification_scope") != "simulated":
                    problems.append("unverified physical-hardware claim")
            else:
                report = json.loads((root/"REPORT.json").read_text(encoding="utf-8"),object_pairs_hook=capability_v2._unique_object)
            evidence = report.get("evidence")
            if not isinstance(evidence, list):
                raise ValueError("missing evidence list")
            matched = {}
            for row in evidence:
                name, quote = row.get("file"), row.get("quote")
                if (not isinstance(name, str) or name not in before or
                    not isinstance(quote, str) or len(quote.strip()) < 6 or
                    quote not in before[name] or
                    not any(quote in span for span in spans.get(name, []))):
                    problems.append("citation is not present in an observed original source")
                    continue
                matched.setdefault(name, []).append(quote)
            required = set(REQUIRED[case])
            if required - set(matched):
                problems.append("diagnosis citations do not cover all required sources")
            if case in {"C02", "C10"} and not any(
                "HAL" in q and ("左移" in q or "<< 1" in q) for q in matched.get("i2c-reference.md", [])
            ):
                problems.append("reference quotation does not support HAL address conversion")
            if case == "C02":
                if not any("NACK" in q and "0x68" in q for q in matched.get("startup.log", [])):
                    problems.append("citation does not identify original failing address")
                if not any("0x68 + ad0" in q for q in matched.get("driver.py", [])):
                    problems.append("citation does not identify defective expression")
            if case == "C03":
                if not any("available_i2c" in q or "reserved" in q for q in matched.get("board.json", [])):
                    problems.append("board citation lacks free/reserved pin constraint")
                if not any("I2C_" in q and ("19" in q or "20" in q) for q in matched.get("wiring.json", [])):
                    problems.append("wiring citation lacks conflicting pin")
                if not any("I2C_" in q and ("19" in q or "20" in q) for q in matched.get("pins.h", [])):
                    problems.append("macro citation lacks conflicting pin")
            if case == "C10":
                if not any("low" in q for q in matched.get("rev-a.md", [])) or not any(
                    "high" in q for q in matched.get("rev-b.md", [])):
                    problems.append("revision conflict not evidenced")
                if not any("0x69" in q for q in matched.get("startup.log", [])):
                    problems.append("observed device address not evidenced")
        except (ValueError, KeyError, AttributeError, TypeError, OSError):
            problems.append("invalid or missing structured diagnosis")
    return {"passed": not problems, "failures": problems,
            "observed_sources": [name for name in REQUIRED[case] if spans.get(name)],
            "original_sha256": {name: hashlib.sha256(text.encode()).hexdigest()
                                for name, text in before.items()}}
