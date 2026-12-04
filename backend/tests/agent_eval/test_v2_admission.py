"""Independent runtime admission regressions, no Agent/model calls."""
import json
from types import SimpleNamespace
import pytest
from . import eval_v2_admission as gate

def test_loopback_aliases_do_not_count_as_independent():
    assert gate.instance_errors("http://127.0.0.1:58081","http://127.0.0.1:58082",
                                ["http://127.0.0.1:58083"],["http://127.0.0.1:58084"])==[]
    for alias in ("http://127.0.0.1:58081/api/","http://[::1]:58081/api"):
        assert any("share" in x for x in gate.instance_errors("http://127.0.0.1:58081",alias,[],[]))
    for bad in ("https://127.0.0.1:58081","http://example.invalid:58081","http://127.0.0.1:80","http://127.0.0.1:58081?x=1"):
        with pytest.raises(ValueError):gate.origin(bad)

def test_image_identity_and_linux_requirements(monkeypatch):
    image="sha256:"+"a"*64
    for record,passes in (({"Id":image,"Os":"linux","Architecture":"amd64","Size":1024},True),
                          ({"Id":image,"Os":"windows"},False),({"Id":"other","Os":"linux"},False)):
        monkeypatch.setattr(gate.subprocess,"run",lambda *a,**k:SimpleNamespace(returncode=0,stdout=json.dumps([record]).encode()))
        if passes:assert gate.image_receipt(image)["id"]==image
        else:
            with pytest.raises(ValueError):gate.image_receipt(image)

def test_fault_control_rejects_active_and_shared_workspace(tmp_path):
    control=tmp_path/"control";control.mkdir()
    scratch=tmp_path/"scratch";scratch.mkdir()
    (control/"active.json").write_text("{}")
    with pytest.raises(ValueError,match="already active"):gate.fault_receipt("http://127.0.0.1:58081",control,scratch)
    with pytest.raises(ValueError,match="separate"):gate.fault_receipt("http://127.0.0.1:58081",control,tmp_path)


def test_target_smoke_requires_all_real_build_evidence(tmp_path):
    from . import scenario_v2_target_build as target
    image="sha256:"+"a"*64
    manifests={name:{"version":"7.0.1" if name=="platform" else "1", "sha256":"a"*64}
               for name in ("platform","framework","compiler","esptool")}
    ref={"status":"observed","image":image,"build":{"exit_code":0},
         "host_compile":{"exit_code":0},"behavior":{"exit_code":0},
         "artifact":{"size":32,"sha256":"b"*64,"esp_image_magic":True},
         "toolchain":{"platformio_version":"6.1.19","manifests":manifests}}
    report={"image":image,"network":"none","model_runs":0,"physical_device":None,"passed":True,
            "cases":[{"id":case,"reference":ref,"reference_pass":True,
                      "initial":{"image":image,"build":{"exit_code":1}}}
                     for case in sorted(target.IDS)]}
    path=tmp_path/"smoke.json"
    def verify(value):
        path.write_text(json.dumps(value),encoding="utf-8")
        return gate.firmware_smoke_receipt(image,path)
    assert verify(report)["passed"] is True
    with pytest.raises(ValueError,match="smoke receipt"):
        gate.firmware_smoke_receipt(image,path,sdk_identity={"volume":"other","lock_sha256":"a"*64})
    with pytest.raises(ValueError,match="smoke receipt"):
        gate.firmware_smoke_receipt(image,path,forbidden_roots=(tmp_path,))
    for mutation in (lambda r:r.update(image="sha256:"+"c"*64),
                     lambda r:r["cases"].pop(),
                     lambda r:r["cases"][0]["reference"]["build"].update(exit_code=1),
                     lambda r:next(x for x in r["cases"] if x["id"]=="C05")["initial"]["build"].update(exit_code=0),
                     lambda r:r.update(network="bridge")):
        bad=json.loads(json.dumps(report))
        mutation(bad)
        with pytest.raises(ValueError,match="smoke receipt"):
            verify(bad)
