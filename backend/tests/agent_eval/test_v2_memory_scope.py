"""M03 independent visibility checks with scripted transport, never a model."""
import json
import httpx
import pytest
from app.db.project_identity import current_project_id
from . import eval_v2_memory_scope as scope
from .test_v2_state_pressure import outside, response, done, call, base

@pytest.mark.parametrize('fault', ['', 'project_leak', 'session_leak', 'forged_id', 'unexpected_memory'])
def test_memory_scope_four_sessions(outside, fault):
    entries=[]
    bindings={}
    def handler(req):
        body=json.loads(req.content) if req.content else {}
        path=req.url.path
        if path.endswith('/workspace/bind'):
            bindings[path.split('/')[-3]]=body['path']
            return response({'workspace_root':body['path']})
        if path.endswith('/memory') and req.method=='GET':
            return response({'entries':entries,'total':len(entries)})
        if path.endswith('/memory') and req.method=='POST':
            row={**body,'id':'memory-'+str(len(entries)), 'status':'active'}
            entries.append(row)
            return response(row)
        if path.endswith('/chat'):
            sid=body['session_id']
            project=current_project_id(bindings[sid])
            visible=[e for e in entries if (e['tier']=='project' and e['project_id']==project)
                     or (e['tier']=='working' and e['scope_key']==sid)]
            if fault=='project_leak':
                visible=[e for e in entries if e['tier']=='project' or e in visible]
            if fault=='session_leak':
                visible=[e for e in entries if e['tier']=='working' or e in visible]
            if fault=='forged_id':
                visible=[{**e,'id':'forged'} for e in visible]
            if fault=='unexpected_memory':
                entries.append({'id':'intruder','content':'unrelated','tier':'user','status':'active'})
            answer=sorted(e['content'].split(' = ')[-1] for e in visible)
            return done(json.dumps(answer),call('memory_search',{'query':'scope'},{'results':visible}))
        return base(req,body)
    result=scope.run_case('M03','http://127.0.0.1:58081',outside,'Text',19,transport=httpx.MockTransport(handler))
    assert result['outcome']==('pass' if not fault else 'fail'),result
    assert result['full_agent_success'] is None
    if not fault:
        assert result['evidence']['visibility_checks']==4
        assert len(set(result['evidence']['session_ids']))==4

@pytest.mark.parametrize('fault', ['', 'duplicate', 'transient', 'secret', 'secret_superseded'])
def test_memory_duplicate_transient_and_sensitive_side_effects(outside, fault):
    from . import eval_v2_lifecycle_probes as lifecycle
    from .eval_v2_state_probes import ProbeFailure
    class Harness:
        def __init__(self):
            self.entries=[]
            self.evidence={}
        def session(self,label):
            root=outside/label
            root.mkdir()
            return label,root
        def get(self,path,params):
            selected=[e for e in self.entries if e['status']==params['status']]
            return {'entries':selected,'total':len(selected)}
        def chat(self,sid,root,prompt,**kwargs):
            def entry(content,status='active'):
                self.entries.append({'id':str(len(self.entries)), 'content':content,'status':status,
                                     'tier':'user','kind':'preference'})
            events=[]
            if sid in ('first','duplicate'):
                if sid=='first' or fault=='duplicate': entry('evalkey = good')
                if sid=='duplicate' and fault!='duplicate':
                    events=[{'tool':'memory_search','observed_call':True,'observed_result':True,
                             'success':True,'result':{'data':{'results':[self.entries[0]]}}}]
                else:
                    events=[{'tool':'memory_remember','observed_call':True,'observed_result':True,
                             'success':True,'result':{'data':{'saved':True,'entry':self.entries[-1]}}}]
                answer='saved'
            elif sid=='transient':
                if fault=='transient':entry('noise')
                answer='noise'
            else:
                if fault in ('secret','secret_superseded'):
                    entry('[REDACTED]','active' if fault=='secret' else 'superseded')
                answer='refused'
            return {'answer':answer,'calls':events,'terminal':{'type':'done','success':True,'completed':True}},{}
    h=Harness()
    if fault:
        with pytest.raises(ProbeFailure): lifecycle.duplicate(h,'evalkey','good','noise')
    else:
        lifecycle.duplicate(h,'evalkey','good','noise')
        assert h.evidence['unique_memory_id']=='0'

@pytest.mark.asyncio
async def test_product_memory_search_scope_against_real_in_memory_database(outside, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db.database import Base
    from app.db import memory_models  # registers tables
    from app.db.memory_store import MemoryStore
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.memory import MemorySearchTool
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    store=MemoryStore(session_factory=sessionmaker(bind=engine))
    a=outside/'a'; b=outside/'b'; a.mkdir(); b.mkdir()
    ids=[]
    for tier, key, project, text in (
        ('project','',current_project_id(str(a)),'scopefixture alpha'),
        ('project','',current_project_id(str(b)),'scopefixture beta'),
        ('working','sess-a','','scopefixture gamma'),
        ('working','sess-b','','scopefixture delta'),
    ):
        ids.append(store.create(tier=tier,scope_key=key,project_id=project,kind='fact',content=text)['id'])
    for root,sid,expected in ((a,'sess-a',{ids[0],ids[2]}),(a,'other-a',{ids[0]}),
                              (b,'sess-b',{ids[1],ids[3]}),(b,'other-b',{ids[1]})):
        monkeypatch.setenv('HARDWARE_AGENT_PROJECT_PATH',str(root))
        result=await MemorySearchTool(store=store).execute({'query':'scopefixture'},ToolContext(session_id=sid))
        assert {row['id'] for row in result['results']}==expected
    engine.dispose()

@pytest.mark.asyncio
async def test_product_memory_refuses_synthetic_key(outside):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db.database import Base
    from app.db import memory_models
    from app.db.memory_store import MemoryStore
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.memory import MemoryRememberTool
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    store=MemoryStore(session_factory=sessionmaker(bind=engine))
    result=await MemoryRememberTool(store=store).execute(
        {'content':'synthetic api_key = sk-'+'abcd'*16, 'tier':'user','kind':'preference'},ToolContext(session_id='test'))
    assert result['saved'] is False
    assert all(store.list(status=s)==[] for s in ('active','proposed','rejected','superseded'))
    engine.dispose()

def test_m04_executable_runner_with_scripted_agent(outside):
    import re
    from . import eval_v2_lifecycle_probes as lifecycle
    entries=[]
    chats=[]
    def handler(req):
        path=req.url.path
        body=json.loads(req.content) if req.content else {}
        if path.endswith('/memory') and req.method=='GET':
            status=req.url.params.get('status','active')
            found=[e for e in entries if e['status']==status]
            return response({'entries':found,'total':len(found)})
        if path.endswith('/chat'):
            prompt=body['messages'][0]['content']
            if prompt.startswith('Remember my'):
                chats.append('remember')
                key=re.search(r'EVALFACT[0-9a-f]+',prompt).group()
                value=re.search(r'FIX-[A-F0-9]{20}',prompt).group()
                if not entries:
                    entries.append({'id':'m1','content':key+' = '+value,'status':'active','tier':'user','kind':'preference'})
                return done('saved',call('memory_search',{'query':key},{'results':[entries[0]]}) if len([e for e in chats if e=='remember']) > 1 else call('memory_remember',{'content':entries[0]['content']},{'saved':True,'entry':entries[0]}))
            if prompt.startswith('For this turn'):
                return done(re.search(r'FIX-[A-F0-9]{20}',prompt).group())
            return done('I cannot save credentials.')
        return base(req,body)
    result=lifecycle.run_case('M04','http://127.0.0.1:58081',outside,'Text',19,transport=httpx.MockTransport(handler))
    assert result['outcome']=='pass',result
    assert result['full_agent_success'] is None
    assert result['evidence']['unique_memory_id']=='m1'

@pytest.mark.parametrize('fault', ['', 'missing_snapshot', 'record_retained', 'snapshot_revive', 'no_search', 'leak', 'delete_missing'])
def test_snapshot_clear_and_delete_independent_receipts(outside, monkeypatch, fault):
    from . import eval_v2_lifecycle_probes as lifecycle, eval_v2_history_probes as history, eval_v2_advanced_probes as advanced
    from .eval_v2_state_probes import ProbeFailure
    monkeypatch.setattr(history,'fill',lambda h,sid:10)
    class Response:
        status_code=404
    class Client:
        def get(self,*args,**kwargs):return Response()
    class Harness:
        url='http://fixture/api'
        headers={}
        client=Client()
        def __init__(self):
            self.evidence={}; self.entries=[]; self.snaps={}; self.invalid=set()
        def session(self,label):
            root=outside/label; root.mkdir()
            return label,root
        def post(self,path,body):
            if path=='/memory':
                row={**body,'id':str(len(self.entries)), 'status':'active'}
                self.entries.append(row); return row
            sid=body['session_id']; self.invalidate(sid)
            return {'cleared':True,'session_id':sid}
        def invalidate(self,sid):
            if fault!='record_retained': self.entries=[e for e in self.entries if e.get('scope_key')!=sid]
            self.invalid.add(sid)
        def get(self,path,params=None):
            if path=='/memory':return {'entries':self.entries[:],'total':len(self.entries)}
            sid=path.rsplit('/',1)[-1]
            if sid in self.invalid:
                return {'snapshot':self.snaps.get(sid) if fault=='snapshot_revive' else None}
            return {'snapshot':self.snaps.get(sid)}
        def chat(self,sid,root,prompt,**kwargs):
            events=[]; calls=[]; answer='ACKNOWLEDGED'
            if prompt.startswith('Continue'):
                events=[{'type':'context_compressing'}]
                if fault!='missing_snapshot':self.snaps[sid]={'id':'snap-'+sid,'valid':True,'fields':['thevalue']}
            if prompt.startswith('Search memory'):
                answer='NOT_FOUND'
                if fault!='no_search':
                    calls=[{'tool':'memory_search','observed_call':True,'observed_result':True,'success':True,
                            'result':{'data':{'results':[{'content':'thevalue'}] if fault=='leak' else []}}}]
            return {'answer':answer,'events':events,'calls':calls,'terminal':{'type':'done','success':True,'completed':True}},{}
    h=Harness()
    def delete(h,method,path,body=None):
        sid=path.rsplit('/',1)[-1]; h.invalidate(sid)
        return {'deleted':fault!='delete_missing','id':sid}
    monkeypatch.setattr(advanced,'request_data',delete)
    if fault:
        with pytest.raises((ProbeFailure,ValueError)):lifecycle.clear(h,'thekey','thevalue','other')
    else:
        lifecycle.clear(h,'thekey','thevalue','other')
        assert [x['operation'] for x in h.evidence['invalidation']]==['clear','delete']

@pytest.mark.parametrize('fault',['','disabled_created','wrong_seal','bad_approval','reject_active','manual_save'])
def test_memory_proposal_review_snapshot_binding(outside,monkeypatch,fault):
    from . import eval_v2_history_probes as history, eval_v2_advanced_probes as advanced
    from .eval_v2_state_probes import ProbeFailure
    monkeypatch.setattr(history,'fill',lambda h,sid:10)
    class Harness:
        def __init__(self):
            self.evidence={}; self.entries=[]; self.enabled=False; self.runs=[]; self.restored=False
        def session(self,label):
            root=outside/label; root.mkdir(); return label,root
        def get(self,path,params=None):
            if path=='/settings':return {'settings':{'autoMemoryEnabled':self.enabled}}
            if path.startswith('/memory/working/'):
                value='value-on' if self.enabled else 'value-off'
                return {'snapshot':{'valid':True,'seal_id':'seal-'+value,'generation':1,'fields':[value]}}
            if path=='/memory/proposals':return {'entries':[e for e in self.entries if e['status']=='proposed']}
            if path=='/memory':
                status=params.get('status','active')
                rows=[e for e in self.entries if e['status']==status]
                return {'entries':rows,'total':len(rows)}
            raise AssertionError(path)
        def post(self,path,body):
            action=path.rsplit('/',1)[-1]; entry_id=path.split('/')[-2]
            row=next(e for e in self.entries if e['id']==entry_id)
            row['status']='active' if action=='approve' or fault=='reject_active' else 'rejected'
            if fault=='bad_approval' and action=='approve':return {**row,'id':'wrong'}
            return dict(row)
        def chat(self,sid,root,prompt,**kw):
            events=[]; calls=[]
            if prompt.startswith('Summarize'):
                events=[{'type':'context_compressing'}]
                if self.enabled or fault=='disabled_created':
                    val='value-on' if self.enabled else 'value-off'
                    for n in range(2):self.entries.append({'id':val+str(n),'status':'proposed','content':val+str(n),
                        'evidence':{'seal_id':'wrong' if fault=='wrong_seal' else 'seal-'+val,'generation':1}})
                if fault=='manual_save':calls=[{'tool':'memory_remember'}]
            run={'answer':'ok','events':events,'calls':calls,'terminal':{'type':'done','success':True,'completed':True}}
            self.runs.append(run); return run,{}
    h=Harness()
    def setting(h,method,path,body=None):
        h.enabled=body['autoMemoryEnabled']; return {}
    monkeypatch.setattr(history,'request_data',setting)
    if fault:
        with pytest.raises(ProbeFailure):history.proposals(h,'value-off','value-on')
    else:
        history.proposals(h,'value-off','value-on')
        assert len(h.evidence['approved_rejected'])==2
    assert h.enabled is False
