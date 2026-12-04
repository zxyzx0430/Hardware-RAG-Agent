"""An unrelated context failure cannot establish tool accumulation."""
import pytest

from . import eval_v2_advanced_probes as adv


def test_context_error_before_tool_threshold_is_incomplete(tmp_path,monkeypatch):
    monkeypatch.setattr(adv,"window",lambda *args:None)
    class Harness:
        model="Text"
        def __init__(self):self.evidence={}
        def session(self,name):
            root=tmp_path/name;root.mkdir()
            return name,root
        def chat(self,sid,root,prompt,**kwargs):
            count=2 if prompt.startswith("Read every") else 1
            calls=[]
            for i in range(count):
                path=f"part-{i:02}.txt"
                calls.append({"tool":"read_file","args":{"path":path},"success":True,
                              "observed_call":True,"observed_result":True,"call_index":2*i,
                              "result_index":2*i+1,"result":{"output":(root/path).read_text(encoding="utf-8")}})
            marker=(root/"part-00.txt").read_text(encoding="utf-8").splitlines()[0]
            return {"calls":calls,"answer":marker,"error":"" if count==1 else "context",
                    "terminal":{"type":"done","success":True,"completed":True},
                    "events":[] if count==1 else [{"type":"error","code":"CONTEXT_LIMIT"}]},{}
    h=Harness()
    with pytest.raises(ValueError,match="threshold not independently established"):
        adv.tool_accumulation(h,"FIX-0123456789ABCDEF0123")
    assert h.evidence["observed_output_tokens"]<h.evidence["limit"]
