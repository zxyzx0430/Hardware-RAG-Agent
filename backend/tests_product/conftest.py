"""Product-fix unit tests live outside backend/tests on purpose.

``backend/tests/`` is inside the evaluation fingerprint scope, so adding a file
there would change ``evaluation_sha256`` and break the "evaluator frozen"
guarantee for the Baseline-vs-Candidate comparison. This directory is a
sibling of ``backend/tests`` and is NOT matched by the freeze pathspec
(``-- backend/tests``), so product-fix tests can live in git without touching
the evaluator fingerprint.
"""
import sys
from pathlib import Path

# backend/ must be importable for `src.*` / `app.*` imports.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
