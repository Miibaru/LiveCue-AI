"""Explicit SDK-free PCM fixture requests on one bounded worker.

UI admission touches cached metadata only. PCM bytes are created on the worker,
never supplied by a microphone/file/wire. This owner is terminal after an active
cancel/context invalidation; it never silently restarts a process or session.
"""
from collections import deque
from dataclasses import dataclass,field
import math
from threading import Event,Lock,Thread,current_thread
import time
from uuid import uuid4
from .engine_session import Snapshot
from .stt_workflow import SyntheticSTTWorkflow,STTHandoffReceipt
from ..domain.engines import STTEngine
from ..providers.contracts import AudioSegment,Cancellation

class STTDemoDenied(ValueError):
    def __init__(self):super().__init__('synthetic_stt_demo_unavailable')

@dataclass(frozen=True)
class STTDemoTicket:
    sequence:int

@dataclass(frozen=True)
class STTDemoOutcome:
    ticket:STTDemoTicket
    status:str
    disposition:str
    segment_id:str|None=None
    snapshot:Snapshot|None=field(default=None,repr=False)

@dataclass(frozen=True)
class STTDemoView:
    started:bool
    alive:bool
    ready:bool
    busy:bool
    closing:bool
    exited:bool
    cleanup_confirmed:bool
    error_code:str|None
    latest:STTDemoOutcome|None=None

@dataclass(frozen=True)
class _Request:
    ticket:STTDemoTicket
    expected:Snapshot=field(repr=False)
    cancellation:Cancellation=field(repr=False)
    request_id:str
    segment_id:str

class SyntheticSTTDemoWorker:
    MAX_RECORDS=8
    MAX_REQUESTS=4096
    def __init__(self,bridge,*,synthetic_confirmed=False):
        if type(bridge) is not SyntheticSTTWorkflow or synthetic_confirmed is not True:raise STTDemoDenied()
        self.bridge=bridge;self.session=bridge._session;self._ui=current_thread();self._lock=Lock();self._wake=Event()
        self._thread=None;self._started=False;self._closing=False;self._ready=False;self._exited=False;self._cleanup=False
        self._error=None;self._pending=None;self._active=None;self._latest=None;self._results=deque();self._sequence=0

    def start(self):
        if current_thread() is not self._ui:raise STTDemoDenied()
        with self._lock:
            if self._started or self._closing:raise STTDemoDenied()
            self._started=True;self._thread=Thread(target=self._run,name='LiveCueSyntheticSTT',daemon=True)
            try:self._thread.start()
            except Exception:
                self._closing=True;self._exited=True;self._error='stt_demo_thread_start_failed'
                self.bridge.close();raise STTDemoDenied() from None

    def post(self,expected,*,user_confirmed=False):
        if current_thread() is not self._ui or user_confirmed is not True or type(expected) is not Snapshot:raise STTDemoDenied()
        with self._lock:
            if (not self._started or not self._ready or self._closing or self._exited or self._error is not None
                    or self._thread is None or not self._thread.is_alive() or self._pending is not None or self._active is not None
                    or len(self._results)>=self.MAX_RECORDS or self._sequence>=self.MAX_REQUESTS or expected.closed or expected.paused
                    or expected.settings.stt.provider is not STTEngine.OPENVINO_WHISPER):raise STTDemoDenied()
            self._sequence+=1;ticket=STTDemoTicket(self._sequence);name=uuid4().hex
            self._pending=_Request(ticket,expected,Cancellation(time.monotonic()+5,time.monotonic),'demo-'+name,'demo-'+name)
            self._wake.set();return ticket

    def _record(self,outcome):
        self._latest=outcome;self._results.append(outcome)

    def cancel(self,ticket=None,*,close=False):
        """Signal only. A committed handoff cannot be retroactively unconfirmed."""
        with self._lock:
            request=self._pending or self._active
            if ticket is not None and (request is None or request.ticket is not ticket):return False
            changed=request is not None
            if self._pending is not None:
                r=self._pending;r.cancellation.cancel();self._pending=None
                self._record(STTDemoOutcome(r.ticket,'discarded','cancelled'))
            if self._active is not None:
                self._active.cancellation.cancel();close=True
            if close:
                self._closing=True;self._ready=False;self.bridge.close()
                if not self._started:self._exited=True
            self._wake.set();return changed

    def read(self):
        with self._lock:
            alive=self._thread is not None and self._thread.is_alive()
            return STTDemoView(self._started,alive,self._ready and not self._closing and self._error is None,
                self._pending is not None or self._active is not None,self._closing,self._exited,self._cleanup,self._error,self._latest)

    def drain_results(self):
        if current_thread() is not self._ui:raise STTDemoDenied()
        with self._lock:values=tuple(self._results);self._results.clear();return values

    def wait_stopped(self,timeout=3):
        if (current_thread() is self._ui or current_thread() is self._thread or type(timeout) not in (int,float)
                or not math.isfinite(timeout) or not 0<=timeout<=15):raise STTDemoDenied()
        with self._lock:thread=self._thread;started=self._started
        if thread is not None and thread.ident is not None:thread.join(timeout)
        if not started or thread is None or thread.ident is None:
            clean=self.bridge._provider.wait_closed(max(.001,timeout))
            with self._lock:self._cleanup=clean and self.bridge._provider.status()['native'].get('cleanup_verified') is True
        with self._lock:return self._exited and self._cleanup and (thread is None or not thread.is_alive())

    def _run(self):
        try:
            with self._lock:self._ready=not self._closing
            while True:
                self._wake.wait(.05);self._wake.clear()
                status=self.bridge._provider.status();closed=self.session.snapshot().closed
                with self._lock:
                    if status['stopped'] or closed:self._closing=True;self._ready=False
                    if self._closing:return
                    request=self._pending
                    if request is None:continue
                    self._pending=None;self._active=request
                receipt=None
                try:
                    if request.cancellation.cancelled:raise STTDemoDenied()
                    # Fixed 100 ms PCM16LE fixture. No caller/file/microphone input.
                    segment=AudioSegment(request.segment_id,0,b'\x01\x00'*1600)
                    ticket=self.bridge.begin(request.request_id,segment,request.expected,user_confirmed=True)
                    receipt=self.bridge.consume(ticket,request.cancellation)
                    if type(receipt) is not STTHandoffReceipt:raise STTDemoDenied()
                    outcome=STTDemoOutcome(request.ticket,'completed',receipt.disposition,receipt.segment_id,receipt.snapshot)
                except Exception:
                    outcome=STTDemoOutcome(request.ticket,'discarded','cancelled_or_stale')
                    with self._lock:self._closing=True;self._ready=False
                # Receipt proves the final workflow transaction already committed;
                # cancellation afterwards cannot retract an accepted transcript.
                with self._lock:self._record(outcome);self._active=None
        except BaseException:
            with self._lock:self._error='stt_demo_worker_failed';self._closing=True
        finally:
            self.bridge.close();clean=False
            try:clean=self.bridge._provider.wait_closed(10) and self.bridge._provider.status()['native'].get('cleanup_verified') is True
            except Exception:pass
            with self._lock:
                for request in (self._pending,self._active):
                    if request is not None:
                        request.cancellation.cancel();self._record(STTDemoOutcome(request.ticket,'discarded','worker_exited'))
                self._pending=self._active=None;self._ready=False;self._closing=True;self._exited=True;self._cleanup=clean
                if not clean:self._error='stt_demo_cleanup_unconfirmed'
