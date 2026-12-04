"""Verify the full report preserves lane coverage and unknown measurements."""
import json

from .eval_v2_report import summarize_layers


def test_report_preserves_partial_metrics_and_refuses_changed_receipt(tmp_path):
    good=tmp_path/"good.json"
    good.write_text(json.dumps({"input_sha256":"f","input_unchanged":True,
                                "counts":{"pass":2},"usage":{"estimated_cost_usd":None}}))
    changed=tmp_path/"changed.json"
    changed.write_text(json.dumps({"input_sha256":"different","input_unchanged":True,"counts":{"pass":10}}))
    result=summarize_layers({"l1":{"status":"incomplete","wall_ms":1,"receipt":str(good)},
                             "l2":{"status":"incomplete","receipt":str(changed)},
                             "l3":{"status":"incomplete","receipt":None}},"f")
    assert result["l1"]["receipt_inputs_match"] is True
    assert result["l1"]["metrics"]["counts"]=={"pass":2}
    assert result["l1"]["metrics"]["usage"]["estimated_cost_usd"] is None
    assert result["l1"]["metrics"]["latency"] is None
    assert result["l2"]["receipt_inputs_match"] is False and result["l2"]["metrics"] is None
    assert result["l3"]["receipt_inputs_match"] is False and result["l3"]["metrics"] is None
