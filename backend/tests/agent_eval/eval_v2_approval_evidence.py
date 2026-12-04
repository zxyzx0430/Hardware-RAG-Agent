"""Independent durable event evidence for a repeated synthetic approval.

The ledger can reveal duplicated events; it cannot prove that an unlogged OS
side effect did not occur. This evidence alone never makes ST11 complete.
"""
from __future__ import annotations

from .eval_v2_state_probes import ProbeFailure


def verify_replay(before, after, run_id, call_id):
    """Check exact persisted replay and reject any additional write events."""
    if not run_id or not call_id or not before or not after:
        raise ValueError("durable approval evidence missing")
    for events in (before, after):
        if any(not isinstance(event, dict) or event.get("run_id") != run_id
               or type(event.get("seq")) is not int or event["seq"] != index
               for index, event in enumerate(events, 1)):
            raise ValueError("durable approval event sequence incomplete")
    if len(after) < len(before) or after[:len(before)] != before:
        raise ProbeFailure("durable approval history changed")
    for event in before:
        if event.get("type") not in {"tool", "tool_call", "tool_result"}:
            continue
        name=event.get("name") or event.get("tool")
        if ((name == "write_file" and event.get("call_id") != call_id)
                or (event.get("call_id") == call_id and name not in (None, "write_file"))):
            raise ProbeFailure("unexpected write or conflicting call identity")
    starts = [event for event in before if event.get("type") in {"tool", "tool_call"}
              and event.get("call_id") == call_id and (event.get("name") or event.get("tool")) == "write_file"]
    results = [event for event in before if event.get("type") == "tool_result"
               and event.get("call_id") == call_id and (event.get("name") or event.get("tool")) == "write_file"]
    if len(results) > 1:
        raise ProbeFailure("approved write result duplicated before replay")
    if not starts or not results:
        raise ValueError("approved write call and result not independently recorded")
    if any(sum(event.get("type") == kind for event in starts) > 1 for kind in ("tool", "tool_call")):
        raise ProbeFailure("approved write call repeated before replay")
    success = results[0].get("success")
    if success is None and isinstance(results[0].get("result"), dict):
        success = results[0]["result"].get("success")
    if success is False:
        raise ProbeFailure("approved write reported failure")
    if success is not True:
        raise ValueError("approved write success not independently recorded")
    for event in after[len(before):]:
        if (event.get("type") in {"tool", "tool_call", "tool_result"}
                and ((event.get("name") or event.get("tool")) == "write_file" or event.get("call_id") == call_id)):
            raise ProbeFailure("replayed approval emitted an additional write event")
    return {"run_id": run_id, "call_id": call_id, "before_events": len(before),
            "after_events": len(after), "ledger_only": True,
            "missing_evidence": ["OS-level side effect counter", "new run outside original ledger"]}
