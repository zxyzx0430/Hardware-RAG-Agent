"""Report arithmetic and missing-data mutation tests; no formal model calls."""
from . import eval_v2_measurements as m
from .eval_v2 import summarize_live

def test_denominator_never_treats_partial_or_unavailable_as_success():
    rows=[{"id":"A","outcome":"pass","full_agent_success":True},
          {"id":"B","outcome":"fail","full_agent_success":False},
          {"id":"C","outcome":"probe_pass","full_agent_success":None},
          {"id":"D","outcome":"unavailable","full_agent_success":None}]
    d=m.strict_counts(rows)
    assert d["strict_observed"]==2 and d["strict_unresolved"]==2
    assert d["strict_success_rate_observed"]==.5
    assert d["strict_success_rate_all"] is None
    assert m.strict_counts(rows[:2])["strict_success_rate_all"]==.5

def test_missing_token_fields_are_null_and_aliases_normalized():
    r=m.usage_fields([{"tokens":{"prompt_tokens":100,"cached_prompt_tokens":20}},{"tokens":None}])
    assert r["prompt_tokens"]=={"observed":1,"expected":2,"sum_observed":100,"complete_sum":None}
    assert r["cached_tokens"]["sum_observed"]==20
    assert r["completion_tokens"]["sum_observed"] is None
    assert m.usage_fields([{"tokens":{"cached_tokens":0}}])["cached_tokens"]["complete_sum"]==0

def test_pressure_difference_requires_comparable_observed_numbers():
    normal=m.phase_metrics([{"tokens":{"total_tokens":100}}],1000)
    treatment=m.phase_metrics([{"tokens":{"total_tokens":200}}],2000)
    recovery=m.phase_metrics([{"tokens":None}],500)
    report=m.compare_phases({"normal":normal,"treatment":treatment,"recovery":recovery},basis="client chat")
    assert report["comparison_verified"] is False
    assert report["differences"]["treatment"]["wall_ratio"]==2
    assert report["differences"]["treatment"]["token_delta"]["total_tokens"]==100
    assert report["differences"]["recovery"]["token_delta"]["total_tokens"] is None

def test_st10_replay_is_not_a_second_model_call_or_comparable_latency():
    row={"id":"ST10","attempt":1,"outcome":"probe_pass","full_agent_success":None,
         "evidence":{"disconnect_branches":[{"boundary":"first_text","phase_ms":{"normal":100,"treatment_until_close":20,"recovery":30,"treatment_total":60},
            "normal_usage":{"total_tokens":9},"treatment_usage":{"total_tokens":9}}]}}
    x=m.pressure_summary([row])[0]["comparisons"][0]
    assert x["differences"]["treatment"]["wall_delta_ms"]==-40
    assert x["phases"]["recovery"]["rounds"]==0
    assert x["differences"]["recovery"]["wall_delta_ms"] is None

def test_summary_exposes_missing_metrics_and_strict_coverage():
    row={"id":"ST17","outcome":"probe_pass","full_agent_success":None,
         "phases":{k:{"run":{"tokens":None,"calls":[],"timing":{}},"wall_ms":i+1} for i,k in enumerate(m.PHASES)}}
    summary=summarize_live([row],1,None)
    assert summary["denominator"]["strict_success_rate_all"] is None
    assert summary["usage"]["partial_token_sums"]["total_tokens"] is None
    assert summary["pressure_comparisons"][0]["comparisons"][0]["differences"]["treatment"]["wall_delta_ms"]==1
