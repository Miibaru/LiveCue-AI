"""Worker-only current-session bridge to the fixed synthetic hash child.

No real LLM reply, grounding draft, provider call, SDK or GUI binding is issued.
"""
from dataclasses import dataclass, field
import asyncio
import hashlib
from threading import Lock, current_thread, main_thread
import time
from .engine_session import EngineSession, Snapshot
from ..domain.engines import identifier
from ..providers.contracts import Cancellation, Identity
from ..workers.process_protocol import ProcessContext, MAX_PAYLOAD, integer
from ..workers.synthetic_process import SyntheticProcessWorker, SyntheticFault, ProcessWorkerDenied


class SessionProcessDenied(ValueError):
    def __init__(self):super().__init__('session_synthetic_process_unavailable')


@dataclass(frozen=True)
class SessionProcessReceipt:
    status: str
    code: str
    identity: Identity | None = None


@dataclass(frozen=True)
class SyntheticHash:
    identity: Identity
    digest: str = field(repr=False)
    size: int = 0
    simulated: bool = True


def _context(state):
    # Domain IDs can contain . : -; wire IDs are deliberately narrower.
    return ProcessContext(hashlib.sha256(state.session_id.encode('ascii')).hexdigest(),
                          state.config_revision,state.context_revision,state.epoch)


class SessionSyntheticProcess:
    def __init__(self, session, *, synthetic_mode=False, fault=SyntheticFault.NONE):
        if type(session) is not EngineSession or synthetic_mode is not True or type(fault) is not SyntheticFault:
            raise SessionProcessDenied()
        self._session=session;self._fault=fault;self._worker=None;self._owner=None
        self._lock=Lock();self._closed=False;self._issued=None;self._retained=None

    @staticmethod
    def _background():
        if current_thread() is main_thread():raise SessionProcessDenied()
        try:asyncio.get_running_loop()
        except RuntimeError:return
        raise SessionProcessDenied()

    def _owned(self):
        self._background()
        if self._owner is not current_thread():raise SessionProcessDenied()

    def start(self, *, user_confirmed=False):
        self._background()
        if user_confirmed is not True:raise SessionProcessDenied()
        with self._lock:
            if self._closed or self._owner is not None:raise SessionProcessDenied()
            state=self._session.snapshot()
            if state.closed:raise SessionProcessDenied()
            worker=SyntheticProcessWorker(_context(state),synthetic_mode=True,fault=self._fault)
            self._owner=current_thread();self._worker=worker
        worker.start(user_confirmed=True)
        end=time.monotonic()+3.5
        while time.monotonic()<end:
            view=worker.read()
            if view.ready:return view
            if view.cleanup_confirmed:raise SessionProcessDenied()
            time.sleep(.005)
        worker.close()
        raise SessionProcessDenied()

    def read(self):
        # Read cached worker metadata only; never query the session from UI.
        with self._lock:worker=self._worker
        return worker.read() if worker else None

    def run(self, request_id, payload, *, expected, cancellation, user_confirmed=False, ttl_ms=1000, delay_ms=0):
        self._owned()
        if (user_confirmed is not True or not identifier(request_id,64) or type(payload) is not bytes
                or len(payload)>MAX_PAYLOAD or type(expected) is not Snapshot or type(cancellation) is not Cancellation
                or not integer(ttl_ms,1,3000) or not integer(delay_ms,0,1000)):
            raise SessionProcessDenied()
        with self._lock:
            if self._closed or self._worker is None:raise SessionProcessDenied()
            worker=self._worker
            self._issued=None;self._retained=None
        token=Cancellation(time.monotonic()+ttl_ms/1000,time.monotonic)
        identity=ticket=None
        try:
            if cancellation.cancelled:raise SessionProcessDenied()
            def admit(issued_identity):
                if cancellation.cancelled:raise SessionProcessDenied()
                context=_context(issued_identity)
                worker.advance(context,user_confirmed=True)
                return worker.submit(hashlib.sha256(request_id.encode('ascii')).hexdigest(),payload,
                    expected=context,user_confirmed=True,ttl_ms=ttl_ms,delay_ms=delay_ms)
            identity,ticket=self._session._reserve_local_process_probe(request_id,expected,token,admit)
            cancel_sent=False
            end=time.monotonic()+4
            while True:
                view=worker.read()
                if not view.busy:break
                if cancellation.cancelled:token.cancel()
                if token.cancelled and not cancel_sent:
                    try:worker.cancel(ticket,user_confirmed=True)
                    except ProcessWorkerDenied:pass
                    cancel_sent=True
                if time.monotonic()>=end:
                    token.cancel();worker.close();raise SessionProcessDenied()
                time.sleep(.005)
            outcomes=worker.drain_results()
            if len(outcomes)!=1 or outcomes[0].ticket is not ticket:raise SessionProcessDenied()
            outcome=outcomes[0]
            if cancellation.cancelled:token.cancel()
            if outcome.status!='completed':
                return SessionProcessReceipt('discarded' if token.cancelled or outcome.status=='discarded' else 'failed',outcome.code,identity)
            receipt=SessionProcessReceipt('completed','synthetic_hash_ready',identity)
            def retain():
                if cancellation.cancelled:raise SessionProcessDenied()
                with self._lock:
                    self._issued=receipt
                    self._retained=(outcome,token,cancellation)
            if not self._session.commit_if_current(identity,token,retain):
                return SessionProcessReceipt('discarded','cancelled_or_stale',identity)
            return receipt
        except Exception:
            token.cancel()
            if ticket is not None:
                try:worker.cancel(ticket,user_confirmed=True)
                except ProcessWorkerDenied:pass
            return SessionProcessReceipt('rejected','session_synthetic_process_unavailable',identity)
        finally:
            if identity is not None:self._session._release_local_process_probe(identity,token)

    def consume(self, receipt, *, user_confirmed=False):
        self._owned()
        if user_confirmed is not True:raise SessionProcessDenied()
        with self._lock:
            if self._closed or receipt is not self._issued or self._retained is None:raise SessionProcessDenied()
            outcome,token,external=self._retained
            self._issued=None;self._retained=None
        if external.cancelled or time.monotonic_ns()>=outcome.ticket.deadline_ns:
            token.cancel();raise SessionProcessDenied()
        selected=[]
        def commit():
            if external.cancelled:raise SessionProcessDenied()
            selected.append(SyntheticHash(receipt.identity,outcome.digest,outcome.size))
        if not self._session.commit_if_current(receipt.identity,token,commit):raise SessionProcessDenied()
        return selected[0]

    def discard(self, receipt, *, user_confirmed=False):
        self._owned()
        with self._lock:
            if user_confirmed is not True or receipt is not self._issued or self._retained is None:
                raise SessionProcessDenied()
            self._retained[1].cancel();self._issued=None;self._retained=None

    def close(self):
        self._owned()
        with self._lock:
            self._closed=True
            if self._retained:self._retained[1].cancel()
            self._issued=None;self._retained=None;worker=self._worker
        if worker:worker.close()

    def wait_stopped(self, timeout=3):
        self._background()
        if current_thread() is self._owner:raise SessionProcessDenied()
        with self._lock:worker=self._worker
        return worker.wait_stopped(timeout) if worker else True
