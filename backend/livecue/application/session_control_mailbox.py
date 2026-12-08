"""Bounded trusted-local UI handoff. No Qt, model, storage or network transport.

GUI offers commands/drains metadata only. One dedicated worker executes session
control outside the mailbox lock. STOP supersedes pending controls and prevents
new controls, but cannot forcibly interrupt a running Python/native operation.
"""
from collections import deque
from dataclasses import dataclass,field
from threading import Lock,current_thread

from .engine_session import EngineSession,Snapshot,SessionControl
from ..domain.engines import STTSettings,LLMSettings


class ControlMailboxDenied(ValueError):
    def __init__(self):super().__init__('session_control_not_admitted')


@dataclass(frozen=True)
class ControlTicket:
    sequence:int
    action:SessionControl


@dataclass(frozen=True)
class ControlResult:
    ticket:ControlTicket
    status:str
    code:str
    snapshot:Snapshot|None=field(default=None,repr=False)


@dataclass(frozen=True)
class _Command:
    ticket:ControlTicket
    expected:Snapshot=field(repr=False)
    settings:STTSettings|LLMSettings|None=field(repr=False)


class SessionControlMailbox:
    MAX_PENDING=8
    MAX_ORDINARY_RECORDS=16
    MAX_SEQUENCE=2**63-1

    def __init__(self,session):
        if type(session) is not EngineSession:raise ControlMailboxDenied()
        # Construct before worker/model activity; hot GUI methods never query it.
        self._session=session;self._session_id=session.snapshot().session_id
        self._ui_thread=current_thread();self._worker=None;self._lock=Lock()
        self._queue=deque();self._results=deque();self._active=None;self._sequence=0;self._stop_ticket=None

    def submit(self,action,expected,*,settings=None,user_confirmed=False):
        if (user_confirmed is not True or type(action) is not SessionControl or type(expected) is not Snapshot
                or expected.session_id!=self._session_id
                or action is SessionControl.SET_STT and type(settings) is not STTSettings
                or action is SessionControl.SET_LLM and type(settings) is not LLMSettings
                or action not in (SessionControl.SET_STT,SessionControl.SET_LLM) and settings is not None):
            raise ControlMailboxDenied()
        with self._lock:
            if self._stop_ticket is not None:
                if action is SessionControl.STOP:return self._stop_ticket
                raise ControlMailboxDenied()
            if action is not SessionControl.STOP:
                records=len(self._queue)+len(self._results)+(self._active is not None)
                if (len(self._queue)>=self.MAX_PENDING or records>=self.MAX_ORDINARY_RECORDS
                        or self._sequence>=self.MAX_SEQUENCE-1):raise ControlMailboxDenied()
            if self._sequence>=self.MAX_SEQUENCE:raise ControlMailboxDenied()
            self._sequence+=1;ticket=ControlTicket(self._sequence,action)
            if action is SessionControl.STOP:
                self._stop_ticket=ticket
                while self._queue:
                    old=self._queue.popleft()
                    self._results.append(ControlResult(old.ticket,'discarded','superseded_by_stop'))
            self._queue.append(_Command(ticket,expected,settings))
            return ticket

    def execute_next(self):
        worker=current_thread()
        with self._lock:
            if worker is self._ui_thread or self._worker is not None and self._worker is not worker or self._active is not None:
                raise ControlMailboxDenied()
            self._worker=worker
            if not self._queue:return None
            command=self._queue.popleft();self._active=command
        try:
            state=self._session.apply_control(command.ticket.action,expected=command.expected,settings=command.settings)
            result=ControlResult(command.ticket,'completed','session_control_applied',state)
        except ValueError:
            result=ControlResult(command.ticket,'rejected','stale_or_invalid_session_control')
        except Exception:
            result=ControlResult(command.ticket,'error','session_control_failed')
        with self._lock:
            self._active=None;self._results.append(result)
        return result.ticket

    def drain_results(self):
        with self._lock:
            results=tuple(self._results);self._results.clear();return results

    @property
    def pending_count(self):
        with self._lock:return len(self._queue)

    @property
    def stop_requested(self):
        with self._lock:return self._stop_ticket is not None
