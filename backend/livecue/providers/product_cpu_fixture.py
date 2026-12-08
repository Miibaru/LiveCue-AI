"""Fixed public-input/fake-CPU product-session assembly. Never a live issuer.

Actual SDK activation is absent: the fixed child rejects SDK imports. This joins
the original product broker/session tokens to the newly pinned preparation host.
"""
import threading,time
from .product_stt_fixture import ProductSTTSyntheticFactory,_LinkedCancellation
from .synthetic_stt_process import _OriginalCancellationEvent,SyntheticSTTUnavailable
from scripts.product_cpu_host_inputs import ROOT,product_host_sources,public_spec,DESCRIPTOR_SHA,read_object,sha,PreflightInputsDenied
from scripts.product_cpu_host_port import PreparedProductCPUHost
COMPOSITION_PROFILE=ROOT/'requirements/product-cpu-composition-7f5t.prepared.json'
COMPOSITION_SOURCES=('backend/livecue/providers/product_cpu_fixture.py','backend/livecue/providers/product_stt_fixture.py',
    'backend/livecue/providers/persistent_session_stt.py','backend/livecue/providers/synthetic_stt_process.py',
    'backend/livecue/providers/stt_runtime.py','backend/livecue/application/engine_session.py',
    'backend/livecue/providers/contracts.py','backend/livecue/domain/engines.py')
def composition_sources():
    try:
        obj,digest=read_object(COMPOSITION_PROFILE)
        if (set(obj)!={'status','actual_execution_authorized','host_profile_sha256','sources'}
                or obj['status']!='FAKE_ONLY_PRODUCT_CPU_COMPOSITION_PREPARED' or obj['actual_execution_authorized'] is not False
                or obj['host_profile_sha256']!=product_host_sources() or set(obj['sources'])!=set(COMPOSITION_SOURCES)):raise PreflightInputsDenied()
        for n,h in obj['sources'].items():
            p=ROOT/n
            if p.is_symlink() or p.resolve(strict=True)!=p or type(h) is not str or sha(p)!=h:raise PreflightInputsDenied()
        return digest
    except Exception:raise PreflightInputsDenied() from None

class ProductCPUPreparationFactory(ProductSTTSyntheticFactory):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        if (self._spec.source_sha256!=composition_sources() or self._spec.inputs_sha256!=DESCRIPTOR_SHA
                or self._spec.model_binding_sha256!=public_spec().plan.binding_sha256):raise SyntheticSTTUnavailable('invalid_input')
    def create(self,settings,*,mode):
        if self._session is None or self._session._clock is not time.monotonic or mode not in ('transcribe','no_speech','stall'):raise SyntheticSTTUnavailable('invalid_input')
        client=super().create(settings,mode=mode)
        try:client._native=_OriginalTokenPreparedHost(self,client._lifetime,settings,mode)
        except Exception:client.close();raise
        return client

class _OriginalTokenPreparedHost(PreparedProductCPUHost):
    def __init__(self,factory,lifetime,settings,mode):
        super().__init__(settings,synthetic_confirmed=True,session_cancellation=lifetime,inputs='fixed_public',mode=mode)
        self._factory=factory;self._stop=factory._provider._closed;self._operation_deadline=None
    def _original(self,cancel):
        if (type(cancel) is not _LinkedCancellation or cancel.session is not self._session_cancel
                or type(cancel.request) is not _OriginalCancellationEvent or cancel.request.closed is not self._stop):raise SyntheticSTTUnavailable('cancelled')
        _,token=self._factory.original_request()
        if (cancel.request.original is not token or token._clock is not time.monotonic
                or type(token._event) is not threading.Event or token.cancelled):raise SyntheticSTTUnavailable('cancelled')
        self._operation_deadline=token._deadline;return token._event
    def start(self,*,cancel):
        event=self._original(cancel)
        try:return super().start(cancel=event,timeout=min(45,self._operation_deadline-time.monotonic()))
        finally:self._operation_deadline=None
    def transcribe(self,request,*,cancel):
        event=self._original(cancel)
        try:return super().transcribe(request,cancel=event)
        finally:self._operation_deadline=None
    def _exchange(self,raw,deadline,cancel,*,gate=False):
        if self._operation_deadline is not None:deadline=min(deadline,self._operation_deadline)
        return super()._exchange(raw,deadline,cancel,gate=gate)
