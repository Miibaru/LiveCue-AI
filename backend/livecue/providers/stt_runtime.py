"""Trusted synthetic runtime composition. No actual SDK factory is installed.

Factory objects belong to local Python composition, never settings/RPC/model
output. Their simulation markers are declarations, not a sandbox or real consent.
An eventual real factory must have separate native ownership and authorization.
"""
import secrets
from ..workers.whisper_owner import WhisperPipelineOwner
from ..workers.stt_protocol import STTProcessOutcome
from .synthetic_stt_process import SyntheticSTTUnavailable


def require_synthetic_factory(factory):
    if getattr(factory,'simulated',None) is not True or not callable(getattr(factory,'create',None)):
        raise SyntheticSTTUnavailable('not_confirmed')


class DefaultSyntheticSTTRuntimeFactory:
    simulated=True
    def create(self,settings,*,mode):
        # Lazy import on the provider owner, preserving the existing native demo.
        from scripts.stt_persistent_port import PersistentSyntheticSTT
        return PersistentSyntheticSTT(settings,synthetic_confirmed=True,mode=mode)


class PipelineSTTRuntimeFactory:
    """In-process fake binding adapter for composition tests, never actual DLL IO."""
    simulated=True
    def __init__(self,pipeline_factory,*,synthetic_confirmed=False):
        if synthetic_confirmed is not True:raise SyntheticSTTUnavailable('not_confirmed')
        require_synthetic_factory(pipeline_factory)
        self._factory=pipeline_factory
    def create(self,settings,*,mode):
        if mode!='transcribe':raise SyntheticSTTUnavailable('invalid_input')
        require_synthetic_factory(self._factory)
        return _PipelineRuntime(settings,self._factory)


class _PipelineRuntime:
    def __init__(self,settings,factory):
        self.instance=secrets.token_hex(16)
        self._owner=WhisperPipelineOwner(settings,factory,synthetic_confirmed=True)
    @property
    def audit(self):
        state=self._owner.status()
        return dict(runtime_kind='synthetic_pipeline',phase=state.phase,accepted=state.accepted,
            completed=state.completed,resources=state.resources,
            cleanup_verified=state.phase=='closed' and state.resources in ('none','released'))
    def start(self,*,cancel):return self._owner.load(cancelled=cancel.is_set)
    def transcribe(self,request,*,cancel):
        text=self._owner.transcribe(request,cancelled=cancel.is_set)
        return STTProcessOutcome(text.status,text.text,True,'simulated')
    def ready_for_request(self):return self._owner.status().phase=='ready'
    def close(self):
        self._owner.close();return self.audit
