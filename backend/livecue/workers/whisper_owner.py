"""Single-thread pipeline owner and synthetic-only loader gate.

Factory callbacks are trusted code, never wire data. The simulation marker is
not an OS security boundary or actual SDK/model activation authorization. Native
owners remain responsible for hard deadlines and process cleanup.
"""
from dataclasses import dataclass,field
import os
import threading

from ..domain.engines import STTEngine,STTSettings
from .stt_protocol import MODEL,REVISION,STTProcessRequest,encode_request,decode_request
from .whisper_core import generate_whisper,WhisperCoreDenied


class WhisperOwnerDenied(ValueError):
    def __init__(self,code):
        allowed={'loader_gate','invalid_settings','wrong_owner','invalid_state','invalid_cancellation',
                 'cancelled','load_failed','invalid_lease','request_rejected','request_limit',
                 'inference_failed','cleanup_failed','busy'}
        self.code=code if type(code) is str and code in allowed else 'invalid_state'
        super().__init__('whisper_owner_'+self.code)


@dataclass(frozen=True,repr=False)
class PipelineLease:
    pipeline:object=field(repr=False)
    release:object=field(repr=False)


@dataclass(frozen=True)
class OwnerStatus:
    phase:str
    resources:str
    accepted:int
    completed:int
    stop_requested:bool
    simulated:bool=True


def _binding(settings):
    if type(settings) is not STTSettings:raise WhisperOwnerDenied('invalid_settings')
    try:settings.__post_init__()
    except Exception:raise WhisperOwnerDenied('invalid_settings') from None
    if settings.provider is not STTEngine.OPENVINO_WHISPER or settings.model!=MODEL or settings.revision!=REVISION:
        raise WhisperOwnerDenied('invalid_settings')
    return settings.provider,settings.model,settings.revision,settings.device


class WhisperPipelineOwner:
    MAX_REQUESTS=4096

    def __init__(self,settings,factory,*,synthetic_confirmed=False):
        if synthetic_confirmed is not True or getattr(factory,'simulated',None) is not True:
            raise WhisperOwnerDenied('loader_gate')
        self._binding=_binding(settings);self._factory=factory
        self._thread=None;self._pid=None;self._lock=threading.RLock();self._stop=threading.Event()
        self._phase='new';self._resources='none';self._lease=None
        self._instance=None;self._sequence=0;self._requests=set();self._segments=set()
        self._accepted=self._completed=0

    def status(self):
        with self._lock:return OwnerStatus(self._phase,self._resources,self._accepted,self._completed,self._stop.is_set())

    def request_stop(self):
        """Signal only, callable from another thread; no factory/release/join."""
        self._stop.set()

    def _owned(self,*,bind=False):
        current=threading.current_thread();pid=os.getpid()
        with self._lock:
            if bind and self._thread is None:self._thread=current;self._pid=pid
            if self._thread is not current or self._pid!=pid:raise WhisperOwnerDenied('wrong_owner')

    def _cancelled(self,checker):
        if self._stop.is_set():return True
        if not callable(checker):raise WhisperOwnerDenied('invalid_cancellation')
        try:value=checker()
        except Exception:raise WhisperOwnerDenied('invalid_cancellation') from None
        if type(value) is not bool:raise WhisperOwnerDenied('invalid_cancellation')
        return value or self._stop.is_set()

    def load(self,*,cancelled):
        self._owned(bind=True)
        with self._lock:
            if self._phase!='new':raise WhisperOwnerDenied('invalid_state')
        if self._cancelled(cancelled):
            with self._lock:self._phase='closed';self._factory=None
            raise WhisperOwnerDenied('cancelled')
        with self._lock:self._phase='loading'
        try:
            factory=self._factory
            if getattr(factory,'simulated',None) is not True:raise WhisperOwnerDenied('loader_gate')
            create=factory.create
            if not callable(create):raise WhisperOwnerDenied('loader_gate')
            # Once create starts, unreturned partial resources are the factory's
            # responsibility; a thrown error cannot attest successful cleanup.
            with self._lock:self._resources='unverified'
            lease=create(STTSettings(*self._binding),cancelled=lambda:self._cancelled(cancelled))
            with self._lock:self._factory=None
            if type(lease) is not PipelineLease:raise WhisperOwnerDenied('invalid_lease')
            with self._lock:self._lease=lease;self._resources='held'
            if not callable(lease.release) or not callable(getattr(lease.pipeline,'generate',None)):
                if callable(lease.release):self._release('failed')
                raise WhisperOwnerDenied('invalid_lease')
            if self._cancelled(cancelled):
                self._release('closed');raise WhisperOwnerDenied('cancelled')
            with self._lock:
                stopping=self._stop.is_set()
                if not stopping:self._phase='ready'
            if stopping:self._release('closed');raise WhisperOwnerDenied('cancelled')
            return self.status()
        except WhisperOwnerDenied:
            with self._lock:
                if self._phase not in ('closed','failed'):self._phase='failed'
            raise
        except Exception:
            with self._lock:self._phase='failed';self._factory=None
            raise WhisperOwnerDenied('load_failed') from None

    def transcribe(self,request,*,cancelled):
        self._owned()
        try:
            if type(request) is not STTProcessRequest:raise ValueError()
            request=decode_request(encode_request(request))  # Capture an immutable validated operation.
        except Exception:raise WhisperOwnerDenied('request_rejected') from None
        if _binding(request.settings)!=self._binding:raise WhisperOwnerDenied('request_rejected')
        if self._cancelled(cancelled):raise WhisperOwnerDenied('cancelled')
        with self._lock:
            if self._phase!='ready' or self._lease is None:raise WhisperOwnerDenied('invalid_state')
            if self._stop.is_set():raise WhisperOwnerDenied('cancelled')
            if self._accepted>=self.MAX_REQUESTS:raise WhisperOwnerDenied('request_limit')
            key=(request.identity.session_id,request.identity.request_id)
            segment=(request.identity.session_id,request.segment.segment_id)
            if (self._instance is not None and request.instance!=self._instance
                    or request.sequence<=self._sequence or key in self._requests or segment in self._segments):
                raise WhisperOwnerDenied('request_rejected')
            self._instance=request.instance;self._sequence=request.sequence
            self._requests.add(key);self._segments.add(segment);self._accepted+=1;self._phase='running'
            pipeline=self._lease.pipeline
        try:
            result=generate_whisper(pipeline,request.segment.pcm16,cancelled=lambda:self._cancelled(cancelled))
            if self._cancelled(cancelled):raise WhisperOwnerDenied('cancelled')
            with self._lock:
                if self._stop.is_set():raise WhisperOwnerDenied('cancelled')
                self._phase='ready';self._completed+=1
            return result
        except Exception as exc:
            with self._lock:self._phase='failed'
            if isinstance(exc,WhisperOwnerDenied):raise
            if type(exc) is WhisperCoreDenied and exc.code=='cancelled':raise WhisperOwnerDenied('cancelled') from None
            raise WhisperOwnerDenied('inference_failed') from None

    def _release(self,final):
        self._owned()
        with self._lock:
            lease=self._lease;self._lease=None;self._phase='closing'
            self._resources='releasing'
        try:
            if type(lease) is not PipelineLease or not callable(lease.release):raise ValueError()
            lease.release()
        except Exception:
            with self._lock:self._phase='failed';self._resources='unverified'
            raise WhisperOwnerDenied('cleanup_failed') from None
        with self._lock:
            self._phase=final;self._resources='released'
            self._factory=None;self._instance=None;self._requests.clear();self._segments.clear()

    def close(self):
        self._owned(bind=True)
        with self._lock:
            if self._phase in ('loading','running','closing'):raise WhisperOwnerDenied('busy')
            if self._resources=='unverified':raise WhisperOwnerDenied('cleanup_failed')
            lease=self._lease
            if lease is None:
                self._phase='closed';self._factory=None
                self._requests.clear();self._segments.clear();return self.status()
        self._release('closed')
        return self.status()
