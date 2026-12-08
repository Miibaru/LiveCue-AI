"""Bounded synthetic PCM stream only; NOT a capture/auth/STT interface.

Caller must separately enforce current registry/session/capture permissions.
No background consumer, file IO, microphone, socket or inference is present.
"""
from collections import deque
from dataclasses import dataclass,field
import hashlib
from threading import RLock

from ..domain.engines import identifier
from ..providers.contracts import Cancellation
from ..security.device_audio import DeviceAudioFrame,SAMPLE_COUNT


class SyntheticAudioDenied(ValueError):
    def __init__(self):super().__init__('synthetic_audio_not_accepted')


@dataclass(frozen=True)
class SyntheticStreamLease:
    session_id:str=field(repr=False)
    stream_id:str=field(repr=False)


@dataclass(frozen=True)
class SyntheticAudioReceipt:
    disposition:str='buffered_synthetic_only'


@dataclass(frozen=True)
class SyntheticAudioStatus:
    active:bool
    queued_frames:int
    queued_samples:int
    next_sample:int|None
    reason:str
    streams_started:int


class SyntheticAudioBuffer:
    MAX_QUEUED_FRAMES=50
    MAX_STREAM_FRAMES=4096
    MAX_STREAM_STARTS=64

    def __init__(self,session_id):
        if not identifier(session_id,64):raise SyntheticAudioDenied()
        self._session_id=session_id;self._lock=RLock();self._queue=deque();self._lease=None
        self._closed=False;self._reason='not_started';self._streams=set();self._seen=set()
        self._binding=None;self._next=None;self._last_sequence=0;self._receipt=None

    @staticmethod
    def _valid(frame):
        if type(frame) is not DeviceAudioFrame:raise SyntheticAudioDenied()
        try:frame.__post_init__()
        except Exception:raise SyntheticAudioDenied() from None

    @staticmethod
    def _frame_binding(frame):
        return (frame.connection_id,frame.session_id,frame.stream_id,frame.config_revision,frame.context_revision,frame.epoch)

    def _discard(self,reason):
        self._queue.clear();self._lease=None;self._binding=None;self._next=None
        self._seen.clear();self._receipt=None;self._last_sequence=0;self._reason=reason

    def start_synthetic(self,first_frame,*,user_confirmed=False):
        self._valid(first_frame)
        with self._lock:
            if (user_confirmed is not True or self._closed or self._lease is not None
                    or first_frame.session_id!=self._session_id or first_frame.stream_id in self._streams
                    or len(self._streams)>=self.MAX_STREAM_STARTS):raise SyntheticAudioDenied()
            lease=SyntheticStreamLease(self._session_id,first_frame.stream_id)
            self._streams.add(first_frame.stream_id);self._seen.clear();self._receipt=None
            self._binding=self._frame_binding(first_frame);self._next=first_frame.start_sample
            self._last_sequence=0;self._lease=lease;self._reason='active_synthetic_only'
            return lease

    def _owned(self,lease):
        if type(lease) is not SyntheticStreamLease or lease is not self._lease or self._closed:raise SyntheticAudioDenied()

    def _not_cancelled(self,cancellation):
        try:valid=type(cancellation) is Cancellation and not cancellation.cancelled
        except Exception:valid=False
        if not valid:self._discard('cancelled');raise SyntheticAudioDenied()

    def push_synthetic(self,lease,frame,cancellation):
        with self._lock:
            self._owned(lease);self._not_cancelled(cancellation)
            try:self._valid(frame)
            except SyntheticAudioDenied:self._discard('invalid_frame');raise
            if self._frame_binding(frame)!=self._binding:
                self._discard('stream_or_revision_changed');raise SyntheticAudioDenied()
            signature=(frame.sequence,frame.request_id,frame.start_sample,hashlib.sha256(frame.pcm16).digest())
            if self._receipt is not None and signature==self._receipt[0]:
                self._not_cancelled(cancellation);return self._receipt[1]
            if frame.start_sample!=self._next or frame.sequence<=self._last_sequence or frame.request_id in self._seen:
                self._discard('gap_or_replay');raise SyntheticAudioDenied()
            if len(self._seen)>=self.MAX_STREAM_FRAMES:
                self._discard('stream_limit');raise SyntheticAudioDenied()
            if len(self._queue)>=self.MAX_QUEUED_FRAMES:
                self._discard('overflow');raise SyntheticAudioDenied()
            self._not_cancelled(cancellation)
            receipt=SyntheticAudioReceipt();self._queue.append(frame)
            self._next=frame.end_sample;self._last_sequence=frame.sequence;self._seen.add(frame.request_id)
            self._receipt=(signature,receipt);return receipt

    def pop_synthetic(self,lease,cancellation):
        with self._lock:
            self._owned(lease);self._not_cancelled(cancellation)
            return self._queue.popleft() if self._queue else None

    def stop_synthetic(self,lease):
        with self._lock:self._owned(lease);self._discard('stopped')

    def close(self):
        with self._lock:self._closed=True;self._discard('closed')

    def status(self):
        with self._lock:
            return SyntheticAudioStatus(self._lease is not None,len(self._queue),len(self._queue)*SAMPLE_COUNT,
                self._next,self._reason,len(self._streams))
