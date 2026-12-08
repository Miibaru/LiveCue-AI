"""PC live STT admission and interview suggestions, with opt-in automatic presentation cards."""
import time
from .dictation import DictationSession,DictationDenied,GroqMicSource,MicStartTiming
from .live_question_candidates import LiveQuestionCandidates
from .live_metrics import LiveMetrics
from .live_auto_generation import AutoGenerationGate
from .material_presentation import MaterialPresentation
from ..providers.contracts import Cancellation,AudioSegment,GenerationCause

class GroqLiveSession(DictationSession):
    def __init__(self,access,presentation,*,clock=time.monotonic,**kwargs):
        if type(presentation) is not MaterialPresentation or presentation._session is not access.session:raise ValueError('live_workflow_required')
        super().__init__(access,**kwargs)
        self.flow=presentation;self.metrics=LiveMetrics(clock);self.candidates=LiveQuestionCandidates(access.session)
        self.auto=AutoGenerationGate(clock);self.start_timing=MicStartTiming()
        self._owned_speech={};self._mic_only=False
        self.access.llm.request_started=self.metrics.llm_started
        self.access._capture_limits.append(self.interrupt)
    def _metric_clock(self):return self.metrics.clock()
    def _source_created(self,source):
        if isinstance(source,GroqMicSource):source.timing=self.start_timing
    def _mode_allowed(self):return self._mode in ('presentation','interview')
    def listening(self):
        """Microphone state for the UI: 'off', 'opening', 'on' or 'stopping'. Never opens anything."""
        with self._lock:
            if not self._alive():return 'off'
            if self._stop.is_set():return 'stopping'
            return 'on' if self._mic=='on' else 'opening'
    def stop_listening(self):
        """User turned speech recognition off only (field report 2026-11-05).

        The session keeps running, so question generation keeps working on the speech already
        confirmed; nothing the room says afterwards enters the question context. Unlike
        interrupt() this does not touch pending automatic requests or latency measurements. An
        STT result still in flight is dropped by the commit check, like on Stop.
        """
        with self._lock:
            if not self._alive() or self._stop.is_set():return False
            self._mic_only=True;self._stop.set();request=self._request
        if request is not None:self.access.session.cancel('stt',request)
        return True
    def select(self,mode):
        super().select(mode)
        self.auto.cancel()
        if mode!='presentation':self.auto.set_enabled(False)
        self.auto.reset()
    def set_auto_generation(self,enabled):
        """Presentation-only opt-in. Off by default; the toggle is the user's consent."""
        if type(enabled) is not bool:raise DictationDenied('invalid_auto_generation')
        if enabled and self.mode!='presentation':raise DictationDenied('auto_generation_unavailable')
        self.auto.set_enabled(enabled)
    def auto_generation_enabled(self):return self.auto.enabled
    def _auto_usage_ready(self):
        """Conservative TPM/TPD headroom check before spending a request (no reservation)."""
        try:
            provider=self.access.llm;usage=provider.usage
            limits=usage.limits.get(provider.settings.model);snapshot=usage.snapshot(provider.settings.model)
        except Exception:return False
        tpm=getattr(limits,'tpm',None);tpd=getattr(limits,'tpd',None)
        if type(tpm) is not int or type(tpd) is not int:return False
        margin=AutoGenerationGate.MIN_TOKENS
        return (snapshot['tokens_minute']+margin<=tpm and snapshot['tokens_day']+margin<=tpd)
    def auto_generation_claim(self):
        """Return `(claim, reason)`; the caller issues the request only for a claim."""
        if self.mode!='presentation':return None,None
        view=self.read()
        if self._closed or self._stop.is_set() or not view.active:return None,None
        return self.auto.claim(busy=view.busy,usage_ready=self._auto_usage_ready())
    @staticmethod
    def auto_generation_reason(result):
        cause=getattr(result,'cause',None);code=getattr(result,'code',None)
        if cause in (GenerationCause.RATE_LIMITED,GenerationCause.PROVIDER_LIMIT,GenerationCause.LOCAL_LIMIT):return 'limit'
        if code in ('tpm','token_limit_hold','request_too_large'):return 'limit'
        if cause is GenerationCause.TRANSPORT or code in ('transport_hold','retry_exhausted','http_rejected'):return 'transport'
        return 'hold'
    def auto_generation_result(self,result):
        """Only the window's own automatic ticket may call this; late results are discarded."""
        if getattr(result,'status',None)=='completed':return self.auto.finished('completed')
        return self.auto.finished('skipped',self.auto_generation_reason(result))
    def auto_generation_denied(self):return self.auto.denied()
    def cancel_auto_generation(self):return self.auto.cancel()
    def auto_generation_summary(self):return self.auto.summary()
    def start(self,*,user_started=False):
        self.candidates.set_mode(self.mode=='interview')
        try:super().start(user_started=user_started)
        except Exception:self.candidates.clear();raise
    def interrupt(self):
        super().interrupt()
        if hasattr(self,'auto'):self.auto.cancel()
        if hasattr(self,'candidates'):self.candidates.clear();self.metrics.interrupt()
    def _accept_final(self,result,row,ended,responded,expected):
        event=next(e for e in reversed(result.output.events) if e.is_final)
        token=Cancellation(time.monotonic()+1,time.monotonic)
        with self.flow._lock:
            self.flow._ready()
            speech=dict(self.flow._speech)
            if event.segment_id in speech:raise DictationDenied('duplicate_live_segment')
            evicted=[]
            while len(speech)>=self.flow.MAX_TRANSCRIPTS:
                victim=next(iter(speech));speech.pop(victim);evicted.append(victim)
            speech[event.segment_id]=event
            def commit():
                with self._lock:
                    if self._stop.is_set() or self._closed:raise DictationDenied('live_interrupted')
                    if len(self._rows)>=self.MAX_ROWS or self._chars+len(row.text)>self.MAX_CHARS:
                        raise DictationDenied('live_capacity')
                    self.flow._speech=speech
                    self._owned_speech={key:value for key,value in self._owned_speech.items() if speech.get(key) is value}
                    self._owned_speech[event.segment_id]=event
                    for victim in evicted:self.flow._forget_transcript_origins(victim)
                    self.flow._tickets.clear();self.flow._used.clear();self.flow._drafts.clear();self.flow._completed_cards.clear()
                    self._rows.append(row);self._chars+=len(row.text)
            current=self.access.session._commit_confirmed_stt_context(result.identity,token,commit)
            if not current:return None
            events=tuple(speech.values())
        with self._lock:
            if self._closed or self._stop.is_set():return None
            self.metrics.transcript(ended,responded)
            self.auto.transcript(row.start_seconds,ended,responded)
        self.candidates.observe(events,current)
        return current
    def _finished(self):
        self.candidates.clear()
        with self._lock:mic_only,self._mic_only=self._mic_only,False
        if not mic_only:self.auto.cancel()
    def save_metrics(self,directory,*,user_confirmed=False):
        if not self.read().finished or self._closed:raise DictationDenied('metrics_session_not_finished')
        return self.metrics.export(directory,user_confirmed=user_confirmed)
    def close(self):
        super().close();self.metrics.clear();self.candidates.clear();self.auto.reset()
        with self.flow._lock:
            with self._lock:
                for key,event in self._owned_speech.items():
                    if self.flow._speech.get(key) is event:
                        self.flow._speech.pop(key);self.flow._forget_transcript_origins(key)
                self._owned_speech.clear()
                self.flow._tickets.clear();self.flow._used.clear();self.flow._drafts.clear();self.flow._completed_cards.clear()
