"""One injected 16kHz float segment; no capture device/provider/UI connection.

Serialized feed/take/stop; a future capture adapter must still require user Start.
Own mutable buffers are overwritten. Caller input and VAD transient PCM copies
are not physically zeroized by this collector. No native timeout is provided.
"""
from array import array
from collections import deque
import asyncio,math,threading
from ..workers.local_vad import LocalVAD
from .local_stt_comparison import PCMComparison

class CollectorError(ValueError):pass

class PCMCollector:
    HISTORY_BLOCKS=12
    MAX_BLOCKS=600  # 30s of input, NOT a wall timeout; no automatic new attempt.
    def __init__(self):
        self._lock=threading.RLock();self._vad=LocalVAD()
        self._ring=deque();self._raw=array('f');self._blocks=0
        self._state='collecting';self.reason=None;self._bounds={};self._baseline_start=None
    @property
    def state(self):
        with self._lock:return self._state
    @property
    def bounds(self):
        with self._lock:return dict(self._bounds)
    @staticmethod
    def _wipe(buffer):
        for i in range(len(buffer)):buffer[i]=0
    def _erase(self):
        self._wipe(self._raw);self._raw=array('f')
        for block in (*self._ring,*self._vad.pre,*self._vad.active):self._wipe(block)
        self._ring.clear();self._vad.clear();self._vad.noise.clear()
    def _fail(self,reason):
        self._state='failed';self.reason=reason;self._bounds.clear();self._erase()
    def stop(self):
        with self._lock:
            if self._state not in ('failed','consumed'):self._state='stopped'
            self._erase()
    def feed(self,samples,*,overflow=False):
        with self._lock:
            if self._state!='collecting':return
            if type(overflow) is not bool or overflow:
                self._fail('capture_overflow');return
            if (type(samples) not in (array,list,tuple) or len(samples)!=800 or
                any(type(x) not in (int,float) or not math.isfinite(x) or abs(x)>1 for x in samples)):
                self._fail('invalid_audio_block');return
            block=array('f',samples);self._blocks+=1
            if len(self._ring)==self.HISTORY_BLOCKS:self._wipe(self._ring.popleft())
            self._ring.append(block)
            was_active=bool(self._vad.active)
            # Snapshot the terminal condition before feed clears VAD.active.
            at_cap=was_active and len(self._vad.active)+1>=230
            _,segment=self._vad.feed(block)
            if not was_active and self._vad.active:
                if len(self._ring)!=self.HISTORY_BLOCKS:
                    self._fail('insufficient_history');return
                self._baseline_start=self._vad.cursor-len(self._vad.active)*800
                self._root_start=self._vad.cursor-self.HISTORY_BLOCKS*800
                for part in self._ring:self._raw.extend(part)
            elif was_active:self._raw.extend(block)
            if at_cap:self._fail('segment_limit');return
            if len(self._raw)>PCMComparison.MAX_SAMPLES:
                self._fail('segment_limit');return
            if was_active and not self._vad.active:
                if segment is None:
                    self._wipe(self._raw);self._raw=array('f');self._baseline_start=None
                else:
                    start,pcm=segment;end=self._vad.cursor
                    trim=self._baseline_start-self._root_start
                    if (start!=self._baseline_start or end-start!=len(pcm)//2 or
                        end-self._root_start!=len(self._raw) or trim!=4800):
                        self._fail('boundary_mismatch');return
                    self._bounds=dict(root_start=self._root_start,baseline_start=start,end=end,trim_samples=trim)
                    self._state='ready'
            if self._blocks>=self.MAX_BLOCKS and self._state=='collecting':self._fail('capture_limit')
    def take_comparison(self):
        if threading.current_thread() is threading.main_thread():raise CollectorError('worker_required')
        try:asyncio.get_running_loop()
        except RuntimeError:pass
        else:raise CollectorError('worker_required')
        with self._lock:
            if self._state!='ready':raise CollectorError('collector_not_ready')
            try:pair=PCMComparison(self._raw,trim_samples=self._bounds['trim_samples'])
            except Exception:
                self._fail('comparison_failed');raise CollectorError('comparison_failed') from None
            self._state='consumed';self._erase();return pair
