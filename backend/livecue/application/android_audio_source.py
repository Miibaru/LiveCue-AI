"""Memory-only decoded LCUA ingress. No transport, capture, files or threads.

Trusted transport must authenticate/authorize frames BEFORE feed(). A decoded
frame and its claimed IDs alone are not a device/capture authorization.
"""
from collections import deque
import math
import struct
import threading
import time
from uuid import uuid4

from .audio_source import AudioSourceStatus
from .engine_session import Snapshot
from ..providers.contracts import AudioSegment
from ..security.device_audio import DeviceAudioFrame
from ..workers.local_vad import LocalVAD


class AndroidAudioSource:
    source_kind='android'
    MAX_FRAMES=50  # 100ms * 50 = 5 seconds; no separate segment backlog.

    def __init__(self,snapshot_getter,*,session_audio_fence=False):
        if not callable(snapshot_getter):raise ValueError('session_snapshot_required')
        self._get=snapshot_getter;self._session_audio_fence=session_audio_fence;self._lock=threading.RLock();self._queue=deque(maxlen=self.MAX_FRAMES)
        self._state='off';self._bound=None;self._dropped=0;self._gaps=0;self._gap_reason=None;self._replayed=0
        self._reset()

    def _reset(self):
        self._vad=LocalVAD();self._sequence=None;self._end=None;self._stream=None
        self._base=None;self._serial=0;self._capture=uuid4().hex;self._level=0.
        self.last_segment_ended_at=None

    def _discard(self,state='off'):
        self._dropped+=len(self._queue);self._queue.clear();self._reset();self._state=state

    def _current(self):
        current=self._get()
        if type(current) is not Snapshot:raise ValueError('session_snapshot_required')
        changed=current!=self._bound
        if self._session_audio_fence and self._bound is not None:
            changed=(current.session_id,current.config_revision)!=(self._bound.session_id,self._bound.config_revision)
        if self._state=='on' and (changed or current.paused or current.closed):
            self.stop()
        return current

    def _gap(self,reason):
        self._gaps+=1;self._gap_reason=reason;self._gap_stream=self._stream;self._discard('gap')

    def start(self,*,user_started=False):
        with self._lock:
            current=self._current()
            if user_started is not True or current.paused or current.closed:raise ValueError('explicit_running_session_required')
            if self._state=='on':raise ValueError('audio_already_started')
            self._discard();self._bound=current;self._state='on'

    def feed(self,frame):
        """Nonblocking fake/authorized transport handoff; False means discarded.

        Gap/overflow consumes no further PCM until explicit start. No retransmit.
        """
        if type(frame) is not DeviceAudioFrame:raise ValueError('decoded_audio_frame_required')
        frame.__post_init__()
        with self._lock:
            current=self._current()
            if self._state=='gap' and self._session_audio_fence and (frame.connection_id,frame.stream_id)!=self._gap_stream:
                self.start(user_started=True)
            if self._state!='on':self._dropped+=1;return False
            claimed=(frame.session_id,frame.config_revision) if self._session_audio_fence else (frame.session_id,frame.config_revision,frame.context_revision,frame.epoch)
            expected=(current.session_id,current.config_revision) if self._session_audio_fence else (current.session_id,current.config_revision,current.context_revision,current.epoch)
            if claimed!=expected:
                self._dropped+=1;return False
            if self._sequence is not None and frame.sequence<=self._sequence:
                self._dropped+=1;self._replayed+=1;return False
            stream=(frame.connection_id,frame.stream_id)
            if self._stream is not None and stream!=self._stream:
                self._dropped+=1;self._gap('stream_changed');return False
            if self._end is not None and frame.start_sample!=self._end:
                self._dropped+=1;self._gap('discontinuity');return False
            if len(self._queue)>=self.MAX_FRAMES:
                self._dropped+=1;self._gap('overflow');return False
            self._stream=stream;self._sequence=frame.sequence;self._end=frame.end_sample
            self._queue.append(frame);return True

    def read(self,timeout=.05):
        # Bounded polling port; never sleep/block the caller or create a worker.
        if type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0<=timeout<=.2:
            raise ValueError('bounded_audio_poll_required')
        with self._lock:
            self._current()
            if self._state!='on':return None
            while self._queue:
                self._current()
                if self._state!='on':return None
                frame=self._queue.popleft()
                if self._base is None:self._base=frame.start_sample
                samples=struct.unpack('<1600h',frame.pcm16)
                output=None
                for offset in (0,800):
                    self._level,segment=self._vad.feed([x/32768. for x in samples[offset:offset+800]])
                    if segment is not None:
                        start,pcm=segment;self._serial+=1
                        output=AudioSegment('android-'+self._capture+'-'+str(self._serial),self._base+start,pcm)
                if output is not None:
                    # The downstream STT handoff also checks the original session fence.
                    self._current()
                    if self._state!='on':return None
                    self.last_segment_ended_at=time.monotonic()-self._vad.last_end_delay
                    return output
            self._current()
            return None

    def stop(self):
        with self._lock:self._discard();self._bound=None

    def status(self):
        with self._lock:
            self._current()
            return AudioSourceStatus(self.source_kind,self._state,self._level,self._dropped)

    def diagnostics(self):
        with self._lock:
            self._current()
            return dict(queued_frames=len(self._queue),gaps=self._gaps,last_gap=self._gap_reason,dropped_frames=self._dropped,replayed_frames=self._replayed)
