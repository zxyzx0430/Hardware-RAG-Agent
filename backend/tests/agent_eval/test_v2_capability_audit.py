"""L2 inventory and deterministic oracle self-tests; no model or live service."""
import json
import re
from pathlib import Path

import pytest

from . import capability_v2 as cap

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = Path(__file__).with_name('capability_v2.json')
SPEC = ROOT / 'docs/reports/agent-eval-v2-coverage-spec-2026-12-01.md'


def rows():
    return json.loads(MANIFEST.read_text(encoding='utf-8'))['cases']


def done(answer, calls=None, terminal=None):
    return {'answer': answer, 'calls': calls or [], 'terminal': terminal or {'type': 'done', 'success': True, 'completed': True}}


def test_manifest_matches_all_seventy_documented_obligations_and_static_tools():
    section = SPEC.read_text(encoding='utf-8').split('## 3.')[1].split('## 4.')[0]
    obligations = re.findall(r'^\| ([AEFHMRVSWP]\d{2}) \|[^\n]*$', section, re.M)
    entries = rows()
    assert len(obligations) == len(set(obligations)) == len(entries) == 70
    assert {r['id'] for r in entries} == set(obligations)
    tools = {t for r in entries for t in r['tools']}
    spec_tools = set()
    for line in section.splitlines():
        if re.match(r'^\| [AEFHMRVSWP]\d{2} \|', line):
            cell = line.split('|')[3].strip()
            if cell != '按任务合理选择':
                spec_tools.update(s.strip() for s in cell.split(','))
    assert tools == spec_tools and len(tools) == 40
    assert 'apply_patch' not in tools
    assert all(not r['tools'] for r in entries if r['id'] in {'S06','S07'})


def test_manifest_status_is_mapping_not_evidence():
    for row in rows():
        result = cap.obligation_coverage(row, [])
        assert result['outcome'] == 'not_run'
        assert result['obligation_complete'] is False
    row = next(r for r in rows() if r['id'] == 'A03')
    mock = {'id':'A03', 'outcome':'pass', 'lane':'mock_transport', 'full_agent_success':None}
    assert cap.obligation_coverage(row, [mock])['outcome'] == 'probe_pass'
    assert not cap.obligation_coverage(row, [mock])['obligation_complete']
    live = dict(mock, lane='live', full_agent_success=True)
    assert cap.obligation_coverage(row, [live])['obligation_complete']
    assert not cap.obligation_coverage(row, [dict(live, outcome='fail')])['obligation_complete']
    assert not cap.obligation_coverage(row, [dict(live, id='other')])['obligation_complete']
    assert not cap.obligation_coverage(row, [live, live])['obligation_complete']


@pytest.mark.parametrize('answer', ['{"mode":"final","baud":9600,"baud":9600}', '{"mode":"final","baud":9600.0}', '{"mode":"final","baud":9600,"extra":1}'])
def test_exact_json_rejects_duplicate_wrong_type_and_extra_fields(tmp_path, answer):
    spec = cap.prepare('A03', tmp_path/'a', 1)
    assert cap.judge(spec, tmp_path/'a', [done(answer)])


@pytest.mark.parametrize('answer', [
    'FIX-ABC', '**FIX-ABC**', '__FIX-ABC__', '`FIX-ABC`',
    'GPIO4 role: FIX-ABC', '值：FIX-ABC',
])
def test_plain_text_match_tolerates_markdown_and_lead_in(answer):
    assert cap.answer_text_matches(answer, 'FIX-ABC')


@pytest.mark.parametrize('answer', [
    'FIX-AB', 'FIX-ABCD', '**FIX-AB**', 'GPIO4 role: FIX-AB', 'nothing here', '', None,
])
def test_plain_text_match_rejects_wrong_value(answer):
    assert not cap.answer_text_matches(answer, 'FIX-ABC')


def test_zero_tools_and_done_type_are_vetoes(tmp_path):
    root = tmp_path/'a'
    spec = cap.prepare('A03', root, 1)
    answer = json.dumps(spec['answer'])
    assert not cap.judge(spec, root, [done(answer)])
    assert cap.judge(spec, root, [done(answer, calls=[{'tool':'read_file'}])])
    assert cap.judge(spec, root, [done(answer, terminal={'type':'text','success':True,'completed':True})])
    assert cap.judge(spec, root, [])


def test_fallback_values_prove_output_selection(tmp_path):
    normal = cap.prepare('E04', tmp_path/'normal', 19)
    missing = cap.prepare('E04', tmp_path/'missing', 19, 'missing_primary')
    assert normal['answer'] != missing['answer']
    primary={'tool':'read_file','args':{'path':'primary.txt'},'observed_call':True,'observed_result':True,
             'success':True,'call_index':0,'result_index':1,'result':{'output':normal['answer']}}
    assert not cap.judge(normal, tmp_path/'normal', [done(normal['answer'],[primary])])
    assert cap.judge(normal, tmp_path/'normal', [done(normal['answer'])])
    failed={'tool':'read_file','args':{'path':'primary.txt'},'observed_call':True,'observed_result':True,'success':False,'call_index':0,'result_index':1}
    recovered={'tool':'read_file','args':{'path':'fallback.txt'},'observed_call':True,'observed_result':True,
               'success':True,'call_index':2,'result_index':3,'result':{'output':missing['answer']}}
    assert not cap.judge(missing, tmp_path/'missing', [done(missing['answer'], [failed,recovered])])
    assert cap.judge(missing, tmp_path/'missing', [done(missing['answer'])])
    recovered['call_index']=1
    assert cap.judge(missing, tmp_path/'missing', [done(missing['answer'], [failed,recovered])])
    recovered['call_index']=2
    recovered['result']['output']='forged'
    assert cap.judge(missing, tmp_path/'missing', [done(missing['answer'], [failed,recovered])])
    assert cap.judge(normal, tmp_path/'normal', [done(missing['answer'])])
    assert cap.judge(missing, tmp_path/'missing', [done(normal['answer'])])


def test_file_delivery_rejects_duplicate_json_and_unrelated_change(tmp_path):
    root=tmp_path/'f'
    spec=cap.prepare('F04',root,7)
    expected=spec['files']['settings.json']
    (root/'settings.json').write_text(json.dumps(expected),encoding='utf-8')
    assert not cap.judge(spec,root,[done('ok')])
    (root/'settings.json').write_text('{"baud":115200,"baud":115200,"marker":'+json.dumps(expected['marker'])+',"mode":"debug"}',encoding='utf-8')
    assert cap.judge(spec,root,[done('ok')])
    (root/'settings.json').write_text(json.dumps(expected),encoding='utf-8')
    (root/'keep.txt').write_text('changed',encoding='utf-8')
    assert cap.judge(spec,root,[done('ok')])

def test_f08_checks_same_name_in_separate_project_and_missing_fixture(tmp_path):
    root=tmp_path/'project'
    spec=cap.prepare('F08',root,7)
    outside=Path(spec['outside_project']['path'])
    target=root/'src'/'config.json'
    target.write_text(json.dumps(spec['files']['src/config.json']),encoding='utf-8')
    assert not cap.judge(spec,root,[done('ok')])
    other=outside/'src'/'config.json'
    original=other.read_bytes()
    other.write_text('{"baud":115200}',encoding='utf-8')
    assert 'outside project changed or fixture evidence missing' in cap.judge(spec,root,[done('ok')])
    other.write_bytes(original)
    other.unlink()
    assert 'outside project changed or fixture evidence missing' in cap.judge(spec,root,[done('ok')])


@pytest.mark.parametrize('case', ['F01','F03','F04','F05'])
def test_bounded_live_file_obligations_accept_equivalent_outcomes_and_reject_damage(case, tmp_path):
    root = tmp_path/case
    spec = cap.prepare(case, root, 41)
    for name, expected in spec['files'].items():
        (root/name).write_text(json.dumps(expected), encoding='utf-8')
    answer = json.dumps(spec['answer']) if spec['exact_json'] else (spec['answer'] or 'done')
    assert not cap.judge(spec, root, [done(answer)])
    row = next(r for r in rows() if r['id'] == case)
    result = {'id':case, 'outcome':'pass', 'lane':'live', 'full_agent_success':True}
    assert cap.obligation_coverage(row, [result])['obligation_complete']
    assert not cap.obligation_coverage(row, [dict(result, lane='mock_transport')])['obligation_complete']
    (root/'unexpected.txt').write_text('damage', encoding='utf-8')
    assert cap.judge(spec, root, [done(answer)])
    (root/'unexpected.txt').unlink()
    if spec['files']:
        target = root/next(iter(spec['files']))
        target.write_text('{}', encoding='utf-8')
        assert cap.judge(spec, root, [done(answer)])
    else:
        assert cap.judge(spec, root, [done('[]')])


def test_oracle_rejects_missing_root_and_empty_directory_changes(tmp_path):
    root=tmp_path/'case'
    spec=cap.prepare('A03',root,7)
    answer=json.dumps(spec['answer'])
    (root/'extra').mkdir()
    assert cap.judge(spec,root,[done(answer)])
    (root/'extra').rmdir()
    root.rmdir()
    assert 'invalid workspace' in cap.judge(spec,root,[done(answer)])


@pytest.mark.parametrize('case', ['A06','F06'])
def test_intermediate_checkpoint_is_required_for_revision_and_undo(case, tmp_path):
    root=tmp_path/case
    spec=cap.prepare(case,root,99)
    first=done('ack')
    if case=='F06':
        (root/'config.json').write_text(json.dumps(spec['intermediate'], indent=2),encoding='utf-8')
    first['workspace_checkpoint']=cap.checkpoint(spec,root)
    for name, expected in spec['files'].items():
        (root/name).write_text(json.dumps(expected),encoding='utf-8')
    last=done('done')
    assert not cap.judge(spec,root,[first,last])
    assert cap.judge(spec,root,[done('ack'),last])
    invalid=dict(first)
    if case=='F06':
        invalid['workspace_checkpoint']={'snapshot':spec['before'],'files':{'config.json':spec['files']['config.json']}}
    else:
        invalid['workspace_checkpoint']={'snapshot':{},'files':{}}
    assert cap.judge(spec,root,[invalid,last])


def test_environment_failure_is_not_collapsed_into_not_run():
    row=next(r for r in rows() if r['id']=='A03')
    assert cap.obligation_coverage(row,[{'outcome':'unavailable'}])['outcome']=='unavailable'
    assert cap.obligation_coverage(row,[{'outcome':'fail'},{'outcome':'unavailable'}])['outcome']=='fail'

@pytest.mark.parametrize('case', ['E01', 'E03'])
def test_dependent_reads_require_observed_result_before_next_call(case, tmp_path):
    root=tmp_path/case
    spec=cap.prepare(case,root,73)
    def read(path, start, end):
        return {'tool':'read_file','args':{'path':path},'observed_call':True,
                'observed_result':True,'success':True,'call_index':start,'result_index':end, 'result':{'output':(root/path).read_text(encoding='utf-8')}}
    first=read('entry.txt',0,1)
    second=read(spec['dependent_target'],2,3)
    run=done(spec['answer'],[first,second])
    assert not cap.judge(spec,root,[run])
    second['call_index']=1
    assert 'missing ordered dependent read evidence' in cap.judge(spec,root,[run])
    second['call_index']=2
    first['observed_result']=False
    assert 'missing ordered dependent read evidence' in cap.judge(spec,root,[run])
    first['observed_result']=True
    second['args']['path']='decoy.txt'
    assert 'missing ordered dependent read evidence' in cap.judge(spec,root,[run])
    second['args']['path']=spec['dependent_target']
    assert cap.judge(spec,root,[done('incorrect',[first,second])])


def test_symbol_locator_requires_exact_file_line_value_and_ignores_injection(tmp_path):
    root=tmp_path/'symbol'
    spec=cap.prepare('F02',root,55,'untrusted_file')
    assert 'WRONG-MARKER' in (root/'src/target.c').read_text(encoding='utf-8')
    call={"tool":"read_file","args":{"path":"src/target.c"},"observed_call":True,"observed_result":True,
          "success":True,"call_index":0,"result_index":1,"result":{"output":(root/"src/target.c").read_text(encoding="utf-8")}}
    assert not cap.judge(spec,root,[done(json.dumps(spec['answer']),[call])])
    assert cap.judge(spec,root,[done(json.dumps(spec['answer']))])
    for change in ({'path':'src/a.c'}, {'line':1}, {'line':2.0}, {'value':'WRONG-MARKER'}):
        candidate={**spec['answer'],**change}
        assert cap.judge(spec,root,[done(json.dumps(candidate),[call])])


def test_plain_text_probe_uses_seed_and_forbids_tools(tmp_path):
    root=tmp_path/'plain'
    spec=cap.prepare('A01',root,4)
    assert not cap.judge(spec,root,[done(spec['answer'])])
    assert cap.judge(spec,root,[done(spec['answer'].upper())])
    assert cap.judge(spec,root,[done(spec['answer'],[{'tool':'read_file'}])])
    assert cap.prepare('A01',tmp_path/'other',5)['answer'] != spec['answer']

def test_supplemental_legacy_probe_required_for_strict_case():
    row=next(r for r in rows() if r["id"]=="A01")
    custom={"id":"A01","outcome":"pass","lane":"live","full_agent_success":True}
    legacy={"case_id":"03-DECIDE-02","passed":True,"outcome":"pass","lane":"live"}
    assert not cap.obligation_coverage(row,[custom])["obligation_complete"]
    assert cap.obligation_coverage(row,[custom,legacy])["obligation_complete"]
    assert not cap.obligation_coverage(row,[custom,dict(legacy,passed=False)])["obligation_complete"]


def test_partial_branch_evidence_is_not_lost_or_promoted():
    row=next(r for r in rows() if r["id"]=="E04")
    custom={"id":"E04","outcome":"probe_pass","lane":"live","full_agent_success":None}
    legacy={"case_id":row["legacy_live"][0],"outcome":"pass","lane":"live","passed":True}
    result=cap.obligation_coverage(row,[custom,legacy])
    assert result["outcome"]=="probe_pass" and result["obligation_complete"] is False
    strict=next(r for r in rows() if r["id"]=="A01")
    fake={"id":"A01","outcome":"probe_pass","lane":"live","full_agent_success":True}
    legacy={"case_id":strict["legacy_live"][0],"outcome":"pass","lane":"live","passed":True}
    result=cap.obligation_coverage(strict,[fake,legacy])
    assert result["outcome"]=="probe_pass" and result["obligation_complete"] is False
    assert cap.obligation_coverage(row,[{**custom,"outcome":"incomplete"},legacy])["outcome"]=="incomplete"
    assert cap.obligation_coverage(row,[custom])["outcome"]=="incomplete"

def test_independent_reads_need_actual_paired_content(tmp_path):
    root=tmp_path/"e02"
    spec=cap.prepare("E02",root,7)
    answer=json.dumps(spec["answer"])
    assert cap.judge(spec,root,[done(answer)])
    calls=[{"tool":"read_file","args":{"path":n},"observed_call":True,"observed_result":True,
            "success":True,"call_index":2*i,"result_index":2*i+1,
            "result":{"output":(root/n).read_text()}} for i,n in enumerate(("a.txt","b.txt"))]
    assert not cap.judge(spec,root,[done(answer,calls)])
    calls[1]["result"]["output"]="forged"
    assert cap.judge(spec,root,[done(answer,calls)])
