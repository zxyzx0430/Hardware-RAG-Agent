"""Summarize measured wall-clock intervals without imputing unobserved stages."""
from collections import defaultdict
from math import ceil, isfinite


def latency_summary(attempts):
    samples = defaultdict(list)

    def add(key, value):
        if type(value) in (int, float) and isfinite(value) and value >= 0:
            samples[key].append(value)

    for attempt in attempts:
        timing = attempt.get("timing") or {}
        add("client.total", timing.get("total_ms"))
        for name, stage in timing.get("stages", {}).items():
            add("client.stage." + name, stage.get("duration_ms"))
        start = timing.get("chat_request_start_ms")
        if start is not None:
            for name in ("response_headers_ms", "first_sse_ms", "first_text_ms", "terminal_ms"):
                offset = timing.get(name)
                if offset is not None:
                    add("client.request_to_" + name.removesuffix("_ms"), offset - start)
        for model_call in (attempt.get("model_timing") or {}).get("calls") or []:
            add("server.model.duration", model_call.get("duration_ms"))
            add("server.model.first_output", model_call.get("first_output_ms"))
        for call in attempt.get("calls", []):
            add("tool." + call["tool"], call.get("duration_ms"))
            retrieval = call.get("retrieval_timing")
            if not isinstance(retrieval, dict):
                continue
            hit = retrieval.get("cache_hit")
            cache = "hit" if hit is True else "miss" if hit is False else "unknown"
            for name, duration in retrieval.items():
                if name.endswith("_ms"):
                    add("search_docs." + cache + "." + name.removesuffix("_ms"), duration)
            for row in (retrieval.get("by_kb") or {}).values():
                for name, duration in row.items():
                    if name.endswith("_ms"):
                        add("search_docs.per_kb." + name.removesuffix("_ms"), duration)

    def stats(values):
        values = sorted(values)
        return {"n": len(values), "p50_ms": values[ceil(0.50 * len(values)) - 1],
                "p90_ms": values[ceil(0.90 * len(values)) - 1],
                "p95_ms": values[ceil(0.95 * len(values)) - 1],
                "p99_ms": values[ceil(0.99 * len(values)) - 1],
                "max_ms": values[-1], "quantile_method": "nearest_rank",
                "tail_sample_note": "fewer than 100 observations" if len(values) < 100 else None}

    return {key: stats(values) for key, values in sorted(samples.items())}
