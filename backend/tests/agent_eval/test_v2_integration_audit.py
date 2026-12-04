"""Validate formal gates and the host-side oracle without an Agent or provider."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from . import eval_v2, eval_v2_oracles, scenario_v2


def test_formal_command_rejects_missing_freeze_before_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_v2,"freeze_inputs",lambda root:{"sha256":"current"})
    monkeypatch.setattr(eval_v2.golden,"main",lambda argv:pytest.fail("formal lane was dispatched"))
    with pytest.raises(SystemExit) as error:
        eval_v2.main(["l1","--scratch",str(tmp_path),"--out",str(tmp_path/"result.json")])
    assert error.value.code==2


@pytest.fixture
def outside_repo():
    with tempfile.TemporaryDirectory(prefix="integration-oracle-",dir=scenario_v2.ROOT.parent) as folder:
        yield Path(folder)


@pytest.mark.parametrize("case,file",[("C02","driver.py"),("C06","report.py")])
def test_black_box_oracle_rejects_original_and_accepts_trusted_reference(case,file,outside_repo):
    root=scenario_v2.prepare(case,outside_repo/"candidate")

    def trusted_observer(workspace,code,inputs):
        # This test only runs the checked-in original and trusted reference.
        wrapper="import sys; sys.path.insert(0, "+repr(str(workspace))+")\n"+code
        completed=subprocess.run([sys.executable,"-I","-B","-c",wrapper],
                                 input=json.dumps(inputs),capture_output=True,text=True,timeout=10)
        if completed.returncode!=0:
            return {"status":"fail"}
        return {"status":"observed","observations":json.loads(completed.stdout)}

    assert eval_v2_oracles.verify(case,root,71,observe=trusted_observer)["status"]=="fail"
    (root/file).write_text(scenario_v2.REFERENCE[case],encoding="utf-8")
    assert eval_v2_oracles.verify(case,root,71,observe=trusted_observer)["status"]=="pass"
    bogus=lambda *args:{"status":"observed","observations":"verified"}
    assert eval_v2_oracles.verify(case,root,71,observe=bogus)["status"]=="fail"


def test_incomplete_sample_does_not_inflate_strict_stability():
    attempts=[
        {"id":"A03","attempt":1,"outcome":"pass","full_agent_success":True},
        {"id":"A03","attempt":2,"outcome":"fail","full_agent_success":False},
        {"id":"C08","attempt":1,"outcome":"not_run","full_agent_success":None},
        {"id":"C08","attempt":2,"outcome":"not_run","full_agent_success":None},
    ]
    result=eval_v2.summarize_live(attempts,2,None)
    assert [row["rate"] for row in result["strict_stability"]]==[0.5,0.0]
    assert result["strict_stability"][0]["cases"]==1
