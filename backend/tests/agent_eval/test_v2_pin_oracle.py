"""C03 bounded header grammar and independent compiler observations."""
import hashlib
import pytest
from . import scenario_v2_data as data,scenario_v2 as scenario
from .eval_v2_pin_oracle import parse,observe
from .test_v2_state_pressure import outside

GOOD=data.REFERENCE["C03"]["pins.h"]

@pytest.mark.parametrize("raw",[
    GOOD+"#undef I2C_SDA\n#define I2C_SDA 19\n",
    GOOD+"#define I2C_SDA 8\n",
    GOOD.replace("I2C_SDA 8","I2C_SDA 010"),
    GOOD.replace("I2C_SDA 8","I2C_SDA 0/**/8"),
    GOOD.replace("#define I2C_SDA","// swallow\\\n#define I2C_SDA"),
    GOOD.replace("#define I2C_SDA","// swallow??/\n#define I2C_SDA"),
    GOOD+"#include <unexpected.h>\n",
    GOOD.replace("I2C_SDA 8","I2C_SDA 8\u2028"),
])
def test_preprocessor_bypass_fails(raw):
    with pytest.raises(ValueError):
        parse(raw)

def test_comment_and_decimal_header_accepted():
    assert parse("#pragma once\n"+GOOD+"// useful comment\n")==data.GOOD_PINS
    assert parse(GOOD.replace("I2C_SDA 8","I2C_SDA /* comment */ 8"))==data.GOOD_PINS

def test_missing_header_snapshot_is_unavailable(outside):
    assert observe(outside,data.GOOD_PINS)["status"]=="unavailable"

def test_duplicate_wiring_key_rejected(outside):
    root=scenario.prepare("C03",outside/"candidate")
    for name,text in data.REFERENCE["C03"].items():
        (root/name).write_text(text,encoding="utf-8")
    p=root/"wiring.json"
    p.write_text(p.read_text(encoding="utf-8").replace('"I2C_SDA": 8','"I2C_SDA": 19, "I2C_SDA": 8'),encoding="utf-8")
    assert not scenario.verify("C03",root)["passed"]

def test_actual_preprocessor_values(outside):
    root=scenario.prepare("C03",outside/"candidate")
    (root/"pins.h").write_text(GOOD,encoding="utf-8")
    result=observe(root,data.GOOD_PINS)
    if result["status"]=="unavailable":
        pytest.skip(result["detail"])
    assert result["status"]=="pass" and result["macros"]==data.GOOD_PINS,result
    (root/"pins.h").write_text(GOOD+"#undef I2C_SDA\n#define I2C_SDA 19\n",encoding="utf-8")
    assert observe(root,data.GOOD_PINS)["status"]=="fail"

@pytest.mark.parametrize("newline",["\n","\r\n"])
def test_preprocessor_and_digest_share_exact_header_bytes(outside,newline,monkeypatch):
    from . import eval_v2_pin_oracle as pin_oracle
    root=scenario.prepare("C03",outside/"candidate")
    raw=GOOD.replace("\n",newline).encode("utf-8")
    (root/"pins.h").write_bytes(raw)
    actual_run=pin_oracle.subprocess.run
    inputs=[]
    def capture(*args,**kwargs):
        inputs.append(kwargs["input"])
        return actual_run(*args,**kwargs)
    monkeypatch.setattr(pin_oracle.subprocess,"run",capture)
    result=observe(root,data.GOOD_PINS)
    if result["status"]=="unavailable":
        pytest.skip(result["detail"])
    assert result["passed"] and result["header_sha256"]==hashlib.sha256(raw).hexdigest()
    assert inputs==[raw]
