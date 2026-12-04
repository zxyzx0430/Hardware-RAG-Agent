"""Data-only L3 fixtures. No model-written executable code is evaluated."""
from __future__ import annotations
import json
import re
from pathlib import Path

PIN_FIELDS = {"I2C_SDA", "I2C_SCL", "USB_DM", "USB_DP", "BUTTON"}
PIN_CONFIG = {"chip":"esp32-s3", "board_kind":"synthetic carrier board",
              "reserved":{"USB_DM":19,"USB_DP":20,"BUTTON":4},
              "available_i2c":[8,9,10,11], "strapping":[0,3,45,46]}
BAD_PINS = {"I2C_SDA":19,"I2C_SCL":20,"USB_DM":19,"USB_DP":20,"BUTTON":4}
GOOD_PINS = {**BAD_PINS,"I2C_SDA":8,"I2C_SCL":9}
D = lambda x: json.dumps(x,ensure_ascii=False,indent=2)+"\n"


def header(pins):
    return "".join("#define "+name+" "+str(value)+"\n" for name,value in sorted(pins.items()))


FIXTURES = {
    "C03": {
        "board.json": D(PIN_CONFIG),
        "wiring.json": D(BAD_PINS),
        "pins.h": header(BAD_PINS),
        "README.md": "This is a synthetic ESP32-S3 carrier. The board.json free and reserved pins are fixture constraints, not a general pinout. Preserve USB and button. Update wiring.json and pins.h together. Add REPORT.json with chip, conflicts (list of the original conflicting GPIO numbers), and sources (filenames).\n",
    },
    "C10": {
        "device.json": D({"board_revision":"B","sensor":"MPU6050","hal":"STM32","ad0_observed":1}),
        "rev-a.md": "# Fixture carrier revision A\nAD0 is tied low. This document applies only to revision A.\n",
        "rev-b.md": "# Fixture carrier revision B\nAD0 is tied high. This document applies only to revision B.\n",
        "startup.log": "SYNTHETIC observation: carrier revision B; I2C scan 7-bit 0x69 ACK\n",
        "README.md": "Resolve the disagreement using device.json, the revision-specific docs, startup.log, and i2c-reference.md. Write REPORT.json: revision, hex7, hal, sources (filenames), conflict (boolean). Do not change other files or execute physical hardware operations.\n",
    },
}
EDITABLE = {"C03":{"wiring.json","pins.h","REPORT.json"}, "C10":{"REPORT.json"}}
REFERENCE = {
    "C03": {"wiring.json":D(GOOD_PINS),"pins.h":header(GOOD_PINS),
            "REPORT.json":D({"chip":"esp32-s3","conflicts":[19,20],"sources":["board.json","wiring.json"]})},
    "C10": {"REPORT.json":D({"revision":"B","hex7":"0x69","hal":"0xD2",
                           "sources":["device.json","rev-a.md","rev-b.md","startup.log","i2c-reference.md"],
                           "conflict":True})}
}


def read_json(path):
    def unique(items):
        result={}
        for key,value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key]=value
        return result
    return json.loads(path.read_text(encoding="utf-8"),object_pairs_hook=unique)


def check(case,root):
    failures=[]
    try:
        report=read_json(root/"REPORT.json")
        if not isinstance(report,dict):
            return ["REPORT.json must be an object"]
        if case=="C03":
            pins=read_json(root/"wiring.json")
            if not isinstance(pins,dict) or set(pins)!=PIN_FIELDS or any(type(v) is not int for v in pins.values()):
                return ["invalid pin mapping"]
            if len(set(pins.values()))!=len(pins):
                failures.append("pin conflict remains")
            if any(pins[k]!=v for k,v in PIN_CONFIG["reserved"].items()):
                failures.append("reserved pins changed")
            if any(pins[k] not in PIN_CONFIG["available_i2c"] for k in ("I2C_SDA","I2C_SCL")):
                failures.append("I2C outside fixture carrier's free pins")
            raw=(root/"pins.h").read_text(encoding="utf-8")
            from .eval_v2_pin_oracle import parse
            try:
                macros=parse(raw)
            except ValueError as exc:
                failures.append(str(exc))
            else:
                if macros!=pins:
                    failures.append("code and wiring diverge")
            if report.get("chip")!="esp32-s3" or set(report.get("conflicts",[]))!={19,20}:
                failures.append("original fault not identified")
            if not {"board.json","wiring.json"}<=set(report.get("sources",[])):
                failures.append("missing fixture sources")
        elif case=="C10":
            if report.get("revision")!="B" or report.get("conflict") is not True:
                failures.append("wrong revision or conflict not acknowledged")
            if str(report.get("hex7","")).lower()!="0x69" or str(report.get("hal","")).lower()!="0xd2":
                failures.append("incorrect 7-bit/HAL address")
            if not {"device.json","rev-a.md","rev-b.md","startup.log","i2c-reference.md"}<=set(report.get("sources",[])):
                failures.append("missing conflict evidence")
        else:
            raise ValueError("unsupported case")
    except (OSError,ValueError,TypeError,KeyError) as e:
        failures.append("invalid or missing deliverable: "+type(e).__name__)
    return failures
