"""One-shot PCM comparison core, unconnected to devices/providers/UI.

Caller owns capture memory. Only this object's PCM buffers are overwritten.
Trusted inference must honor the original cancellation/deadline; no hard timeout
or native memory erasure is provided by this synchronous core.
"""
from array import array
from dataclasses import dataclass,field
import asyncio,math,sys,threading
from ..providers.contracts import Cancellation,bounded_text

class ComparisonError(ValueError):pass

@dataclass
class ComparisonResult:
    texts:dict=field(repr=False)
    metadata:dict
    def clear(self):self.texts.clear()

class PCMComparison:
    MAX_SAMPLES=192000
    def __init__(self,samples,*,trim_samples):
        if type(samples) not in (array,list,tuple) or not 9600<=len(samples)<=self.MAX_SAMPLES:
            raise ComparisonError('invalid_samples')
        if type(trim_samples) is not int or not 0<=trim_samples<=4800 or trim_samples%800 or len(samples)-trim_samples<9600:
            raise ComparisonError('invalid_trim')
        peak=0.
        for value in samples:
            if type(value) not in (int,float) or not math.isfinite(value) or abs(value)>1:raise ComparisonError('invalid_samples')
            peak=max(peak,abs(value))
        if peak<=1e-6:raise ComparisonError('silent_input')
        gain=min(300.,.5/peak)
        normalized=array('h',(int(value*gain*32767) for value in samples))
        if sys.byteorder!='little':normalized.byteswap()
        candidate=bytearray(normalized)
        self._data={'candidate':candidate,'baseline':candidate[trim_samples*2:]}
        self._metadata=dict(sample_rate=16000,root_samples=len(samples),trim_samples=trim_samples,
            common_gain=gain,overlap_byte_identical=True,engine_verified=False)
        self._lock=threading.Lock();self._used=False;self._stopped=False;self._token=None;self.erased=False
    def __enter__(self):return self
    def __exit__(self,*exc):self.stop()
    def _erase_locked(self):
        for buffer in self._data.values():buffer[:]=bytes(len(buffer))
        self.erased=True
    def stop(self):
        with self._lock:
            self._stopped=True
            if self._token is not None:self._token.cancel()
            else:self._erase_locked()
    def run(self,infer,cancellation,*,order=('baseline','candidate')):
        if threading.current_thread() is threading.main_thread():raise ComparisonError('worker_required')
        try:asyncio.get_running_loop()
        except RuntimeError:pass
        else:raise ComparisonError('worker_required')
        if not callable(infer) or type(cancellation) is not Cancellation or order not in (('baseline','candidate'),('candidate','baseline')):
            raise ComparisonError('invalid_comparison')
        remaining=cancellation._deadline-cancellation._clock()
        if not math.isfinite(remaining) or remaining>10:raise ComparisonError('invalid_deadline')
        with self._lock:
            if self._used:raise ComparisonError('comparison_consumed')
            self._used=True;self._token=cancellation
        texts={};calls=0
        try:
            for label in order:
                if cancellation.cancelled or self._stopped:raise ComparisonError('comparison_cancelled')
                remaining=cancellation._deadline-cancellation._clock()
                if not math.isfinite(remaining) or remaining<=0:raise ComparisonError('comparison_cancelled')
                value=infer(label,memoryview(self._data[label]).toreadonly(),cancellation,timeout=min(5.,remaining));calls+=1
                if cancellation.cancelled or self._stopped:raise ComparisonError('comparison_cancelled')
                if type(value) is not str or value and not bounded_text(value,2000):raise ComparisonError('invalid_result')
                texts[label]=value
            with self._lock:
                if cancellation.cancelled or self._stopped:raise ComparisonError('comparison_cancelled')
                return ComparisonResult(texts,{**self._metadata,'calls':calls,'order':order})
        except ComparisonError as exc:
            texts.clear()
            if str(exc) in ('comparison_cancelled','invalid_result'):raise
            raise ComparisonError('comparison_failed') from None
        except Exception:
            texts.clear();raise ComparisonError('comparison_failed') from None
        finally:
            with self._lock:self._token=None;self._erase_locked()
