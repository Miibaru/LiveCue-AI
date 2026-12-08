"""Bounded experience edit admission/cache over the existing desktop worker."""
from collections import deque
from dataclasses import dataclass,field
from threading import Lock,current_thread
import time
from .experience_editor import ExperienceEditor,ExperienceEditDenied,validate_experience_command
from .engine_session import Snapshot
from ..providers.contracts import Cancellation


@dataclass(frozen=True)
class ExperienceEditTicket:
    sequence:int


@dataclass(frozen=True)
class ExperienceEditOutcome:
    ticket:ExperienceEditTicket
    status:str
    code:str


@dataclass(frozen=True)
class _Request:
    ticket:ExperienceEditTicket
    command:object=field(repr=False)
    expected:Snapshot=field(repr=False)
    cancellation:Cancellation=field(repr=False)


class ExperienceEditChannel:
    MAX_PENDING=2
    MAX_RECORDS=8

    def __init__(self,editor):
        if type(editor) is not ExperienceEditor:raise ExperienceEditDenied()
        self.editor=editor;self._ui=current_thread();self._worker=None;self._lock=Lock()
        self._pending=deque();self._results=deque();self._active=None;self._catalog=None
        self._sequence=0;self._closed=False

    @property
    def busy(self):
        with self._lock:return bool(self._pending or self._active is not None)

    def post(self,command,expected):
        if current_thread() is not self._ui or type(expected) is not Snapshot:raise ExperienceEditDenied()
        validate_experience_command(command)
        with self._lock:
            if (self._closed or self._catalog is None or self._catalog.expected!=expected or
                    len(self._pending)>=self.MAX_PENDING or
                    len(self._pending)+len(self._results)+(self._active is not None)>=self.MAX_RECORDS or
                    self._sequence>=2**63-1):raise ExperienceEditDenied()
            self._sequence+=1;ticket=ExperienceEditTicket(self._sequence)
            self._pending.append(_Request(ticket,command,expected,Cancellation(time.monotonic()+3,time.monotonic)))
            return ticket

    def read(self,expected):
        with self._lock:
            if self._closed or self._pending or self._active is not None or self._catalog is None or self._catalog.expected!=expected:return None
            return self._catalog

    def cancel(self,*,close=False):
        with self._lock:
            while self._pending:
                request=self._pending.popleft();request.cancellation.cancel()
                self._results.append(ExperienceEditOutcome(request.ticket,'discarded','experience_edit_cancelled'))
            if self._active is not None:self._active.cancellation.cancel()
            if close:self._closed=True;self._catalog=None

    def drain_results(self):
        if current_thread() is not self._ui:raise ExperienceEditDenied()
        with self._lock:values=tuple(self._results);self._results.clear();return values

    def _worker_only(self):
        worker=current_thread()
        if worker is self._ui or self._worker is not None and self._worker is not worker:raise ExperienceEditDenied()
        self._worker=worker

    def execute_next(self):
        self._worker_only()
        with self._lock:
            if self._closed or not self._pending:return
            request=self._pending.popleft();self._active=request
        outcome=ExperienceEditOutcome(request.ticket,'error','experience_edit_failed')
        try:
            self.editor.apply(request.command,request.expected,request.cancellation,user_confirmed=True)
            outcome=ExperienceEditOutcome(request.ticket,'completed','experience_edit_applied')
        except Exception:outcome=ExperienceEditOutcome(request.ticket,'rejected','experience_edit_rejected_or_cancelled')
        finally:
            with self._lock:self._results.append(outcome);self._active=None

    def publish(self):
        self._worker_only()
        with self._lock:
            if self._closed:return
        catalog=self.editor.snapshot()
        with self._lock:
            if not self._closed:self._catalog=catalog
