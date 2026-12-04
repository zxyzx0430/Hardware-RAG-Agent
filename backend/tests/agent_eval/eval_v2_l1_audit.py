"""Per-case human audit records with freshness checks; not test results.

Hashes detect changes, not forgery. Reviewers must enumerate relevant
implementation and supporting files; unlisted transitive dependencies are
not covered. A current record never means that a test was executed or passed.
"""
from __future__ import annotations

from dataclasses import asdict
import ast
import hashlib
import json
from pathlib import Path, PurePosixPath

VERSION = 1
VERDICTS = frozenset({"full", "partial", "incorrect"})
RECORDS_PATH = "backend/tests/agent_eval/l1_audit_records.json"


def load_records(root):
    """Load explicit reviews; missing records are unreviewed, never passes."""
    root = Path(root).resolve()
    path = root / RECORDS_PATH
    if not path.exists():
        return {}
    _file_hash(root, RECORDS_PATH)
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate audit record field")
            result[key] = value
        return result
    records = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(records, dict) or any(not isinstance(k, str) or not isinstance(v, dict)
                                            for k, v in records.items()):
        raise ValueError("invalid L1 audit records")
    return records


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _case_snapshot(case):
    return json.loads(json.dumps(asdict(case), ensure_ascii=False))


def _file_hash(root, name):
    if not isinstance(name, str) or not name or "\\" in name:
        raise ValueError("invalid relative source path")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in {".", ".."} for part in path.parts) or ":" in name:
        raise ValueError("invalid relative source path")
    root = Path(root).resolve()
    candidate = root.joinpath(*path.parts)
    if not candidate.resolve().is_relative_to(root) or not candidate.is_file():
        raise ValueError("source file missing or outside root")
    if any(p.is_symlink() for p in (candidate, *candidate.parents) if p != root and p.is_relative_to(root)):
        raise ValueError("symlink source not supported")
    return hashlib.sha256(candidate.read_bytes()).hexdigest()


def _required(case):
    contract, line = case.contract.rsplit(":", 1)
    if not line.isdigit() or int(line) < 1:
        raise ValueError("invalid contract reference")
    if case.runner in {"pytest", "vitest"}:
        filename, sep, selector = case.target.partition("::")
        if not sep or not selector:
            raise ValueError("invalid test target")
        test = ("backend/" if case.runner == "pytest" else "frontend/") + filename
    elif case.runner == "live":
        test = "backend/tests/agent_eval/golden_live.py"
    else:
        raise ValueError("unknown runner")
    return contract, test


def _check_findings(root, findings, paths):
    if not isinstance(findings, list) or not findings:
        raise ValueError("concrete evidence and counterexample required")
    for item in findings:
        if not isinstance(item, dict) or set(item) != {"file", "locator", "analysis"}:
            raise ValueError("invalid evidence")
        name, locator, analysis = item["file"], item["locator"], item["analysis"]
        if (name not in paths or not isinstance(locator, str) or len(locator.strip()) < 8
                or not isinstance(analysis, str) or len(analysis.strip()) < 8):
            raise ValueError("evidence must identify a declared source and explain its relevance")
        if locator not in (Path(root) / name).read_text(encoding="utf-8"):
            raise ValueError("evidence locator absent")


def _check_target(case, root, test):
    text = (Path(root) / test).read_text(encoding="utf-8")
    if case.runner == "pytest":
        selector = case.target.split("::")[1:]
        nodes = ast.parse(text).body
        for index, part in enumerate(selector):
            name = part.split("[", 1)[0]
            allowed = (ast.FunctionDef, ast.AsyncFunctionDef) if index == len(selector)-1 else (ast.ClassDef,)
            match = next((node for node in nodes if isinstance(node, allowed) and node.name == name), None)
            if match is None:
                raise ValueError("test selector not found in source")
            nodes = match.body
    elif case.runner == "vitest":
        if case.target.split("::", 1)[1] not in text:
            raise ValueError("test selector not found in source")
    elif case.id not in text:
        raise ValueError("live case not found in source")


def create_record(case, root, *, implementation, support, reviewer, verdict, rationale, boundary,
                  evidence, counterexamples):
    """Capture a review explicitly supplied by a reviewer, not an automatic grade."""
    if (verdict not in VERDICTS or not isinstance(reviewer, str) or not reviewer.strip()
            or any(not isinstance(x, str) or len(x.strip()) < 8 for x in (rationale, boundary))):
        raise ValueError("reviewer, verdict, rationale and boundary required")
    if not isinstance(implementation, (list, tuple)) or not implementation:
        raise ValueError("reviewed implementation files required")
    if not isinstance(support, (list, tuple)):
        raise ValueError("support files must be listed explicitly")
    contract, test = _required(case)
    roles = {"contract": [contract], "test": [test],
             "implementation": sorted(set(implementation)), "support": sorted(set(support))}
    if any(not isinstance(name, str) for items in roles.values() for name in items):
        raise ValueError("invalid source path")
    paths = sorted({name for items in roles.values() for name in items})
    hashes = {name: _file_hash(root, name) for name in paths}
    line = int(case.contract.rsplit(":", 1)[1])
    if line > len((Path(root) / contract).read_text(encoding="utf-8").splitlines()):
        raise ValueError("contract line missing")
    _check_target(case, root, test)
    _check_findings(root, evidence, paths)
    _check_findings(root, counterexamples, paths)
    record = {"version": VERSION, "case": _case_snapshot(case), "roles": roles,
              "source_sha256": hashes,
              "review": {"reviewer": reviewer, "verdict": verdict,
                         "rationale": rationale, "boundary": boundary,
                         "evidence": json.loads(json.dumps(evidence)),
                         "counterexamples": json.loads(json.dumps(counterexamples))}}
    record["record_sha256"] = _digest(record)
    return record


def inspect_record(case, root, record):
    """Return current/stale/invalid/unreviewed; never return a pass result."""
    if record is None:
        return {"status": "unreviewed"}
    try:
        if not isinstance(record, dict) or set(record) != {"version", "case", "roles", "source_sha256", "review", "record_sha256"}:
            raise ValueError("invalid record fields")
        body = {k: v for k, v in record.items() if k != "record_sha256"}
        if record["version"] != VERSION or _digest(body) != record["record_sha256"]:
            raise ValueError("record digest mismatch")
        review = record["review"]
        if not isinstance(review, dict) or set(review) != {"reviewer", "verdict", "rationale", "boundary", "evidence", "counterexamples"}:
            raise ValueError("invalid review")
        roles = record["roles"]
        if not isinstance(roles, dict) or set(roles) != {"contract", "test", "implementation", "support"}:
            raise ValueError("invalid roles")
        # Rebuild using the current case. This validates required paths and
        # makes case, selector, contract and every declared source binding fail closed.
        if record["case"] != _case_snapshot(case):
            return {"status": "stale", "reason": "case changed"}
        contract, test = _required(case)
        if (roles["contract"] != [contract] or roles["test"] != [test]
                or not isinstance(roles["implementation"], list) or not roles["implementation"]
                or not isinstance(roles["support"], list)):
            raise ValueError("required source roles differ")
        paths = {name for items in roles.values() for name in items}
        if not isinstance(record["source_sha256"], dict) or set(record["source_sha256"]) != paths:
            raise ValueError("source manifest differs")
        try:
            actual = {name: _file_hash(root, name) for name in paths}
        except (OSError, ValueError):
            return {"status": "stale", "reason": "declared source missing or inaccessible"}
        if record["source_sha256"] != actual:
            return {"status": "stale", "reason": "declared source changed"}
        fresh = create_record(case, root, implementation=roles["implementation"], support=roles["support"], **review)
        if record["roles"] != fresh["roles"]:
            raise ValueError("required source roles differ")
        return {"status": "current", "verdict": review["verdict"], "boundary": review["boundary"]}
    except (ValueError, TypeError, KeyError, OSError, AttributeError, SyntaxError):
        return {"status": "invalid"}
