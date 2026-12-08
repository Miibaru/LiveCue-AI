"""Input-source port. Segments are memory-only and bounded."""
from dataclasses import dataclass
from typing import Protocol
import queue,threading,time,math
from ..providers.contracts import AudioSegment
from ..workers.local_engine_wire import pcm_decode,LocalEngineError
@dataclass(frozen=True)
class AudioSourceStatus:
    source_kind:str
    state:str
    level:float
    dropped:int=0
    capture_mode:str='default'
    silent_warning:bool=False
class AudioSource(Protocol):
    source_kind:str
    def start(self,*,user_started:bool=False):...
    def stop(self):...
    def read(self,timeout:float=.05)->AudioSegment|None:...
    def status(self)->AudioSourceStatus:...
class PCMicSource:
    source_kind='pc_mic'
    def __init__(self,engine_getter,*,device=None):
        if not callable(engine_getter):raise ValueError('engine_required')
        self._get=engine_getter;self.device=device;self._engine=None;self._state='off';self._capture_id=None;self._lock=threading.Lock();self.last_segment_ended_at=None;self._last_diagnostics={}
    def inspect_microphone(self):
        from .local_readiness import MicrophoneCheck
        engine=self._get()
        if engine is None:raise LocalEngineError('engine_not_prepared')
        row=engine.request('inspect_microphone',device=self.device)
        name,available,code=row.get('name'),row.get('available'),row.get('code')
        mode=row.get('capture_mode','default')
        if type(mode) is not str or mode not in ('raw','default'):raise LocalEngineError('invalid_microphone_info')
        if (type(name) is not str or not 1<=len(name)<=160 or type(available) is not bool
                or (code is not None if available else code not in ('microphone_missing','microphone_unavailable'))):
            raise LocalEngineError('invalid_microphone_info')
        return MicrophoneCheck(name,available,code,mode)
    def start(self,*,user_started=False):
        if user_started is not True:raise LocalEngineError('microphone_not_started')
        with self._lock:
            if self._state!='off':raise LocalEngineError('microphone_already_started')
            self._state='starting';self._engine=self._get()
            self._last_diagnostics={}
        try:
            if self._engine is None:raise LocalEngineError('engine_not_prepared')
            self._engine.clear_segments();row=self._engine.request('capture_start',user_started=True,device=self.device)
            if row.get('state')!='on':raise LocalEngineError('microphone_failed')
            if row.get('capture_mode','default') not in ('raw','default'):raise LocalEngineError('microphone_failed')
            with self._lock:self._capture_id=self._engine._capture_id;self._state='on'
        except Exception:
            with self._lock:self._state='error'
            raise
    def read(self,timeout=.05):
        if not 0<=timeout<=.2:raise ValueError('bounded_audio_poll_required')
        with self._lock:engine=self._engine;capture_id=self._capture_id;state=self._state
        if state!='on' or engine is None:return None
        try:row=engine.segments.get(timeout=timeout)
        except queue.Empty:return None
        with self._lock:
            if self._state!='on' or self._capture_id!=capture_id or row.get('request_id')!=capture_id:return None
        sequence=row.get('sequence');start=row.get('start_sample')
        ended=row.get('ended_at',time.monotonic())
        self.last_segment_ended_at=ended if type(ended) in (int,float) and math.isfinite(ended) and 0<=time.monotonic()-ended<=60 else time.monotonic()
        if type(sequence) is not int or not 1<=sequence<=4096 or type(start) is not int:raise LocalEngineError('invalid_audio_segment')
        return AudioSegment('mic-'+capture_id+'-'+str(sequence),start,pcm_decode(row.get('pcm')))
    def stop(self):
        self._last_diagnostics=self.diagnostics()
        with self._lock:engine=self._engine;state=self._state;self._state='stopping';self._capture_id=None
        try:
            if engine is not None:
                engine.clear_segments()
                if state in ('on','starting'):engine.request('capture_stop',timeout=3)
        except Exception:
            if engine is not None:engine.abort()
            raise
        finally:
            if engine is not None:engine.clear_segments()
            with self._lock:self._state='off';self._engine=None
    def status(self):
        with self._lock:engine=self._engine;state=self._state
        mic=engine.mic_status() if engine is not None else {}
        if state=='on' and mic.get('state')=='error':state='error'
        mode=mic.get('capture_mode','default')
        if type(mode) is not str or mode not in ('raw','default'):raise LocalEngineError('invalid_capture_mode')
        return AudioSourceStatus(self.source_kind,state,float(mic.get('level',0)) if state=='on' else 0,getattr(engine,'dropped_segments',0),mode,
            state=='on' and mic.get('diagnostics',{}).get('silent_warning_active') is True)
    def diagnostics(self):
        from ..workers.local_input_meter import validated_metrics
        with self._lock:engine=self._engine
        return validated_metrics(engine.mic_status().get('diagnostics')) if engine is not None else dict(self._last_diagnostics)
class FakeAudioSource:
    """Synthetic test source: injection only, no socket/device/process access."""
    source_kind='pc_mic'
    def __init__(self):self._queue=queue.Queue(maxsize=2);self._on=False;self.dropped=0
    def inspect_microphone(self):
        from .local_readiness import MicrophoneCheck
        return MicrophoneCheck('합성 마이크',True)
    def start(self,*,user_started=False):
        if user_started is not True:raise ValueError('explicit_start_required')
        self._on=True
    def feed(self,segment):
        if not self._on or type(segment) is not AudioSegment:raise ValueError('source_not_started')
        try:self._queue.put_nowait(segment)
        except queue.Full:self._queue.get_nowait();self.dropped+=1;self._queue.put_nowait(segment)
    def read(self,timeout=.05):
        if not self._on:return None
        try:return self._queue.get(timeout=timeout)
        except queue.Empty:return None
    def stop(self):
        self._on=False
        while True:
            try:self._queue.get_nowait()
            except queue.Empty:break
    def status(self):return AudioSourceStatus(self.source_kind,'on' if self._on else 'off',.01 if self._on else 0,self.dropped)
