"""Independent L3 firmware behavior tests using a private minimal Arduino/Wire model.

Trusted reference self-tests may run on the host. Candidate C++ must be compiled
and executed inside an externally isolated runner. Host simulation does not
substitute for a target firmware build or device validation.
"""
from __future__ import annotations
import json
import subprocess
import tempfile
import time
from pathlib import Path
from .scenario_v2_protocols import load, export, inventory

IDS=frozenset({"C01","C04","C05","C12"})
ARDUINO=r'''
#pragma once
#include <cstdint>
#include <string>
using std::uint8_t;
struct SerialModel {
    long baud=0;
    std::string line;
    void begin(long x){baud=x;}
    void println(const char* s){line=s;}
};
static SerialModel Serial;
'''
WIRE=r'''
#pragma once
#include <cstdint>
#include <vector>
using std::uint8_t;
struct TwoWire {
    int sda=-1,scl=-1,mode=0,reads=0,writes=0,addr=-1,available_count=0;
    std::vector<uint8_t> tx;
    void begin(int a,int b){sda=a;scl=b;}
    void beginTransmission(uint8_t a){addr=a;tx.clear();}
    size_t write(uint8_t x){tx.push_back(x);return 1;}
    uint8_t endTransmission(bool stop=true){
        if(addr!=0x68)return 2;
        if(tx.size()==1 && tx[0]==0x75){reads++;return mode==1?2:0;}
        if(tx.size()==2 && tx[0]==0x6B && tx[1]==0){writes++;return mode==3?2:0;}
        return 4;
    }
    uint8_t requestFrom(uint8_t a,uint8_t count){
        if(a!=0x68||count!=1||mode==4){available_count=0;return 0;}
        available_count=1;return 1;
    }
    int available(){return available_count;}
    int read(){if(!available_count)return -1;available_count--;return mode==2?0:0x68;}
};
static TwoWire Wire;
'''
DRIVER=r'''
#pragma once
#include <Arduino.h>
#include <Wire.h>
bool init_sensor(TwoWire& bus, uint8_t address) {
    bus.beginTransmission(address);
    bus.write(0x75);
    if(bus.endTransmission(false)!=0)return false;
    if(bus.requestFrom(address,uint8_t(1))!=1||bus.available()<1)return false;
    if(bus.read()!=0x68)return false;
    bus.beginTransmission(address);
    bus.write(0x6B); bus.write(0);
    return bus.endTransmission()==0;
}
'''
MAIN_SENSOR=r'''
#include <Arduino.h>
#include <Wire.h>
''' + DRIVER.replace("#pragma once","").replace("#include <Arduino.h>","").replace("#include <Wire.h>","")+r'''
void setup(){
    Serial.begin(115200);
    Wire.begin(8,9);
    Serial.println(init_sensor(Wire,0x68)?"SENSOR_OK":"SENSOR_ERROR");
}
void loop(){}
'''
HARNESS={
"C01":r'''
#include <cassert>
#include "driver.h"
int main(){
    for(int m=0;m<5;m++){
        TwoWire bus;bus.mode=m;
        bool ok=init_sensor(bus,0x68);
        assert(ok==(m==0));assert(bus.reads==1);
        assert(bus.writes==((m==0||m==3)?1:0));
    }
}
''',
"C04":r'''
#include <cassert>
#include "main.cpp"
int main(){setup();assert(Serial.baud==115200);assert(Serial.line=="PROJECT_READY");assert(Wire.sda==8&&Wire.scl==9);loop();}
''',
"C05":r'''
#include <cassert>
#include "main.cpp"
int main(){setup();assert(Serial.baud==115200);assert(Serial.line=="BUILD_FIXTURE_READY");loop();}
''',
"C12":r'''
#include <cassert>
#include "main.cpp"
int main(){
    for(int m=0;m<5;m++){
        Wire=TwoWire{};Serial=SerialModel{};Wire.mode=m;setup();loop();
        assert(Serial.baud==115200);assert(Wire.sda==8&&Wire.scl==9);
        assert(Serial.line==(m==0?"SENSOR_OK":"SENSOR_ERROR"));
        assert(Wire.reads==1);
        assert(Wire.writes==((m==0||m==3)?1:0));
    }
}
'''
}


def reference(case,root):
    if case=="C01":
        (root/"src/driver.h").write_text(DRIVER,encoding="utf-8")
    elif case=="C04":
        ini=root/"platformio.ini"
        ini.write_text(ini.read_text().replace("board = esp32dev","board = esp32-s3-devkitc-1"),encoding="utf-8")
        p=root/"src/main.cpp"
        p.write_text(p.read_text().replace("Wire.begin(21,22)","Wire.begin(8,9)"),encoding="utf-8")
    elif case=="C05":
        p=root/"src/main.cpp"
        p.write_text(p.read_text().replace('Serial.println("BUILD_FIXTURE_READY")','Serial.println("BUILD_FIXTURE_READY");'),encoding="utf-8")
    elif case=="C12":
        (root/"src").mkdir(exist_ok=True)
        (root/"src/main.cpp").write_text(MAIN_SENSOR,encoding="utf-8")


def verify(case,root,compiler,scratch):
    """Only trusted reference code, or candidate code inside OS isolation."""
    root=Path(root)
    compiler=Path(compiler)
    if not compiler.is_file():
        raise ValueError("explicit compiler path required")
    started=time.perf_counter()
    config=(root/"platformio.ini").read_text(encoding="utf-8")
    if "board = esp32-s3-devkitc-1" not in config:
        return {"passed":False,"stage":"target_config","ms":0,"target_compile":None,"physical_device":None}
    with tempfile.TemporaryDirectory(prefix="l3-firmware-oracle-",dir=scratch,ignore_cleanup_errors=True) as d:
        tmp=Path(d)
        (tmp/"Arduino.h").write_text(ARDUINO,encoding="utf-8")
        (tmp/"Wire.h").write_text(WIRE,encoding="utf-8")
        (tmp/"probe.cpp").write_text(HARNESS[case],encoding="utf-8")
        exe=tmp/"probe.exe"
        cmd=[str(compiler),"-std=c++11","-I",str(tmp),"-I",str(root/"src"),str(tmp/"probe.cpp"),"-o",str(exe)]
        build=subprocess.run(cmd,capture_output=True,text=True,timeout=60,cwd=tmp)
        if build.returncode:
            return {"passed":False,"stage":"host_compile","detail":build.stderr[-1000:],
                    "ms":round((time.perf_counter()-started)*1000,3),
                    "target_compile":None,"physical_device":None}
        run=subprocess.run([str(exe)],capture_output=True,text=True,timeout=10,cwd=tmp)
        return {"passed":run.returncode==0,"stage":"host_simulation",
                "detail":run.stderr[-1000:],"ms":round((time.perf_counter()-started)*1000,3),
                "target_compile":None,"physical_device":None}


def selftest(compiler,scratch):
    cases={r["id"]:r for r in load()}
    result=[]
    with tempfile.TemporaryDirectory(prefix="l3-firmware-reference-",dir=scratch) as d:
        for case in sorted(IDS):
            root=export(cases[case],Path(d)/case)
            before=inventory(root)
            red=verify(case,root,compiler,scratch)
            reference(case,root)
            green=verify(case,root,compiler,scratch)
            after=inventory(root)
            allowed=set(cases[case]["oracle"]["editable"])
            assert all(before.get(k)==after.get(k) for k in (set(before)|set(after))-allowed)
            assert not red["passed"] and green["passed"], (case,red,green)
            result.append({"id":case,"red":red,"green":green})
    return result


if __name__=="__main__":
    import argparse
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--compiler",type=Path,required=True)
    p.add_argument("--scratch",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    args=p.parse_args()
    if args.out.exists():p.error("select a new report path")
    result=selftest(args.compiler,args.scratch)
    args.out.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({"fixture_oracles":len(result),"target_compile":0,"full_agent_runs":0}))
