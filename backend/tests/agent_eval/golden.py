"""Run the versioned Agent golden ledger from the backend directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from time import perf_counter
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from math import comb
from pathlib import Path

import yaml

from .case_schema import dump_report, load_cases
from .golden_knowledge import KNOWLEDGE_PROBES
from .golden_timing import latency_summary


ROOT = Path(__file__).resolve().parents[3]
GOLDEN_DIR = Path(__file__).with_name("golden_cases")
LEGACY_DIR = Path(__file__).with_name("cases")
CASE_ID = re.compile(r"(\d{2})-([A-Z]+)-\d{2}")
LANES = {"pytest", "vitest", "live"}
SOURCE_EXTENSIONS = {
    ".py", ".md", ".json", ".yaml", ".yml", ".txt", ".ini", ".ps1", ".toml", ".js", ".ts",
}
LEGACY_REGRESSIONS = {
    "T1-018": "03-MEMORY-01",
    "T1-015": "03-PLAN-01",
    "T1-035": "03-DECIDE-01",
}
EXPECTED_HITL_IDS = {"04-MODE-02", "04-MODE-04", "04-APPROVAL-01"}


@dataclass(frozen=True)
class GoldenCase:
    id: str
    module: str
    group: str
    initial: str
    action: str
    expected: str
    contract: str
    runner: str
    target: str
    legacy: tuple[str, ...] = ()


def _source_fingerprint() -> str:
    """Digest the product sources a run judges.

    Without this a report cannot say which code produced its numbers: the
    isolated copy is taken from the working tree, so an uncommitted edit
    changes results while the ledger digest stays the same.
    """
    digest = hashlib.sha256()
    listed = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
         "backend/app", "backend/src", "backend/main.py"],
        cwd=ROOT,
    )
    for name in sorted(set(os.fsdecode(listed).split("\0")) - {""}):
        path = ROOT / name
        if not path.is_file() or path.is_symlink():
            continue
        digest.update(name.encode("utf-8") + b"\0" + path.read_bytes())
    return digest.hexdigest()[:16]


def load_ledger() -> tuple[str, list[GoldenCase]]:
    versions: set[int] = set()
    seen: set[str] = set()
    verifier_files: set[Path] = {Path(__file__), Path(__file__).with_name("golden_live.py")}
    verifier_files.update(Path(__file__).with_name(name) for name in
                          ("golden_knowledge.py", "golden_memory.py", "golden_timing.py"))
    legacy_ids = {case.id for path in LEGACY_DIR.glob("*.yaml") for case in load_cases(path)}
    cases: list[GoldenCase] = []
    digest = hashlib.sha256()
    paths = sorted(GOLDEN_DIR.glob("*.yaml"))
    if not paths:
        raise ValueError("No golden ledger files found")
    for path in paths:
        content = path.read_bytes()
        digest.update(path.name.encode("utf-8") + b"\0" + content)
        page = yaml.safe_load(content)
        versions.add(page["version"])
        module = page["module"]
        for group, reference in page["contracts"].items():
            filename, line = reference.rsplit(":", 1)
            source = (ROOT / filename).resolve()
            if (not source.is_relative_to(ROOT) or not source.is_file()
                    or not 1 <= int(line) <= len(source.read_text(encoding="utf-8").splitlines())):
                raise ValueError(f"{path.name}: missing contract for {group}: {reference}")
        for row in page["cases"]:
            case_id = row["id"]
            match = CASE_ID.fullmatch(case_id)
            if not match or match[1] != module or case_id in seen:
                raise ValueError(f"{path.name}: invalid or duplicate ID {case_id}")
            seen.add(case_id)
            group = match[2]
            for field in ("initial", "action", "expected", "runner", "target"):
                if not isinstance(row.get(field), str) or not row[field].strip():
                    raise ValueError(f"{case_id}: missing {field}")
            runner = row["runner"]
            if runner not in LANES:
                raise ValueError(f"{case_id}: invalid runner {runner}")
            if runner != "live":
                filename, separator, selector = row["target"].partition("::")
                directory = ROOT / ("backend" if runner == "pytest" else "frontend")
                candidate = (directory / filename).resolve()
                if not separator or not selector or not candidate.is_relative_to(directory) or not candidate.is_file():
                    raise ValueError(f"{case_id}: invalid test target {row['target']}")
                verifier_files.add(candidate)
            elif case_id not in _live_case_ids():
                raise ValueError(f"{case_id}: live dispatch is missing")
            legacy = tuple(row.get("legacy", []))
            if set(legacy) - legacy_ids:
                raise ValueError(f"{case_id}: unknown historical case ID")
            cases.append(GoldenCase(
                id=case_id, module=module, group=group, legacy=legacy,
                contract=page["contracts"][group],
                **{key: row[key] for key in ("initial", "action", "expected", "runner", "target")},
            ))
    if len(versions) != 1:
        raise ValueError("Golden ledger modules must share one version")
    for verifier in sorted(verifier_files):
        digest.update(verifier.relative_to(ROOT).as_posix().encode("utf-8") + b"\0")
        digest.update(verifier.read_bytes())
    return f"v{versions.pop()}-{digest.hexdigest()[:12]}", cases


def _live_case_ids() -> frozenset[str]:
    from .golden_live import LIVE_IDS

    return LIVE_IDS


def _runtime_env(scratch: Path) -> dict[str, str]:
    app_data = scratch / "app-data"
    runtime_temp = scratch / "runtime-temp"
    app_data.mkdir()
    runtime_temp.mkdir()
    return {
        **os.environ,
        "TEMP": str(runtime_temp),
        "TMP": str(runtime_temp),
        "TMPDIR": str(runtime_temp),
        "HWRAG_APP_DATA_DIR": str(app_data),
        "HARDWARE_AGENT_HOME": str(app_data / "memory"),
        "SQLITE_DB_PATH": str(app_data / "test.db"),
        "AGENT_CHECKPOINTER_TYPE": "memory",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "ANONYMIZED_TELEMETRY": "False",
        "LLM_BASE_URL": "http://127.0.0.1:1",
        "LLM_API_KEY": "",
        "EMBEDDING_API_KEY": "",
        "TAVILY_API_KEY": "",
    }


def _copy_isolated_backend(scratch: Path) -> Path:
    # ``git ls-files --cached`` lists tracked paths but ``copyfile`` then reads
    # the *working tree*, so uncommitted edits are included. Do not read blobs
    # from the index (``git show :path``): a run must judge what is on disk.
    source_list = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
         "backend/app", "backend/src", "backend/tests", "backend/main.py", "backend/pytest.ini",
         "data/test_docs"], cwd=ROOT,
    )
    for name in sorted(set(os.fsdecode(source_list).split("\0")) - {""}):
        relative = Path(name)
        source = ROOT / relative
        if (source.suffix not in SOURCE_EXTENSIONS or source.is_symlink() or not source.is_file()
                or any(part in {"results", "__pycache__"} for part in relative.parts)
                or source.name.startswith(("keys_store", ".enc_key"))
                or not source.resolve().is_relative_to(ROOT)):
            continue
        target = scratch / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    (scratch / "backend" / "data").mkdir(exist_ok=True)
    return scratch / "backend"


def _combine_observations(observations: list[dict], reason: str) -> dict:
    if not observations:
        return {"status": "unavailable", "detail": reason, "checks": []}
    statuses = {item["status"] for item in observations}
    status = next(state for state in ("fail", "unavailable", "skipped", "pass") if state in statuses)
    return {"status": status, "checks": observations}


def _read_pytest_report(report: Path) -> dict[str, list[dict]]:
    results: dict[str, list[dict]] = defaultdict(list)
    if report.is_file():
        for node in ET.parse(report).iter("testcase"):
            filename = node.get("file")
            if not filename:
                continue
            class_name = node.get("classname", "")
            module = Path(filename).with_suffix("").as_posix().replace("/", ".")
            nested = class_name.removeprefix(module).strip(".").replace(".", "::")
            name = node.get("name", "")
            base_name = name.partition("[")[0]
            components = [part for part in (filename.replace("\\", "/"), nested, base_name) if part]
            failure = node.find("failure")
            error = node.find("error")
            skipped = node.find("skipped")
            status = "fail" if failure is not None or error is not None else "skipped" if skipped is not None else "pass"
            detail = next((child.get("message", "") for child in (failure, error, skipped) if child is not None), "")
            observation = {
                "name": name, "status": status, "seconds": float(node.get("time", 0)),
                "detail": detail,
            }
            base = "::".join(components)
            results[base].append(observation)
            if name != base_name:
                results[base + name[len(base_name):]].append(observation)
    return results


def _run_pytest(cases: list[GoldenCase], scratch: Path, env: dict, timings: dict) -> dict[str, dict]:
    started = perf_counter()
    backend = _copy_isolated_backend(scratch)
    timings["backend_copy_ms"] = round((perf_counter() - started) * 1000, 3)
    report = scratch / "pytest.xml"
    targets = sorted({case.target for case in cases})
    # A file avoids the Windows command length limit for the full ledger.
    selector_file = scratch / "pytest-selectors.txt"
    selector_file.write_text("\n".join(targets), encoding="utf-8")
    entry = (
        "import sys, pyarrow, pytest; from pathlib import Path; "
        "raise SystemExit(pytest.main(sys.argv[2:] + Path(sys.argv[1]).read_text(encoding='utf-8').splitlines()))"
    )
    command = [
        sys.executable, "-c", entry, str(selector_file), "-p", "pytest_asyncio.plugin",
        "-p", "pytest_timeout", "-p", "no:cacheprovider", "-o", "junit_family=xunit1",
        "-o", "asyncio_mode=auto", "--timeout=120", "--timeout-method=thread",
        "--disable-warnings", "--basetemp", str(scratch / "pytest-temp"),
        "--junitxml", str(report), "--tb=short", "-q",
    ]
    started = perf_counter()
    completed = subprocess.run(command, cwd=backend, env=env, check=False)
    timings["pytest_process_ms"] = round((perf_counter() - started) * 1000, 3)
    results = _read_pytest_report(report)
    output = {
        case.id: _combine_observations(results.get(case.target, []), f"pytest exit {completed.returncode}")
        for case in cases
    }
    if completed.returncode not in (0, 1):
        for case in cases:
            if output[case.id]["status"] == "pass":
                output[case.id]["status"] = "unavailable"
                output[case.id]["detail"] = f"pytest interrupted with exit {completed.returncode}"
    return output


def _run_vitest(cases: list[GoldenCase], scratch: Path, env: dict) -> dict[str, dict]:
    frontend = ROOT / "frontend"
    vitest = frontend / "node_modules" / "vitest" / "vitest.mjs"
    node = shutil.which("node")
    if not node or not vitest.is_file():
        return {case.id: _combine_observations([], "Local Node/Vitest is unavailable") for case in cases}
    report = scratch / "vitest.json"
    targets = sorted({case.target.partition("::")[0] for case in cases})
    completed = subprocess.run(
        [node, str(vitest), "run", "--reporter=json", f"--outputFile={report}", *targets],
        cwd=frontend, env=env, check=False,
    )
    observed: dict[str, list[dict]] = defaultdict(list)
    if report.is_file():
        payload = json.loads(report.read_text(encoding="utf-8"))
        mapping = {"passed": "pass", "failed": "fail", "pending": "skipped", "skipped": "skipped"}
        for suite in payload["testResults"]:
            filename = Path(suite["name"]).resolve().relative_to(frontend).as_posix()
            for test in suite["assertionResults"]:
                title = test["title"]
                observed[f"{filename}::{title}"].append({
                    "name": title, "status": mapping.get(test["status"], "unavailable"),
                    "seconds": (test.get("duration") or 0) / 1000,
                    "detail": "\n".join(test.get("failureMessages", [])),
                })
    return {
        case.id: _combine_observations(observed.get(case.target, []), f"Vitest exit {completed.returncode}")
        for case in cases
    }


def _stability(live_runs: list[dict], repeat_count: int) -> list[dict]:
    trials: dict[str, list[bool]] = defaultdict(list)
    observed: dict[str, list[dict]] = defaultdict(list)
    for result in live_runs:
        observed[result["case_id"]].append(result)
        error=result.get("error")
        if isinstance(error,str) and not error.startswith("transport:") and type(result.get("passed")) is bool:
            trials[result["case_id"]].append(result["passed"])
    def identified(rows):
        ids=[row.get("attempt") for row in rows]
        return (len(ids)==repeat_count and all(type(value) is int for value in ids)
                and set(ids)==set(range(1,repeat_count+1)))
    complete = [runs for case_id,runs in trials.items()
                if len(runs) == repeat_count and identified(observed[case_id])]
    excluded = [{"case_id":case_id,"observed_attempts":len(rows),
                 "valid_attempts":len(trials.get(case_id,[])),"required_attempts":repeat_count,
                 "attempt_identity_verified":identified(rows)}
                for case_id,rows in sorted(observed.items())
                if not identified(rows) or len(trials.get(case_id,[])) != repeat_count]
    stability = []
    for k in range(1, repeat_count + 1):
        combinations = len(complete) * comb(repeat_count, k)
        successful = sum(comb(sum(runs), k) for runs in complete)
        stability.append({
            "k": k, "cases": len(complete), "successful_subsets": successful,
            "total_subsets": combinations, "rate": successful / combinations if combinations else None,
            "cases_with_attempt_records":len(observed),"excluded_cases":len(excluded),"excluded":excluded,
            "coverage_among_recorded_cases":len(complete)/len(observed) if observed else None,
            "rate_all_recorded":successful/combinations if combinations and not excluded else None,
        })
    return stability


def _add_costs(attempts: list[dict], prices: list[float] | None) -> None:
    for attempt in attempts:
        attempt["cost_usd"] = None
        usage = attempt["tokens"]
        if prices is None or not isinstance(usage, dict):
            continue
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        cached = usage.get("cached_tokens", usage.get("cached_prompt_tokens"))
        if not (type(prompt) is int and type(completion) is int and type(cached) is int):
            continue
        if not (0 <= cached <= prompt and completion >= 0):
            continue
        input_price, output_price, cached_price = prices
        attempt["cost_usd"] = ((prompt - cached) * input_price + completion * output_price + cached * cached_price) / 1_000_000


def main(argv: list[str] | None = None) -> int:
    started = perf_counter()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="Verify and list selected cases")
    parser.add_argument("--require-complete", action="store_true", help="Exit 2 if any selected case or requested probe was skipped or not run")
    parser.add_argument("--modules", help="Comma-separated modules, for example 01,04")
    parser.add_argument("--ids", help="Comma-separated golden case IDs")
    parser.add_argument("--scratch", type=Path, help="Parent directory for isolated test files")
    parser.add_argument("--out", type=Path, help="Write a JSON run receipt")
    parser.add_argument("--live-url", help="API base URL of a dedicated evaluation backend")
    parser.add_argument("--live-work-root", type=Path, help="Fixture parent visible to the evaluation backend")
    parser.add_argument("--regressions", action="store_true", help="Run historical live probes for the selected golden IDs")
    parser.add_argument("--fresh-memory-url", action="append", default=[],
                        help="Dedicated empty-memory backend URL per attempt of T1-018")
    parser.add_argument("--model", default="Text")
    parser.add_argument("--knowledge-kb-id", help="Also run grounded Text probes on the dedicated fixture KB")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--usd-per-million", type=float, nargs=3, metavar=("INPUT", "OUTPUT", "CACHED_INPUT"),
                        help="Optional pricing for estimating cost from measured provider usage")
    parser.add_argument("--lane", choices=sorted(LANES))
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    if args.usd_per_million and any(not 0 <= price < float("inf") for price in args.usd_per_million):
        parser.error("prices must be finite and nonnegative")
    if args.live_url and args.live_work_root is None:
        parser.error("--live-url requires the isolated backend's --live-work-root")
    if args.regressions and not args.live_url:
        parser.error("--regressions requires --live-url")
    if args.knowledge_kb_id and not args.live_url:
        parser.error("--knowledge-kb-id requires --live-url")
    if args.fresh_memory_url and (
        not args.regressions or len(args.fresh_memory_url) != args.repeats
        or len(set(args.fresh_memory_url)) != args.repeats
    ):
        parser.error("supply a distinct --fresh-memory-url per attempt with --regressions")
    version, cases = load_ledger()
    for field, attribute in ((args.modules, "module"), (args.ids, "id"), (args.lane, "runner")):
        if field:
            keys = set(field.split(","))
            available = {getattr(case, attribute) for case in cases}
            if keys - available:
                parser.error(f"unknown {attribute}: {', '.join(sorted(keys - available))}")
            cases = [case for case in cases if getattr(case, attribute) in keys]
    if not cases:
        parser.error("no cases selected")
    selected_ids = {case.id for case in cases}
    if args.knowledge_kb_id and not selected_ids.intersection(KNOWLEDGE_PROBES.values()):
        parser.error("--knowledge-kb-id requires selecting an associated 01-EVIDENCE case")
    print(f"{version}  {len(cases)} cases  {dict(sorted(Counter(case.module for case in cases).items()))}", flush=True)
    if args.list:
        for case in cases:
            print(f"{case.id}\t{case.runner}\t{case.target}\t{case.contract}")
        return 0
    if args.scratch is not None:
        args.scratch.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="agent-golden-", dir=args.scratch)).resolve()
    env = _runtime_env(scratch)
    timings = {"suite_setup_ms": round((perf_counter() - started) * 1000, 3)}
    results: dict[str, dict] = {}
    live_runs: list[dict] = []
    for lane in ("pytest", "vitest"):
        selected = [case for case in cases if case.runner == lane]
        if selected:
            lane_start = perf_counter()
            if lane == "pytest":
                results.update(_run_pytest(selected, scratch, env, timings))
            else:
                results.update(_run_vitest(selected, scratch, env))
            timings[lane + "_lane_ms"] = round((perf_counter() - lane_start) * 1000, 3)
    for case in (case for case in cases if case.runner == "live"):
        if not args.live_url:
            results[case.id] = {"status": "not_run", "detail": "Requires --live-url"}
            continue
        from .golden_live import run_live_case

        attempts = [
            run_live_case(case.id, base_url=args.live_url, work_root=args.live_work_root,
                          attempt=attempt, model=args.model)
            for attempt in range(1, args.repeats + 1)
        ]
        _add_costs(attempts, args.usd_per_million)
        live_runs.extend(attempts)
        results[case.id] = _live_observation(attempts)

    probes: dict[str, dict] = {}
    if args.regressions:
        from .golden_live import run_live_case

        selected_ids = {case.id for case in cases}
        for historical, case_id in {**LEGACY_REGRESSIONS, "05-SCOPE-03": "05-SCOPE-03"}.items():
            if case_id not in selected_ids:
                continue
            urls = args.fresh_memory_url if historical == "T1-018" else [args.live_url] * args.repeats
            attempts = [
                run_live_case(historical, base_url=url, work_root=args.live_work_root,
                              attempt=index, model=args.model)
                for index, url in enumerate(urls, start=1)
            ]
            _add_costs(attempts, args.usd_per_million)
            probes[historical] = {"golden_id": case_id, **_live_observation(attempts)}
    knowledge = {}
    if args.knowledge_kb_id:
        from .golden_live import run_live_case
        for probe, case_id in KNOWLEDGE_PROBES.items():
            if case_id not in selected_ids:
                continue
            attempts = [run_live_case(probe, base_url=args.live_url, work_root=args.live_work_root,
                                      attempt=i, model=args.model, knowledge_kb_id=args.knowledge_kb_id)
                        for i in range(1, args.repeats + 1)]
            _add_costs(attempts, args.usd_per_million)
            knowledge[probe] = {"golden_id": case_id, **_live_observation(attempts)}
    for case_id in EXPECTED_HITL_IDS & results.keys():
        if results[case_id]["status"] == "pass":
            results[case_id]["outcome"] = "expected_hitl"

    extra_attempts = [attempt for item in (*probes.values(), *knowledge.values()) for attempt in item.get("attempts", [])]
    latency = latency_summary(live_runs + extra_attempts)
    fingerprint = _source_fingerprint()
    timings["suite_to_report_ms"] = round((perf_counter() - started) * 1000, 3)
    report = {
        "ledger": version, "model": args.model if args.live_url else None,
        "source_fingerprint": fingerprint,
        "usd_per_million": args.usd_per_million,
        "repeats": args.repeats, "counts": dict(Counter(item["status"] for item in results.values())),
        "stability": _stability(live_runs, args.repeats) if live_runs else [],
        "historical_regressions": probes,
        "knowledge_probes": knowledge,
        "knowledge_stability": _stability([a for item in knowledge.values() for a in item["attempts"]], args.repeats) if knowledge else [],
        "suite_timing": timings, "live_latency_summary": latency,
        "scratch": str(scratch),
        "cases": [{**asdict(case), **results[case.id]} for case in cases],
    }
    if args.out:
        dump_report(args.out, report)
    concise = {k: v for k, v in report.items() if k not in {"cases", "historical_regressions", "knowledge_probes", "live_latency_summary"}}
    if knowledge:
        concise["knowledge_probes"] = {name: item["status"] for name, item in knowledge.items()}
    if probes:
        concise["historical_regressions"] = {name: item["status"] for name, item in probes.items()}
    print(json.dumps(concise, ensure_ascii=False, indent=2))
    observations = [*results.values(), *probes.values(), *knowledge.values()]
    if any(item["status"] in {"fail", "unavailable"} for item in observations):
        return 1
    if args.require_complete and any(item["status"] != "pass" for item in observations):
        return 2
    return 0 if any(item["status"] == "pass" for item in results.values()) else 2


def _live_observation(attempts: list[dict]) -> dict:
    if not attempts:
        return {"status": "not_run", "detail": "Requires a fresh memory backend per attempt"}
    if any(item["error"].startswith("transport:") for item in attempts):
        status = "unavailable"
    else:
        status = "pass" if all(item["passed"] for item in attempts) else "fail"
    return {"status": status, "attempts": attempts}


if __name__ == "__main__":
    raise SystemExit(main())
