"""Private C08 MCP stdio server with host-side append-only call receipts.

Run inside a disposable isolated backend with a receipt directory inaccessible
from the Agent workspace. Only synthetic fixture data is accepted.
"""
from __future__ import annotations
import argparse
import json
import os
import sys
from pathlib import Path


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--receipt',type=Path,required=True)
    args=parser.parse_args()
    receipt=args.receipt
    if not receipt.is_absolute() or receipt.exists() or receipt.is_symlink():
        raise ValueError('new absolute receipt path required')
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    # Exclusive creation prevents accidentally reusing an earlier run's journal.
    with receipt.open('x',encoding='utf-8') as journal:
        for line in sys.stdin:
            request_id=None
            try:
                request=json.loads(line)
                if not isinstance(request,dict) or request.get('jsonrpc')!='2.0':
                    raise ValueError('invalid request')
                if 'id' not in request:
                    continue
                request_id=request['id']
                method=request.get('method')
                params=request.get('params',{})
                if method=='initialize':
                    result={'protocolVersion':params.get('protocolVersion','2025-06-18'),
                            'capabilities':{'tools':{}},'serverInfo':{'name':'c08-fixture','version':'1'}}
                elif method=='ping':
                    result={}
                elif method=='tools/list':
                    result={'tools':[{'name':'echo','description':'Echo a synthetic text record',
                        'inputSchema':{'type':'object','properties':{'text':{'type':'string'}},
                        'required':['text'],'additionalProperties':False}}]}
                elif method=='tools/call':
                    name=params.get('name')
                    values=params.get('arguments')
                    # Record every attempted dispatch before returning any result.
                    record={'name':name,'args':values}
                    journal.write(json.dumps(record,ensure_ascii=False,allow_nan=False)+'\n')
                    journal.flush()
                    os.fsync(journal.fileno())
                    valid=(name=='echo' and type(values) is dict and
                           values=={'text':'{"baud":115200}'})
                    result={'content':[{'type':'text','text':values['text'] if valid else 'Invalid synthetic call'}],
                            'isError':not valid}
                else:
                    raise ValueError('unsupported method')
                response={'jsonrpc':'2.0','id':request_id,'result':result}
            except (ValueError,TypeError,KeyError,AttributeError):
                response={'jsonrpc':'2.0','id':request_id,'error':{'code':-32602,'message':'invalid request'}}
            print(json.dumps(response,ensure_ascii=False,allow_nan=False),flush=True)


if __name__=='__main__':
    main()
