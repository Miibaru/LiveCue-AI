"""Latest-only simulation status for a future GUI. No capture/transmission IO.

Worker reads the session; GUI reads a bounded cache only. Command ACK snapshots
are never accepted as publications. Runtime activity remains unavailable until
real telemetry is implemented; configured engines do not prove activity.
"""
from dataclasses import dataclass,field
from enum import StrEnum
import math
from threading import Lock,current_thread
import time

from .engine_session import EngineSession,Snapshot
from .session_control_mailbox import SessionControlMailbox
from ..domain.engines import STTSettings,LLMSettings


class DesktopStatusDenied(ValueError):
    def __init__(self):super().__init__('desktop_status_unavailable')


class SessionPhase(StrEnum):
    UNKNOWN='unknown'
    PAUSED='paused'
    RUNNING='running'
    CLOSED='closed'


class RuntimeActivity(StrEnum):
    UNAVAILABLE='unavailable'


@dataclass(frozen=True)
class DesktopStatusView:
    sequence:int
    fresh:bool
    reason:str
    phase:SessionPhase
    stop_requested:bool
    controls_enabled:bool
    expected:Snapshot|None=field(repr=False)
    # Deliberately stale-capable; terminal STOP only, never a current-state ACK.
    stop_expected:Snapshot=field(repr=False)
    configured_stt:STTSettings=field(repr=False)
    configured_llm:LLMSettings=field(repr=False)
    microphone:RuntimeActivity=RuntimeActivity.UNAVAILABLE
    audio_storage:RuntimeActivity=RuntimeActivity.UNAVAILABLE
    external_stt:RuntimeActivity=RuntimeActivity.UNAVAILABLE
    external_llm:RuntimeActivity=RuntimeActivity.UNAVAILABLE

    @property
    def status_text(self):
        if not self.fresh:return '상태 확인 필요'
        if self.stop_requested and self.phase is not SessionPhase.CLOSED:return '중지 요청됨'
        return {SessionPhase.PAUSED:'일시정지',SessionPhase.RUNNING:'세션 진행 중',SessionPhase.CLOSED:'세션 종료'}[self.phase]


class DesktopStatusChannel:
    MAX_SEQUENCE=2**63-1

    def __init__(self,session,commands,*,clock=time.monotonic,max_age=3.0):
        if (type(session) is not EngineSession or type(commands) is not SessionControlMailbox
                or commands._session is not session or commands._ui_thread is not current_thread()
                or not callable(clock) or type(max_age) not in (int,float)
                or not math.isfinite(max_age) or not .05<=max_age<=30):raise DesktopStatusDenied()
        self._session=session;self._commands=commands;self._clock=clock;self._max_age=float(max_age)
        # Compose before backend activity. No hot GUI read touches the session.
        self._initial=session.snapshot();self._ui_thread=current_thread();self._worker=None
        self._lock=Lock();self._snapshot=None;self._published_at=None;self._sequence=0;self._failed=False;self._publishing=False

    def _now(self):
        value=self._clock()
        if type(value) not in (int,float) or not math.isfinite(value) or value<0:raise DesktopStatusDenied()
        return value

    def publish_current(self):
        worker=current_thread()
        with self._lock:
            if (worker is self._ui_thread or self._worker is not None and self._worker is not worker
                    or self._publishing or self._failed):raise DesktopStatusDenied()
            self._worker=worker;self._publishing=True
        try:
            snapshot=self._session.snapshot();now=self._now()
            with self._lock:
                previous=self._snapshot or self._initial
                if (type(snapshot) is not Snapshot or snapshot.session_id!=self._initial.session_id
                        or self._sequence>=self.MAX_SEQUENCE
                        or any(getattr(snapshot,k)<getattr(previous,k) for k in ('config_revision','context_revision','epoch'))
                        or self._published_at is not None and now<self._published_at):raise DesktopStatusDenied()
                self._sequence+=1;self._snapshot=snapshot;self._published_at=now
                return self._sequence
        except Exception:
            with self._lock:self._failed=True
            raise DesktopStatusDenied() from None
        finally:
            with self._lock:self._publishing=False

    def read(self):
        with self._lock:
            snapshot=self._snapshot;published_at=self._published_at;sequence=self._sequence;failed=self._failed
        reason='current';fresh=False
        try:now=self._now()
        except Exception:reason='clock_unavailable'
        else:
            if failed:reason='publisher_failed'
            elif snapshot is None:reason='not_published'
            elif now<published_at:reason='clock_unavailable'
            elif now-published_at>self._max_age:reason='expired'
            else:fresh=True
        last=snapshot or self._initial;stop=self._commands.stop_requested
        phase=(SessionPhase.CLOSED if last.closed else SessionPhase.PAUSED if last.paused else SessionPhase.RUNNING) if fresh else SessionPhase.UNKNOWN
        return DesktopStatusView(sequence,fresh,reason,phase,stop,fresh and not stop and not last.closed,
            snapshot if fresh else None,last,last.settings.stt,last.settings.llm)
