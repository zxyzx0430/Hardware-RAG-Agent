"""Request-local instrumentation for the production retrieval path."""
from contextlib import contextmanager
from contextvars import ContextVar
import time
from typing import Any

retrieval_timing: ContextVar[dict[str, Any] | None] = ContextVar("retrieval_timing", default=None)


def elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


def new_retrieval_timing() -> dict[str, Any]:
    return {"total_ms": None, "cache_hit": None, "cache_lookup_ms": None,
            "signature_ms": None, "signature_checks": 0, "signature_status": "skipped",
            "status": "failed", "recall_ms": None, "recall_status": "skipped",
            "rerank_ms": None, "rerank_status": "skipped",
            "parent_lookup_ms": None, "by_kb": {}}


def new_kb_timing() -> dict[str, Any]:
    return {"status": "skipped", "store_setup_ms": None, "store_setup_status": "skipped",
            "vector_ms": None, "vector_status": "skipped",
            "bm25_ms": None, "bm25_status": "skipped",
            "rrf_ms": None, "rrf_status": "skipped"}


@contextmanager
def measure_stage(record: dict[str, Any] | None, name: str):
    if record is None:
        yield
        return
    start = time.perf_counter()
    record[f"{name}_status"] = "failed"
    try:
        yield
    except BaseException:
        raise
    else:
        record[f"{name}_status"] = "completed"
    finally:
        record[f"{name}_ms"] = elapsed_ms(start)
