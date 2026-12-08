"""Separately confirmed stage-4 runner. Importing this module performs no IO.

Only Claude executes the real CLI after review. Tests inject transport, store,
synthesizer and corpus loader. No CLI key, model, endpoint or corpus overrides.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from statistics import median
from threading import Event
import argparse,base64,io,json,math,re,subprocess,sys,time,wave

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from scripts import groq_stage4_eval as scoring
from backend.livecue.application.groq_session import GroqSession,_Pending
from backend.livecue.application.groq_audio import GroqAudioBatch
from backend.livecue.application.groq_usage import UsageLimitReached,duration
from backend.livecue.providers.contracts import AudioSegment,Cancellation,Identity,STTNoSpeech
from backend.livecue.providers.groq_http import GroqHTTP,GroqError,HTTPReply
from backend.livecue.providers.groq_stt import GroqSTTProvider,GROQ_STT
from backend.livecue.providers.groq_llm import GroqLLMProvider,GROQ_LLM,load_json,usage_total
from backend.livecue.providers import interview_prompt
from backend.livecue.domain.number_guard import bounded_quote
from backend.livecue.domain.generation_contract import TAG
from backend.livecue.security.policy import CallIntent,Scope,Purpose,DataKind,ALL_TEXT,PolicyDenied
from backend.livecue.security.credentials import CredentialError

STT_MODELS=('whisper-large-v3','whisper-large-v3-turbo')
LLM_MODELS=('openai/gpt-oss-120b','qwen/qwen3.8-27b')
REQUEST_CAP={'A':10,'B':78,'C':48,'D':48,'DR':14}
# C and D run the same LLM comparison; D uses the unseen holdout set 2.
# DR sends only the scenes D never sent (P2-P8); the stopped P1 is not retried.
COMPARE_SETS={'C':'prototype/LLM_COMPARE_SET.md','D':'prototype/LLM_COMPARE_SET2.md','DR':'prototype/LLM_COMPARE_SET2.md'}
TOKEN_CAP=120000
ERROR_BODY_LIMIT=64*1024
ERROR_CODE_NAMES=frozenset(('json_validate_failed rate_limit_exceeded model_decommissioned model_not_found '
                          'context_length_exceeded invalid_request_error other').split())
SCHEMA_FAILED=object()
MAX_SYNTH_SECONDS=60
MAX_SYNTH_BYTES=MAX_SYNTH_SECONDS*32000
TAG_TRANSLATIONS={'갈등':'conflict','개선':'improvement','고객':'customer','리더십':'leadership',
                  '실패':'failure','일정':'schedule','협업':'collaboration'}
ERRORS=frozenset('http_429 http_rejected transport_timeout transport_failed http_redirect_rejected invalid_response request_cap token_cap consent_required key_required synthesis_failed input_invalid policy_denied usage_limit interrupted internal_error tpm token_limit_hold request_too_large'.split())


class StageStop(GroqError):
    def __init__(self,code):super().__init__(code if code in ERRORS else 'internal_error')


# Text enters stdin as base64, never a process argument or script/log file.
# Stdout contains only the bounded memory WAV; diagnostics stay generic.
SPEECH_SCRIPT=r'''
$ErrorActionPreference='Stop'
try {
  Add-Type -AssemblyName System.Speech
  $s=New-Object System.Speech.Synthesis.SpeechSynthesizer
  $voice=@($s.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Name -in @('Microsoft Heami','Microsoft Heami Desktop') -and $_.VoiceInfo.Culture.Name -eq 'ko-KR' })
  if ($voice.Count -ne 1) { throw 'voice_unavailable' }
  $s.SelectVoice($voice[0].VoiceInfo.Name)
  $m=New-Object System.IO.MemoryStream
  $f=New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo -ArgumentList 16000,([System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen),([System.Speech.AudioFormat.AudioChannel]::Mono)
  $s.SetOutputToAudioStream($m,$f)
  $t=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadToEnd()))
  $s.Speak($t)
  $s.SetOutputToNull()
  $b=$m.ToArray()
  if ($b.Length -gt 1920000) { throw 'audio_too_large' }
  $o=New-Object System.IO.MemoryStream
  $w=New-Object System.IO.BinaryWriter -ArgumentList $o
  $w.Write([Text.Encoding]::ASCII.GetBytes('RIFF')); $w.Write([uint32]($b.Length+36))
  $w.Write([Text.Encoding]::ASCII.GetBytes('WAVEfmt ')); $w.Write([uint32]16)
  $w.Write([uint16]1); $w.Write([uint16]1); $w.Write([uint32]16000); $w.Write([uint32]32000)
  $w.Write([uint16]2); $w.Write([uint16]16)
  $w.Write([Text.Encoding]::ASCII.GetBytes('data')); $w.Write([uint32]$b.Length); $w.Write($b)
  $w.Flush(); $wav=$o.ToArray()
  [Console]::OpenStandardOutput().Write($wav,0,$wav.Length)
} catch { [Console]::Error.Write('synthesis_failed'); exit 2 }
finally { if ($s) { $s.Dispose() }; if ($w) { $w.Dispose() }; if ($o) { $o.Dispose() }; if ($m) { $m.Dispose() } }
'''


def synthesize(text,*,run=None):
    scoring._text(text)
    try:
        result=(run or subprocess.run)(['powershell.exe','-NoProfile','-NonInteractive','-Command',SPEECH_SCRIPT],
            input=base64.b64encode(text.encode('utf-8')),stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            timeout=60,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode or len(result.stdout)>MAX_SYNTH_BYTES+10000:raise ValueError()
        return pcm_from_wav(result.stdout)
    except Exception:raise StageStop('synthesis_failed') from None


def pcm_from_wav(raw):
    try:
        if type(raw) is not bytes or len(raw)>MAX_SYNTH_BYTES+10000:raise ValueError()
        with wave.open(io.BytesIO(raw),'rb') as wav:
            if (wav.getframerate(),wav.getnchannels(),wav.getsampwidth(),wav.getcomptype())!=(16000,1,2,'NONE'):raise ValueError()
            count=wav.getnframes()
            if not 0<count<=MAX_SYNTH_SECONDS*16000:raise ValueError()
            pcm=wav.readframes(count)
            if len(pcm)!=count*2:raise ValueError()
        return pcm
    except Exception:raise StageStop('synthesis_failed') from None


def audio_batch(case_id,pcm,*,start_sample=0):
    if type(pcm) is not bytes or not pcm or len(pcm)%2 or len(pcm)>960000:raise StageStop('synthesis_failed')
    pieces=tuple(AudioSegment(case_id+'-'+str(i),start_sample+start//2,pcm[start:start+384000])
                 for i,start in enumerate(range(0,len(pcm),384000)))
    return GroqAudioBatch(pieces)


def audio_batches(case_id,pcm):
    if type(pcm) is not bytes or not pcm or len(pcm)%2 or len(pcm)>MAX_SYNTH_BYTES:raise StageStop('synthesis_failed')
    return tuple(audio_batch(case_id+'-b'+str(i),pcm[start:start+960000],start_sample=start//2)
                 for i,start in enumerate(range(0,len(pcm),960000)))


def parse_comparison(text):
    """Format only; expected/gold fields never enter provider inputs."""
    interviews=tuple(replace(c,tags=_tags(','.join(c.tags))) for c in scoring.parse_interview(text))
    presentations=scoring.parse_presentation(text)
    sources={};contexts={};current=None
    sections={'상황':'situation','과제':'task','행동':'action','결과':'result',
              'situation':'situation','task':'task','action':'action','result':'result',
              'S':'situation','T':'task','A':'action','R':'result'}
    for line in scoring._lines(text):
        if line.startswith('- E') and '|' in line:
            parts=[s.strip() for s in line[2:].split('|',3)]
            if len(parts)!=4 or not re.fullmatch(r'E\d{1,2}-\d{1,2}',parts[0]) or parts[1] not in sections:raise StageStop('input_invalid')
            fact_id,section,tags,sentence=parts;key=fact_id.split('-')[0]
            facts=sources.setdefault(key,[])
            if any(f['fact_id']==fact_id for f in facts):raise StageStop('input_invalid')
            facts.append(dict(fact_id=fact_id,section=sections[section],tags=list(_tags(tags)),text=scoring._text(sentence,400)))
        match=re.fullmatch(r'###\s+(P\d{1,3})\s*',line)
        if match:current=match[1];contexts[current]=([],[])
        elif current:
            match=re.fullmatch(r'(발언 T|자료 S)(\d+):\s*(.+)',line)
            if match:
                rows=contexts[current][0 if match[1]=='발언 T' else 1]
                if int(match[2])!=len(rows)+1:raise StageStop('input_invalid')
                rows.append(scoring._text(match[3],2000))
            elif line.startswith(('발언 T','자료 S')):raise StageStop('input_invalid')
    if (not 1<=len(sources)<=6 or any(key not in ('E1','E2','E3','E4','E5','E6') for key in sources)
            or any(not 1<=len(facts)<=16 for facts in sources.values())):raise StageStop('input_invalid')
    for case in presentations:
        speech,refs=contexts.get(case.case_id,([],[]))
        if not 1<=len(speech)<=3 or len(refs)>4:raise StageStop('input_invalid')
    return interviews,presentations,sources,contexts


def _tags(text):
    tags=tuple(TAG_TRANSLATIONS.get(t,t) for t in re.split(r'[,\s]+',text) if t and t!='-')
    if len(tags)>8 or any(not TAG.fullmatch(t) for t in tags):raise StageStop('input_invalid')
    return tags


def route_interviews(cases,sources):
    """Model evaluation with oracle experience selection, app-selected facts.

    Only questions requiring more than the app's four experiences are skipped.
    Ungrounded hold cases cycle through one experience at a time.
    """
    if not 1<=len(sources)<=6 or any(key not in ('E1','E2','E3','E4','E5','E6') for key in sources):raise StageStop('input_invalid')
    keys=tuple(key for key in ('E1','E2','E3','E4','E5','E6') if key in sources)
    known={f['fact_id']:key for key,facts in sources.items() for f in facts}
    routes={};hold_index=0
    for case in cases:
        if any(f not in known for f in case.gold):raise StageStop('input_invalid')
        experiences={known[f] for f in case.gold}
        if not experiences:
            key=keys[hold_index%len(keys)]
            routes[case.case_id]={key:sources[key]};hold_index+=1
        else:
            routes[case.case_id]={key:sources[key] for key in keys if key in experiences} if len(experiences)<=4 else None
    return routes


def llm_payload(identity,case,sources,context=None):
    data=dict(contract_version=2,request_id=identity.request_id,session_id=identity.session_id,
        config_revision=identity.config_revision,context_revision=identity.context_revision,
        instruction='합성 발표의 근거를 확인해 주세요',mode='presentation',difficulty='medium',
        selected_experience_ids=[],required_tags=[],sources=[])
    if type(case) is scoring.InterviewCase:
        data.update(mode='interview',difficulty='none',instruction=case.question,
                    selected_experience_ids=list(sources),required_tags=list(_tags(','.join(case.tags))))
        data['sources']=[dict(source_id=key,revision=1,kind='experience',locator='synthetic:'+key,
                             facts=[fact|{'tags':list(_tags(','.join(fact.get('tags',()))))} for fact in facts])
                         for key,facts in sources.items()]
        rows=interview_prompt.catalog(data)  # Exactly the app's bounded fact selection.
        if not 1<=len(rows)<=12:raise StageStop('input_invalid')
    else:
        rows=()
        speech,refs=context
        for kind,values in (('transcript',speech),('reference',refs)):
            data['sources'].extend(dict(source_id=kind+str(i),revision=1,kind=kind,locator='synthetic:'+kind+str(i),text=value,
                **({'final':True} if kind=='transcript' else {})) for i,value in enumerate(values,1))
    return json.dumps(data,ensure_ascii=False),rows


def load_phase(phase):
    if phase=='A':
        stt=tuple(scoring.STTCase('R0'+str(i),'general','synthetic',text) for i,text in enumerate((
            '아침에 도서관 창문을 열었습니다','점심에는 따뜻한 차를 마십니다','저녁에 공원 산책을 마쳤습니다'),1))
        interview=scoring.InterviewCase('Q01','answer',('E1-1',),'점검에서 맡은 행동은 무엇인가요?')
        presentation=scoring.PresentationCase('P1','question')
        return stt,(),(interview,),(presentation,),{'E1':[dict(fact_id='E1-1',section='action',tags=[],text='합성 표의 누락을 점검했습니다')]},{'P1':(['합성 절차의 확인 순서를 검증했습니다'],[])}
    if phase=='B':
        a,terms=scoring.parse_stt((ROOT/'prototype/STT_READ_SCRIPT.md').read_text(encoding='utf-8'))
        b,_=scoring.parse_stt((ROOT/'prototype/STT_READ_SCRIPT2.md').read_text(encoding='utf-8'))
        if tuple(c.case_id for c in a)!=tuple('R'+str(i).zfill(2) for i in range(1,31)) or tuple(c.case_id for c in b)!=tuple('L'+str(i) for i in range(1,9)):raise StageStop('input_invalid')
        return a+b,terms,(),(),{},{}
    interviews,presentations,sources,contexts=parse_comparison((ROOT/COMPARE_SETS[phase]).read_text(encoding='utf-8'))
    if len(interviews)!=16 or len(presentations)!=8:raise StageStop('input_invalid')
    if phase=='DR':
        if presentations[0].case_id!='P1':raise StageStop('input_invalid')
        return (),(),(),presentations[1:],sources,contexts
    return (),(),interviews,presentations,sources,contexts


def model_stats():
    return dict(requests=0,audio_seconds=0.,charged_audio_seconds=0.,input_tokens=0,output_tokens=0,reasoning_tokens=0,tokens=0,
                failed_tokens_estimate=0,latency_ms=dict(median=0.,maximum=0.),remote={},http_status={},strict_accepted=0,error_code_counts={})


def error_code(body):
    """Discard untrusted error text; retain only one closed numeric-report key."""
    if type(body) is not bytes or len(body)>ERROR_BODY_LIMIT:return 'other'
    try:
        row=load_json(body.decode('utf-8'))['error']
        if type(row) is not dict:return 'other'
        code=row.get('code')
        if type(code) is str and code in ERROR_CODE_NAMES:return code
        if code is None and row.get('type')=='invalid_request_error':return 'invalid_request_error'
    except Exception:pass
    return 'other'


def _scores(rows,kind):
    result=scoring._sum_scores(rows,kind)
    if kind!='stt':result['schema_failed']=sum(row['schema_failed'] for row in rows)
    return result


class MeteredTransport:
    def __init__(self,runner,model,transport):self.runner=runner;self.model=model;self.transport=transport;self.content=None;self.error=None;self.schema_failed=False;self.audio_seconds=0.
    def close(self):self.transport.close()
    def post(self,path,body,content_type,cancellation):
        self.content=None;self.error=None;self.schema_failed=False;runner=self.runner;stats=runner.report['models'][self.model]
        if runner.sent>=REQUEST_CAP[runner.phase]:
            self.error='request_cap';raise StageStop(self.error)
        if runner.phase in COMPARE_SETS and stats['tokens']+stats['failed_tokens_estimate']+len(body)+256>TOKEN_CAP:
            self.error='token_cap';raise StageStop(self.error)
        runner.sent+=1;stats['requests']+=1;stats['audio_seconds']+=self.audio_seconds
        if self.model in STT_MODELS:stats['charged_audio_seconds']+=max(10.,self.audio_seconds)
        started=runner.monotonic()
        try:
            try:reply=self.transport.post(path,body,content_type,cancellation)
            except Exception as error:
                code='transport_timeout' if str(error)=='timeout' else 'http_redirect_rejected' if str(error)=='http_redirect_rejected' else 'transport_failed'
                raise StageStop(code) from None
            status=reply.status
            stats['http_status'][str(status)]=stats['http_status'].get(str(status),0)+1
            for header,key in (('x-ratelimit-remaining-requests','remaining_requests'),('x-ratelimit-remaining-tokens','remaining_tokens'),
                               ('x-ratelimit-reset-requests','reset_requests_seconds'),('x-ratelimit-reset-tokens','reset_tokens_seconds')):
                value={k.lower():v for k,v in reply.headers.items()}.get(header)
                parsed=duration(value) if key.startswith('reset_') else _header_number(value)
                if parsed is not None:stats['remote'][key]=parsed
            if status!=200:
                if self.model in LLM_MODELS:
                    code=error_code(reply.body);counts=stats['error_code_counts'];counts[code]=counts.get(code,0)+1
                    if status==400 and code=='json_validate_failed':
                        # No usage receipt: retain the conservative reservation in the C cap.
                        stats['failed_tokens_estimate']+=len(body)+256
                        self.schema_failed=True
                        # Let the existing provider observe quota headers and reject
                        # HTTP 400 without retrying; never pass it the error text.
                        return HTTPReply(status,reply.headers,b'')
                raise StageStop('http_429' if status==429 else 'http_rejected')
            if self.model in LLM_MODELS:
                try:
                    obj=load_json(reply.body.decode('utf-8'));usage=obj['usage'];total=usage_total(usage)
                    stats['input_tokens']+=usage['prompt_tokens'];stats['output_tokens']+=usage['completion_tokens']
                    stats['reasoning_tokens']+=usage.get('completion_tokens_details',{}).get('reasoning_tokens',0)
                    stats['tokens']+=total
                    self.content=load_json(obj['choices'][0]['message']['content'])
                except Exception:raise StageStop('invalid_response') from None
            return reply
        except StageStop as error:
            self.error=str(error);raise
        finally:
            runner.latencies[self.model].append(max(0.,(runner.monotonic()-started)*1000))


def _header_number(value):
    try:
        result=float(value)
        return result if math.isfinite(result) and 0<=result<=10**12 else None
    except (TypeError,ValueError):return None


class Runner:
    def __init__(self,phase,*,confirmed=False,store=None,transport_factory=None,synth=synthesize,loader=load_phase,clock=time.time,
                 monotonic=time.monotonic,wait=None):
        if phase not in REQUEST_CAP:raise StageStop('input_invalid')
        self.phase=phase;self.confirmed=confirmed;self.store=store;self.factory=transport_factory;self.synth=synth;self.loader=loader
        self.clock=clock;self.monotonic=monotonic;self.cancelled=Event();self.wait=wait or self.cancelled.wait
        self.sent=0;self.accesses=[];self.last_sent={};self.latencies={};self._closed=False
        self.report=dict(schema_version=1,phase={phase:1},models={},error_codes={})
    def _access(self,index):
        if self.confirmed is not True:raise StageStop('consent_required')
        stt=GroqSTTProvider(settings=replace(GROQ_STT,model=STT_MODELS[index]))
        llm=GroqLLMProvider(settings=replace(GROQ_LLM,model=LLM_MODELS[index]),evaluate_trivial=True)
        access=GroqSession(store=self.store,stt=stt,llm=llm,clock=self.clock);self.accesses.append(access)
        access.load_key()
        if access._secret is None:raise StageStop('key_required')
        access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);access.session.resume()
        for provider in (stt,llm):
            model=provider.settings.model
            if (self.phase=='B' and model in LLM_MODELS) or (self.phase in COMPARE_SETS and model in STT_MODELS):continue
            self.report['models'][model]=model_stats();self.latencies[model]=[]
            def credential(access=access):
                access.require_ready()
                return access._secret
            transport=(self.factory or GroqHTTP)(external=True,credential=credential,timeout=5.)
            provider.transport=MeteredTransport(self,model,transport)
        return access
    def _call(self,access,kind,argument,case_id):
        provider=getattr(access,kind);model=provider.settings.model
        earliest=self.last_sent.get(model,-10**9)+(61. if kind=='llm' else 3.1)
        while self.monotonic()<earliest:
            if self.cancelled.is_set():raise StageStop('interrupted')
            access.authorization(kind)
            self.wait(min(.1,earliest-self.monotonic()))
        if self.cancelled.is_set():raise StageStop('interrupted')
        state=access.session.snapshot();settings=provider.settings
        identity=Identity(state.session_id,state.config_revision,state.context_revision,state.epoch,case_id)
        auth=access.authorization(kind)
        scope=Scope(Purpose(kind),'groq','livecue',settings.model,settings.revision,state.session_id,state.config_revision)
        intent=CallIntent(scope,identity,frozenset({DataKind.AUDIO}) if kind=='stt' else ALL_TEXT,auth)
        token=Cancellation(time.monotonic()+5,time.monotonic);permit=access.policy.reserve(intent,token)
        self.last_sent[model]=self.monotonic()
        try:
            provider.transport.schema_failed=False;provider.transport.error=None
            if kind=='llm':argument,rows=llm_payload(identity,*argument)
            else:rows=()
            pending=access.policy.begin(permit,lambda:_Pending(access,provider,'generate' if kind=='llm' else 'transcribe',(settings,identity,argument,token)))
            result=pending.finish()
            if provider.transport.error:raise StageStop(provider.transport.error)
            if not access.policy.finish(permit):raise StageStop('consent_required')
            if kind=='llm':
                if provider.transport.schema_failed:return SCHEMA_FAILED
                if provider.last_code not in (None,'model_hold','number_guard_hold'):
                    raise StageStop(provider.last_code if provider.last_code in ('tpm','token_limit_hold','request_too_large') else 'invalid_response')
                self.report['models'][model]['strict_accepted']+=1
                content=provider.transport.content;provider.transport.content=None
                if type(argument) is str and json.loads(argument)['mode']=='interview':
                    mapping={'F'+str(i):f['fact_id'] for i,(s,f) in enumerate(rows,1)}
                    return {'fact_ids':[mapping[k] for k in content['fact_ids']]}
                return content
            return '' if type(result) is STTNoSpeech else result.events[0].text
        finally:
            access.policy.abort(permit)
            access.policy.finish(permit)
            provider.transport.content=None
    def run(self):
        try:
            if self.confirmed is not True:raise StageStop('consent_required')
            stt,terms,interviews,presentations,sources,contexts=self.loader(self.phase)
            routes=route_interviews(interviews,sources) if self.phase in COMPARE_SETS and interviews else {c.case_id:sources for c in interviews}
            if self.phase in COMPARE_SETS:
                coverage=dict(matches=0,count=len(interviews),gold_questions=sum(bool(c.gold) for c in interviews),cases={})
                self.report['catalog_coverage']=coverage;self.report['skipped_questions']={}
                for case in interviews:
                    selected=routes[case.case_id]
                    if selected is None:
                        self.report['skipped_questions'][case.case_id]={'experience_limit':1};available=set()
                    else:
                        _,rows=llm_payload(Identity('coverage',1,1,1,case.case_id),case,selected)
                        available={f['fact_id'] for s,f in rows}
                    covered=int(bool(case.gold) and set(case.gold)<=available)
                    coverage['matches']+=covered
                    coverage['cases'][case.case_id]=dict(matches=covered,fact_ids={fact_id:int(fact_id in available) for fact_id in case.gold})
            accesses=[self._access(i) for i in range(2)]
            for case in stt:
                pcm=self.synth(case.text);batches=audio_batches(case.case_id,pcm)
                for access in accesses:
                    model=access.stt.settings.model;parts=[]
                    for i,batch in enumerate(batches):
                        access.stt.transport.audio_seconds=len(batch.pcm16)/32000
                        parts.append(self._call(access,'stt',batch,case.case_id+'-b'+str(i)))
                    hypothesis=' '.join(parts);parts.clear()
                    row=scoring.cer(case.text,hypothesis)
                    stats=self.report['models'][model]
                    stats.setdefault('stt',dict(cases={},by_type={},by_situation={},terms=dict(matches=0,count=0,accuracy=0)))['cases'][case.case_id]=row
                    group=stats['stt']['by_type'].setdefault(case.kind,[]);group.append(row)
                    situation='S'+str(tuple(dict.fromkeys(c.situation for c in stt)).index(case.situation)+1)
                    stats['stt']['by_situation'].setdefault(situation,[]).append(row)
                    for term,cid in terms:
                        if cid==case.case_id:
                            stats['stt']['terms']['count']+=1
                            stats['stt']['terms']['matches']+=int(scoring.normalize_stt(term) in scoring.normalize_stt(hypothesis))
                    del hypothesis
                del pcm,batch,batches
            for name,cases in (('interview',interviews),('presentation',presentations)):
                for case in cases:
                    selected=routes[case.case_id] if name=='interview' else sources
                    if selected is None:continue
                    for access in accesses:
                        output=self._call(access,'llm',(case,selected,contexts.get(case.case_id)),case.case_id)
                        failed=output is SCHEMA_FAILED
                        if name=='interview':row=scoring.score_interview(case.expected,case.gold,'{' if failed else output)
                        else:
                            speech,refs=contexts[case.case_id]
                            row=scoring.score_presentation(case,'{' if failed else output,transcripts=tuple(bounded_quote(t,300) for t in speech),
                                references=tuple(bounded_quote(t,400) for t in refs))
                        row['schema_failed']=int(failed)
                        stats=self.report['models'][access.llm.settings.model].setdefault(name,dict(cases={},by_expected={}))
                        stats['cases'][case.case_id]=row;stats['by_expected'].setdefault(case.expected,[]).append(row)
                        del output
        except StageStop as error:self.report['error_codes'][str(error)]=1
        except CredentialError:self.report['error_codes']['key_required']=1
        except PolicyDenied as error:self.report['error_codes']['consent_required' if error.code=='consent_required' else 'policy_denied']=1
        except UsageLimitReached:self.report['error_codes']['usage_limit']=1
        except GroqError:self.report['error_codes']['invalid_response']=1
        except Exception:self.report['error_codes']['input_invalid']=1
        finally:
            self.close()
            for model,stats in self.report['models'].items():
                values=self.latencies[model]
                if values:stats['latency_ms']=dict(median=median(values),maximum=max(values))
                for name in ('stt','interview','presentation'):
                    if name not in stats:continue
                    group=stats[name];group['total']=_scores(list(group['cases'].values()),name)
                    for key in ('by_type','by_situation','by_expected'):
                        if key in group:group[key]={k:_scores(v,name) for k,v in group[key].items()}
                    if name=='stt':group['terms']['accuracy']=group['terms']['matches']/max(1,group['terms']['count'])
        return self.report
    def close(self):
        self.cancelled.set()
        if not self._closed:
            self._closed=True
            for access in self.accesses:access.close()


class Parser(argparse.ArgumentParser):
    def error(self,message):raise StageStop('input_invalid')


def main(argv=None,*,runner_factory=Runner,writer=scoring.write_report):
    runner=pool=None
    try:
        parser=Parser(description='Claude 검증 후 실행하는 무료·ZDR 합성 평가',allow_abbrev=False)
        parser.add_argument('--phase',choices=tuple(REQUEST_CAP),required=True)
        parser.add_argument('--confirm-free-zdr',action='store_true')
        options=parser.parse_args(argv)
        if not options.confirm_free_zdr:raise StageStop('consent_required')
        runner=runner_factory(options.phase,confirmed=True)
        pool=ThreadPoolExecutor(1);report=pool.submit(runner.run).result()
        print('REPORT_PATH='+str(writer(report)))
        return 2 if report['error_codes'] else 0
    except KeyboardInterrupt:
        if runner is not None:runner.close()
        print('interrupted',file=sys.stderr);return 2
    except Exception:
        print('stage4_failed',file=sys.stderr);return 2
    finally:
        if runner is not None:runner.close()
        if pool is not None:pool.shutdown(wait=True,cancel_futures=True)


if __name__=='__main__':raise SystemExit(main())
