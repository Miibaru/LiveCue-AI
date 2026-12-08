"""Worker-only synthetic ingress: current audio permission/session fences.

No microphone, model, file IO, background timer or transport is started.
The owning worker must poll regularly; status alone is not live capture proof.
Lock order: ingress -> message gate -> registry -> session -> buffer.
"""
from dataclasses import dataclass
import math
from threading import RLock
import time

from .engine_session import EngineSession,Snapshot
from .synthetic_audio_buffer import SyntheticAudioBuffer,SyntheticAudioStatus
from ..security.device_audio import DeviceAudioFrame,decode_device_audio
from ..security.device_messages import OfflineMessageGate
from ..security.pairing import PairingRegistry,DeviceScope
from ..providers.contracts import Cancellation


class OfflineAudioDenied(ValueError):
    def __init__(self):super().__init__('offline_audio_not_admitted')


@dataclass(frozen=True)
class OfflineAudioStatus:
    active:bool
    buffer:SyntheticAudioStatus
    reason:str


class OfflineAudioIngress:
    INPUT_TIMEOUT_SECONDS=10.0

    def __init__(self,session,registry,*,clock=time.monotonic):
        if type(session) is not EngineSession or type(registry) is not PairingRegistry or not callable(clock):raise OfflineAudioDenied()
        self._session=session;self._registry=registry;self._session_id=session.snapshot().session_id
        self._buffer=SyntheticAudioBuffer(self._session_id);self._lock=RLock();self._clock=clock
        self._last_clock=None;self._last_input=None;self._active=None;self._closed=False;self._reason='not_started'

    def _discard(self,reason):
        if self._active is not None and self._buffer.status().active:
            try:self._buffer.stop_synthetic(self._active[2])
            except Exception:self._buffer.close();self._closed=True
        self._active=None;self._last_input=None;self._reason=reason

    def _now(self):
        try:
            value=self._clock()
            if (type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=1e12
                    or self._last_clock is not None and value<self._last_clock):raise ValueError()
        except Exception:
            self._discard('clock_invalid');self._closed=True;raise OfflineAudioDenied() from None
        self._last_clock=value;return value

    def _timely(self):
        now=self._now()
        if self._last_input is None or now-self._last_input>=self.INPUT_TIMEOUT_SECONDS:
            self._discard('input_timeout');raise OfflineAudioDenied()
        return now

    def _gate(self,gate):
        if (type(gate) is not OfflineMessageGate or gate._registry is not self._registry
                or gate._session_id!=self._session_id):raise OfflineAudioDenied()

    def start_synthetic(self,gate,first_frame,expected,cancellation,*,user_confirmed=False):
        self._gate(gate)
        if (type(first_frame) is not DeviceAudioFrame or type(expected) is not Snapshot or type(cancellation) is not Cancellation
                or user_confirmed is not True or expected.paused or expected.closed or expected.session_id!=self._session_id
                or first_frame.connection_id!=gate._connection.connection_id or first_frame.session_id!=self._session_id
                or (first_frame.config_revision,first_frame.context_revision,first_frame.epoch)!=
                    (expected.config_revision,expected.context_revision,expected.epoch)):raise OfflineAudioDenied()
        with self._lock:
            if self._closed or self._active is not None:raise OfflineAudioDenied()
            try:
                def consume(decision,guard):
                    def start():
                        now=self._now()
                        if not guard() or cancellation.cancelled:raise OfflineAudioDenied()
                        lease=self._buffer.start_synthetic(first_frame,user_confirmed=True)
                        self._active=(gate,expected,lease);self._last_input=now;self._reason='active_synthetic_only'
                    if not self._session.commit_local_if_current(expected,cancellation,start):raise OfflineAudioDenied()
                gate.with_current_access(DeviceScope.AUDIO,cancellation,consume)
            except Exception:
                if self._active is not None:self._discard('start_not_confirmed')
                raise OfflineAudioDenied() from None
            return self.status()

    def _run(self,gate,cancellation,work,message=None):
        self._gate(gate)
        if self._closed or self._active is None or gate is not self._active[0]:raise OfflineAudioDenied()
        try:
            if type(cancellation) is not Cancellation:raise OfflineAudioDenied()
            self._timely();result=[];expected=self._active[1]
            def consume(decision,guard):
                def commit():
                    now=self._timely()
                    if not guard() or cancellation.cancelled:raise OfflineAudioDenied()
                    result.append(work(now))
                if not self._session.commit_local_if_current(expected,cancellation,commit):raise OfflineAudioDenied()
            if message is None:gate.with_current_access(DeviceScope.AUDIO,cancellation,consume)
            else:gate.with_message_access(message,cancellation,lambda ack,decision,guard:consume(decision,guard))
            return result[0]
        except Exception:
            if self._active is not None:self._discard('audio_permission_or_session_unavailable')
            raise OfflineAudioDenied() from None

    def push_synthetic(self,gate,wire,cancellation):
        # Bounded parsing before the locks. Invalid unauthenticated syntax alone
        # must not be able to stop another active stream.
        try:decoded=decode_device_audio(wire)
        except Exception:raise OfflineAudioDenied() from None
        with self._lock:
            def push(now):
                previous=self._buffer.status().next_sample
                receipt=self._buffer.push_synthetic(self._active[2],decoded.frame,cancellation)
                if self._buffer.status().next_sample!=previous:self._last_input=now
                return receipt
            return self._run(gate,cancellation,push,decoded.message)

    def pop_synthetic(self,gate,cancellation):
        with self._lock:
            return self._run(gate,cancellation,lambda now:self._buffer.pop_synthetic(self._active[2],cancellation))

    def poll_synthetic(self,cancellation):
        with self._lock:
            if self._active is not None:
                try:self._run(self._active[0],cancellation,lambda now:None)
                except OfflineAudioDenied:pass
            return self.status()

    def stop_synthetic(self):
        with self._lock:self._discard('stopped')

    def close(self):
        with self._lock:
            self._discard('closed');self._closed=True;self._buffer.close()

    def status(self):
        with self._lock:return OfflineAudioStatus(self._active is not None,self._buffer.status(),self._reason)
