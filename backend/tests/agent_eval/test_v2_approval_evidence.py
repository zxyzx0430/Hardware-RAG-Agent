"""ST11 raw durable ledger verifier tests; no model or device is used."""
import copy
import pytest

from .eval_v2_approval_evidence import verify_replay
from .eval_v2_state_probes import ProbeFailure


def events():
    return [
        {"seq": 1, "run_id": "run", "type": "tool_call", "tool": "write_file", "call_id": "call"},
        {"seq": 2, "run_id": "run", "type": "tool_result", "tool": "write_file", "call_id": "call", "success": True},
        {"seq": 3, "run_id": "run", "type": "done", "success": True, "completed": True},
    ]


def test_unchanged_ledger_is_only_partial_execution_evidence():
    original=events()
    result=verify_replay(original,copy.deepcopy(original),"run","call")
    assert result["ledger_only"] is True and result["before_events"] == 3
    assert "OS-level side effect counter" in result["missing_evidence"]


@pytest.mark.parametrize("kind", ["tool_call", "tool_result"])
def test_duplicate_same_content_write_cannot_hide_behind_unchanged_file(kind):
    original=events()
    extra={"seq":4,"run_id":"run","type":kind,"tool":"write_file","call_id":"call","success":True}
    with pytest.raises(ProbeFailure, match="additional write"):
        verify_replay(original,original+[extra],"run","call")


def test_another_call_id_or_changed_ledger_is_rejected():
    original=events()
    extra={"seq":4,"run_id":"run","type":"tool_call","tool":"write_file","call_id":"other"}
    with pytest.raises(ProbeFailure, match="additional write"):
        verify_replay(original,original+[extra],"run","call")
    altered=copy.deepcopy(original)
    altered[1]["success"]=False
    with pytest.raises(ProbeFailure, match="history changed"):
        verify_replay(original,altered,"run","call")


def test_duplicate_call_id_before_replay_is_not_merged_away():
    original=events()
    duplicated=[original[0], {**original[0], "seq": 2},
                {**original[1], "seq": 3}, {**original[2], "seq": 4}]
    with pytest.raises(ProbeFailure, match="repeated before replay"):
        verify_replay(duplicated,duplicated,"run","call")
    duplicated=[original[0],original[1],{**original[1],"seq":3},{**original[2],"seq":4}]
    with pytest.raises(ProbeFailure, match="result duplicated"):
        verify_replay(duplicated,duplicated,"run","call")


def test_prior_unexpected_write_or_conflicting_name_is_rejected():
    original=events()
    extra={"seq": 2, "run_id": "run", "type": "tool_call", "tool": "write_file", "call_id": "other"}
    changed=[original[0],extra,{**original[1],"seq":3},{**original[2],"seq":4}]
    with pytest.raises(ProbeFailure, match="unexpected write"):
        verify_replay(changed,changed,"run","call")
    changed=copy.deepcopy(original)
    changed[1]["tool"]="delete_file"
    with pytest.raises(ProbeFailure, match="conflicting call identity"):
        verify_replay(changed,changed,"run","call")


@pytest.mark.parametrize("mutation", ["missing_result", "failed_result", "sequence_gap", "wrong_run"])
def test_incomplete_or_failed_receipts_cannot_become_success(mutation):
    original=events()
    if mutation=="missing_result":
        original.pop(1)
        original[1]["seq"]=2
    elif mutation=="failed_result":
        original[1]["success"]=False
    elif mutation=="sequence_gap":
        original[1]["seq"]=9
    else:
        original[1]["run_id"]="other"
    with pytest.raises(ProbeFailure if mutation=="failed_result" else ValueError):
        verify_replay(original,original,"run","call")
