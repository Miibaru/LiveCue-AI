"""Explicit SDK-free integration fixture for product authority/session lifetime.

Always simulated; never a live provider/real grant issuer. Existing native child
has 128MiB/30s limits, distinct from the proposed 2GiB/60s actual-model budget.
Original session and per-request cancellations are not replaced by new budgets.
"""
import copy,threading,time
from ..application.engine_session import EngineSession
from ..domain.engines import STTEngine,STTSettings,identifier
from .persistent_session_stt import PersistentSessionSTTProvider
from .synthetic_stt_process import SyntheticSTTUnavailable
from .contracts import Cancellation
from .product_stt_contract import PreparedLocalSTTRequest
from ..security.product_stt_authorization import (ProductSTTSpec,ProductSTTUseLedger,ProductSTTExecutionBroker,LIMITS)

class _LinkedCancellation(threading.Event):
    def __init__(self,request,session):super().__init__();self.request=request;self.session=session
    def is_set(self):return super().is_set() or self.request.is_set() or self.session.cancelled

class ProductSTTSyntheticFactory:
    simulated=True
    def __init__(self,spec=None,ledger=None,grant_id=None,*,resolve_grant=None,synthetic_confirmed=False,clock=time.time):
        if (synthetic_confirmed is not True or type(spec) is not ProductSTTSpec or type(ledger) is not ProductSTTUseLedger
                or not identifier(grant_id,64) or not callable(resolve_grant) or not callable(clock)):raise SyntheticSTTUnavailable('not_confirmed')
        self._spec=spec;self._ledger=ledger;self._grant_id=grant_id;self._resolve=resolve_grant;self._clock=clock
        self._session=self._provider=None;self._created=False;self._client=None;self.observations=[]
    def bind(self,session,provider):
        if (self._session is not None or type(session) is not EngineSession or type(provider) is not PersistentSessionSTTProvider
                or provider._session is not session or provider._runtime_factory is not self
                or session._registry.resolve('stt',STTEngine.OPENVINO_WHISPER) is not provider):raise SyntheticSTTUnavailable('invalid_input')
        state=session.snapshot()
        if not state.paused or state.closed or state.settings.stt.device!='CPU':raise SyntheticSTTUnavailable('invalid_input')
        self._session=session;self._provider=provider
    def original_request(self):
        with self._session._lock:
            current=self._session._active.get('stt')
            if current is None or current[1].cancelled or not self._session.is_current(current[0]):raise SyntheticSTTUnavailable('cancelled')
            return current
    def create(self,settings,*,mode):
        if self._session is None or self._created or type(settings) is not STTSettings or settings.device!='CPU':raise SyntheticSTTUnavailable('not_confirmed')
        identity,token=self.original_request();runtime=self._session._stt_runtime_key(identity)
        self._created=True;self._client=_BrokeredSyntheticClient(self,settings,mode,runtime);return self._client

class _BrokeredSyntheticClient:
    def __init__(self,factory,settings,mode,runtime):
        from scripts.stt_persistent_port import PersistentSyntheticSTT
        self._factory=factory;self._session=factory._session;self._permit=None;self._closed=False;self._audit={}
        self._native=PersistentSyntheticSTT(settings,synthetic_confirmed=True,mode=mode)
        self._lifetime=Cancellation(self._session._clock()+LIMITS['session_seconds'],self._session._clock)
        self._runtime=runtime;self._views=[]
        self._broker=ProductSTTExecutionBroker(factory._ledger,resolve_grant=factory._resolve,
            is_runtime_current=lambda key: not factory._provider._closed.is_set() and self._session.is_stt_runtime_current(key),
            is_request_current=self._session.is_current,clock=factory._clock,monotonic_clock=self._session._clock)
    @property
    def instance(self):return self._native.instance
    @property
    def audit(self):
        row=copy.deepcopy(self._audit or self._native.audit)
        row['product_contract']=self._broker.status;row['simulated']=True;row['actual_model_calls']=0
        return row
    def start(self,*,cancel):
        identity,token=self._factory.original_request()
        if getattr(cancel,'original',None) is not token:raise SyntheticSTTUnavailable('cancelled')
        self._permit=self._broker.reserve(self._factory._grant_id,self._factory._spec,self._runtime,self._lifetime)
        self._broker.begin_session(self._permit,self._factory._spec.model_binding_sha256,
            lambda:self._native.start(cancel=_LinkedCancellation(cancel,self._lifetime)))
    def transcribe(self,request,*,cancel):
        identity,token=self._factory.original_request()
        if request.identity!=identity or getattr(cancel,'original',None) is not token:raise SyntheticSTTUnavailable('cancelled')
        spec=self._factory._spec
        scope=PreparedLocalSTTRequest(identity,request.settings,request.segment,token,source_sha256=spec.source_sha256,
            inputs_sha256=spec.inputs_sha256,resources_sha256=spec.resource_sha256,registration_id=spec.registration_id)
        self._views.append((identity,token,scope))
        outcome=self._broker.begin_request(self._permit,scope,
            lambda:self._native.transcribe(request,cancel=_LinkedCancellation(cancel,self._lifetime)))
        if not self._broker.finish_request(self._permit,scope):raise SyntheticSTTUnavailable('cancelled')
        if outcome.simulated is not True:raise SyntheticSTTUnavailable('invalid_outcome')
        return outcome # Never relabel a synthetic child as real CPU inference.
    def ready_for_request(self):
        self._broker._owned()
        if self._closed or self._permit is not self._broker._permit or self._broker.status['state']!='ready':return False
        try:self._broker._check()
        except Exception:return False
        return self._native.ready_for_request()
    def close(self):
        if self._closed:return self.audit
        try:self._audit=self._native.close()
        finally:
            try:
                if self._broker.status['state']=='new':self._lifetime.cancel()
                else:self._broker.close(self._permit)
            finally:
                self._closed=True;self._views.clear()
                self._factory.observations.append(self.audit)
        return self.audit
