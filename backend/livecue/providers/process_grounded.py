"""Explicit worker-owned process simulation provider; no SDK or model loading."""
import asyncio
import hashlib
from threading import Lock,current_thread,main_thread
import time
from ..domain.engines import LLMEngine,LLMSettings
from .contracts import Cancellation,Identity,LLMReply,ProviderInfo,bounded_text
from ..workers.process_protocol import ProcessContext,integer
from ..workers.synthetic_process import SyntheticProcessWorker,SyntheticFault,SyntheticOperation,ProcessWorkerDenied
from ..workers.grounded_operation import encode_request,validate_response
from ..domain.generation_contract import Request,prepare,provider_payload,valid_request


class ProcessGroundedDenied(ValueError):
    def __init__(self):super().__init__('process_synthetic_generation_unavailable')


class ProcessGroundedProvider:
    simulated=True
    engine=LLMEngine.LLAMA_CPP_GEMMA

    def __init__(self,*,synthetic_mode=False,fault=SyntheticFault.NONE,delay_ms=0):
        if synthetic_mode is not True or type(fault) is not SyntheticFault or not integer(delay_ms,0,1000):
            raise ProcessGroundedDenied()
        self._lock=Lock();self._owner=None;self._session=None;self._worker=None
        self._closed=False;self._calls=0;self._fault=fault;self._delay=delay_ms
        self._outer=None;self._outer_identity=None;self._request=None

    @property
    def calls(self):
        with self._lock:return self._calls

    @staticmethod
    def _background():
        if current_thread() is main_thread():raise ProcessGroundedDenied()
        try:asyncio.get_running_loop()
        except RuntimeError:return
        raise ProcessGroundedDenied()

    def _owned(self):
        self._background()
        if current_thread() is not self._owner:raise ProcessGroundedDenied()

    @staticmethod
    def _context(identity):
        return ProcessContext(hashlib.sha256(identity.session_id.encode('ascii')).hexdigest(),
                              identity.config_revision,identity.context_revision,identity.epoch)

    def start(self,session,*,user_confirmed=False):
        from ..application.engine_session import EngineSession
        self._background()
        if user_confirmed is not True or type(session) is not EngineSession:raise ProcessGroundedDenied()
        state=session.snapshot()
        if state.closed or state.settings.llm.provider is not self.engine or session._registry.resolve('llm',self.engine) is not self:
            raise ProcessGroundedDenied()
        with self._lock:
            if self._owner is not None or self._closed:raise ProcessGroundedDenied()
            self._owner=current_thread();self._session=session
            self._worker=SyntheticProcessWorker(self._context(state),synthetic_mode=True,
                fault=self._fault,operation=SyntheticOperation.GROUNDED)
            worker=self._worker
        worker.start(user_confirmed=True)
        end=time.monotonic()+3.5
        while time.monotonic()<end:
            view=worker.read()
            if view.ready:return view
            if view.cleanup_confirmed:raise ProcessGroundedDenied()
            time.sleep(.005)
        worker.close();raise ProcessGroundedDenied()

    def read(self):
        with self._lock:worker=self._worker
        return worker.read() if worker else None

    def _bind_generation(self,identity,cancellation,request):
        self._owned()
        with self._lock:
            if self._closed or self._outer is not None or type(identity) is not Identity or type(cancellation) is not Cancellation:
                raise ProcessGroundedDenied()
            if cancellation.cancelled:raise ProcessGroundedDenied()
            if (type(request) is not Request or not valid_request(request)
                    or (request.request_id,request.session_id,request.config_revision,request.context_revision)!=(
                        identity.request_id,identity.session_id,identity.config_revision,identity.context_revision)):
                raise ProcessGroundedDenied()
            self._outer=cancellation;self._outer_identity=identity;self._request=request

    def _release_generation(self,identity,cancellation):
        self._owned()
        with self._lock:
            if self._outer_identity is identity and self._outer is cancellation:
                self._outer=None;self._outer_identity=None;self._request=None

    def generate(self,settings,identity,payload,cancellation):
        self._owned();ticket=None
        with self._lock:
            worker=self._worker;session=self._session;outer=self._outer;bound=self._outer_identity
            closed=self._closed;request=self._request
        try:
            if (closed or worker is None or session is None or type(settings) is not LLMSettings
                    or settings.provider is not self.engine or type(identity) is not Identity or bound!=identity
                    or type(cancellation) is not Cancellation or type(outer) is not Cancellation
                    or outer.cancelled or cancellation.cancelled or not bounded_text(payload,32768)
                    or len(payload.encode('utf-8'))>32768):raise ProcessGroundedDenied()
            if type(request) is not Request:raise ProcessGroundedDenied()
            early,sources=prepare(request)
            if early is not None or payload!=provider_payload(request,sources):raise ProcessGroundedDenied()
            if (request.request_id,request.session_id,request.config_revision,request.context_revision)!=(
                    identity.request_id,identity.session_id,identity.config_revision,identity.context_revision):
                raise ProcessGroundedDenied()
            packet=encode_request(request)
            issued=[]
            def admit():
                active=session._active.get('llm')
                if (outer.cancelled or active is None or active[0] is not identity or active[1] is not cancellation
                        or session.snapshot().settings.llm!=settings or session._registry.resolve('llm',self.engine) is not self):
                    raise ProcessGroundedDenied()
                context=self._context(identity);worker.advance(context,user_confirmed=True)
                issued.append(worker.submit(hashlib.sha256(identity.request_id.encode('ascii')).hexdigest(),packet,
                    expected=context,user_confirmed=True,ttl_ms=2000,delay_ms=self._delay))
                with self._lock:self._calls+=1
            if not session.commit_if_current(identity,cancellation,admit):raise ProcessGroundedDenied()
            ticket=issued[0];cancel_sent=False;end=time.monotonic()+3.5
            while worker.read().busy:
                if outer.cancelled:cancellation.cancel()
                if cancellation.cancelled and not cancel_sent:
                    try:worker.cancel(ticket,user_confirmed=True)
                    except ProcessWorkerDenied:pass
                    cancel_sent=True
                if time.monotonic()>=end:
                    worker.close();raise ProcessGroundedDenied()
                time.sleep(.005)
            outcomes=worker.drain_results()
            if (len(outcomes)!=1 or outcomes[0].ticket is not ticket or outcomes[0].status!='completed'
                    or outer.cancelled or cancellation.cancelled or time.monotonic_ns()>=ticket.deadline_ns):
                raise ProcessGroundedDenied()
            response=outcomes[0].response
            validate_response(request,response)
            if outer.cancelled or cancellation.cancelled or time.monotonic_ns()>=ticket.deadline_ns:
                raise ProcessGroundedDenied()
            return LLMReply(ProviderInfo(settings.provider,settings.model,settings.revision,settings.device,
                actual_device='simulated',simulated=True),response.decode('utf-8'))
        except Exception:
            if ticket is not None:
                try:worker.cancel(ticket,user_confirmed=True)
                except ProcessWorkerDenied:pass
            raise ProcessGroundedDenied() from None

    def close(self):
        self._owned()
        with self._lock:
            self._closed=True
            if self._outer:self._outer.cancel()
            self._outer=None;self._outer_identity=None;self._request=None;worker=self._worker
        if worker:worker.close()

    def wait_stopped(self,timeout=3):
        self._background()
        if current_thread() is self._owner:raise ProcessGroundedDenied()
        with self._lock:worker=self._worker
        return worker.wait_stopped(timeout) if worker else True
