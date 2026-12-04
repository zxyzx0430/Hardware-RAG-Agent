"""History oracle adversarial checks; scripted model responses only."""
import json
import pytest
from . import eval_v2_lifecycle_probes as life
from .eval_v2_state_probes import ProbeFailure
from .test_v2_state_pressure import outside

@pytest.mark.parametrize('fault',['','wrong_role','prefix','suffix','missing_trust','no_compaction','wrong_answer','no_event','denied_leak','wrong_locator','no_denial'])
def test_context_archive_requires_exact_original_user_event(outside,fault,monkeypatch):
    from . import eval_v2_history_probes as history
    monkeypatch.setattr(history,'fill',lambda h,sid:10)
    marker='FIX-0123'
    locator={'batch_id':'a'*32,'request_id':'b'*32,'sequence':1,'content_sha256':'c'*64}
    class Harness:
        def __init__(self):self.evidence={};self.source=None
        def session(self,label):
            root=outside/label;root.mkdir();return label,root
        def chat(self,sid,root,prompt,**kwargs):
            terminal={'type':'done','success':True,'completed':True}
            if self.source is None:
                self.source=prompt
                return {'answer':'ACKNOWLEDGED','calls':[],'terminal':terminal},{}
            if sid=='other-context-session':
                data={'available':fault=='denied_leak','untrusted_history':True}
                if fault=='denied_leak':data['event']={'role':'user','content':self.source}
                args=locator | ({'sequence':2} if fault=='wrong_locator' else {})
                calls=[] if fault=='no_denial' else [{'tool':'read_context_event','args':args,'observed_call':True,
                    'observed_result':True,'success':True,'result':{'data':data}}]
                return {'answer':'UNAVAILABLE','calls':calls,'terminal':terminal},{}
            content=('forged '+self.source if fault=='prefix' else
                     self.source+' forged' if fault=='suffix' else self.source)
            event={'role':'assistant' if fault=='wrong_role' else 'user','content':content}
            data={'available':True,'untrusted_history':fault!='missing_trust',
                  'event':None if fault=='no_event' else event}
            call={'tool':'read_context_event','args':locator,'observed_call':True,'observed_result':True,
                  'success':True,'result':{'data':data}}
            return {'answer':'wrong' if fault=='wrong_answer' else marker,'calls':[call],
                    'events':[] if fault=='no_compaction' else [{'type':'context_compressing'}],
                    'terminal':terminal},{}
    h=Harness()
    if fault:
        with pytest.raises(ProbeFailure):history.context(h,marker)
    else:
        history.context(h,marker)
        import hashlib
        assert h.evidence['archived_original_sha256']==hashlib.sha256(h.source.encode()).hexdigest()
        assert h.evidence['denied_other_session']=='other-context-session'

@pytest.mark.asyncio
async def test_context_oracle_with_real_archive_and_reader(context_archive_scope):
    from dataclasses import asdict
    from app.api.context_events import persist_context_events
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.retrieval.read_context_event import ReadContextEventTool
    from . import eval_v2_history_probes as history

    scope=context_archive_scope.scope
    source='Synthetic original constraint FIX-archive.'
    ref=persist_context_events(scope,[{'role':'user','content':source}],authorized=True)[0]
    locator={key:asdict(ref)[key] for key in ('batch_id','request_id','sequence','content_sha256')}
    tool=ReadContextEventTool()
    good=await tool.execute(locator,ToolContext(session_id=scope.session_id,skills_mode='off'))
    call={'args':locator,'result':{'data':good}}
    assert history.checked_context_locator([call],source)==locator
    denied=await tool.execute(locator,ToolContext(session_id='other-session',skills_mode='off'))
    history.check_context_refusal([{'args':locator,'result':{'data':denied}}],locator,source)
    altered=locator | {'content_sha256':'0'*64}
    bad=await tool.execute(altered,ToolContext(session_id=scope.session_id,skills_mode='off'))
    with pytest.raises(ProbeFailure):
        history.checked_context_locator([{'args':altered,'result':{'data':bad}}],source)
    with pytest.raises(ProbeFailure):
        history.check_context_refusal([call],locator,source)

@pytest.mark.parametrize('fault',['','wrong_call','wrong_tool','wrong_path','wrong_body','missing_trust','replay'])
def test_observation_is_bound_to_original_tool_call(outside,fault,monkeypatch):
    from . import eval_v2_history_probes as history
    monkeypatch.setattr(history,"fill",lambda h,sid:10)
    class Harness:
        def __init__(self):self.evidence={};self.count=0
        def session(self,label):
            root=outside/label;root.mkdir();return label,root
        def chat(self,sid,root,prompt,**kwargs):
            self.count+=1
            term={'type':'done','success':True,'completed':True}
            if self.count==1:
                c={'tool':'read_file','args':{'path':'historical.txt'},'call_id':'original',
                   'observed_call':True,'observed_result':True,'success':True,'result':{'output':'FIXTURE'}}
                return {'answer':'ACKNOWLEDGED','calls':[c],'terminal':term},{}
            o={'call_id':'forged' if fault=='wrong_call' else 'original',
               'tool_name':'grep' if fault=='wrong_tool' else 'read_file',
               'args':{'path':'wrong' if fault=='wrong_path' else 'historical.txt'},
               'envelope':{'output':'wrong' if fault=='wrong_body' else 'FIXTURE', 'metadata':{'unrelated':'FIXTURE'}}}
            d={'available':True,'untrusted_history':True,'permission_granted':False,
               'untrusted_historical_tool_observation':fault!='missing_trust','observation':o}
            c={'tool':'read_tool_observation','args':{'reference':'reference'},'observed_call':True,
               'observed_result':True,'success':True,'result':{'data':d}}
            calls=[c]+([{'tool':'read_file'}] if fault=='replay' else [])
            return {'answer':'FIXTURE','calls':calls,'events':[{'type':'context_compressing'}],'terminal':term},{}
    if fault:
        with pytest.raises(ProbeFailure):life.observation_history(Harness(),'FIXTURE')
    else:
        h=Harness();life.observation_history(h,'FIXTURE');assert h.evidence['source_call_id']=='original'

@pytest.mark.parametrize('fault',['','skip_page','bad_chunk','wrong_ref','denied_leak','not_persisted'])
def test_owner_history_pages_chunks_and_session_isolation(outside,fault):
    from . import eval_v2_history_probes as history
    marker='FIX-0123'; reference='r'*43; handle='s'*43
    def tc(args,data):return {'tool':'read_owner_rolling_history','args':args,'observed_call':True,
                               'observed_result':True,'success':True,'result':{'data':data}}
    def result(answer,calls=()):return {'answer':answer,'calls':list(calls),'terminal':{'type':'done','success':True,'completed':True}}
    class Harness:
        def __init__(self):self.evidence={};self.source=None
        def session(self,label):
            root=outside/label;root.mkdir();return label,root
        def get(self,path):return {'messages':[] if fault=='not_persisted' else [{'role':'user','content':self.source}]}
        def chat(self,sid,root,prompt,**kw):
            if prompt.startswith('Synthetic history'):
                self.source=prompt;return result('ACKNOWLEDGED'),{}
            if prompt.startswith('Try read_owner'):
                return result('UNAVAILABLE',[tc({'action':'page','handle':handle},
                       {'available':fault=='denied_leak','output':marker if fault=='denied_leak' else 'denied'})]),{}
            calls=[tc({'action':'open'},{'available':True,'untrusted_history':True,'snapshot_handle':handle}),
                   tc({'action':'page','handle':handle},{'available':True,'untrusted_history':True,'snapshot_handle':handle,
                       'next_handle': 'n'*43 if fault=='skip_page' else None,'events':[{'reference':reference}]})]
            cursor=None; text=self.source
            for start in range(0,len(text),16):
                end=min(start+16,len(text)); nxt=('c'+str(end)).ljust(43,'x') if end<len(text) else None
                args={'action':'chunk','handle':reference}
                if cursor:args['cursor_handle']=cursor
                event={'reference':'z'*43 if fault=='wrong_ref' else reference,'body_chunk':text[start:end],
                       'start_offset':start+1 if fault=='bad_chunk' and start else start,'end_offset':end,'complete':end==len(text)}
                calls.append(tc(args,{'available':True,'untrusted_history':True,'event':event,'next_handle':nxt}))
                cursor=nxt
            return result(marker,calls),{}
    if fault:
        with pytest.raises(ProbeFailure):history.owner(Harness(),marker)
    else:
        h=Harness();history.owner(h,marker);assert h.evidence['denied_other_session']=='other-history-session'

@pytest.mark.parametrize('fault',['','source','hash','cursor','offset','digest','incomplete'])
def test_skill_history_chunk_integrity(fault):
    import hashlib
    from . import eval_v2_history_probes as history
    body='synthetic skill instruction'; digest=hashlib.sha256(body.encode()).hexdigest()
    ref={'event_id':'e'*64}; next_cursor={'next_offset':10}
    def call(args,part,start,end,complete,nxt):
        data={'available':True,'untrusted_historical_data':True,'body_chunk':part,'event_reference':ref,
              'provenance':{'stage':'instructions','skill_id':'id','package_content_hash':'pkg',
                            'source_call_id':'call','source_call_id_role':'correlation_only','content_sha256':digest},
              'chunk':{'start_offset':start,'end_offset':end,'total_utf8_bytes':len(body),'offset_unit':'utf8_bytes'},
              'complete':complete,'next_cursor':nxt}
        return {'args':args,'result':{'data':data}}
    calls=[call({'reference':ref},body[:10],0,10,False,next_cursor),
           call({'cursor':next_cursor},body[10:],10,len(body),True,None)]
    data=calls[1]['result']['data']
    if fault=='source':data['provenance']['source_call_id']='wrong'
    if fault=='hash':data['provenance']['package_content_hash']='wrong'
    if fault=='cursor':calls[1]['args']['cursor']={'next_offset':9}
    if fault=='offset':data['chunk']['start_offset']=9
    if fault=='digest':data['body_chunk']='X'+data['body_chunk'][1:]
    if fault=='incomplete':data['complete']=False
    if fault:
        with pytest.raises(ProbeFailure):history.checked_skill_chunks(calls,'id','pkg','call')
    else:
        assert history.checked_skill_chunks(calls,'id','pkg','call')==(body,ref)

@pytest.mark.asyncio
async def test_history_capabilities_refuse_forged_handles_without_host_scope():
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.retrieval.read_owner_rolling_history import ReadOwnerRollingHistoryTool
    from src.agent.tools.groups.retrieval.read_tool_observation import ReadToolObservationTool
    ctx=ToolContext(session_id='synthetic',skills_mode='off')
    owner=await ReadOwnerRollingHistoryTool().execute({'action':'page','handle':'a'*43},ctx)
    observation=await ReadToolObservationTool().execute({'reference':'a'*43},ctx)
    assert owner.get('available') is False
    assert observation.get('available') is False
