"""Bounded raw-segment queue and 30s upload batch, separate from the 12s port."""
from collections import deque
from dataclasses import dataclass,field
from hashlib import sha256
import math,time
from threading import RLock

from ..providers.contracts import AudioSegment,Identity
from ..domain.engines import identifier

SHORT_SECONDS=1.5
MAX_WAIT_SECONDS=2.
QUESTION_SILENCE_SECONDS=.7
MAX_BATCH_SECONDS=30
MAX_QUEUE_SEGMENTS=8


def session_key(identity):
    if (type(identity) is not Identity or not identifier(identity.session_id,64) or not identifier(identity.request_id,64)
            or any(type(n) is not int or not 1<=n<=2**63-1 for n in
                   (identity.config_revision,identity.context_revision,identity.epoch))):raise ValueError('invalid_audio_identity')
    return (identity.session_id,identity.config_revision,identity.context_revision,identity.epoch)


@dataclass(frozen=True)
class GroqAudioBatch:
    segments:tuple[AudioSegment,...]=field(repr=False)
    def __post_init__(self):
        if (type(self.segments) is not tuple or not 1<=len(self.segments)<=MAX_QUEUE_SEGMENTS
                or any(type(s) is not AudioSegment for s in self.segments)
                or any(a.end_sample>b.start_sample for a,b in zip(self.segments,self.segments[1:]))
                or self.end_sample-self.start_sample>MAX_BATCH_SECONDS*16000):raise ValueError('invalid_audio_batch')
    @property
    def segment_id(self):
        if len(self.segments)==1:return self.segments[0].segment_id
        spans=tuple((s.segment_id,s.start_sample,s.end_sample) for s in self.segments)
        return 'groq-batch-'+sha256(repr(spans).encode('ascii')).hexdigest()[:32]
    @property
    def start_sample(self):return self.segments[0].start_sample
    @property
    def end_sample(self):return self.segments[-1].end_sample
    @property
    def pcm16(self):
        pieces=[];end=self.start_sample
        for segment in self.segments:
            pieces.extend((bytes(2*(segment.start_sample-end)),segment.pcm16));end=segment.end_sample
        return b''.join(pieces)


class GroqAudioQueue:
    def __init__(self,*,clock=time.monotonic):
        self.clock=clock;self._lock=RLock();self._rows=deque();self._key=None;self._active=None
        self.generation=0;self.dropped=0;self.discarded=0;self.limit_notice=None

    def start(self,identity):
        key=session_key(identity)
        with self._lock:
            self._clear();self._key=key;self.limit_notice=None

    def _clear(self):
        self.discarded+=len(self._rows);self._rows.clear();self.generation+=1
        if self._active is not None:self._active.cancel()

    def stop(self):
        with self._lock:self._clear();self._key=None

    pause=stop

    def put(self,segment,identity,*,trailing_silence_seconds=0.):
        if (type(segment) is not AudioSegment or type(trailing_silence_seconds) not in (float,int)
                or not math.isfinite(trailing_silence_seconds) or not 0<=trailing_silence_seconds<=30):
            raise ValueError('invalid_queued_audio')
        key=session_key(identity)
        with self._lock:
            if key!=self._key or self.limit_notice is not None:self.discarded+=1;return False
            if self._rows and segment.start_sample<self._rows[-1][0].end_sample:raise ValueError('audio_overlap')
            if len(self._rows)>=MAX_QUEUE_SEGMENTS:self._rows.popleft();self.dropped+=1
            self._rows.append((segment,identity,self.clock(),trailing_silence_seconds));return True

    @property
    def pending(self):
        with self._lock:return len(self._rows)

    def _ready(self):
        if not self._rows:return None
        first,identity,arrived,silence=self._rows[0];count=1;end=first.end_sample
        immediate=(end-first.start_sample)/16000>=SHORT_SECONDS or silence>=QUESTION_SILENCE_SECONDS
        while not immediate and count<len(self._rows):
            following,_,_,silence=self._rows[count]
            if following.end_sample-first.start_sample>MAX_BATCH_SECONDS*16000:
                immediate=True;break
            end=following.end_sample;count+=1
            immediate=(end-first.start_sample)/16000>=SHORT_SECONDS or silence>=QUESTION_SILENCE_SECONDS
        if not immediate and self.clock()-arrived<MAX_WAIT_SECONDS:return None
        segments=tuple(self._rows.popleft()[0] for _ in range(count))
        return GroqAudioBatch(segments),identity

    def take_ready(self):
        with self._lock:return self._ready()

    def process_next(self,provider,settings,cancellation):
        from .groq_usage import UsageLimitReached
        with self._lock:
            if self._active is not None:raise ValueError('audio_worker_busy')
            row=self._ready()
            if row is None:return None
            batch,identity=row;generation=self.generation;self._active=cancellation
        try:
            reply=provider.transcribe(settings,identity,batch,cancellation)
            with self._lock:
                if generation!=self.generation or cancellation.cancelled:raise ValueError('cancelled_audio')
                try:provider.usage.check(settings.model)
                except UsageLimitReached as error:
                    self.discarded+=len(self._rows);self._rows.clear()
                    self.limit_notice=provider.usage.notice(error)
            return reply
        except UsageLimitReached as error:
            with self._lock:
                if generation==self.generation:
                    self._clear();self.limit_notice=provider.usage.notice(error)
            raise
        except Exception:
            with self._lock:
                if generation==self.generation:self._clear()
            raise
        finally:
            with self._lock:self._active=None
