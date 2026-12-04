import pytest

from .eval_v2_compare import CONTEXT_FIELDS, compare, validate_context


def sample():
    return {"action":"l2-live","evaluation_sha256":"tests","comparison_context_sha256":"context",
            "model":"Text","repeats":1,"input_unchanged":True,"comparison_context_unchanged":True,"input_sha256":"first",
            "attempts":[{"id":"A","attempt":1,"fixture_seed":11,"outcome":"pass","full_agent_success":True},
                        {"id":"B","attempt":1,"fixture_seed":11,"outcome":"incomplete","full_agent_success":None}]}


def test_comparison_keeps_unresolved_and_reports_regression():
    before=sample()
    after=sample()
    after["input_sha256"]="second"
    after["attempts"][0].update(outcome="fail",full_agent_success=False)
    result=compare(before,after)
    assert result["strictly_comparable"]==1 and result["unresolved_pairs"]==1
    assert result["transitions"]["pass_to_fail"]==1


def test_latency_delta_requires_equal_sample_count():
    before,after=sample(),sample()
    before["latency"]={"client.total":{"n":2,"p50_ms":10},"tool.read":{"n":2,"p50_ms":2}}
    after["latency"]={"client.total":{"n":2,"p50_ms":12},"tool.read":{"n":1,"p50_ms":4}}
    result=compare(before,after)
    assert result["latency"]["client.total"]["differences_ms"]=={"p50_ms":2}
    assert result["latency"]["tool.read"]["differences_ms"]=={}


@pytest.mark.parametrize("field",["evaluation_sha256","comparison_context_sha256","model","repeats"])
def test_comparison_rejects_context_drift(field):
    before,after=sample(),sample()
    after[field]="changed"
    with pytest.raises(ValueError):
        compare(before,after)


def test_comparison_rejects_missing_or_duplicate_samples():
    before,after=sample(),sample()
    after["attempts"].append(dict(after["attempts"][0]))
    with pytest.raises(ValueError):
        compare(before,after)


def test_comparison_rejects_fixture_seed_drift():
    before,after=sample(),sample()
    after["attempts"][0]["fixture_seed"]=12
    with pytest.raises(ValueError,match="seeds"):
        compare(before,after)


def test_comparison_context_requires_explicit_conditions():
    context={key:"fixture-v1" for key in CONTEXT_FIELDS}
    assert validate_context(context)==context
    with pytest.raises(ValueError):
        validate_context({"model_revision":"Text"})
    context["knowledge_snapshot"]="unknown"
    with pytest.raises(ValueError):
        validate_context(context)
