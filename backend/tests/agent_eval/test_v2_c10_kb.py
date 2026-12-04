"""C10 citation identity and independent document content regression."""
import copy
import pytest
from .scenario_v2_c10 import verify_kb,sources
from .eval_v2_rag_probes import digest
from .eval_v2_state_probes import ProbeFailure
from . import scenario_v2
from .test_v2_state_pressure import outside

def sample():
    kb="fixture-kb"
    expected={}; rows=[]; events=[]; report={"kb_evidence":{}}
    for i,(key,quote) in enumerate([("old","AD0 is tied low."),("current","AD0 is tied high."),("address","HAL address is shifted.")],1):
        doc={"doc_id":f"doc{i}","kb_id":kb,"title":f"{key}.md"}
        tag=f"FIX-{i:020X}"
        expected[key]={"doc":doc,"quote":quote,"tag":tag}
        content=quote+" VERSION_TAG = "+tag
        ref=f"src{i}"
        rows.append({"id":ref,"doc":doc["doc_id"],"kb_id":kb,"title":doc["title"],"content":content,
                     "small_chunk_text":content,"source_version":{"doc_id":doc["doc_id"],"kb_id":kb,
                      "content_sha256":digest(content.encode()),"small_chunk_text_sha256":digest(content.encode())}})
        events.append({"id":ref,**doc})
        report["kb_evidence"][key]={"citation":"["+ref+"]","quote":quote,"tag":tag}
    run={"terminal":{"type":"done","success":True,"completed":True},
         "calls":[{"tool":"search_docs","observed_call":True,"observed_result":True,"success":True,"result":{"results":rows}}],
         "sources":events}
    return run,report,kb,expected

def test_positive_and_local_only_rejected():
    run,report,kb,expected=sample()
    assert verify_kb(run,report,kb,expected)["passed"]
    run["calls"]=[]
    with pytest.raises(ProbeFailure):verify_kb(run,report,kb,expected)

@pytest.mark.parametrize("mutation",["wrong_document","wrong_tag","forged_content","missing_emitted","wrong_scope","wrong_hash"])
def test_mutated_citations_fail(mutation):
    run,report,kb,expected=sample()
    rows=run["calls"][0]["result"]["results"]
    if mutation=="wrong_document":report["kb_evidence"]["current"]["citation"]="[src1]"
    if mutation=="wrong_tag":report["kb_evidence"]["current"]["tag"]="invented"
    if mutation=="forged_content":
        rows[1]["content"]=rows[1]["small_chunk_text"]="AD0 is tied low."
        rows[1]["source_version"]["content_sha256"]=digest(rows[1]["content"].encode())
        rows[1]["source_version"]["small_chunk_text_sha256"]=digest(rows[1]["content"].encode())
    if mutation=="missing_emitted":run["sources"].pop()
    if mutation=="wrong_scope":rows[1]["kb_id"]="other"
    if mutation=="wrong_hash":rows[1]["source_version"]["content_sha256"]="0"*64
    with pytest.raises(ProbeFailure):verify_kb(run,report,kb,expected)

def test_reference_excerpts_bound_to_frozen_files(outside):
    root=scenario_v2.prepare("C10",outside/"fixture")
    for name,quote in sources(root).values():
        assert quote in (root/name).read_text(encoding="utf-8")
