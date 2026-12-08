"""Presentation-only automatic generation cadence. Pure accounting, no I/O or text.

Chapter 102 keeps automatic generation deliberately rare: one request per 60 second
interval, at most five per session, only after a new confirmed transcript, and only
when the token budget still has room for a card. A skipped attempt is never retried
for the same transcript. Everything here is clock-injected so tests use a fake clock.
"""
from dataclasses import dataclass
import threading,time


class AutoGenerationDenied(ValueError):pass


@dataclass(frozen=True)
class AutoClaim:
    """One issued automatic request. Text never enters this object."""
    claim_id:int
    transcript_start:float
    ended:float
    responded:float

    def __repr__(self):return f'AutoClaim({self.claim_id})'


@dataclass(frozen=True)
class AutoGenerationSummary:
    automatic:int
    skipped:int
    reasons:tuple
    cancelled:int
    discarded:int

    def reason_text(self):
        names={'usage':'한도 부족','limit':'공급자 한도','transport':'연결 실패','hold':'보류',
               'session_limit':'세션 상한','denied':'요청 거부'}
        return ', '.join(f'{names.get(reason,reason)} {count}' for reason,count in self.reasons)


class AutoGenerationGate:
    MIN_INTERVAL_SECONDS=60.
    MAX_PER_SESSION=5
    MIN_TOKENS=4000
    def __init__(self,clock=time.monotonic):
        if not callable(clock):raise AutoGenerationDenied('invalid_auto_generation_clock')
        self.clock=clock;self._lock=threading.RLock()
        self._enabled=False;self._pending=None;self._new=None
        self._issued=0;self._automatic=0;self._last_at=None
        self._skips={};self._cancelled=0;self._discarded=0;self._sequence=0
    def __repr__(self):return 'AutoGenerationGate(<redacted>)'
    @property
    def enabled(self):
        with self._lock:return self._enabled
    def set_enabled(self,enabled):
        if type(enabled) is not bool:raise AutoGenerationDenied('invalid_auto_generation')
        with self._lock:
            self._enabled=enabled
            if not enabled and self._pending is not None:self._pending=None;self._cancelled+=1
    def reset(self):
        """New user session or mode choice. The 60s cadence survives on purpose."""
        with self._lock:
            self._pending=None;self._new=None
            self._issued=0;self._automatic=0
            self._skips={};self._cancelled=0;self._discarded=0
    def transcript(self,start,ended,responded):
        for value in (start,ended,responded):
            if type(value) not in (int,float) or value!=value or value<0 or value==float('inf'):
                raise AutoGenerationDenied('invalid_auto_generation_clock')
        with self._lock:self._new=(float(start),float(ended),float(responded))
    def claim(self,*,busy=False,usage_ready=True):
        """Return `(claim, reason)`. `interval`/`stt_busy` defer without consuming."""
        if type(busy) is not bool or type(usage_ready) is not bool:raise AutoGenerationDenied('invalid_auto_generation')
        with self._lock:
            if not self._enabled or self._pending is not None or self._new is None:return None,None
            if busy:return None,'stt_busy'
            now=self.clock()
            if type(now) not in (int,float):raise AutoGenerationDenied('invalid_auto_generation_clock')
            if self._last_at is not None and now-self._last_at<self.MIN_INTERVAL_SECONDS:return None,'interval'
            if self._issued>=self.MAX_PER_SESSION:
                self._new=None;self._skip('session_limit');return None,'session_limit'
            if usage_ready is not True:
                self._new=None;self._skip('usage');return None,'usage'
            self._sequence+=1;claim=AutoClaim(self._sequence,self._new[0],self._new[1],self._new[2])
            self._new=None;self._pending=claim;self._issued+=1;self._last_at=now
            return claim,None
    def _skip(self,reason):self._skips[reason]=self._skips.get(reason,0)+1
    def finished(self,status,reason=None):
        """Report the issued request's outcome. A non-pending result is discarded."""
        with self._lock:
            if self._pending is None:self._discarded+=1;return False
            self._pending=None
            if status=='completed':self._automatic+=1;return True
            self._skip(reason if reason is not None else 'hold');return True
    def denied(self):
        with self._lock:
            if self._pending is None:return False
            self._pending=None;self._skip('denied');return True
    def cancel(self):
        with self._lock:
            if self._pending is None:return False
            self._pending=None;self._cancelled+=1;return True
    def summary(self):
        with self._lock:
            return AutoGenerationSummary(self._automatic,sum(self._skips.values()),
                tuple(sorted(self._skips.items())),self._cancelled,self._discarded)
    def discard_context(self):
        """Forget deferred speech after exclusion, preserving cadence and budget accounting."""
        with self._lock:
            self._new=None
            self.cancel()
