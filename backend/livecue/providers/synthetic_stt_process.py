"""Explicit SDK-free native STT simulation with the original session token.

No provider auto-registration, microphone, live SDK, model or fallback. Native
calls belong to a caller worker; close only signals cancellation and never joins.
"""
import asyncio
import secrets
import threading

from ..domain.engines import STTEngine,STTSettings
from .contracts import (AudioSegment,Cancellation,Identity,ProviderInfo,STTCapabilities,
                        STTReply,STTNoSpeech,TranscriptEvent)
from ..workers.stt_protocol import STTProcessRequest,STTProcessOutcome


class SyntheticSTTUnavailable(ValueError):
    def __init__(self,code='unavailable'):
        allowed={'unavailable','not_confirmed','invalid_input','worker_required','event_loop',
                 'closed','busy','cancelled','request_limit','transport_failed','invalid_outcome'}
        self.code=code if type(code) is str and code in allowed else 'unavailable'
        super().__init__('synthetic_stt_'+self.code)


class _OriginalCancellationEvent(threading.Event):
    """Poll-only Event view; this port never uses Event.wait for wakeup."""
    def __init__(self,original,closed):
        super().__init__();self.original=original;self.closed=closed
    def is_set(self):
        return super().is_set() or self.original.cancelled or self.closed.is_set()


class SyntheticProcessSTTProvider:
    engine=STTEngine.OPENVINO_WHISPER
    simulated=True
    capabilities=STTCapabilities()

    def __init__(self,*,synthetic_confirmed=False,mode='transcribe'):
        if synthetic_confirmed is not True or type(mode) is not str or mode not in ('transcribe','no_speech','no_read','stall'):
            raise SyntheticSTTUnavailable('not_confirmed')
        self._mode=mode;self._instance=secrets.token_hex(16);self._sequence=0
        self._call=threading.Lock();self._state=threading.Lock();self._closed=threading.Event();self._active=None

    def close(self):
        """Nonblocking signal only. The owning worker verifies native cleanup."""
        with self._state:
            self._closed.set()
            if self._active is not None:self._active.cancel()

    def transcribe(self,settings,identity,segment,cancellation):
        if threading.current_thread() is threading.main_thread():raise SyntheticSTTUnavailable('worker_required')
        try:asyncio.get_running_loop()
        except RuntimeError:pass
        else:raise SyntheticSTTUnavailable('event_loop')
        if (type(settings) is not STTSettings or type(identity) is not Identity
                or type(segment) is not AudioSegment or type(cancellation) is not Cancellation):
            raise SyntheticSTTUnavailable('invalid_input')
        if cancellation.cancelled:raise SyntheticSTTUnavailable('cancelled')
        if not self._call.acquire(blocking=False):raise SyntheticSTTUnavailable('busy')
        try:
            with self._state:
                if self._closed.is_set():raise SyntheticSTTUnavailable('closed')
                if cancellation.cancelled:raise SyntheticSTTUnavailable('cancelled')
                if self._sequence>=2**31-1:raise SyntheticSTTUnavailable('request_limit')
                self._sequence+=1;sequence=self._sequence;self._active=cancellation
            request=STTProcessRequest(identity,segment,settings,self._instance,sequence,5000)
            linked=_OriginalCancellationEvent(cancellation,self._closed)
            from scripts.stt_native_port import run_synthetic_stt,STTTransportReceipt
            try:result=run_synthetic_stt(request,synthetic_confirmed=True,mode=self._mode,cancel=linked)
            except Exception:raise SyntheticSTTUnavailable('transport_failed') from None
            if cancellation.cancelled or self._closed.is_set():raise SyntheticSTTUnavailable('cancelled')
            if (type(result) is not STTTransportReceipt or result.status!='completed'
                    or type(result.audit) is not dict or result.audit.get('cleanup_verified') is not True
                    or result.audit.get('temp_cleanup') is not True or type(result.outcome) is not STTProcessOutcome):
                raise SyntheticSTTUnavailable('transport_failed')
            outcome=result.outcome
            try:outcome.__post_init__()
            except Exception:raise SyntheticSTTUnavailable('invalid_outcome') from None
            if outcome.simulated is not True or outcome.reported_device!='simulated':raise SyntheticSTTUnavailable('invalid_outcome')
            info=ProviderInfo(settings.provider,settings.model,settings.revision,settings.device)
            if outcome.status=='no_speech':return STTNoSpeech(info,segment.segment_id)
            if outcome.status!='completed':raise SyntheticSTTUnavailable('invalid_outcome')
            return STTReply(info,(TranscriptEvent(segment.segment_id,1,outcome.text),))
        finally:
            with self._state:
                if self._active is cancellation:self._active=None
            self._call.release()
