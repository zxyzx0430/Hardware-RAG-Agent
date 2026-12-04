"""Static checks for contract mappings. This module does not execute tests."""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path


def check_contracts(cases, root: Path):
    aliases = Counter((row.runner, row.target) for row in cases)
    duplicates = [target for (_, target), count in aliases.items() if count > 1]
    if duplicates:
        raise ValueError("duplicate L1 verifier targets: " + ", ".join(sorted(duplicates)))
    for row in cases:
        if row.runner == "live":
            continue
        file, _, selector = row.target.partition("::")
        path = root / ("backend" if row.runner == "pytest" else "frontend") / file
        contents = path.read_text(encoding="utf-8")
        if row.runner == "vitest":
            if not any(quote + selector + quote in contents for quote in ("'", '"', "`")):
                raise ValueError(f"{row.id}: Vitest title missing from {path.name}")
            continue
        block = ast.parse(contents, filename=str(path)).body
        parts = selector.split("::")
        for cls in parts[:-1]:
            node = next((n for n in block if isinstance(n, ast.ClassDef) and n.name == cls), None)
            block = node.body if node else []
        name = parts[-1].partition("[")[0]
        if not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name for n in block):
            raise ValueError(f"{row.id}: pytest selector missing from {path.name}")
    return {"modules": dict(sorted(Counter(row.module for row in cases).items())), "unique_verifier_targets": len(aliases)}
