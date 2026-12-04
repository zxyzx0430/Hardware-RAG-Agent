import json

import pytest

from . import eval_v2_checkpoint as checkpoint


def test_resume_preserves_completed_and_never_replays_inflight(tmp_path):
    path=tmp_path/"progress.json"
    config={"requested":["A","B"],"repeats":2,"input_sha256":"fixture"}
    completed=[{"id":"A","attempt":1,"outcome":"pass","full_agent_success":True}]
    checkpoint.save(path,config=config,attempts=completed,in_flight={"id":"A","attempt":2})
    rows=checkpoint.load(path,config=config)
    assert rows[0]==completed[0]
    assert rows[1]["id"]=="A" and rows[1]["attempt"]==2
    assert rows[1]["outcome"]=="unavailable" and rows[1]["full_agent_success"] is None
    checkpoint.save(path,config=config,attempts=rows)
    assert checkpoint.load(path,config=config)==rows


def test_resume_refuses_changed_configuration_and_duplicate_attempts(tmp_path):
    path=tmp_path/"progress.json"
    config={"requested":["A"],"repeats":1,"input_sha256":"fixture"}
    checkpoint.save(path,config=config,attempts=[])
    with pytest.raises(ValueError):
        checkpoint.load(path,config={**config,"input_sha256":"different"})
    bad={"id":"A","attempt":1,"outcome":"pass"}
    checkpoint.save(path,config=config,attempts=[bad,bad])
    with pytest.raises(ValueError):
        checkpoint.load(path,config=config)
    data=json.loads(path.read_text(encoding="utf-8"))
    data["config"]["repeats"]=2
    path.write_text(json.dumps(data),encoding="utf-8")
    with pytest.raises(ValueError):
        checkpoint.load(path,config=config)


def test_live_entry_recovers_interrupted_attempt_without_calling_agent_again(tmp_path,monkeypatch):
    from . import eval_v2
    monkeypatch.setattr(eval_v2,"freeze_inputs",lambda root:{"sha256":"approved","files":{}})
    calls=[]
    def interrupted(*args,**kwargs):
        calls.append(args[0])
        raise KeyboardInterrupt()
    monkeypatch.setattr(eval_v2.eval_v2_live,"run_case",interrupted)
    common=["l2-live","--ids","A03","--scratch",str(tmp_path),"--url","http://127.0.0.1:12345",
            "--frozen-sha256","approved","--externally-isolated"]
    with pytest.raises(KeyboardInterrupt):
        eval_v2.main([*common,"--out",str(tmp_path/"first.json")])
    progress=list(tmp_path.glob("pinproof-attempts-*/progress.json"))
    assert len(progress)==1
    result=tmp_path/"resumed.json"
    assert eval_v2.main([*common,"--out",str(result),"--resume-progress",str(progress[0])])==2
    assert calls==["A03"]
    row=json.loads(result.read_text(encoding="utf-8"))["attempts"][0]
    assert row["outcome"]=="unavailable" and row["full_agent_success"] is None
