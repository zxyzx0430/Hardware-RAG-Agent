"""Contract-only tests; these do not run an Agent or establish TCP teardown."""
import json

import httpx
import pytest

from .eval_v2_pressure import stream_disconnect_pair


def test_stream_adapter_reconnects_and_checks_persisted_events():
    calls = []

    def frames(run, sequences):
        return "".join(
            f'id: {run}:{seq}\ndata: {json.dumps({"seq": seq, "type": "done" if seq == 3 else "text", "content": "answer", "success": True, "completed": True})}\n\n'
            for seq in sequences
        )

    def handler(request):
        calls.append(request)
        if request.method == "POST":
            run = "normal" if len([r for r in calls if r.method == "POST"]) == 1 else "fault"
            return httpx.Response(200, text=frames(run, [1, 2, 3]), headers={"content-type": "text/event-stream", "X-Run-Id": run})
        if request.url.path.endswith("/events"):
            seqs = [2, 3] if request.headers.get("Last-Event-ID") else [1, 2, 3]
            return httpx.Response(200, text=frames("fault", seqs))
        return httpx.Response(200, json={"status": "completed"})

    result = stream_disconnect_pair("http://127.0.0.1:1234", {}, {}, transport=httpx.MockTransport(handler), expected_answer="answeranswer")
    assert result["prefix_count"] == 1 and result["replay_count"] == 2
    assert result["server_disconnect_observed"] is None
    assert result["normal_answer_passed"] and result["treatment_answer_passed"]
    assert set(result["elapsed_seconds"]) == {"normal", "treatment", "recovery"}
    assert all(value >= 0 for value in result["elapsed_seconds"].values())
    assert next(r for r in calls if r.headers.get("Last-Event-ID")).headers["Last-Event-ID"] == "fault:1"


def test_stream_adapter_refuses_unisolated_or_nonlocal_targets():
    with pytest.raises(ValueError, match="isolation"):
        stream_disconnect_pair("http://127.0.0.1:1234", {}, {})
    with pytest.raises(ValueError, match="loopback"):
        stream_disconnect_pair("http://example.com", {}, {}, transport=httpx.MockTransport(lambda r: httpx.Response(200)))


def test_stream_adapter_rejects_gap_on_reconnect():
    count = 0
    def handler(request):
        nonlocal count
        if request.method == "POST":
            count += 1
            run = str(count)
            text = "".join(f'id: {run}:{i}\ndata: {{"seq":{i},"type":"{t}","success":true,"completed":true}}\n\n' for i, t in [(1, "token"), (2, "done")])
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream", "X-Run-Id": run})
        if request.url.path.endswith("/events"):
            return httpx.Response(200, text='id: 2:3\ndata: {"seq":3,"type":"done"}\n\n')
        return httpx.Response(200, json={"status": "completed"})
    with pytest.raises(ValueError, match="gap or duplicate"):
        stream_disconnect_pair("http://localhost:1234", {}, {}, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("payload,expected,match", [
    ({"type": "done", "success": False, "completed": False}, None, "successful completed"),
    ({"type": "done", "success": True, "completed": True}, "missing answer", "expected answer"),
])
def test_stream_adapter_rejects_bad_completion_and_missing_answer(payload, expected, match):
    def handler(request):
        body = dict(payload, seq=1)
        return httpx.Response(200, text=f'id: normal:1\ndata: {json.dumps(body)}\n\n',
                              headers={"content-type": "text/event-stream", "X-Run-Id": "normal"})
    with pytest.raises(ValueError, match=match):
        stream_disconnect_pair("http://localhost:1234", {}, {}, expected_answer=expected,
                               transport=httpx.MockTransport(handler))
