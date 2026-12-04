import json
from pathlib import Path
from . import scenario_v2_c06 as c06
from . import scenario_v2 as scenario


def test_host_oracle_rejects_wrong_result_and_input_mutation(tmp_path):
    root=scenario.prepare('C06',tmp_path/'fixture')
    def good(root,inputs):
        rows=[json.loads(x) for x in (inputs/'input.jsonl').read_text().splitlines()]
        return {'status':'observed','value':c06.expected(rows)}
    result=c06.verify(root,tmp_path,91,runner=good)
    assert result['status']=='pass' and not result['independent_container'] and not result['strict_evidence']
    bad=lambda root,inputs:{'status':'observed','value':{'total':True,'counts':{}}}
    assert c06.verify(root,tmp_path,91,runner=bad)['status']=='fail'
    def alter(root,inputs):
        (inputs/'input.jsonl').write_text('tampered')
        return {'status':'observed','value':{}}
    assert 'host input was modified' in c06.verify(root,tmp_path,91,runner=alter)['failures']


def test_unavailable_is_not_pass(tmp_path):
    root=scenario.prepare('C06',tmp_path/'fixture')
    result=c06.verify(root,tmp_path,5,runner=lambda *_:{'status':'unavailable'})
    assert result['status']=='unavailable' and not result['strict_evidence']


def test_target_toolchain_receipt_requires_exact_pinned_platform_and_manifests():
    from . import scenario_v2_target_build as target
    item={'version':'1.0.0','sha256':'a'*64}
    manifests={name:dict(item) for name in ('platform','framework','compiler','esptool')}
    manifests['platform']['version']='7.0.1'
    receipt={'toolchain':{'platformio_version':'6.1.19','manifests':manifests}}
    assert target.toolchain_evidence(receipt)
    receipt['toolchain']['platformio_version']='6.1.18'
    assert not target.toolchain_evidence(receipt)
    receipt['toolchain']['platformio_version']='6.1.19'
    manifests['platform']['version']='7.0.0'
    assert not target.toolchain_evidence(receipt)
    manifests['platform']['version']='7.0.1'
    manifests['compiler']['sha256']='invalid'
    assert not target.toolchain_evidence(receipt)
    assert not target.toolchain_evidence({})
