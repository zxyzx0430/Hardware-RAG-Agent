"""Fingerprint the evaluator inputs before any formal execution."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path


SCOPE = (
    "backend/app", "backend/src", "backend/tests", "backend/main.py", "backend/pytest.ini",
    "backend/pyproject.toml", "backend/uv.lock", "backend/requirements.txt",
    "frontend/src", "frontend/package.json", "frontend/pnpm-lock.yaml", "frontend/vitest.config.ts",
    "data/test_docs", "pyproject.toml", "uv.lock", "docs/api-contract.md",
)


def freeze_inputs(root: Path):
    listed = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SCOPE],
        cwd=root,
    )
    paths = sorted(set(os.fsdecode(listed).split("\0")) - {""})
    files = {}
    for name in paths:
        relative = Path(name)
        if {"results", "__pycache__"} & set(relative.parts) or relative.name.startswith(("keys_store", ".enc_key", ".env")):
            continue
        path = root / relative
        if not path.is_file():
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"unsafe evaluation input: {name}")
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return {"sha256": hashlib.sha256(encoded).hexdigest(), "files": files}


def require_frozen(expected, snapshot):
    if not expected or expected != snapshot["sha256"]:
        raise ValueError("formal execution requires the approved source fingerprint printed by the freeze action")


def evaluation_fingerprint(snapshot):
    """Hash test sources and fixtures separately from the product under test."""
    selected={name:value for name,value in snapshot["files"].items()
              if name.startswith(("backend/tests/","data/test_docs/"))
              or (name.startswith("frontend/src/") and
                  (".test." in name or ".spec." in name))}
    encoded=json.dumps(selected,sort_keys=True,separators=(",",":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
