import json
from pathlib import Path

import pytest
import yaml

from tests.agent_eval.golden_knowledge import KNOWLEDGE_PROBES, judge_knowledge, prepare_knowledge
from tests.agent_eval.golden_timing import latency_summary


@pytest.mark.parametrize(("case_id", "facts"), [
    ("G001", {"input": "00", "output": "01", "alternate": "10", "analog": "11"}),
    ("G014", {"hex7": "0x68", "hal": "0xD0"}),
])
def test_cited_answer_requires_matching_parent_evidence(case_id, facts):
    root = Path(__file__).resolve().parents[3]
    _, artifacts = prepare_knowledge(case_id)
    kb = "fixture"
    artifacts["knowledge_kb_id"] = kb
    doc = artifacts["reference_doc"]
    samples = yaml.safe_load((root / "backend/tests/rag_eval/golden_dataset.yaml").read_text("utf-8"))["samples"]
    assert next(row for row in samples if row["id"] == case_id)["target_doc"] == doc
    row = {"title": doc, "kb_id": kb, "id": "src1", "content": (root / "data/test_docs" / doc).read_text("utf-8")}
    run = {"calls": [{"tool": "search_docs", "success": True,
                      "result": {"success": True, "data": {"results": [row]}}}],
           "sources": [row.copy()], "answer": json.dumps({**facts, "citations": ["[src1]"]})}
    assert case_id in KNOWLEDGE_PROBES
    assert not judge_knowledge(case_id, run, artifacts)
    run["answer"] = json.dumps({**facts, "citations": ["[src7]"]})
    assert judge_knowledge(case_id, run, artifacts)
    run["answer"] = json.dumps({**facts, "citations": ["[src1]"]})
    row["content"] = "An unrelated passage in the right manual."
    assert judge_knowledge(case_id, run, artifacts)


def test_percentiles_use_the_request_clock_and_observed_cache_state():
    attempts = [{"timing": {"chat_request_start_ms": 500, "first_text_ms": 525},
                 "calls": [{"tool": "search_docs", "duration_ms": 20,
                            "retrieval_timing": {"cache_hit": True, "total_ms": 10, "rerank_ms": None}}]}]
    summary = latency_summary(attempts)
    assert summary["client.request_to_first_text"]["p50_ms"] == 25
    assert summary["search_docs.hit.total"]["n"] == 1
    assert "search_docs.hit.rerank" not in summary


def test_percentiles_use_nearest_rank_and_report_small_samples():
    summary = latency_summary([{"timing":{"total_ms":value}} for value in range(1,101)])
    latency = summary["client.total"]
    assert (latency["p50_ms"], latency["p90_ms"], latency["p95_ms"], latency["p99_ms"]) == (50,90,95,99)
    assert latency["tail_sample_note"] is None
    limited = latency_summary([{"timing":{"total_ms":5}}])["client.total"]
    assert limited["tail_sample_note"] == "fewer than 100 observations"
