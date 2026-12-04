"""F06 tests use actual product snapshot/undo code and a scripted chat transport."""
from __future__ import annotations
import json
from pathlib import Path

import httpx
import pytest

from . import eval_v2_undo_probe as undo
from .test_v2_state_pressure import outside,base,done,frames,call


@pytest.mark.parametrize("mutation",[None,"bad_snapshot","bad_conflict"])
def test_undo_real_git_contract(outside,monkeypatch,mutation):
    from src.agent.tools.groups.file_ops import _git_snapshot as product
    paused={}
    def handle(req):
        path=req.url.path
        body=json.loads(req.content) if req.content else {}
        if path.endswith("/chat"):
            root=Path(body["workspace_root"])
            monkeypatch.setattr(product,"ROOT_DIR",root)
            if "undo_edit" in body["messages"][0]["content"]:
                cid="undo-"+body["session_id"]
                paused[cid]=root
                return frames([{"type":"tool_confirm_required","calls":[{"name":"undo_edit","args":{},"call_id":cid}]}])
            token=product._begin_snapshot([str(root/"config.json")],"write_file")
            assert token is not None
            content='{"baud":115200}'
            (root/"config.json").write_bytes(content.encode())
            if mutation!="bad_snapshot":product._finish_snapshot(token)
            return done("written",call("write_file",{"path":"config.json","content":content},{"success":True},cid="write"))
        if path.endswith("/agent-sandbox/resume"):
            cid=body["call_id"]
            root=paused[cid]
            monkeypatch.setattr(product,"ROOT_DIR",root)
            if mutation=="bad_conflict" and root.name=="conflict":
                (root/"config.json").write_bytes(b'{"baud":115200}')
            result=product.undo_latest_snapshot()
            if isinstance(result,tuple):
                return done("UNDONE",call("undo_edit",{},{"success":True,"reverted_files":result[0]},cid))
            return done("CONFLICT",call("undo_edit",{},{"success":False,"reverted_files":[]},cid,False))
        return base(req,body)
    result=undo.run_case("F06","http://127.0.0.1:1",outside,"Text",1,transport=httpx.MockTransport(handle))
    assert result["full_agent_success"] is None
    assert result["outcome"]==("probe_pass" if mutation is None else "fail"),result
    if mutation is None:
        assert set(result["evidence"])=={"restore","conflict"}
        assert result["evidence"]["restore"]["before_undo"]["unstaged.txt"]==result["evidence"]["restore"]["after_undo"]["unstaged.txt"]
