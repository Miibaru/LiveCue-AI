"""Bounded transcript adapter for a required injected port; no built-in model runtime."""
import asyncio,base64,re,threading,time
from .local import LocalProvider
from ..domain.audited_settings import LOCAL_STT
from .contracts import ProviderInfo,STTCapabilities,STTReply,STTNoSpeech,TranscriptEvent,AudioSegment,Cancellation,Identity
from ..domain.engines import STTEngine,STTSettings
from ..workers.local_engine_wire import LocalEngineError
from ..application.term_hint import valid_hint
from ..workers.local_transcript_filter import COUNTERS
def hallucinated(text,duration):
    compact=re.sub(r'[\s.,!?…~♪♫\[\]()]','',text).lower()
    if duration<2 and compact in {'감사합니다','감사','시청해주셔서감사합니다','bgm','네','아','끝','음악','자막','자막제공'}:return True
    return re.search(r'(.{2,100}?)(?:[\s,.!?]*\1){3,}',text,re.IGNORECASE) is not None
class AuditedTranscriptProvider(LocalProvider):
    engine=STTEngine.OPENVINO_WHISPER
    capabilities=STTCapabilities()
    def __init__(self,process_factory):
        if not callable(process_factory):raise ValueError('audited_port_required')
        self._factory=process_factory;self.process=None;self.settings=None;self.last_ms=None;self._call=threading.Lock();self._cleanup_ok=True;self.external_stop=None;self.term_hint=None;self.hint_retries=0
        self.transcript_diagnostics=dict.fromkeys(COUNTERS,0)
        self._context_lock=threading.RLock();self._context_generation=0
        self._previous_text='';self._previous_end=None;self._context_key=None
    def reset_context(self):
        with self._context_lock:
            self._previous_text='';self._previous_end=None;self._context_key=None
            self._context_generation+=1;self.transcript_diagnostics['context_reset']+=1
    @staticmethod
    def _worker():
        if threading.current_thread() is threading.main_thread():raise LocalEngineError('worker_required')
        try:asyncio.get_running_loop()
        except RuntimeError:return
        raise LocalEngineError('worker_required')
    def prepare(self,settings=LOCAL_STT):
        self._worker()
        if type(settings) is not STTSettings or settings.provider is not self.engine:raise ValueError('invalid_audited_settings')
        if not self._cleanup_ok:raise LocalEngineError('cleanup_unverified')
        if self.process is not None and self.settings==settings:return
        if self.close().get('cleanup_verified') is not True:raise LocalEngineError('cleanup_unverified')
        process=self._factory();self.process=process
        try:
            stop=self.external_stop
            if stop is not None and stop.is_set():raise LocalEngineError('stopped')
            preparation=Cancellation(time.monotonic()+90,lambda:float('inf') if stop is not None and stop.is_set() else time.monotonic())
            process.start();row=process.request('prepare',device=settings.device,timeout=90,cancellation=preparation)
            if row.get('type')!='ready' or row.get('fake') is not False or row.get('actual_device')!=settings.device:raise LocalEngineError('device_not_verified')
            self.settings=settings
        except Exception:self.close();raise
    def transcribe(self,settings,identity,segment,cancellation):
        self._worker()
        if (type(settings) is not STTSettings or settings!=self.settings or self.process is None or type(identity) is not Identity
                or type(segment) is not AudioSegment or type(cancellation) is not Cancellation or cancellation.cancelled
                or not self._call.acquire(blocking=False)):raise LocalEngineError('stt_unavailable')
        try:
            info=ProviderInfo(settings.provider,settings.model,settings.revision,settings.device,actual_device=settings.device,simulated=False)
            with self._context_lock:
                # Admission updates context/epoch after each confirmed segment.
                # Capture lifecycle resets are explicit, not inferred from those.
                key=(identity.session_id,identity.config_revision)
                if self._context_key!=key or (self._previous_end is not None and
                        (segment.start_sample-self._previous_end>30*16000 or segment.start_sample<self._previous_end-4800)):
                    self.reset_context()
                self._context_key=key
                generation=self._context_generation
                previous=self._previous_text
            if not any(segment.pcm16):
                self.reset_context();return STTNoSpeech(info,segment.segment_id)
            hint=self.term_hint if valid_hint(self.term_hint) else None
            prompt=hint or ''
            room=200-len(prompt)-(1 if prompt else 0)
            if previous and room>0:
                prompt+=((' ' if prompt else '')+previous[-room:])
                with self._context_lock:self.transcript_diagnostics['context_used']+=1
            row=self.process.request('transcribe',cancellation=cancellation,timeout=5,pcm=base64.b64encode(segment.pcm16).decode('ascii'),
                **({'initial_prompt':prompt} if prompt else {}))
            if cancellation.cancelled:raise LocalEngineError('cancelled')
            if row.get('fake') is not False or row.get('actual_device')!=settings.device:raise LocalEngineError('device_not_verified')
            text=row.get('text','');self.last_ms=row.get('stt_ms')
            if row.get('hint_retry') is True:self.hint_retries+=1  # count only; no text is kept
            stats=row.get('transcript_diagnostics',{})
            if 'transcript_diagnostics' in row and (type(stats) is not dict or set(stats)!=set(COUNTERS) or any(type(v) is not int or not 0<=v<=4096 for v in stats.values())):raise LocalEngineError('invalid_transcript_diagnostics')
            for key in COUNTERS:self.transcript_diagnostics[key]+=stats.get(key,0)
            if type(text) is not str or len(text)>2000:raise LocalEngineError('invalid_text')
            if row['type']=='no_speech' or not text.strip() or hallucinated(text,len(segment.pcm16)/32000):
                self.reset_context();return STTNoSpeech(info,segment.segment_id)
            if row['type']!='text':raise LocalEngineError('invalid_response')
            with self._context_lock:
                if row.get('hint_retry') is True:self.reset_context()
                elif generation==self._context_generation:
                    self._previous_text=text.strip()[-200:];self._previous_end=segment.end_sample
            return STTReply(info,(TranscriptEvent(segment.segment_id,1,text.strip()),))
        except Exception:
            self.reset_context();raise
        finally:self._call.release()
    def close(self):
        self.reset_context()
        process=self.process;self.process=None;self.settings=None
        if process is not None:
            try:
                try:process.abort()
                except Exception:pass
                row=process.close();self._cleanup_ok&=row.get('cleanup_verified') is True
                return {**row,'cleanup_verified':self._cleanup_ok}
            except Exception:self._cleanup_ok=False;raise
        return {'cleanup_verified':self._cleanup_ok}
