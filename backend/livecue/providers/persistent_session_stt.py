"""Explicit persistent synthetic STT provider; no SDK/model/capture/auto-registry.

One dedicated worker owns all native IO. Original EngineSession Cancellation is
never rewrapped with a new deadline. Session binding is terminal on invalidation.
"""
import asyncio
import copy
from dataclasses import dataclass,field
import threading
import time

from ..domain.engines import STTEngine,STTSettings
from .contracts import (AudioSegment,Cancellation,Identity,ProviderInfo,STTCapabilities,
                        STTReply,STTNoSpeech,TranscriptEvent)
from .synthetic_stt_process import _OriginalCancellationEvent,SyntheticSTTUnavailable
from .stt_runtime import DefaultSyntheticSTTRuntimeFactory,require_synthetic_factory
from ..workers.stt_protocol import STTProcessRequest,STTProcessOutcome,encode_request,decode_request


@dataclass(repr=False)
class _Operation:
    settings:object
    identity:object
    segment:object
    cancellation:object
    done:object=field(default_factory=threading.Event)
    reply:object=None
    failed:bool=False


class PersistentSessionSTTProvider:
    engine=STTEngine.OPENVINO_WHISPER
    simulated=True
    capabilities=STTCapabilities()

    def __init__(self,*,synthetic_confirmed=False,mode='transcribe',runtime_factory=None):
        if synthetic_confirmed is not True or type(mode) is not str or mode not in ('transcribe','no_speech','stall','no_request_read'):
            raise SyntheticSTTUnavailable('not_confirmed')
        runtime_factory=DefaultSyntheticSTTRuntimeFactory() if runtime_factory is None else runtime_factory
        require_synthetic_factory(runtime_factory)
        self._runtime_factory=runtime_factory
        self._mode=mode;self._condition=threading.Condition();self._call=threading.Lock()
        self._closed=threading.Event();self._stopped=threading.Event();self._thread=None
        self._session=None;self._pending=None;self._active=None;self._binding=None;self._audit={}

    def bind_session(self,session):
        from ..application.engine_session import EngineSession
        if type(session) is not EngineSession:raise SyntheticSTTUnavailable('invalid_input')
        with self._condition:
            if self._session is not None or self._thread is not None or self._closed.is_set():raise SyntheticSTTUnavailable('closed')
            self._session=session

    @staticmethod
    def _worker():
        if threading.current_thread() is threading.main_thread():raise SyntheticSTTUnavailable('worker_required')
        try:asyncio.get_running_loop()
        except RuntimeError:return
        raise SyntheticSTTUnavailable('event_loop')

    def _key(self,identity):return self._session._stt_runtime_key(identity)

    def status(self):
        with self._condition:return {'stop_requested':self._closed.is_set(),'stopped':self._stopped.is_set(),
            'pending':self._pending is not None,'active':self._active is not None,'native':copy.deepcopy(self._audit)}

    def close(self):
        """Nonblocking signal. Native close/join belongs to the owner worker."""
        with self._condition:
            self._closed.set()
            for job in (self._active,self._pending):
                if job is not None:job.cancellation.cancel()
            if self._thread is None:
                self._runtime_factory=None
                self._audit={'reason':'never_started','cleanup_verified':True};self._stopped.set()
            self._condition.notify_all()

    def wait_closed(self,timeout=10):
        self._worker()
        if type(timeout) not in (int,float) or not 0<timeout<=15:raise SyntheticSTTUnavailable('invalid_input')
        end=time.monotonic()+timeout
        if not self._stopped.wait(timeout):return False
        with self._condition:thread=self._thread
        if thread is not None:thread.join(max(0,end-time.monotonic()))
        return thread is None or not thread.is_alive()

    def transcribe(self,settings,identity,segment,cancellation):
        self._worker()
        if (type(settings) is not STTSettings or type(identity) is not Identity or type(segment) is not AudioSegment
                or type(cancellation) is not Cancellation):raise SyntheticSTTUnavailable('invalid_input')
        # Capture through the existing strict codec before retaining private bytes.
        try:captured=decode_request(encode_request(STTProcessRequest(identity,segment,settings,'a'*32,1,5000)))
        except Exception:raise SyntheticSTTUnavailable('invalid_input') from None
        if not self._call.acquire(blocking=False):raise SyntheticSTTUnavailable('busy')
        job=None
        try:
            if self._session is None:raise SyntheticSTTUnavailable('not_confirmed')
            if cancellation.cancelled or not self._session.is_current(identity):raise SyntheticSTTUnavailable('cancelled')
            with self._condition:
                if self._closed.is_set():raise SyntheticSTTUnavailable('closed')
                key=self._key(identity)
                if self._binding is not None and self._binding is not key:raise SyntheticSTTUnavailable('closed')
                if self._pending is not None or self._active is not None:raise SyntheticSTTUnavailable('busy')
                self._binding=key
                job=_Operation(captured.settings,captured.identity,captured.segment,cancellation)
                self._pending=job
                if self._thread is None:
                    self._thread=threading.Thread(target=self._run,name='persistent-stt-owner',daemon=True)
                    try:self._thread.start()
                    except Exception:
                        self._pending=None;self._thread=None;self._closed.set();self._stopped.set()
                        raise SyntheticSTTUnavailable('transport_failed') from None
                self._condition.notify_all()
            while not job.done.wait(.01):
                if cancellation.cancelled or not self._session.is_current(identity):
                    self.close();raise SyntheticSTTUnavailable('cancelled')
            if cancellation.cancelled or not self._session.is_current(identity):raise SyntheticSTTUnavailable('cancelled')
            with self._condition:
                reply=job.reply;job.reply=None
            if job.failed or reply is None or self._closed.is_set():raise SyntheticSTTUnavailable('transport_failed')
            return reply
        finally:
            if job is not None:
                with self._condition:job.reply=None
            self._call.release()

    def _perform(self,client,job,sequence):
        require_synthetic_factory(self._runtime_factory)
        linked=_OriginalCancellationEvent(job.cancellation,self._closed)
        if linked.is_set() or not self._session.is_current(job.identity):raise SyntheticSTTUnavailable('cancelled')
        request=STTProcessRequest(job.identity,job.segment,job.settings,client.instance,sequence,5000)
        outcome=client.transcribe(request,cancel=linked)
        require_synthetic_factory(self._runtime_factory)
        if linked.is_set() or not self._session.is_current(job.identity):raise SyntheticSTTUnavailable('cancelled')
        if type(outcome) is not STTProcessOutcome:raise SyntheticSTTUnavailable('invalid_outcome')
        outcome.__post_init__()
        info=ProviderInfo(job.settings.provider,job.settings.model,job.settings.revision,job.settings.device)
        if outcome.simulated is not True or outcome.reported_device!='simulated':raise SyntheticSTTUnavailable('invalid_outcome')
        if outcome.status=='no_speech':return STTNoSpeech(info,job.segment.segment_id)
        if outcome.status!='completed':raise SyntheticSTTUnavailable('invalid_outcome')
        return STTReply(info,(TranscriptEvent(job.segment.segment_id,1,outcome.text),))

    def _run(self):
        client=None;job=None;last_identity=None;sequence=0;creation_started=False
        try:
            while not self._closed.is_set():
                require_synthetic_factory(self._runtime_factory)
                if last_identity is not None and (not self._session.is_stt_runtime_current(self._binding) or not client.ready_for_request()):break
                with self._condition:
                    if self._pending is None and not self._closed.is_set():self._condition.wait(.02)
                    if self._closed.is_set():break
                    job=self._pending;self._pending=None;self._active=job
                if job is None:continue
                if client is None:
                    linked=_OriginalCancellationEvent(job.cancellation,self._closed)
                    if linked.is_set() or not self._session.is_current(job.identity):
                        raise SyntheticSTTUnavailable('cancelled')
                    creation_started=True
                    client=self._runtime_factory.create(job.settings,mode=self._mode)
                    if any(not callable(getattr(client,name,None)) for name in ('start','transcribe','ready_for_request','close')):
                        raise SyntheticSTTUnavailable('transport_failed')
                    require_synthetic_factory(self._runtime_factory)
                    if linked.is_set() or not self._session.is_current(job.identity):
                        raise SyntheticSTTUnavailable('cancelled')
                    client.start(cancel=_OriginalCancellationEvent(job.cancellation,self._closed))
                elif job.settings!=last_settings:raise SyntheticSTTUnavailable('invalid_input')
                sequence+=1;reply=self._perform(client,job,sequence)
                last_identity=job.identity;last_settings=job.settings
                with self._condition:
                    if job.cancellation.cancelled or self._closed.is_set() or not self._session.is_current(job.identity):raise SyntheticSTTUnavailable('cancelled')
                    job.reply=reply;self._active=None;self._audit=client.audit;job.done.set()
                reply=None;job=None
        except Exception:
            with self._condition:
                if job is not None:job.failed=True;job.reply=None
        finally:
            self._closed.set()
            try:
                audit=(client.close() if client is not None else
                    {'reason':'factory_failed' if creation_started else 'never_started','cleanup_verified':not creation_started})
                if type(audit) is not dict or type(audit.get('cleanup_verified')) is not bool:
                    raise SyntheticSTTUnavailable('transport_failed')
                audit=copy.deepcopy(audit)
            except Exception:audit={'reason':'cleanup_failed','cleanup_verified':False}
            with self._condition:
                self._runtime_factory=None
                self._audit=audit
                for waiting in (job,self._active,self._pending):
                    if waiting is not None:waiting.reply=None;waiting.failed=True;waiting.done.set()
                self._active=self._pending=None;self._condition.notify_all()
            self._stopped.set()
