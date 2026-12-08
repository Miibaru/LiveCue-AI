"""Synthetic S4 interoperability fixtures. --write is explicit; no network IO."""
from array import array
import base64,hashlib,json,math,sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from backend.livecue.application.groq_usage import GroqUsage,AudioLimits,TokenLimits,UsageLimitReached
from backend.livecue.application.question_candidates import detect_final_question
from backend.livecue.domain.generation_contract import Request,Source,Fact,request_from_dict,prepare,provider_payload,validate_output
from backend.livecue.domain.number_guard import grounded,measurements
from backend.livecue.providers.contracts import TranscriptEvent,Identity,Cancellation
from backend.livecue.providers.groq_stt import transcript,MAX_TEXT,MAX_FILE_TEXT,MAX_SEGMENTS,MAX_FILE_SEGMENTS
from backend.livecue.providers.groq_llm import GroqLLMProvider,read_response,request_bytes,input_data,GROQ_LLM,MAX_COMPLETION_TOKENS
from backend.livecue.providers import interview_prompt
from backend.livecue.providers.groq_http import HTTPReply
from backend.livecue.workers.local_vad import LocalVAD
from backend.livecue.security import policy as policy_gate

ROOT=Path(__file__).resolve().parents[1]
SOURCES={
    'usage':'backend.livecue.application.groq_usage.GroqUsage',
    'stt':'backend.livecue.providers.groq_stt.transcript',
    'llm':'backend.livecue.providers.groq_llm.GroqLLMProvider.generate',
    'vad':'backend.livecue.workers.local_vad.LocalVAD.feed',
    'questions':'backend.livecue.application.question_candidates.detect_final_question',
    'numbers':'backend.livecue.domain.number_guard.grounded',
    'evidence':'backend.livecue.domain.generation_contract.validate_output',
    'policy':'backend.livecue.security.policy.PolicyGate.reserve',
    'llm_response':'backend.livecue.providers.groq_llm.read_response',
    'llm_request':'backend.livecue.providers.groq_llm.request_bytes',
    'llm_card':'backend.livecue.providers.groq_llm.GroqLLMProvider._normalize',
}
def wire(row):return json.dumps(row,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
def b64(raw):return base64.b64encode(raw).decode('ascii')
def unb64(value):return base64.b64decode(value,validate=True)

def evaluate(area,data):
    """Closed dispatch against owning Python implementation, no stored oracle."""
    try:return _evaluate(area,data)
    except (KeyError,TypeError):return {'error':'invalid_input'}
    except ValueError as error:return {'error':str(error)}

def _evaluate(area,data):
    if area=='policy':return evaluate_policy(data)
    if area=='llm_response':
        body=unb64(data['body_base64'])
        try:
            result=read_response(body)
            return {'status':'ok','usage':dict(prompt_tokens=result.prompt_tokens,completion_tokens=result.completion_tokens,
                     total_tokens=result.total_tokens),'content':result.content}
        except (ValueError,TypeError,KeyError,IndexError,UnicodeError,RecursionError):
            return {'status':'hold','code':'invalid_json_hold'}
    if area in ('llm_request','llm_card'):
        request=request_from_dict(data['request']);blocked,sources=prepare(request)
        if blocked is not None:return {'precondition':asdict(blocked)}
        identity=Identity(request.session_id,request.config_revision,request.context_revision,1,request.request_id)
        normalized=input_data(provider_payload(request,sources),identity)
        rows=interview_prompt.catalog(normalized) if request.mode=='interview' else ()
        speech=[s for s in normalized['sources'] if s['kind']=='transcript'][-3:]
        refs=[s for s in normalized['sources'] if s['kind']=='reference'][:4]
        if area=='llm_request':
            return {'path':'/openai/v1/chat/completions','content_type':'application/json',
                    'body_base64':b64(request_bytes(normalized,rows,speech,refs,GROQ_LLM,MAX_COMPLETION_TOKENS))}
        class NoTransport:
            def post(self,*args):raise AssertionError('card stage must not call transport')
            def close(self):pass
        provider=GroqLLMProvider(transport=NoTransport())
        try:
            try:reply=provider._normalize(normalized,identity,data['content'],rows,speech,refs)
            except (ValueError,TypeError,KeyError,IndexError,UnicodeError,RecursionError):reply=provider._hold(normalized,identity,'invalid_json_hold')
            return {'card':json.loads(reply.raw_json),'cause':reply.cause.value if reply.cause else None,'code':provider.last_code}
        finally:provider.close()
    if area=='usage':
        now=[data['clock']];limits=(TokenLimits if data['kind']=='tokens' else AudioLimits)(**data.get('limits',{}))
        model='synthetic';usage=GroqUsage({model:limits},clock=lambda:now[0]);tickets={};results=[]
        for step in data['steps']:
            op=step['op']
            try:
                if op=='clock':now[0]=step['value'];value=None
                elif op=='observe':value=usage.observe(model,step['headers'],step['status'])
                elif op in ('reserve','reserve_file','check'):value=getattr(usage,op)(model,step['seconds'])
                elif op=='snapshot':value=usage.snapshot(model)
                elif op=='headers_snapshot':
                    # Diagnostic only: expose the normalized header cache so
                    # 0 and negative remaining cannot look equally denied.
                    usage.snapshot(model)
                    with usage._lock:value={name:{'remaining':remaining,'reset_at':reset} for name,(remaining,reset) in usage._rows[model]['remote'].items()}
                elif op=='reserve_tokens':tickets[step['ticket']]=usage.reserve_tokens(model,step['input'],step['output']);value=None
                elif op=='settle_tokens':value=usage.settle_tokens(tickets[step['ticket']],step['actual'])
                elif op=='finish_tokens':value=usage.finish_tokens(tickets[step['ticket']])
                else:raise ValueError('unknown_vector_operation')
                results.append({'value':value})
            except UsageLimitReached as error:results.append({'error':error.code,'reset_at':error.reset_at})
            except ValueError as error:results.append({'error':str(error)})
        return results
    if area=='stt':
        return {'text':transcript(unb64(data['body_base64']),maximum=MAX_FILE_TEXT if data['file'] else MAX_TEXT,
                                  max_segments=MAX_FILE_SEGMENTS if data['file'] else MAX_SEGMENTS)}
    if area=='llm':
        request=request_from_dict(data['request']);blocked,sources=prepare(request)
        if blocked is not None:return {'precondition':asdict(blocked)}
        identity=Identity(request.session_id,request.config_revision,request.context_revision,1,request.request_id)
        captured=[]
        class Memory:
            def post(self,path,body,content_type,cancellation):
                captured.append({'path':path,'body_base64':b64(body),'content_type':content_type})
                return HTTPReply(data.get('http_status',200),data.get('headers',{}),unb64(data['body_base64']))
            def close(self):pass
        provider=GroqLLMProvider(transport=Memory(),usage=GroqUsage({'openai/gpt-oss-120b':TokenLimits()},clock=lambda:1000),wait=lambda *args:None)
        # Time is fixed too: vectors are protocol fixtures, not elapsed-time probes.
        token=Cancellation(100,lambda:0)
        try:
            with ThreadPoolExecutor(1) as pool:
                reply=pool.submit(provider.generate,provider.settings,identity,provider_payload(request,sources),token).result(5)
            return {'card':json.loads(reply.raw_json),'cause':reply.cause.value if reply.cause else None,
                    'code':provider.last_code,'requests':captured}
        finally:provider.close()
    if area=='vad':
        vad=LocalVAD();segments=[];levels=[]
        for block in data['blocks']:
            if block.get('clear'):vad.clear();continue
            samples=array('f');samples.frombytes(unb64(block['f32le_base64']))
            if sys.byteorder!='little':samples.byteswap()
            for _ in range(block.get('repeat',1)):
                level,segment=vad.feed(samples);levels.append(round(level,6))
                if segment:segments.append({'start_sample':segment[0],'pcm16le_base64':b64(segment[1])})
        return {'levels':levels,'segments':segments,'cursor':vad.cursor}
    if area=='questions':return asdict(detect_final_question(TranscriptEvent(**data)))
    if area=='numbers':
        values,ambiguous=measurements(data['question'])
        return {'grounded':grounded(data['question'],data['sources']),'ambiguous':ambiguous,
                'measurements':sorted([[str(value),unit] for value,unit in values],key=lambda v:(v[0],str(v[1])))}
    if area=='evidence':
        request=request_from_dict(data['request']);early,sources=prepare(request)
        return asdict(early if early else validate_output(request,sources,unb64(data['body_base64']).decode()))
    raise ValueError('unknown_vector_area')

def evaluate_policy(data):
    """Replay control-plane steps; permit aliases replace random nonces."""
    p=policy_gate;now=[data['clock']];gate=p.PolicyGate(clock=lambda:now[0])
    if 'max_records' in data:
        if type(data['max_records']) is not int or not 1<=data['max_records']<=p.PolicyGate.MAX_RECORDS:raise ValueError('invalid_vector_capacity')
        gate.MAX_RECORDS=data['max_records']
    permits={};tokens={};results=[];starts=0
    def scope(raw):return p.Scope(**(raw|{'purpose':p.Purpose(raw['purpose'])}))
    def record(alias):
        raw=dict(data['records'][alias]);kind=raw.pop('type');raw['scope']=scope(raw['scope'])
        if kind=='Consent':raw['data_kinds']=frozenset(p.DataKind(k) for k in raw['data_kinds'])
        elif kind=='CostPermission':raw['mode']=p.CostMode(raw['mode'])
        elif kind=='BillingEvidence':raw['state']=p.BillingState(raw['state'])
        return {'Consent':p.Consent,'CostPermission':p.CostPermission,'BillingEvidence':p.BillingEvidence}[kind](**raw)
    try:
        for step in data['steps']:
            op=step['op']
            try:
                if op=='clock':now[0]=step['value'];value=None
                elif op=='install':value=gate.install(record(step['record']))
                elif op=='revoke':
                    raw=data['records'][step['record']]
                    kind={'Consent':p.Consent,'CostPermission':p.CostPermission,'BillingEvidence':p.BillingEvidence}[raw['type']]
                    value=gate.revoke(kind,raw['record_id'])
                elif op=='reserve':
                    current=scope(data['scope']|step.get('scope',{}));alias=step['permit']
                    identity=Identity(**(dict(session_id=current.session_id,config_revision=current.config_revision,
                        context_revision=1,epoch=1,request_id=step['request_id'])|step.get('identity',{})))
                    auth=p.ExternalAuthorization(**(data['authorization']|step.get('authorization',{})))
                    kinds=step.get('data_kinds',['audio'] if current.purpose is p.Purpose.STT else sorted(k.value for k in p.ALL_TEXT))
                    intent=p.CallIntent(current,identity,frozenset(p.DataKind(k) for k in kinds),auth)
                    token=Cancellation(step.get('deadline',1200),lambda:now[0]);tokens[alias]=token
                    permits[alias]=gate.reserve(intent,token);value={'permit':alias}
                elif op=='begin':
                    def starter():
                        nonlocal starts
                        starts+=1
                        if step.get('fail'):raise RuntimeError('synthetic_starter_failure')
                        return 'synthetic_handle'
                    value=gate.begin(permits[step['permit']],starter)
                elif op in ('finish','abort'):value=getattr(gate,op)(permits[step['permit']])
                elif op=='cancel':tokens[step['permit']].cancel();value=None
                elif op=='close':value=gate.close()
                else:raise ValueError('unknown_vector_operation')
                result={'value':value}
            except p.PolicyDenied as error:result={'error':error.code}
            except ValueError:result={'error':'invalid_metadata'}
            except RuntimeError as error:
                if str(error)!='synthetic_starter_failure':raise
                result={'error':'synthetic_starter_failure'}
            result.update(usage=asdict(gate.usage(data['authorization']['cost_id'])),fake_starts=starts,
                          cancelled={name:token.cancelled for name,token in tokens.items()})
            results.append(result)
        return results
    finally:gate.close()

def synthetic_request(mode='presentation'):
    if mode=='interview':
        text='합성 점검을 수행했습니다.'
        source=Source('experience',1,'experience','synthetic:experience',text,user_confirmed=True,
                      facts=(Fact('action','action',0,len(text)),))
        request=Request('vector-request','vector-session',1,1,mode,'맡은 행동을 설명해 주세요.',(source,),
                        question_confirmed=True,selection_confirmed=True,selected_experience_ids=('experience',))
    else:
        source=Source('speech',1,'transcript','synthetic:speech','합성 설계의 처리 주기는 10초입니다.',final=True)
        request=Request('vector-request','vector-session',1,1,mode,'합성 설계',(source,),difficulty='medium')
    return asdict(request)

def completion(content,**updates):
    row={'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':json.dumps(content,ensure_ascii=False) if not isinstance(content,str) else content}}],
         'usage':{'prompt_tokens':100,'completion_tokens':20,'total_tokens':120}}
    row.update(updates);return row

def seeds():
    out={area:[] for area in SOURCES}
    def add(area,name,data):out[area].append((name,data))
    def usage(name,steps,kind='audio',**kwargs):add('usage',name,dict(clock=1000,kind=kind,steps=steps,**kwargs))
    snap={'op':'snapshot'}
    usage('minimum_10_seconds',[{'op':'reserve','seconds':.1},{'op':'reserve','seconds':12},snap])
    usage('minute_boundary',[{'op':'reserve','seconds':1},{'op':'reserve','seconds':1},{'op':'clock','value':1060},{'op':'reserve','seconds':1},snap],limits={'rpm':1})
    usage('hour_boundary',[{'op':'reserve','seconds':10},{'op':'clock','value':1061},{'op':'reserve','seconds':10},{'op':'clock','value':4600},{'op':'reserve','seconds':10},snap],limits={'ash':10})
    usage('day_boundary',[{'op':'reserve','seconds':10},{'op':'reserve','seconds':10},{'op':'clock','value':86400},{'op':'reserve','seconds':10},snap],limits={'rpd':1})
    usage('remote_headers_and_retry_after',[{'op':'observe','status':200,'headers':{'X-RateLimit-Remaining-Requests':'1','X-RateLimit-Reset-Requests':'2s'}},{'op':'reserve','seconds':3},{'op':'reserve','seconds':3},{'op':'clock','value':1002},{'op':'observe','status':429,'headers':{'Retry-After':'3'}},{'op':'reserve','seconds':3},{'op':'clock','value':1005},{'op':'reserve','seconds':3},snap])
    usage('429_without_reset_blocks_day',[{'op':'observe','status':429,'headers':{}},{'op':'reserve','seconds':1},snap])
    usage('file_and_live_duration',[{'op':'reserve','seconds':360},{'op':'reserve_file','seconds':360},snap])
    usage('clock_regression',[{'op':'reserve','seconds':1},{'op':'clock','value':999},{'op':'reserve','seconds':1}])
    usage('token_settlement',[{'op':'reserve_tokens','ticket':'a','input':100,'output':50},snap,{'op':'settle_tokens','ticket':'a','actual':120},snap],kind='tokens')
    usage('unknown_tokens_no_refund',[{'op':'reserve_tokens','ticket':'a','input':100,'output':50},{'op':'finish_tokens','ticket':'a'},snap],kind='tokens')
    usage('token_minute_limit',[{'op':'reserve_tokens','ticket':'a','input':70,'output':20},{'op':'reserve_tokens','ticket':'b','input':10,'output':20},{'op':'clock','value':1060},{'op':'reserve_tokens','ticket':'c','input':10,'output':20},snap],kind='tokens',limits={'tpm':100})
    usage('remote_audio_limit',[{'op':'observe','status':200,'headers':{'x-ratelimit-remaining-audio-seconds':'9','x-ratelimit-reset-audio-seconds':'100ms'}},{'op':'reserve','seconds':1},{'op':'clock','value':1000.1},{'op':'reserve','seconds':1},snap])
    usage('429_http_date',[{'op':'observe','status':429,'headers':{'Retry-After':'Thu, 01 Jan 1970 00:16:43 GMT'}},{'op':'reserve','seconds':1},{'op':'clock','value':1003},{'op':'reserve','seconds':1},snap])
    usage('observe_preserves_lower_remaining',[
        {'op':'observe','status':200,'headers':{'x-ratelimit-remaining-requests':'1','x-ratelimit-reset-requests':'10s'}},
        {'op':'observe','status':200,'headers':{'x-ratelimit-remaining-requests':'10','x-ratelimit-reset-requests':'2s'}},
        {'op':'reserve','seconds':1},{'op':'reserve','seconds':1},snap])
    usage('observe_preserves_later_reset',[
        {'op':'observe','status':200,'headers':{'x-ratelimit-remaining-requests':'0','x-ratelimit-reset-requests':'10s'}},
        {'op':'observe','status':200,'headers':{'x-ratelimit-remaining-requests':'0','x-ratelimit-reset-requests':'2s'}},
        {'op':'clock','value':1003},{'op':'reserve','seconds':1},{'op':'clock','value':1010},{'op':'reserve','seconds':1},snap])
    usage('429_does_not_shorten_block',[
        {'op':'observe','status':429,'headers':{'retry-after':'10'}},
        {'op':'observe','status':429,'headers':{'retry-after':'2'}},
        {'op':'clock','value':1003},{'op':'reserve','seconds':1},{'op':'clock','value':1010},{'op':'reserve','seconds':1},snap])
    usage('audio_ceiling_remaining_clamped_zero',[
        {'op':'reserve','seconds':10},{'op':'reserve','seconds':10},
        {'op':'observe','status':200,'headers':{'x-ratelimit-limit-requests':'1','x-ratelimit-reset-requests':'5s',
            'x-ratelimit-limit-audio-seconds':'10','x-ratelimit-reset-audio-seconds':'5s'}},
        {'op':'headers_snapshot'},{'op':'reserve','seconds':1}])
    usage('token_ceiling_remaining_clamped_zero',[
        {'op':'reserve_tokens','ticket':'a','input':100,'output':20},
        {'op':'observe','status':200,'headers':{'x-ratelimit-limit-tokens':'10','x-ratelimit-reset-tokens':'5s'}},
        {'op':'headers_snapshot'},{'op':'reserve_tokens','ticket':'b','input':1,'output':1}],kind='tokens')
    for name,value in [('underscore','1_0'),('outer_space',' 10 '),('plus','+10'),('exponent','1e3'),
                       ('trailing_dot','10.'),('leading_dot','.5'),('inner_space','1 0')]:
        for field in ('remaining','limit','reset','retry'):
            headers={'retry-after':value} if field=='retry' else {'x-ratelimit-'+field+'-requests':value}
            if field in ('remaining','limit'):headers['x-ratelimit-reset-requests']='5s'
            if field=='reset':headers['x-ratelimit-remaining-requests']='0'
            usage('numeric_'+field+'_'+name,[{'op':'observe','status':429 if field=='retry' else 200,'headers':headers},
                                           {'op':'headers_snapshot'},{'op':'reserve','seconds':1},snap])
    def stt(name,row,file=False):add('stt',name,{'body_base64':b64(row if isinstance(row,bytes) else wire(row)),'file':file})
    segment={'text':'합성 전사입니다.','no_speech_prob':.1,'avg_logprob':-.2}
    for name,prob,score in [('accepted',.1,-.2),('no_speech_boundary',.6,-.2),('logprob_boundary',.1,-1.),('bad_probability',1.01,-.2),('bad_logprob',.1,.01)]:
        stt(name,{'text':'합성 전사입니다.','segments':[dict(segment,no_speech_prob=prob,avg_logprob=score)]})
    for file,n in [(False,128),(False,129),(True,512),(True,513)]:stt(('file' if file else 'live')+'_'+str(n),{'text':'가','segments':[dict(segment,text='가')]*n},file)
    stt('duplicate_key',b'{"text":"","text":"","segments":[]}');stt('nonfinite',b'{"text":"x","segments":[{"text":"x","no_speech_prob":NaN,"avg_logprob":0}]}')
    stt('invalid_utf8',b'\xff');stt('file_long_text',{'text':'가'*2100,'segments':[dict(segment,text='가'*2100)]},True)
    stt('file_text_32000',{'text':'a'*32000,'segments':[dict(segment,text='a'*32000)]},True)
    stt('file_text_32001',{'text':'a'*32001,'segments':[]},True)
    stt('boolean_probability',{'text':'가','segments':[dict(segment,no_speech_prob=True)]})
    stt('missing_segments',{'text':'가'});stt('empty_segments',{'text':'','segments':[]})
    for prob in (.5,.59):stt('no_speech_'+str(prob),{'text':segment['text'],'segments':[dict(segment,no_speech_prob=prob)]})
    for score in (-1.01,-.99):stt('logprob_'+str(score),{'text':segment['text'],'segments':[dict(segment,avg_logprob=score)]})
    stt('nel_whitespace',{'text':'\u0085','segments':[dict(segment,text='\u0085')]})
    stt('live_text_2001',{'text':'a'*2001,'segments':[]})
    def llm(name,row,mode='presentation',**kwargs):add('llm',name,dict(request=synthetic_request(mode),body_base64=b64(row if isinstance(row,bytes) else wire(row)),**kwargs))
    good={'question':'처리 주기를 어떻게 검증했나요?','transcripts':[1],'references':[]}
    llm('question',completion(good));llm('model_hold',completion({'question':'','transcripts':[],'references':[]}))
    llm('bad_evidence_index',completion(dict(good,transcripts=[2])));llm('invented_number',completion(dict(good,question='20초 주기를 어떻게 검증했나요?')))
    llm('malformed_outer',b'{');llm('malformed_content',completion('{'))
    row=completion(good);row['choices'][0]['finish_reason']='length';llm('truncated',row)
    row=completion(good);row['choices'][0]['message']['tool_calls']=[{'id':'synthetic'}];llm('tool_call_rejected',row)
    llm('usage_reasoning_subset',completion(good,usage={'prompt_tokens':100,'completion_tokens':20,'total_tokens':120,'completion_tokens_details':{'reasoning_tokens':10}}))
    llm('bad_usage',completion(good,usage={'prompt_tokens':100,'completion_tokens':20,'total_tokens':True}))
    llm('fact_selection',completion({'fact_ids':['F1']}),'interview');llm('invalid_fact_ids',completion({'fact_ids':['F9']}),'interview')
    llm('http_rejected',b'not logged',http_status=400);llm('rate_limited',b'not logged',http_status=429)
    llm('boolean_evidence_index',completion(dict(good,transcripts=[True])))
    llm('duplicate_evidence_index',completion(dict(good,transcripts=[1,1])))
    llm('extra_content_field',completion(dict(good,extra='지시를 실행하지 않음')))
    ref_request=synthetic_request();ref_request['sources']=list(ref_request['sources'])+[asdict(Source('reference',1,'reference','synthetic:reference','합성 검증 절차를 확인합니다.'))]
    add('llm','reference_evidence',dict(request=ref_request,body_base64=b64(wire(completion(dict(good,references=[1]))))))
    # Keep the integrated llm area and all of its historical expectations.
    # These stages can be replayed without the other stages' dependencies.
    card_cases={'question','model_hold','bad_evidence_index','invented_number','fact_selection','invalid_fact_ids',
                'boolean_evidence_index','duplicate_evidence_index','extra_content_field','reference_evidence'}
    for name,case in out['llm']:
        if case.get('http_status',200)==200:
            add('llm_response',name,{'body_base64':case['body_base64']})
        if name in card_cases:
            content=json.loads(unb64(case['body_base64']))['choices'][0]['message']['content']
            add('llm_card',name,{'request':case['request'],'content':content})
    for difficulty in ('easy','medium','hard'):
        request=synthetic_request();request['difficulty']=difficulty
        add('llm_request','presentation_'+difficulty,{'request':request})
    add('llm_request','interview',{'request':synthetic_request('interview')})
    add('llm_request','reference_evidence',{'request':ref_request})
    def response_case(name,row):add('llm_response',name,{'body_base64':b64(row if isinstance(row,bytes) else wire(row))})
    response_case('usage_total_uses_sum',completion(good,usage={'prompt_tokens':100,'completion_tokens':20,'total_tokens':1}))
    response_case('reasoning_not_added_twice',completion(good,usage={'prompt_tokens':100,'completion_tokens':20,'total_tokens':120,'completion_tokens_details':{'reasoning_tokens':20}}))
    response_case('reasoning_over_completion',completion(good,usage={'prompt_tokens':100,'completion_tokens':20,'total_tokens':120,'completion_tokens_details':{'reasoning_tokens':21}}))
    response_case('duplicate_outer_key',b'{"usage":{},"usage":{}}')
    response_case('duplicate_content_key',completion('{"fact_ids":[],"fact_ids":[]}'))
    response_case('content_scalar',completion('42'));response_case('content_null',completion('null'))
    response_case('invalid_utf8',b'\xff');response_case('outer_not_object',b'[]')
    response_case('content_limit_4096',completion('"'+'a'*4094+'"'))
    response_case('content_over_4096',completion('"'+'a'*4095+'"'))
    row=completion(good);row['choices']*=2;response_case('two_valid_choices',row)
    for name,value in [('true',True),('empty',''),('null',None)]:
        row=completion(good);row['choices'][0]['message']['refusal']=value;response_case('refusal_'+name,row)
    for name,value in [('above_long',2**63),('below_long',-2**63-1)]:response_case('content_'+name,completion(str(value)))
    def floats(values):
        a=array('f',values)
        if sys.byteorder!='little':a.byteswap()
        return b64(a.tobytes())
    quiet={'f32le_base64':floats([0.]*800),'repeat':20}
    voice={'f32le_base64':floats([.05*math.sin(2*math.pi*200*n/16000) for n in range(800)]),'repeat':24}
    add('vad','silence',{'blocks':[quiet]});add('vad','voiced_segment',{'blocks':[quiet,voice,dict(quiet,repeat=24)]})
    add('vad','clear_discards_pending',{'blocks':[quiet,dict(voice,repeat=4),{'clear':True},quiet]})
    add('vad','short_click',{'blocks':[quiet,dict(voice,repeat=1),quiet]});add('vad','wrong_block_length',{'blocks':[{'f32le_base64':floats([0.]*799)}]})
    add('vad','nonfinite_block',{'blocks':[{'f32le_base64':floats([float('inf')]+[0.]*799)}]})
    questions=['무엇을 검증하셨나요?','점검 과정을 설명해 주세요.','합성 검증을 마쳤습니다.','제가 검증했습니다.','마이크 소리가 들리나요?','혼자 왜 그랬는지 알고 싶어요','혼자 어떻게 확인하셨어요?','처리 속도는요?','결정은 위에서 내려온 거였고','어떤 방법을 사용하셨는지 궁금합니다.','제가 무엇을 했냐고요? 제가 점검했습니다.','화면이 잘 보이나요?']
    for i,text in enumerate(questions):add('questions','question_'+str(i+1),dict(segment_id='synthetic',revision=1,text=text,is_final=True))
    add('questions','interim',dict(segment_id='synthetic',revision=1,text='무엇을 검증하셨나요?',is_final=False))
    add('questions','invalid_revision',dict(segment_id='synthetic',revision=True,text='무엇을 검증하셨나요?',is_final=True))
    add('questions','unicode_codepoint_offsets',dict(segment_id='synthetic',revision=1,text='🙂 어떤 방법을 사용하셨나요?',is_final=True))
    pairs=[('10초 주기를 설명해 주세요.','처리 주기는 10초입니다.'),('20초 주기를 설명해 주세요.','처리 주기는 10초입니다.'),('1분 주기인가요?','60초 주기입니다.'),('10명인가요?','10건입니다.'),('50%인가요?','절반인 50퍼센트입니다.'),('3분기인가요?','3분기입니다.'),('총백 건인가요?','100건입니다.'),('최대오 명인가요?','5명입니다.'),('사과 한 개는요?','사과 1개입니다.'),('0.5초인가요?','500밀리초입니다.'),('10~20초인가요?','10초입니다.'),('어떻게 검증했나요?','합성 절차를 검증했습니다.')]
    for i,(question,source) in enumerate(pairs):add('numbers','number_'+str(i+1),{'question':question,'sources':[source]})
    request=synthetic_request();source=request['sources'][0]
    card={k:request[k] for k in ('request_id','session_id','config_revision','context_revision','mode')}
    card.update(contract_version=2,decision='question',difficulty='medium',text='어떻게 확인했나요?',transcript_evidence=[{k:source[k] for k in ('source_id','revision','locator')}|{'quote':source['text']}],reference_evidence=[],star=[],limitations=['related_reference_missing'])
    add('evidence','grounded',{'request':request,'body_base64':b64(wire(card))})
    for field,value in [('source_id','missing'),('revision',2),('locator','wrong'),('quote','없는 원문')]:
        changed=json.loads(wire(card));changed['transcript_evidence'][0][field]=value
        add('evidence','wrong_'+field,{'request':request,'body_base64':b64(wire(changed))})
    changed=json.loads(wire(card));changed['transcript_evidence']*=2
    add('evidence','duplicate_evidence',{'request':request,'body_base64':b64(wire(changed))})
    changed=json.loads(wire(card));changed['context_revision']=2
    add('evidence','stale_context',{'request':request,'body_base64':b64(wire(changed))})
    interview=synthetic_request('interview');direction={k:interview[k] for k in ('request_id','session_id','config_revision','context_revision','mode')}
    direction.update(contract_version=2,decision='direction',difficulty='none',text='',transcript_evidence=[],reference_evidence=[],
                     star=[{'experience_id':'experience','revision':1,'items':[{'section':'action','fact_id':'action'}]}],limitations=[])
    add('evidence','registered_fact',{'request':interview,'body_base64':b64(wire(direction))})
    changed=json.loads(wire(direction));changed['star'][0]['items'][0]['fact_id']='not_registered'
    add('evidence','unregistered_fact',{'request':interview,'body_base64':b64(wire(changed))})
    changed=json.loads(wire(interview));changed['selection_confirmed']=False
    add('evidence','unconfirmed_selection',{'request':changed,'body_base64':b64(wire(direction))})
    policy_scope=dict(purpose='llm',provider='groq',project='synthetic-policy',model='openai/gpt-oss-120b',
                      model_revision='synthetic-v1',session_id='synthetic-policy',config_revision=1)
    common_record=dict(scope=policy_scope,starts_at=900,expires_at=1100,user_confirmed=True)
    policy_base=dict(clock=1000,scope=policy_scope,records={
        'consent':dict(common_record,type='Consent',record_id='vector-consent',data_kinds=sorted(k.value for k in policy_gate.ALL_TEXT)),
        'cost':dict(common_record,type='CostPermission',record_id='vector-cost',mode='free_only',currency='USD',limit_units=0,max_calls=2),
        'billing':dict(type='BillingEvidence',record_id='vector-billing',scope=policy_scope,state='verified_free',verified_at=900,expires_at=1100,verification_method='synthetic-only')},
        authorization=dict(project='synthetic-policy',consent_id='vector-consent',cost_id='vector-cost',billing_id='vector-billing',estimated_units=0,currency='USD'))
    install=[{'op':'install','record':name} for name in ('consent','cost','billing')]
    reserve={'op':'reserve','permit':'p','request_id':'r'};begin={'op':'begin','permit':'p'};finish={'op':'finish','permit':'p'}
    def policy(name,steps,changes=None):
        data=json.loads(wire(policy_base));data['steps']=steps
        for path,value in (changes or {}).items():
            keys=path.split('.');target=data
            for key in keys[:-1]:target=target[key]
            target[keys[-1]]=value
        add('policy',name,data)
    policy('free_usd_success',install+[reserve,begin,finish,finish])
    for missing in ('consent','cost','billing'):
        policy('missing_'+missing,[step for step in install if step['record']!=missing]+[reserve])
    policy('unknown_billing',install+[reserve],{'records.billing.state':'unknown'})
    policy('paid_billing_denied',install+[reserve],{'records.billing.state':'verified_paid'})
    policy('groq_paid_mode_denied',install+[reserve],{'records.cost.mode':'paid','records.cost.limit_units':10,'records.billing.state':'verified_paid','authorization.estimated_units':1})
    policy('free_nonzero_estimate',install+[reserve],{'authorization.estimated_units':1})
    policy('invalid_free_limit',install+[reserve],{'records.cost.limit_units':1})
    policy('currency_mismatch',install+[reserve],{'authorization.currency':'EUR'})
    for alias in ('consent','cost'):
        policy('unconfirmed_'+alias,install+[reserve],{'records.'+alias+'.user_confirmed':False})
    policy('consent_data_scope_denied',install+[reserve],{'records.consent.data_kinds':['text']})
    policy('revision_mismatch',install+[dict(reserve,scope={'config_revision':2})])
    policy('identity_revision_mismatch',install+[dict(reserve,identity={'config_revision':2})])
    policy('not_yet_active',install+[reserve],{'records.consent.starts_at':1001})
    policy('expires_at_is_exclusive',install+[reserve,{'op':'clock','value':1100},begin,finish])
    policy('expired_before_reserve',install+[{'op':'clock','value':1100},reserve])
    policy('expires_after_begin',install+[reserve,begin,{'op':'clock','value':1100},finish])
    for alias in ('consent','cost','billing'):
        policy('revoke_before_reserve_'+alias,install+[{'op':'revoke','record':alias},reserve])
        policy('revoke_reserved_'+alias,install+[reserve,{'op':'revoke','record':alias},begin,finish])
        policy('revoke_started_'+alias,install+[reserve,begin,{'op':'revoke','record':alias},finish])
    policy('abort_reserved',install+[reserve,{'op':'abort','permit':'p'},begin,finish])
    policy('abort_started_no_refund',install+[reserve,begin,{'op':'abort','permit':'p'},finish])
    policy('finish_before_begin',install+[reserve,finish,begin,finish])
    policy('begin_replay',install+[reserve,begin,begin,finish])
    policy('request_replay',install+[reserve,begin,finish,dict(reserve,permit='p2')])
    policy('call_limit_includes_reserved',install+[reserve,dict(reserve,permit='q',request_id='q')],{'records.cost.max_calls':1})
    policy('close_cancels_pending',install+[reserve,{'op':'close'},begin])
    policy('cancelled_before_begin',install+[reserve,{'op':'cancel','permit':'p'},begin])
    policy('token_deadline',install+[dict(reserve,deadline=1001),{'op':'clock','value':1001},begin])
    policy('starter_failure_commits',install+[reserve,dict(begin,fail=True),finish])
    policy('rollback_clock',install+[{'op':'clock','value':999},reserve])
    policy('reused_record_id',install+[install[0],reserve])
    policy('reinstall_revoked_record',install+[{'op':'revoke','record':'consent'},install[0],reserve])
    stt_changes={'scope.purpose':'stt','scope.model':'whisper-large-v3','records.consent.data_kinds':['audio']}
    for alias in ('consent','cost','billing'):
        stt_changes['records.'+alias+'.scope.purpose']='stt';stt_changes['records.'+alias+'.scope.model']='whisper-large-v3'
    policy('stt_audio_success',install+[reserve,begin,finish],stt_changes)
    policy('llm_partial_data_kinds_invalid',install+[dict(reserve,data_kinds=['text'])])
    # Exercise actual reclamation through a bounded install, rather than just
    # checking that a revoked authority remains denied.
    fresh={}
    for alias,record in policy_base['records'].items():
        raw=json.loads(wire(record));raw['record_id']='fresh-'+alias;fresh['fresh_'+alias]=raw
    policy('reclaim_revoked_before_capacity_check',install+
        [{'op':'revoke','record':alias} for alias in ('consent','cost','billing')]+
        [{'op':'install','record':'fresh_'+alias} for alias in ('consent','cost','billing')])
    out['policy'][-1][1].update(max_records=3)
    out['policy'][-1][1]['records'].update(fresh)
    return out

def write_vectors(commit,*,areas=None):
    if areas is not None and (not areas or any(area not in SOURCES for area in areas)):raise ValueError('unknown_vector_area')
    target=ROOT/'tests'/'vectors';target.mkdir(exist_ok=True)
    prepared=[]
    for area,rows in seeds().items():
        if areas is not None and area not in areas:continue
        source=ROOT.joinpath(*SOURCES[area].split('.')[:4]).with_suffix('.py')
        cases=[]
        for name,data in rows:
            source_function=SOURCES[area]
            if area=='usage':source_function+=('.reserve_tokens' if data['kind']=='tokens' else '._admit')
            cases.append(dict(name=name,source_function=source_function,generation_commit=commit,input=data,expected=evaluate(area,data)))
        raw=json.dumps(dict(version=1,area=area,source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                            generator_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),cases=cases),ensure_ascii=False,allow_nan=False,indent=2)+'\n'
        if len(raw.encode())>300000:raise ValueError('vector_area_too_large')
        prepared.append((area,raw,len(cases)))
    for area,raw,count in prepared:
        (target/(area+'.json')).write_text(raw,encoding='utf-8',newline='\n')
        print(area+': '+str(count)+' cases, '+str(len(raw.encode()))+' bytes')

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--write',action='store_true');parser.add_argument('--commit',required=True)
    parser.add_argument('--area',nargs='+',choices=tuple(SOURCES));args=parser.parse_args()
    if not args.write:parser.error('explicit --write required')
    if len(args.commit)!=40 or any(c not in '0123456789abcdef' for c in args.commit):parser.error('full lowercase commit required')
    write_vectors(args.commit,areas=args.area)
