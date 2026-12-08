"""One optional synthetic generation thread, separate from desktop control.

UI calls only bounded metadata admission/cache/cancellation. No backend read,
join, provider call or implicit session resume occurs on the UI thread.
"""
from collections import deque
from dataclasses import dataclass,field,replace
from threading import Event,Lock,Thread,current_thread
import math
import time
from .engine_session import Snapshot
from .synthetic_generation import SyntheticGeneration,GenerationCommand,GenerationMode,GenerationResult,validate_generation_command
from .local_generation import LocalGeneration
from .groq_generation import GroqGeneration
from ..domain.engines import LLMEngine
from ..providers.contracts import Cancellation,GenerationCause
from ..providers.process_grounded import ProcessGroundedProvider


class GenerationWorkerDenied(ValueError):
    def __init__(self):super().__init__('generation_worker_unavailable')


@dataclass(frozen=True)
class GenerationTicket:
    sequence:int
    mode:GenerationMode


@dataclass(frozen=True)
class GenerationOutcome:
    ticket:GenerationTicket
    status:str
    code:str
    request_id:str|None=None
    cause:GenerationCause|None=None

    def __post_init__(self):
        if self.cause is not None and type(self.cause) is not GenerationCause:
            raise ValueError('invalid_generation_cause')


@dataclass(frozen=True)
class GenerationWorkerView:
    started:bool
    alive:bool
    busy:bool
    closing:bool
    exited:bool
    cleanup_confirmed:bool
    error_code:str|None
    latest:tuple[GenerationOutcome,...]=field(repr=False)
    ready:bool=False
    process_mode:bool=False
    process_status:object|None=field(default=None,repr=False)


@dataclass(frozen=True)
class _Request:
    ticket:GenerationTicket
    command:GenerationCommand=field(repr=False)
    expected:Snapshot=field(repr=False)
    cancellation:Cancellation=field(repr=False)


class SyntheticGenerationWorker:
    MAX_RECORDS=8
    def __init__(self,service):
        if type(service) not in (SyntheticGeneration,LocalGeneration,GroqGeneration):raise GenerationWorkerDenied()
        self.service=service;self._ui=current_thread();self._lock=Lock();self._wake=Event()
        self._thread=None;self._started=False;self._closing=False;self._exited=False;self._cleanup=False
        self._error=None;self._pending=None;self._active=None;self._results=deque();self._latest={};self._sequence=0
        self._process_mode=type(service._provider) is ProcessGroundedProvider
        self._process_status=None;self._ready=False

    def start(self):
        if current_thread() is not self._ui:raise GenerationWorkerDenied()
        with self._lock:
            if self._started or self._closing:raise GenerationWorkerDenied()
            self._started=True;self._thread=Thread(target=self._run,name='LiveCueSyntheticGeneration',daemon=True)
            try:self._thread.start()
            except Exception:
                self._error='generation_worker_start_failed';self._closing=True;self._exited=True;self._cleanup=True
                raise GenerationWorkerDenied() from None

    def post(self,command,expected):
        if current_thread() is not self._ui or type(expected) is not Snapshot:raise GenerationWorkerDenied()
        validate_generation_command(command)
        with self._lock:
            if (not self._started or self._closing or self._exited or self._error is not None or
                    self._thread is None or not self._thread.is_alive() or self._pending is not None or self._active is not None
                    or len(self._results)>=self.MAX_RECORDS or self._sequence>=2**63-1 or expected.closed or expected.paused
                    or expected.settings.llm.provider is not self.service.engine
                    or self._process_mode and not self._can_use_process_locked()):raise GenerationWorkerDenied()
            self._sequence+=1;ticket=GenerationTicket(self._sequence,command.mode)
            self._pending=_Request(ticket,command,expected,Cancellation(time.monotonic()+3,time.monotonic))
            self._wake.set();return ticket

    def _record(self,outcome):
        self._results.append(outcome);self._latest[outcome.ticket.mode]=outcome

    def cancel(self,ticket=None,*,close=False):
        """Metadata only, also callable by the control worker during shutdown.

        An explicit target must be the original issued ticket. With no target,
        trusted controller control/edit/close cancels current work, at most one.
        """
        with self._lock:
            request=self._pending or self._active
            if ticket is not None and (request is None or request.ticket is not ticket):return False
            changed=request is not None
            if self._pending is not None:
                r=self._pending;r.cancellation.cancel();self._pending=None
                self._record(GenerationOutcome(r.ticket,'discarded','generation_cancelled'))
            if self._active is not None:self._active.cancellation.cancel()
            if close:
                self._closing=True
                if not self._started:self._exited=True;self._cleanup=True
            self._wake.set();return changed

    def _can_use_process_locked(self):
        view=self._process_status
        return (self._ready and view is not None and view.ready and view.observed_at>0
                and 0<=time.monotonic()-view.observed_at<=.25 and view.error_code is None)

    def _observe_process(self):
        view=self.service._provider.read()
        with self._lock:self._process_status=view
        return view

    def read(self):
        with self._lock:
            alive=self._thread is not None and self._thread.is_alive()
            process=self._process_status
            if process is not None and not 0<=time.monotonic()-process.observed_at<=.25:
                process=replace(process,ready=False,observation_fresh=False)
            ready=self._ready and (not self._process_mode or self._can_use_process_locked()) and not self._closing and self._error is None
            return GenerationWorkerView(self._started,alive,self._pending is not None or self._active is not None,
                self._closing,self._exited,self._cleanup,self._error,tuple(self._latest.values()),ready,self._process_mode,process)

    def drain_results(self):
        if current_thread() is not self._ui:raise GenerationWorkerDenied()
        with self._lock:values=tuple(self._results);self._results.clear();return values

    def wait_stopped(self,timeout=3):
        if (current_thread() is self._ui or current_thread() is self._thread or type(timeout) not in (int,float)
                or not math.isfinite(timeout) or not 0<=timeout<=3):raise GenerationWorkerDenied()
        with self._lock:thread=self._thread;started=self._started
        if not started:return self._closing
        if thread is None or thread.ident is None:
            with self._lock:return self._exited and self._cleanup
        deadline=time.monotonic()+timeout
        thread.join(timeout)
        if thread.is_alive():return False
        if self._process_mode:
            try:
                stopped=self.service._provider.wait_stopped(max(0,deadline-time.monotonic()))
                observed=self._observe_process()
                clean=stopped and (observed is None or observed.cleanup_confirmed and not observed.supervisor_alive and not observed.child_alive_observed)
            except Exception:clean=False
            with self._lock:
                self._cleanup=clean
                if not clean and self._error is None:self._error='generation_process_shutdown_unconfirmed'
            return clean
        return True

    def _run(self):
        try:
            with self._lock:
                if self._closing:return
            if self._process_mode:
                try:self.service._provider.start(self.service._session,user_confirmed=True)
                except Exception:
                    with self._lock:
                        if not self._closing:self._error='generation_process_start_failed'
                    return
                self._observe_process()
            with self._lock:self._ready=True
            while True:
                self._wake.wait(.05 if self._process_mode else None);self._wake.clear()
                if self._process_mode:
                    observed=self._observe_process()
                    with self._lock:
                        if not self._closing and observed is not None and (observed.error_code is not None or observed.cleanup_confirmed or not observed.supervisor_alive):
                            self._error='generation_process_failed';self._closing=True
                with self._lock:
                    if self._closing:return
                    request=self._pending
                    if request is None:continue
                    self._pending=None;self._active=request
                result=None
                try:
                    result=self.service.run(request.command,request.expected,request.cancellation,user_confirmed=True)
                    if type(result) is not GenerationResult:raise GenerationWorkerDenied()
                    outcome=GenerationOutcome(request.ticket,result.status,result.code,result.request_id,result.cause)
                except Exception:outcome=GenerationOutcome(request.ticket,'rejected','generation_rejected_or_cancelled')
                # This lock is the cancellation versus announced-result boundary.
                with self._lock:
                    discarded=request.cancellation.cancelled or self._closing
                    if not discarded:
                        self._record(outcome);self._active=None
                if discarded:
                    if result is not None and result.status=='completed':
                        if self.service._discard_unpublished(result) is not True:raise GenerationWorkerDenied()
                    with self._lock:
                        self._record(GenerationOutcome(request.ticket,'discarded','generation_cancelled'))
                        self._active=None
        except BaseException:
            with self._lock:self._error='generation_worker_failed';self._closing=True
        finally:
            if self._process_mode:
                try:
                    if self.service._provider.read() is not None:self.service._provider.close()
                    self._observe_process()
                except Exception:
                    with self._lock:
                        if self._error is None:self._error='generation_process_close_failed'
            with self._lock:
                self._ready=False
                for request in (self._pending,self._active):
                    if request is not None:
                        request.cancellation.cancel();self._record(GenerationOutcome(request.ticket,'discarded','generation_worker_exited'))
                self._pending=self._active=None;self._exited=True;self._cleanup=False if self._process_mode else self._error is None
