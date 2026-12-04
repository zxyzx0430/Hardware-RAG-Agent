"""Iteration four verifier self-tests; no real models or external services."""
import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
from . import eval_v2_run_probes as runs,eval_v2_external_runtime as external,eval_v2_external_probes as external_probe
from . import eval_v2_media_probes as media,eval_v2_history_probes as history
from . import eval_v2_hardware_probes as hardware,eval_v2
from .eval_v2_state_probes import ProbeFailure
from .test_v2_state_pressure import outside,response,frames,call,done,base

MARKER="FIX-0123456789ABCDEF0123"
def test_pinned_github_real_importer(outside):
    from src.skills.github_import import GitHubSkillImporter,GitHubTransportError
    from src.skills.repository import SkillRepository
    row={"fixture_id":"0123456789abcdef","marker":MARKER}
    spec=external.skill_fixture(**row)
    class Transport:
        def get(self,url,*,max_bytes,timeout):
            return external.github_response(row,url,max_bytes)
    repo=SkillRepository(outside/"skills",scope="project",staging_root=outside/"staging")
    importer=GitHubSkillImporter(repo,Transport())
    preview=importer.preview(spec["url"],ref=spec["commit_sha"],path=spec["path"])
    assert preview["source"]=={k:spec[k] for k in ("owner","repo","commit_sha","path")}
    assert preview["candidates"][0]["name"]==spec["name"]
    assert preview["candidates"][0]["compatibility_status"]=="supported"
    assert repo.list_skills()==[]
    installed=importer.import_skills(preview["source"],[spec["path"]])
    assert installed[0]["id"]==spec["name"]
    actual=repo.get_skill(spec["name"])
    assert actual["source"]["commit_sha"]==spec["commit_sha"]
    assert repo.read_skill_resource(spec["name"],"references/note.md",actual["content_hash"])==MARKER+"\n"
    with pytest.raises(GitHubTransportError):
        external.github_response(row,"https://raw.githubusercontent.com/"+spec["owner"]+"/"+spec["repo"]+"/main/SKILL.md",10000)


def test_preview_evidence_is_bound_to_actual_fixture_transport(outside):
    from src.skills.github_import import GitHubSkillImporter
    from src.skills.repository import SkillRepository
    row={"fixture_id":"0123456789abcdef","marker":MARKER}
    spec=external.skill_fixture(**row)
    receipts=[]
    class Transport:
        def get(self,url,*,max_bytes,timeout):
            result=external.github_response(row,url,max_bytes)
            receipts.append({"target":"github_fixture_transport","url":url,"status":result.status,
                             "response_sha256":hashlib.sha256(result.body).hexdigest()})
            return result
    repo=SkillRepository(outside/"skills",scope="project",staging_root=outside/"staging")
    preview=GitHubSkillImporter(repo,Transport()).preview(spec["url"],ref=spec["commit_sha"],path=spec["path"])
    assert preview["source"]["commit_sha"]==spec["commit_sha"] and repo.list_skills()==[]
    external_probe.verify_preview_receipts(receipts,spec,**row)
    for index in range(len(receipts)):
        damaged=[dict(r) for r in receipts]
        damaged[index]["response_sha256"]="wrong"
        if damaged[index]["url"].endswith((spec["commit_sha"],"recursive=1","SKILL.md")):
            with pytest.raises(ProbeFailure):
                external_probe.verify_preview_receipts(damaged,spec,**row)
            with pytest.raises(ProbeFailure):
                external_probe.verify_preview_receipts(receipts[:index]+receipts[index+1:],spec,**row)
            damaged[index]["response_sha256"]=receipts[index]["response_sha256"]
            damaged[index]["status"]=503
            with pytest.raises(ProbeFailure):
                external_probe.verify_preview_receipts(damaged,spec,**row)

def test_explicit_install_prompt_admitted():
    from src.agent.tools.groups.skills.install_tool import parse_explicit_install_intent
    spec=external.skill_fixture("0123456789abcdef",MARKER)
    intent=parse_explicit_install_intent("安装这个技能 "+spec["url"])
    assert intent and intent.url==spec["url"]

def test_webfetch_real_conversion_and_isolated_transport(outside,monkeypatch):
    import asyncio
    from src.agent.tools.groups.retrieval import webfetch
    from src.skills.github_import import UrllibGitHubTransport
    from .eval_v2_fault_runtime import Controller
    from src.agent.exceptions import ToolContext
    c=Controller(outside);c.ready_id="fixture"
    for obj,key in ((webfetch,"_resolve_addresses"),(webfetch.WebFetchTool,"_fetch_html"),(UrllibGitHubTransport,"get")):
        monkeypatch.setattr(obj,key,getattr(obj,key))
    monkeypatch.setenv("WEBFETCH_ALLOWED_HOSTS",external.WEB_HOST)
    row={"profile":"WEB_FETCH","phase":"normal","nonce":"a"*32,"marker":MARKER}
    (outside/"active.json").write_text(json.dumps(row),encoding="utf-8")
    external.install(c)
    url="https://"+external.WEB_HOST+"/manual"
    result=asyncio.run(webfetch.WebFetchTool().execute({"url":url,"prompt":"extract"},ToolContext()))
    assert MARKER in result["content"] and result["url"]==url and result["truncated"] is False
    with pytest.raises(RuntimeError):
        asyncio.run(webfetch.WebFetchTool().execute({"url":"http://127.0.0.1/","prompt":"extract"},ToolContext()))

def event_frames(rid,events):
    return httpx.Response(200,text="".join(f"id: {rid}:{e['seq']}\ndata: "+json.dumps(e)+"\n\n" for e in events))

def test_replay_requires_exact_wire_and_sequence():
    rows=[{"type":"text","run_id":"r","seq":1,"content":"hello"},{"type":"done","run_id":"r","seq":2,"success":True}]
    with httpx.Client(transport=httpx.MockTransport(lambda req:event_frames("r",rows))) as client:
        h=SimpleNamespace(client=client,url="http://fixture/api",headers={})
        assert runs.replay(h,"r",0,2)==rows
    with httpx.Client(transport=httpx.MockTransport(lambda req:event_frames("r",rows[1:]))) as client:
        h=SimpleNamespace(client=client,url="http://fixture/api",headers={})
        with pytest.raises(ProbeFailure):runs.replay(h,"r",0,2)

def test_run_replay_mutation_fails():
    old={"events":[{"type":"text","seq":1,"run_id":"r","content":"original","_eval_elapsed_ms":12}]}
    with pytest.raises(ProbeFailure):
        runs.compare_live_prefix(old,[{"type":"text","seq":1,"run_id":"r","content":"forged"}])

def test_real_diagram_and_image_decoder():
    raw,expected=media.diagram(17)
    assert expected["sda"]!=expected["scl"]
    receipt=media.decode_image(base64.b64encode(raw).decode())
    assert receipt["sha256"]==hashlib.sha256(raw).hexdigest() and receipt["width"]==1000
    with pytest.raises(ValueError):media.decode_image("not base64!")
    assert media.diagram(17)[0]==raw

def test_uploaded_image_probes_only_paired_vision(outside):
    raw,expected=media.diagram(17)
    def handler(req):
        body=json.loads(req.content) if req.content else {}
        if req.url.path.endswith("/chat"):
            image=body["messages"][0]["content"][1]["image_url"]["url"]
            assert base64.b64decode(image.split(",",1)[1])==raw
            return done(json.dumps(expected),call("vision_analysis",{"image":"cache:img_12345678"},
                                                  {"analysis":json.dumps(expected)}))
        return base(req,body)
    result=media.run_case("V04","http://127.0.0.1:58081",outside,"Text",17,transport=httpx.MockTransport(handler))
    assert result["outcome"]=="probe_pass",result
    assert result["full_agent_success"] is None

def test_compile_grants_cannot_substitute_board_or_hooks():
    code=hardware.code_for(MARKER)
    assert hardware.matching({"code":code},code)
    assert not hardware.matching({"code":code,"board":"esp32dev"},code)
    assert not hardware.matching({"code":code,"options":{"extra_scripts":"unsafe.py"}},code)
    assert not hardware.matching({"code":code+"x"},code)

def test_all_registered_ids_have_an_entry():
    data=eval_v2.inventory()
    plan=eval_v2.plan(data)
    for layer in ("l2","l3","l4"):
        assert plan["strict_coverage"]["layers"][layer].get("missing",0)==0
    assert plan["l2"]["adapter_status"]=={"live_adapter":70}
    assert not plan["strict_coverage"]["adapters_ready"]
