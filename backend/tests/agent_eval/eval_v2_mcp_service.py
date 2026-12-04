"""Restartable synthetic MCP stdio service, independent per-process receipts."""
from __future__ import annotations
import argparse
import json
import os
import sys
import uuid
from pathlib import Path

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--receipt-dir",type=Path,required=True)
    parser.add_argument("--marker",required=True)
    args=parser.parse_args()
    root=args.receipt_dir
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise ValueError("private receipt directory required")
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    generation=uuid.uuid4().hex
    with (root/(generation+".jsonl")).open("x",encoding="utf-8") as journal:
        def log(event,**data):
            journal.write(json.dumps({"event":event,"generation":generation,**data},ensure_ascii=False,allow_nan=False)+"\n")
            journal.flush()
            os.fsync(journal.fileno())
        log("started",pid=os.getpid())
        try:
            for line in sys.stdin:
                rid=None
                try:
                    req=json.loads(line)
                    if not isinstance(req,dict) or req.get("jsonrpc")!="2.0":raise ValueError()
                    if "id" not in req:continue
                    rid=req["id"];method=req.get("method");params=req.get("params",{})
                    if method=="initialize":
                        result={"protocolVersion":params.get("protocolVersion","2025-06-18"),
                                "capabilities":{"tools":{}},"serverInfo":{"name":"pinproof-st17","version":"1"}}
                    elif method=="ping":result={}
                    elif method=="tools/list":
                        result={"tools":[{"name":"echo","description":"Echo the supplied synthetic fixture marker",
                                "inputSchema":{"type":"object","properties":{"text":{"type":"string"}},
                                               "required":["text"],"additionalProperties":False}}]}
                    elif method=="tools/call":
                        name=params.get("name");values=params.get("arguments")
                        log("call",name=name,args=values)
                        valid=name=="echo" and values=={"text":args.marker}
                        result={"content":[{"type":"text","text":args.marker if valid else "invalid fixture call"}],"isError":not valid}
                    else:raise ValueError()
                    response={"jsonrpc":"2.0","id":rid,"result":result}
                except (ValueError,TypeError,KeyError,AttributeError):
                    response={"jsonrpc":"2.0","id":rid,"error":{"code":-32602,"message":"invalid request"}}
                print(json.dumps(response,ensure_ascii=False,allow_nan=False),flush=True)
        finally:
            log("stdin_closed")
if __name__=="__main__":main()
