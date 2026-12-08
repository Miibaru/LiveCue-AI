"""Default-denied CPU owner candidate; not registered or native authorization.

Trusted factory/gate callbacks need an owned native broker/Job externally. A
WhisperText result contains no device/provenance attestation. Tests fake callbacks.
"""
import os,threading,time
from .whisper_sdk_loader import WhisperSDKFactory,WhisperLoadPlan
from .whisper_core import generate_whisper
from .whisper_cpu_fence import PROBE_PCM
from .stt_protocol import STTProcessRequest,encode_request,decode_request
from ..providers.contracts import Cancellation
from ..domain.engines import STTSettings
class ProductCPUOwnerDenied(ValueError):pass
class ProductCPUOwner:
    def __init__(self,plan=None,factory=None,*,authorize=None):
        if (type(plan) is not WhisperLoadPlan or type(factory) is not WhisperSDKFactory or factory.simulated is not False
                or factory._plan.binding_sha256!=plan.binding_sha256 or not callable(authorize)):raise ProductCPUOwnerDenied('default_denied')
        self._plan=plan;self._factory=factory;self._authorize=authorize;self._owner=None;self._pid=None
        self._phase='new';self._lease=None;self._root=None;self._count=0;self._seen=set();self._busy=False
    def _owned(self,bind=False):
        if threading.current_thread() is threading.main_thread():raise ProductCPUOwnerDenied('worker_required')
        if bind and self._owner is None:self._owner=threading.current_thread();self._pid=os.getpid()
        if self._owner is not threading.current_thread() or self._pid!=os.getpid():raise ProductCPUOwnerDenied('wrong_owner')
    def _token(self,token,maximum):
        if (type(token) is not Cancellation or token._clock is not time.monotonic or type(token._event) is not threading.Event
                or token.cancelled or token._deadline>time.monotonic()+maximum):raise ProductCPUOwnerDenied('invalid_token')
    def _cancelled(self,token,identity):
        if token.cancelled or self._root.cancelled:return True
        result=self._authorize(self._plan,identity)
        return result is not True
    def start(self,root):
        self._owned(True)
        if self._phase!='new':raise ProductCPUOwnerDenied('state')
        self._token(root,60);self._root=root;self._phase='loading'
        try:
            if self._cancelled(root,None):raise ProductCPUOwnerDenied('denied')
            self._lease=self._factory.create(STTSettings(device='CPU'),cancelled=lambda:self._cancelled(root,None))
            if self._cancelled(root,None):raise ProductCPUOwnerDenied('cancelled')
            self._phase='ready'
        except Exception:
            self._phase='failed';self.close();raise ProductCPUOwnerDenied('start_failed') from None
    def transcribe(self,request,token):
        self._owned()
        if self._phase!='ready' or self._busy or self._count>=2:raise ProductCPUOwnerDenied('state')
        self._token(token,5)
        if type(request) is not STTProcessRequest:raise ProductCPUOwnerDenied('request')
        captured=decode_request(encode_request(request));key=(captured.identity.session_id,captured.identity.request_id)
        if captured.settings!=STTSettings(device='CPU') or captured.segment.pcm16!=PROBE_PCM or key in self._seen:raise ProductCPUOwnerDenied('request')
        self._busy=True
        try:
            if self._cancelled(token,captured.identity):raise ProductCPUOwnerDenied('denied')
            self._seen.add(key);self._count+=1
            return generate_whisper(self._lease.pipeline,captured.segment.pcm16,cancelled=lambda:self._cancelled(token,captured.identity))
        finally:self._busy=False
    def close(self):
        self._owned()
        if self._busy:raise ProductCPUOwnerDenied('busy')
        if self._phase=='closed':return
        lease=self._lease;self._lease=None;self._phase='closed';self._factory=None;self._seen.clear()
        if lease is not None:lease.release()
