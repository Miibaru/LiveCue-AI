"""Prepared CPU-only OpenVINO SDK boundary, disabled unless trusted gates pass.

No import of the SDK at module import/construction. Gate/verification/runtime
callbacks are trusted native composition, never settings, JSON or model output.
A positive callback is not proof of human approval, OS containment or device
attestation; a future owned native runner must establish those separately.
"""
from array import array
from dataclasses import dataclass,field,replace
import asyncio,hashlib,importlib,json,math,os
from importlib.metadata import version
from pathlib import Path
import threading
from .stt_protocol import MODEL,REVISION
from .whisper_core import generation_kwargs,MAX_PCM
from .whisper_owner import PipelineLease
from ..domain.engines import STTEngine,STTSettings

VERSIONS=(('openvino','2026.4.1'),('openvino-genai','2026.4.1.0'),('openvino-tokenizers','2026.4.1.0'))

class WhisperSDKDenied(ValueError):
    def __init__(self,code):
        allowed={'invalid_plan','execution_not_authorized','inputs_not_verified','wrong_owner','invalid_state','invalid_cancellation',
            'cancelled','load_failed','invalid_pipeline','invalid_input','invalid_options','pipeline_failed','busy','cleanup_failed'}
        self.code=code if type(code) is str and code in allowed else 'invalid_state'
        super().__init__('whisper_sdk_'+self.code)

@dataclass(frozen=True)
class WhisperLoadPlan:
    model_directory:str=field(repr=False)
    readiness_sha256:str
    model:str=MODEL
    revision:str=REVISION
    device:str='CPU'
    def __post_init__(self):
        path=self.model_directory
        if (type(path) is not str or not path or len(path)>1024 or path.startswith(('\\\\','//'))
                or not Path(path).is_absolute() or any(ord(c)<32 for c in path) or '..' in Path(path).parts
                or Path(path).name!=REVISION or Path(path).parent.name!='whisper-base-fp16-ov'
                or type(self.readiness_sha256) is not str or len(self.readiness_sha256)!=64
                or any(c not in '0123456789abcdef' for c in self.readiness_sha256)
                or type(self.model) is not str or type(self.revision) is not str or type(self.device) is not str
                or self.model!=MODEL or self.revision!=REVISION or self.device!='CPU'):
            raise WhisperSDKDenied('invalid_plan')
    @property
    def binding_sha256(self):
        return hashlib.sha256(json.dumps([self.model_directory,self.readiness_sha256,self.model,self.revision,self.device],separators=(',',':')).encode()).hexdigest()

def _check(cancelled):
    if not callable(cancelled):raise WhisperSDKDenied('invalid_cancellation')
    try:value=cancelled()
    except Exception:raise WhisperSDKDenied('invalid_cancellation') from None
    if type(value) is not bool:raise WhisperSDKDenied('invalid_cancellation')
    if value:raise WhisperSDKDenied('cancelled')

def _worker():
    if threading.current_thread() is threading.main_thread():raise WhisperSDKDenied('wrong_owner')
    try:asyncio.get_running_loop()
    except RuntimeError:return
    raise WhisperSDKDenied('wrong_owner')

class _NativeBinding:
    simulated=False
    def load(self,plan):
        # Called only after external native authorization AND source verification.
        # The product's existing registry/CLI do not instantiate this binding.
        if any(version(name)!=expected for name,expected in VERSIONS):raise WhisperSDKDenied('inputs_not_verified')
        sdk=importlib.import_module('openvino_genai')
        return sdk.WhisperPipeline(plan.model_directory,'CPU')
    def release(self,pipeline):
        # No documented explicit WhisperPipeline close API. Only drop references;
        # SDK memory/native resources require owned process shutdown evidence.
        del pipeline

class _SDKPipeline:
    def __init__(self,pipeline,runtime):
        if not callable(getattr(pipeline,'generate',None)):raise WhisperSDKDenied('invalid_pipeline')
        self._pipeline=pipeline;self._runtime=runtime;self._thread=threading.current_thread();self._pid=os.getpid()
        self._busy=False;self._closed=False;self._released=False
    def _owned(self):
        if threading.current_thread() is not self._thread or os.getpid()!=self._pid:raise WhisperSDKDenied('wrong_owner')
    def generate(self,samples,**options):
        self._owned()
        if self._closed or self._busy:raise WhisperSDKDenied('invalid_state')
        expected=generation_kwargs()
        if (set(options)!=set(expected) or any(type(options[k]) is not type(v) or options[k]!=v for k,v in expected.items())):
            raise WhisperSDKDenied('invalid_options')
        if (type(samples) is not array or samples.typecode!='f' or samples.itemsize!=4 or not 0<len(samples)<=MAX_PCM//2):
            raise WhisperSDKDenied('invalid_input')
        # Documented sequence contract: bounded independent native Python floats.
        values=list(samples)
        if any(type(v) is not float or not math.isfinite(v) or not -1<=v<1 for v in values):raise WhisperSDKDenied('invalid_input')
        self._busy=True
        try:return self._pipeline.generate(values,**expected)
        except Exception:raise WhisperSDKDenied('pipeline_failed') from None
        finally:self._busy=False
    def release(self):
        self._owned()
        if self._busy:raise WhisperSDKDenied('busy')
        if self._closed:raise WhisperSDKDenied('invalid_state')
        self._closed=True;pipeline=self._pipeline;self._pipeline=None
        try:self._runtime.release(pipeline)
        except Exception:raise WhisperSDKDenied('cleanup_failed') from None
        self._released=True

class WhisperSDKFactory:
    """Default denied loader. Actual execution is not registered by this stage.

    Tests inject an explicitly simulated binding. Native binding requires two
    trusted, plan-bound checks; constructor booleans/engine selection are never
    interpreted as actual activation permission.
    """
    def __init__(self,plan,*,execution_gate=None,verify_inputs=None,runtime=None,synthetic_confirmed=False):
        if type(plan) is not WhisperLoadPlan:raise WhisperSDKDenied('invalid_plan')
        plan.__post_init__();self._plan=replace(plan);self._binding=plan.binding_sha256
        self._runtime=_NativeBinding() if runtime is None else runtime
        simulated=getattr(self._runtime,'simulated',None)
        if (type(simulated) is not bool or not callable(getattr(self._runtime,'load',None))
                or not callable(getattr(self._runtime,'release',None)) or simulated and synthetic_confirmed is not True):
            raise WhisperSDKDenied('execution_not_authorized')
        self.simulated=simulated;self._gate=execution_gate;self._verify=verify_inputs;self._used=False;self._load_lock=threading.Lock()
    def create(self,settings,*,cancelled):
        _worker();_check(cancelled)
        with self._load_lock:
            if self._used:raise WhisperSDKDenied('invalid_state')
            self._used=True
        self._plan.__post_init__()
        if self._plan.binding_sha256!=self._binding:raise WhisperSDKDenied('invalid_plan')
        if (type(settings) is not STTSettings or settings.provider is not STTEngine.OPENVINO_WHISPER
                or settings.model!=self._plan.model or settings.revision!=self._plan.revision or settings.device!='CPU'):
            raise WhisperSDKDenied('invalid_plan')
        try:
            if not self.simulated and (not callable(self._gate) or self._gate(self._plan) is not True):raise WhisperSDKDenied('execution_not_authorized')
            _check(cancelled)
            if not callable(self._verify) or self._verify(self._plan) is not True:raise WhisperSDKDenied('inputs_not_verified')
            _check(cancelled)
            self._plan.__post_init__()
            if self._plan.binding_sha256!=self._binding:raise WhisperSDKDenied('invalid_plan')
            pipeline=self._runtime.load(self._plan)
        except WhisperSDKDenied:raise
        except Exception:raise WhisperSDKDenied('load_failed') from None
        try:adapter=_SDKPipeline(pipeline,self._runtime)
        except Exception:
            try:self._runtime.release(pipeline)
            except Exception:raise WhisperSDKDenied('cleanup_failed') from None
            raise WhisperSDKDenied('invalid_pipeline') from None
        try:_check(cancelled)
        except Exception:
            adapter.release();raise
        return PipelineLease(adapter,adapter.release)
