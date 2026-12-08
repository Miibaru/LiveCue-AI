"""PC-only preparation/audio worker. UI reads snapshots and sends metadata only."""
from dataclasses import dataclass,field,replace
from collections import deque
import threading,time,uuid
from .local_stt_workflow import LocalSTTWorkflow
from .live_question_candidates import LiveQuestionCandidates
from .term_hint import merge_hints,parse_manual_terms
from .material_hint_worker import MaterialHintWorker
from ..providers.contracts import Cancellation
from .local_readiness import LocalPreparation,MicrophoneCheck
from ..workers.local_engine_wire import LocalEngineError
@dataclass(frozen=True)
class LocalSpeechView:
    segment_id:str
    revision:int
    text:str=field(repr=False)
    origin:str='local_stt'
    seconds:float=0.0
@dataclass(frozen=True)
class LocalRuntimeView:
    phase:str
    ready:bool
    mic:object
    stt_busy:bool
    speech:tuple=field(repr=False)
    speech_version:int=0
    error:str|None=None
    cleanup_confirmed:bool=False
    stt_ms:float|None=None
    llm_ms:float|None=None
    expected:object=field(default=None,repr=False)
    preparation:LocalPreparation=field(default_factory=LocalPreparation)
    error_stage:str|None=None
    retry_pending:bool=False
    medium_available:bool|None=None
    medium_reason:str='medium 파일을 확인하고 있어요'
    question_candidate:object=field(default=None,repr=False)
class LocalSessionRuntime:
    def __init__(self,session,workflow,stt,llm,source,*,model_check=None):
        self.session=session;self.flow=workflow;self.stt=stt;self.llm=llm;self.source=source
        workflow.MAX_TRANSCRIPTS=3;workflow.local_context=True
        self.bridge=LocalSTTWorkflow(workflow,stt,local_confirmed=True)
        self.question_candidates=LiveQuestionCandidates(session)
        self._lock=threading.Lock();self._wake=threading.Event();self._stop=threading.Event();self._retry=threading.Event();self._thread=None
        self._phase='new';self._ready=False;self._capture=False;self._busy=False;self._speech=();self._speech_version=0;self._error=None;self._cleanup=False;self._snapshot=session.snapshot()
        self._started_at=None;self._times={};self._last_end=None;self._cleanup_ok=True;self._card_metrics=deque(maxlen=8);self._stats=dict(confirmed=0,no_speech=0,discarded=0,mic_starts=0,cards=0,last_card_latency_ms=None)
        self._preparation=LocalPreparation();self._error_stage=None
        self._model_check=model_check;self._medium_available=None;self._medium_reason='medium 파일을 확인하고 있어요'
        self._mobile_source=None;self._reload=threading.Event()
        self._generation_options=('presentation','easy',True)
        self._hint_lock=threading.Lock();self._manual_terms=[]
        self._hint_cache=MaterialHintWorker(lambda selection:[m.text for m in self.flow._library.select(selection)],
                                           lambda:getattr(self.flow,'_selection',()))
        if getattr(llm,'server',None) is not None:llm.server.external_stop=self._stop
        stt.external_stop=self._stop
    def _term_hint(self):
        """Terms from the selected materials, recomputed only when the selection changes."""
        selection=getattr(self.flow,'_selection',())
        hint=self._hint_cache.get(selection)
        with self._hint_lock:return merge_hints(self._manual_terms,hint)
    def set_manual_terms(self,text):
        """User-typed domain terms for this session only: memory, never logged or stored."""
        with self._hint_lock:
            self._manual_terms=parse_manual_terms(text)
            return len(self._manual_terms)
    def set_generation_options(self,mode,difficulty,enabled):
        if mode not in ('presentation','interview') or difficulty not in ('easy','medium','hard') or type(enabled) is not bool:
            raise ValueError('invalid_generation_options')
        with self._lock:
            changed=self._generation_options!=(mode,difficulty,enabled)
            self._generation_options=(mode,difficulty,enabled)
        if changed:
            self.session._cancel_completed_publications()
            with self.flow._lock:self.flow._completed_cards.clear()
    def generation_options(self):
        with self._lock:return self._generation_options
    def start(self):
        if self._thread is not None:raise ValueError('runtime_already_started')
        self._thread=threading.Thread(target=self._run,name='LiveCueLocalAudio',daemon=True);self._thread.start()
    def listen(self,*,user_started=False):
        if user_started is not True:raise ValueError('explicit_start_required')
        with self._lock:
            if not self._ready or self._stop.is_set() or self._mobile_source is not None:raise ValueError('engines_not_ready_or_mobile_input')
            self._reset_stt_context()
            self._capture=True
            if self._started_at is None:self._started_at=time.monotonic()
        self._wake.set()
    def pause(self):
        self._reset_stt_context()
        with self._lock:self._capture=False
        if self._mobile_source is not None:self._mobile_source.stop()
        self._wake.set()
    @property
    def mobile_input(self):return self._mobile_source is not None
    def acquire_mobile(self,source):
        with self._lock:
            if self._mobile_source is not None or not self._ready or self._busy or self._capture or self.source.status().state!='off':
                raise ValueError('pause_pc_input_first')
            self._mobile_source=source;self._capture=False
        self._reset_stt_context()
        self.session.pause();self._wake.set()
    def release_mobile(self,source):
        self._reset_stt_context()
        source.stop()
        with self._lock:
            if self._mobile_source is source:
                self._mobile_source=None;self._ready=False;self._capture=False;self._reload.set()
        self._wake.set()
    def mobile_busy(self,busy):
        with self._lock:self._busy=busy
    def mobile_receipt(self,receipt,segment,ended):
        if receipt.disposition!='confirmed':self._reset_stt_context()
        with self._lock:self._stats['no_speech' if receipt.disposition=='no_speech' else 'confirmed']+=1
        if receipt.disposition=='confirmed':
            self._last_end=ended or time.monotonic();self._times[segment.segment_id]=0
            self._speech_snapshot()
    def retry(self):
        with self._lock:
            if self._phase!='error' or not self._cleanup_ok or self._stop.is_set():return False
            self._retry.set();self._wake.set();return True
    def shutdown(self):
        self._reset_stt_context()
        self.question_candidates.clear()
        self._stop.set();self.session.stop()
        self._hint_cache.close()
        with self._lock:self._capture=False;self._phase='closing';self._speech=()
        self._wake.set()
    def read(self):
        with self._lock:
            mic=(self._mobile_source or self.source).status()
            phase='listening' if self._mobile_source is not None and mic.state=='on' else self._phase
            return LocalRuntimeView(phase,self._ready,mic,self._busy,self._speech,self._speech_version,
            self._error,self._cleanup,self.stt.last_ms,getattr(self.llm,'last_ms',None),self._snapshot,self._preparation,self._error_stage,self._retry.is_set(),self._medium_available,self._medium_reason,self.question_candidates.read())
    def metrics(self):
        with self._lock:return dict(self._stats,transcript_filter=dict(getattr(self.stt,'transcript_diagnostics',{})),cleanup_confirmed=self._cleanup,source_kind=self.source.source_kind,card_metrics=list(self._card_metrics),input_diagnostics=getattr(self.source,'diagnostics',lambda:{})(),llm_runtime=getattr(getattr(self.llm,'server',None),'runtime_evidence',{}),interview_llm=getattr(self.llm,'interview_diagnostics',lambda:{})(),presentation_llm=getattr(self.llm,'presentation_diagnostics',lambda:{})())
    def card_displayed(self,*,automatic=False):
        with self._lock:
            self._stats['cards']+=1
            if self._last_end is not None:self._stats['last_card_latency_ms']=round((time.monotonic()-self._last_end)*1000,2)
            self._card_metrics.append(dict(automatic=automatic,stt_ms=self.stt.last_ms,llm_ms=getattr(self.llm,'last_ms',None),end_to_card_ms=self._stats['last_card_latency_ms'],
                hint_retries=getattr(self.stt,'hint_retries',0)))
    def wait_closed(self,timeout=5):
        if self._thread is None:return False
        self._thread.join(timeout);return not self._thread.is_alive()
    def _speech_snapshot(self):
        with self.flow._lock:
            rows=tuple(LocalSpeechView(e.segment_id,e.revision,e.text,self.flow.transcript_origin(e),self._times.get(e.segment_id,0)) for e in self.flow._speech.values())
            events=tuple(e for e in self.flow._speech.values() if self.flow.transcript_origin(e) in ('local_stt','android_stt'))
            snapshot=self.session.snapshot()
        self.question_candidates.observe(events,snapshot)
        with self._lock:
            self._snapshot=snapshot
            if rows!=self._speech:self._speech=rows;self._speech_version+=1
        keys={r.segment_id for r in rows};self._times={k:v for k,v in self._times.items() if k in keys}
    def _reset_stt_context(self):
        reset=getattr(self.stt,'reset_context',None)
        if callable(reset):reset()
    def _source_stop(self):
        self._reset_stt_context()
        try:self.source.stop()
        except Exception:
            try:self._cleanup_ok&=self.stt.close().get('cleanup_verified') is True
            except Exception:self._cleanup_ok=False
    def _run(self):
        ok=True
        try:
            if self._model_check is not None:
                available,reason=self._model_check(stopping=self._stop.is_set)
                with self._lock:self._medium_available=available;self._medium_reason=reason
            while not self._stop.is_set():
                try:
                    self._retry.clear();stage='whisper'
                    with self._lock:
                        self._phase='preparing';self._ready=False;self._error=None;self._error_stage=None
                        self._preparation=LocalPreparation(whisper='preparing')
                    settings=self.session.snapshot().settings
                    self.stt.prepare(settings.stt)
                    if self._stop.is_set():break
                    stage='microphone'
                    with self._lock:self._preparation=replace(self._preparation,whisper='ready')
                    microphone=self.source.inspect_microphone()
                    with self._lock:self._preparation=replace(self._preparation,microphone=microphone)
                    if microphone.available is not True:raise LocalEngineError(microphone.code or 'microphone_unavailable')
                    stage='gemma'
                    with self._lock:self._preparation=replace(self._preparation,gemma='preparing',server='preparing')
                    self.llm.prepare(settings.llm)
                    if self._stop.is_set():break
                    with self._lock:
                        self._preparation=replace(self._preparation,gemma='ready',server='ready')
                        self._ready=True;self._phase='ready'
                    needs_stt=False
                    while not self._stop.is_set():
                        snap=self.session.snapshot()
                        if snap.closed:self._stop.set();break
                        if snap.settings!=settings or self._reload.is_set():
                            self._reload.clear()
                            with self._lock:self._capture=False
                            self._source_stop()
                            for provider in (self.stt,self.llm):
                                if provider.close().get('cleanup_verified') is not True:raise LocalEngineError('cleanup_unverified')
                            break
                        self._speech_snapshot()
                        with self._lock:capture=self._capture
                        if snap.paused or not capture:
                            if self._phase not in ('paused','ready'):self._reset_stt_context()
                            if self.source.status().state!='off':self._source_stop()
                            with self._lock:self._phase='paused' if self._started_at is not None else 'ready'
                            self._wake.wait(.05);self._wake.clear();continue
                        if needs_stt:
                            with self._lock:self._phase='preparing';self._ready=False
                            self.stt.prepare(settings.stt);needs_stt=False
                            with self._lock:self._ready=True
                        if self.source.status().state=='off':
                            stage='microphone'
                            self.source.start(user_started=True)
                            with self._lock:self._stats['mic_starts']+=1
                        if self.source.status().state=='error':raise LocalEngineError('microphone_failed')
                        with self._lock:self._phase='listening'
                        segment=self.source.read(.05)
                        if segment is None:continue
                        before=self.session.snapshot()
                        stage='whisper'
                        with self._lock:self._busy=True
                        try:
                            ended=getattr(self.source,'last_segment_ended_at',None) or time.monotonic()
                            self._hint=self.stt.term_hint=self._term_hint()
                            ticket=self.bridge.begin('mic-'+uuid.uuid4().hex,segment,before,user_confirmed=True)
                            receipt=self.bridge.consume(ticket,Cancellation(time.monotonic()+5,time.monotonic))
                            if receipt.disposition!='confirmed':self._reset_stt_context()
                            with self._lock:self._stats['no_speech' if receipt.disposition=='no_speech' else 'confirmed']+=1
                            if receipt.disposition=='confirmed':
                                self._last_end=ended;self._times[segment.segment_id]=max(0,ended-(self._started_at or ended))
                                self._speech_snapshot()
                        except Exception:
                            self._reset_stt_context()
                            current=self.session.snapshot()
                            if current!=before or current.paused or current.closed or self._stop.is_set():
                                with self._lock:self._stats['discarded']+=1
                                process=getattr(self.stt,'process',None)
                                if process is not None and getattr(process,'_closing',threading.Event()).is_set():
                                    self._source_stop();self.stt.close();needs_stt=True
                            else:raise
                        finally:
                            with self._lock:self._busy=False
                except Exception as exc:
                    self._source_stop()
                    for provider in (self.stt,self.llm):
                        try:self._cleanup_ok&=provider.close().get('cleanup_verified') is True
                        except Exception:self._cleanup_ok=False
                    if self._stop.is_set():break
                    allowed={'model_not_allowed','local_model_missing','local_llm_missing','local_llm_integrity','model_integrity','llm_model_not_approved','vulkan_device_not_verified','engine_failed','microphone_failed','microphone_missing','microphone_unavailable','cleanup_unverified','server_start_failed','server_start_deadline','local_llm_failed','local_http_failed'}
                    code=getattr(exc,'code',None)
                    with self._lock:
                        if stage=='whisper' and self.session.snapshot().settings.stt.model=='whisper-medium' and code in ('model_integrity','local_model_missing'):
                            self._medium_available=False;self._medium_reason='medium 파일 무결성을 확인하지 못했어요' if code=='model_integrity' else 'medium 파일이 없어요'
                        self._phase='error';self._ready=False;self._capture=False
                        self._error=code if code in allowed else 'local_engine_or_microphone_failed'
                        if not self._cleanup_ok:self._error='cleanup_unverified'
                        self._error_stage=stage
                        mic=self._preparation.microphone
                        if stage=='microphone' and mic.available is not False:mic=MicrophoneCheck(mic.name,False,'microphone_unavailable')
                        failed='server' if code in ('server_start_failed','server_start_deadline','local_llm_failed','local_http_failed') else stage
                        self._preparation=LocalPreparation(mic,**{failed:'error'} if failed in ('whisper','gemma','server') else {})
                    while not self._stop.is_set() and not self._retry.wait(.05):pass
        finally:
            self._hint_cache.close()
            self.question_candidates.clear()
            self._source_stop()
            ok=self._hint_cache.wait_closed(5) and ok
            for provider in (self.stt,self.llm):
                try:ok=provider.close().get('cleanup_verified') is True and ok
                except Exception:ok=False
            try:self.bridge.close();self.flow.close()
            except Exception:ok=False
            ok=ok and self._cleanup_ok
            with self._lock:self._speech=();self._times.clear();self._ready=False;self._busy=False;self._cleanup=ok;self._phase='stopped' if ok else 'cleanup_error'
