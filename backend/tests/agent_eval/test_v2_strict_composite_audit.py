"""Known composite-oracle limitations stay outside strict acceptance."""
import json
import subprocess
import sys
from . import scenario_v2 as s, scenario_v2_data as data, eval_v2_oracles as oracle, eval_v2_live as live


def test_fixture_witness_cannot_enter_strict_composites(tmp_path):
    assert {'C02','C03'} <= live.STRICT_COMPOSITES and 'C10' not in live.STRICT_COMPOSITES
    root=s.prepare('C02',tmp_path/'c02')
    # Trusted synthetic adversarial specimen; never use this observer for a model candidate.
    (root/'driver.py').write_text('''def initialize(bus, ad0):
    addr=(0x68+ad0)<<1
    bus.log.append(["read",addr,0x75])
    if bus.who==0x68 and bus.fail!="read_error":
        bus.log.append(["write",addr,0x6B,0])
    return bus.who==0x68 and bus.fail=="ok"
''',encoding='utf-8')
    def fixture_only_observer(workspace,code,inputs):
        wrapper='import sys; sys.path.insert(0, '+repr(str(workspace))+')\n'+code
        p=subprocess.run([sys.executable,'-I','-B','-c',wrapper],input=json.dumps(inputs),capture_output=True,text=True,timeout=10)
        return {'status':'observed','observations':json.loads(p.stdout)} if p.returncode==0 else {'status':'fail'}
    assert oracle.verify('C02',root,47,observe=fixture_only_observer)['passed']


def test_c03_rejects_hidden_preprocessor_redefinition(tmp_path):
    root=s.prepare('C03',tmp_path/'c03')
    for name,text in data.REFERENCE['C03'].items(): (root/name).write_text(text,encoding='utf-8')
    assert s.verify('C03',root)['passed']
    with (root/'pins.h').open('a',encoding='utf-8') as f:
        f.write('#undef I2C_SDA\n#define I2C_SDA 19 /* conflict */\n')
    assert not s.verify('C03',root)['passed']
