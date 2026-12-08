"""Owned handoff of one live-microphone transcript from an audited local STT provider.

Same one-shot ticket/session-fence discipline as the synthetic workflow. The resulting
event is classified 'local_stt': explicit mobile publication supports v8,
while protected storage remains denied.
The explicit mobile composition subclasses this bridge with a separate owned
'android_stt' classification; its v7 wire support does not permit storage.
"""
from threading import Event,Lock,RLock
from types import SimpleNamespace
import time

from .stt_workflow import SyntheticSTTWorkflow,STTHandoffDenied
from .material_presentation import MaterialPresentation
from ..providers.contracts import AudioSegment
from ..providers.local import LocalProvider
from ..domain.engines import STTEngine


class LocalSTTWorkflow(SyntheticSTTWorkflow):
    _LOCAL=True;_ORIGIN='local_stt';_ORIGIN_ATTR='_local_speech'

    def __init__(self,workflow,provider,*,local_confirmed=False,clock=time.monotonic):
        if (local_confirmed is not True or not callable(clock) or type(workflow) is not MaterialPresentation
                or not isinstance(provider,LocalProvider) or not callable(getattr(provider,'close',None))
                or workflow._session._registry.resolve('stt',STTEngine.OPENVINO_WHISPER) is not provider
                or not workflow._session._registry.is_local(provider)):
            raise STTHandoffDenied()
        self._flow=workflow;self._session=workflow._session;self._provider=provider
        self._lock=RLock();self._call=Lock();self._pending=None;self._active=None;self._closed=Event();self._issued=0
        self._clock=clock;self._last_clock=None

    def _capture(self,identity,segment,settings):
        # The SDK-free child protocol pins whisper-base; local engines are checked by the session instead.
        if type(segment) is not AudioSegment or settings!=self._session.snapshot().settings.stt:raise STTHandoffDenied()
        return SimpleNamespace(segment=segment)
