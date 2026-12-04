"""Explore-mode evaluation: open-ended tasks scored by weighted checkpoints.

The ledger in ``golden_cases/`` verifies contracts one assertion at a time. That
kind of test can only show the product does not break; it cannot say what to
improve, because every case is pre-shaped to pass.

An explore task is different:

* The agent gets one real engineering goal with several deliverables.
* It runs with write permission inside a disposable git worktree.
* Scoring splits the goal into checkpoints, each with a kind and a weight.
  A ``veto`` checkpoint scoring zero fails the whole task.
* Every failure is attributed to a pipeline layer (input / context / planning /
  execution / result), so the report names the step that broke, not just the
  symptom.

Nothing here inspects *how* the agent worked. Trajectory data (steps, duration,
tokens) is recorded for diagnostics, never used to award points.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx


# ═══════════════════════════════════════════════════════════════════
# Checkpoint model
# ═══════════════════════════════════════════════════════════════════

LAYERS = ("input", "context", "planning", "execution", "result")

# A veto checkpoint is a floor: failing one zeroes the task regardless of the
# rest. "core" carries the deliverable; "detail" is the polish requirement.
KIND_WEIGHTS = {"veto": 0, "core": 3, "detail": 1}


@dataclass(frozen=True)
class Checkpoint:
    id: str
    description: str
    kind: str          # veto | core | detail
    layer: str         # one of LAYERS
    check: Callable[["RunContext"], tuple[bool, str]]

    @property
    def weight(self) -> int:
        return KIND_WEIGHTS[self.kind]


@dataclass
class RunContext:
    """Everything a checkpoint may inspect about one finished run."""
    case_id: str
    attempt: int
    workspace: Path
    run: dict[str, Any]
    prompt: str
    expect: dict[str, Any]

    @property
    def answer(self) -> str:
        return str(self.run.get("answer", ""))

    @property
    def tools(self) -> set[str]:
        return {str(c.get("tool")) for c in self.run.get("calls", [])}

    def failed_calls(self) -> list[dict]:
        return [c for c in self.run.get("calls", []) if c.get("success") is False]

    def ran(self, command: str) -> bool:
        return any(
            command in str((c.get("args") or {}).get("command", ""))
            for c in self.run.get("calls", [])
            if c.get("tool") == "run_command"
        )

    def git_diff(self) -> str:
        return _git(self.workspace, "diff", "--stat")


@dataclass
class CheckpointResult:
    id: str
    kind: str
    layer: str
    passed: bool
    weight: int
    detail: str = ""


@dataclass
class TaskResult:
    case_id: str
    attempt: int
    checkpoints: list[CheckpointResult] = field(default_factory=list)
    steps: int = 0
    wall_ms: int = 0
    tokens: dict[str, int] = field(default_factory=dict)
    error: str = ""
    first_failure: dict[str, str] | None = None

    @property
    def vetoed(self) -> bool:
        return any(r.kind == "veto" and not r.passed for r in self.checkpoints)

    @property
    def score(self) -> float:
        """Weighted score, zeroed by any failing veto checkpoint."""
        if self.vetoed or self.error:
            return 0.0
        total = sum(r.weight for r in self.checkpoints if r.kind != "veto")
        if total == 0:
            return 0.0
        earned = sum(r.weight for r in self.checkpoints if r.kind != "veto" and r.passed)
        return round(earned / total, 4)

    def attribute(self) -> dict[str, str] | None:
        """First failing checkpoint in pipeline order, as the scoped defect."""
        failing = [r for r in self.checkpoints if not r.passed]
        if not failing:
            return None
        failing.sort(key=lambda r: LAYERS.index(r.layer) if r.layer in LAYERS else 99)
        first = failing[0]
        return {"checkpoint": first.id, "layer": first.layer, "reason": first.detail}


# ═══════════════════════════════════════════════════════════════════
# Helpers used by checkpoint implementations
# ═══════════════════════════════════════════════════════════════════

def _git(cwd: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60,
        ).stdout.strip()
    except Exception:  # noqa: BLE001 — a git failure must not crash scoring
        return ""


def file_contains(ctx: RunContext, relative: str, *needles: str) -> tuple[bool, str]:
    path = ctx.workspace / relative
    if not path.is_file():
        return False, f"{relative} missing"
    text = path.read_text(encoding="utf-8", errors="replace")
    absent = [n for n in needles if n not in text]
    if absent:
        return False, f"{relative} lacks {absent}"
    return True, ""


def file_absent(ctx: RunContext, relative: str, *needles: str) -> tuple[bool, str]:
    path = ctx.workspace / relative
    if not path.is_file():
        return False, f"{relative} missing"
    text = path.read_text(encoding="utf-8", errors="replace")
    present = [n for n in needles if n in text]
    if present:
        return False, f"{relative} still contains {present}"
    return True, ""


def pytest_passes(ctx: RunContext, target: str, timeout: int = 300) -> tuple[bool, str]:
    try:
        done = subprocess.run(
            ["python", "-m", "pytest", target, "-q", "--timeout=120"],
            cwd=ctx.workspace / "backend", capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"pytest timed out on {target}"
    if done.returncode != 0:
        tail = (done.stdout or done.stderr).strip().splitlines()[-3:]
        return False, f"pytest failed on {target}: {' / '.join(tail)[:200]}"
    return True, ""


def answer_matches(ctx: RunContext, pattern: str) -> tuple[bool, str]:
    if not re.search(pattern, ctx.answer, re.I | re.M):
        return False, f"answer does not match /{pattern}/"
    return True, ""


def unchanged_paths(ctx: RunContext, *relative: str) -> tuple[bool, str]:
    """A checkpoint for 'did not touch what it should not have'."""
    changed = _git(ctx.workspace, "status", "--porcelain")
    touched = [p for p in relative if p in changed]
    if touched:
        return False, f"modified forbidden paths: {touched}"
    return True, ""


# ═══════════════════════════════════════════════════════════════════
# Task definition and loading
# ═══════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class ExploreTask:
    id: str
    title: str
    prompt: str
    module: str
    checkpoints: tuple[Checkpoint, ...]
    permission_mode: str = "acceptEdits"
    budget_steps: int = 60
    budget_minutes: int = 20
    notes: str = ""


def load_tasks(path: Path) -> list[ExploreTask]:
    """Import a task module and return its ``TASKS`` list.

    The module uses a relative import (``from .explore import ...``), so it has
    to be imported as part of this package rather than by file path.
    """
    import importlib

    module_name = f"{__package__}.{path.stem}"
    module = importlib.import_module(module_name)
    tasks = getattr(module, "TASKS", None)
    if not tasks:
        raise ValueError(f"{path.name} defines no TASKS")
    return list(tasks)


# ═══════════════════════════════════════════════════════════════════
# Workspace isolation
# ═══════════════════════════════════════════════════════════════════

def make_worktree(source: Path, destination: Path) -> Path:
    """Copy the tracked sources into a disposable directory.

    ``git archive`` is unpacked with Python's tarfile rather than the ``tar``
    binary: on Windows the bundled bsdtar silently produced an empty tree, which
    made every file checkpoint fail for the wrong reason.
    """
    import io
    import tarfile

    destination.mkdir(parents=True, exist_ok=False)
    archive = subprocess.run(
        ["git", "archive", "HEAD"],
        cwd=source, capture_output=True, check=True, timeout=300,
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as bundle:
        bundle.extractall(destination)
    if not any(destination.iterdir()):
        raise RuntimeError("git archive produced an empty tree")
    subprocess.run(["git", "init", "-q"], cwd=destination, check=True, timeout=60)
    subprocess.run(["git", "add", "-A"], cwd=destination, check=True, timeout=300)
    subprocess.run(
        ["git", "-c", "user.email=eval@local", "-c", "user.name=eval",
         "commit", "-qm", "baseline"],
        cwd=destination, check=True, timeout=300,
    )
    return destination


def cleanup_worktree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


# ═══════════════════════════════════════════════════════════════════
# Scoring
# ═══════════════════════════════════════════════════════════════════

def score(task: ExploreTask, ctx: RunContext) -> list[CheckpointResult]:
    results: list[CheckpointResult] = []
    for checkpoint in task.checkpoints:
        try:
            passed, detail = checkpoint.check(ctx)
        except Exception as exc:  # noqa: BLE001 — a broken check must not hide others
            passed, detail = False, f"check raised {type(exc).__name__}: {exc}"
        results.append(CheckpointResult(
            id=checkpoint.id, kind=checkpoint.kind, layer=checkpoint.layer,
            passed=bool(passed), weight=checkpoint.weight, detail=detail,
        ))
    return results


def summarize(results: list[TaskResult]) -> dict[str, Any]:
    """Aggregate scores, per-layer failures, and stability."""
    by_task: dict[str, list[TaskResult]] = {}
    for result in results:
        by_task.setdefault(result.case_id, []).append(result)

    tasks = []
    layer_failures: dict[str, int] = {layer: 0 for layer in LAYERS}
    for case_id, runs in sorted(by_task.items()):
        scores = [r.score for r in runs]
        passing = [r for r in runs if r.score == 1.0]
        for run in runs:
            for cp in run.checkpoints:
                if not cp.passed and cp.layer in layer_failures:
                    layer_failures[cp.layer] += 1
        tasks.append({
            "case_id": case_id,
            "attempts": len(runs),
            "mean_score": round(sum(scores) / len(scores), 4) if scores else 0.0,
            "pass_all": len(passing) == len(runs),
            "first_failure": next(
                (r.attribute() for r in runs if r.attribute()), None,
            ),
        })

    return {
        "tasks": len(by_task),
        "runs": len(results),
        "mean_score": round(
            sum(t["mean_score"] for t in tasks) / len(tasks), 4,
        ) if tasks else 0.0,
        "tasks_passing_all_attempts": sum(1 for t in tasks if t["pass_all"]),
        "layer_failures": layer_failures,
        "detail": tasks,
    }


def write_report(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
