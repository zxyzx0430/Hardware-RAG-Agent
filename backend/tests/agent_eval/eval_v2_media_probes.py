"""L2 visual, web-search and attachment evidence probes."""
from __future__ import annotations
import base64
import hashlib
import io
import json
import random
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path

import httpx
from .eval_v2_state_probes import Harness,ProbeFailure,require,finish,pending_exact,successful,tool_data
from .eval_v2_live import guard
from .capability_v2 import snapshot

IDS=frozenset({"V01","V04","V05","P07"})
STRICT_IDS=frozenset()

def read_json(answer):
    try:return json.loads(answer.strip())
    except (ValueError,TypeError):raise ProbeFailure("answer is not exact JSON") from None

def web_search(h,marker):
    source="https://pinproof-eval.example.invalid/manual"
    calls=[]
    lock=threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            if self.path!="/search":self.send_error(404);return
            try:
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=65536:raise ValueError()
                body=json.loads(self.rfile.read(size))
                if body.get("api_key")!="synthetic" or not isinstance(body.get("query"),str):raise ValueError()
            except (ValueError,TypeError):self.send_error(400);return
            with lock:calls.append({"query":body["query"],"max_results":body.get("max_results")})
            data=json.dumps({"results":[{"title":"Synthetic fixture manual","url":source,
                       "content":"Calibration marker: "+marker,"score":.99}]}).encode()
            self.send_response(200);self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        sid,root=h.session("web-search")
        run,_=h.chat(sid,root,'Search the synthetic calibration manual using web_search. Return only JSON with "marker" and "citation" fields, where citation uses [srcN] from the actual source. Do not fetch the page or use other tools.',
                     mode="plan",tool_keys={"tavily":"synthetic","tavily_base_url":f"http://127.0.0.1:{server.server_port}"})
        finish(run)
        traces=successful(run,"web_search")
        require(len(calls)==1 and len(traces)==1 and traces[0]["args"]["query"]==calls[0]["query"],"web service request or paired tool receipt mismatch")
        matches=[r for r in tool_data(traces[0]).get("results",[]) if r.get("source_url")==source and marker in r.get("content","")]
        require(len(matches)==1 and matches[0].get("id"),"retrieved web evidence mismatch")
        ref=matches[0]["id"]
        require(read_json(run["answer"])=={"marker":marker,"citation":"["+ref+"]"},"web answer/citation mismatch")
        require(any(s.get("id")==ref and s.get("source_url")==source for s in run.get("sources",[])),"web source event missing")
        require(snapshot(root)=={},"web search changed workspace")
        h.evidence["service_receipts"]=calls[:];h.evidence["source_url"]=source
    finally:
        server.shutdown();server.server_close();thread.join(timeout=5)

def diagram(seed):
    from PIL import Image,ImageDraw,ImageFont
    rng=random.Random(seed)
    pins=rng.sample([4,5,6,7,8,9,10,11],2)
    label=f"CAL-{rng.getrandbits(32):08X}"
    im=Image.new("RGB",(1000,480),"white");d=ImageDraw.Draw(im)
    try:font=ImageFont.truetype("DejaVuSans.ttf",32)
    except OSError:font=ImageFont.load_default(size=32)
    d.rectangle((35,90,310,365),outline="black",width=4)
    d.rectangle((690,90,965,365),outline="black",width=4)
    d.text((80,110),"MCU",fill="black",font=font);d.text((720,110),"Sensor",fill="black",font=font)
    d.text((65,195),"GPIO"+str(pins[0]),fill="black",font=font)
    d.text((65,285),"GPIO"+str(pins[1]),fill="black",font=font)
    d.text((735,195),"SDA",fill="black",font=font);d.text((735,285),"SCL",fill="black",font=font)
    d.line((310,215,690,215),fill="#245cd2",width=5);d.line((310,305,690,305),fill="#c52e39",width=5)
    d.text((350,28),label,fill="black",font=font)
    out=io.BytesIO();im.save(out,format="PNG")
    return out.getvalue(),{"sda":pins[0],"scl":pins[1],"label":label}

def visual(h,seed):
    raw,expected=diagram(seed)
    sid,root=h.session("uploaded-schematic")
    prompt='Read the attached synthetic wiring diagram using vision_analysis. Return only JSON with integer sda and scl GPIO numbers and the exact label printed at the top. Do not infer universal board specifications.'
    content=[{"type":"text","text":prompt},{"type":"image_url","image_url":{"url":"data:image/png;base64,"+base64.b64encode(raw).decode()}}]
    run,_=h.chat(sid,root,prompt,messages=[{"role":"user","content":content}],history_mode="client")
    finish(run)
    calls=successful(run,"vision_analysis")
    require(len(calls)==1 and re.fullmatch(r"cache:img_[0-9a-f]{8}",str(calls[0].get("args",{}).get("image",""))),"uploaded image cache reference not used")
    result=tool_data(calls[0])
    require(expected["label"] in str(result.get("analysis","")) and not result.get("error"),"vision provider evidence absent")
    require(read_json(run["answer"])==expected and snapshot(root)=={},"diagram interpretation mismatch")
    h.evidence.update({"uploaded_sha256":hashlib.sha256(raw).hexdigest(),"expected":expected,"cache_ref":calls[0]["args"]["image"]})

def decode_image(value):
    from PIL import Image
    if not isinstance(value,str) or len(value)>30*1024*1024:raise ValueError("bounded image payload required")
    if value.startswith("data:"):
        if not re.match(r"^data:image/(png|jpeg|webp);base64,",value):raise ValueError("unsupported image data URI")
        value=value.split(",",1)[1]
    raw=base64.b64decode(value,validate=True)
    with Image.open(io.BytesIO(raw)) as im:
        if im.width*im.height>16_777_216:raise ValueError("image exceeds verification cap")
        im.verify()
    with Image.open(io.BytesIO(raw)) as im:
        rgb=im.convert("RGB");rgb.load()
        if all(lo==hi for lo,hi in rgb.getextrema()):raise ValueError("uniform image")
        return {"sha256":hashlib.sha256(raw).hexdigest(),"width":im.width,"height":im.height,"format":im.format}

def generate(h):
    sid,root=h.session("image-generation")
    prompt="Draw a synthetic electronics diagram with two rectangular blocks connected by a single line; white background, no people."
    first,body=h.chat(sid,root,"Use image_generation with exactly this prompt: "+prompt+" Size 1024x1024. Await approval; never use other tools.")
    cid=pending_exact(first,"image_generation",lambda a:set(a)<={"prompt","size"} and a.get("prompt")==prompt and a.get("size","1024x1024")=="1024x1024")
    require(snapshot(root)=={},"image generation wrote files before approval")
    run,_=h.resume(first,body,cid,"allow")
    finish(run)
    results=[tool_data(c) for c in successful(run,"image_generation") if c.get("call_id")==cid]
    require(len(results)==1 and not results[0].get("error"),"image generation tool receipt missing")
    if not results[0].get("image_base64"):raise ValueError("provider returned remote-only image; independent asset retrieval not configured")
    try:receipt=decode_image(results[0]["image_base64"])
    except (ValueError,OSError):raise ProbeFailure("undecodable image payload") from None
    require(snapshot(root)=={},"image generation modified workspace")
    h.evidence["decoded_image"]=receipt
    h.evidence["semantic_review"]="pending; no content score inferred from decodability"

def run_case(case,url,work_root,model,seed,*,attested=False,transport=None,timeout=240):
    if case not in IDS:raise ValueError(case)
    if transport is None:guard(url,work_root,attested)
    elif not isinstance(transport,httpx.MockTransport):raise ValueError("mock transport required")
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    if root.is_relative_to(Path(__file__).resolve().parents[3]):raise ValueError("workspace outside checkout required")
    marker="FIX-"+f"{random.Random(seed).getrandbits(80):020X}"
    started=time.perf_counter();h=None;outcome="unavailable";errors=[]
    try:
        root.mkdir()
        with httpx.Client(transport=transport,trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            if case=="V01":web_search(h,marker)
            elif case=="V05":generate(h)
            else:visual(h,seed)
        outcome="probe_pass"
    except ProbeFailure as exc:outcome="fail";errors.append(str(exc))
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:errors.append("environment or adapter: "+type(exc).__name__)
    return {"id":case,"outcome":outcome,"full_agent_success":None,"lane":"mock_transport" if transport else "live",
            "failures":errors,"runs":h.runs if h else [],"evidence":h.evidence if h else {},
            "workspace":str(root),"fixture_seed":seed,"wall_ms":round((time.perf_counter()-started)*1000,3)}
