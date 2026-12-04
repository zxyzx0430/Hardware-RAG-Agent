"""Check that important L1 reference lines still identify the intended API."""
from pathlib import Path

import pytest
import yaml

ROOT=Path(__file__).resolve().parents[3]
CASES=Path(__file__).with_name("golden_cases")
ANCHORS={
    ("01","EVIDENCE"):"def build_source_event_from_dict",
    ("02","SESSION"):"/api/sessions",
    ("02","CONFIG"):"/api/models",
    ("03","PLAN"):"class SubmitPlanTool",
    ("04","COMMAND"):"def is_auto_allowable",
    ("04","APPROVAL"):"agent-sandbox/resume",
    ("04","SKILL"):"/api/skills/",
    ("04","MCP"):"/api/mcp/servers",
    ("05","EDIT"):"/api/explorer/write",
    ("06","DEVICE"):"/api/devices",
    ("06","BUILD"):"/api/build",
    ("06","FLASH"):"/api/upload",
    ("06","SERIAL"):"/monitor/",
    ("06","PIN"):"/api/audit_pins",
}


@pytest.mark.parametrize(("module","group","anchor"),
                         [(module,group,anchor) for (module,group),anchor in ANCHORS.items()])
def test_contract_source_references_current_production_symbol(module,group,anchor):
    page=next(p for p in CASES.glob(module+"_*.yaml"))
    contract=yaml.safe_load(page.read_text(encoding="utf-8"))["contracts"][group]
    filename,line=contract.rsplit(":",1)
    source=(ROOT/filename).read_text(encoding="utf-8").split("\n")
    assert anchor in source[int(line)-1]
