"""Product migration candidate: request binding and reply DATA validation only.

No permission issuer, provider registration, execution, SDK or storage exists
here. A valid shape/binding is NOT human approval or native runtime attestation.
Existing simulation-only contracts/session remain unchanged and authoritative.
"""
from enum import StrEnum
import hashlib,json,math,threading
from ..domain.engines import STTEngine,STTSettings,identifier
from .contracts import (Identity,AudioSegment,Cancellation,ProviderInfo,STTReply,STTNoSpeech,
    STTCapabilities,TranscriptEvent,bounded_text)
from ..workers.stt_protocol import MODEL,REVISION,STTProcessRequest,encode_request

class STTExecutionClass(StrEnum):
    SIMULATION='simulation'
    LOCAL_CPU='local_cpu'

class PreparedSTTDenied(ValueError):
    def __init__(self):super().__init__('prepared_product_stt_invalid')

def _sha(value):return type(value) is str and len(value)==64 and all(c in '0123456789abcdef' for c in value)
def _local_settings(settings):
    if type(settings) is not STTSettings:raise PreparedSTTDenied()
    settings.__post_init__()
    if (settings.provider is not STTEngine.OPENVINO_WHISPER or settings.model!=MODEL
            or settings.revision!=REVISION or settings.device!='CPU'):raise PreparedSTTDenied()

class PreparedLocalSTTRequest:
    """Captured synthetic input and original token. This is not an execution permit."""
    purpose='product-stt-request-v1'
    input_kind='synthetic_pcm'
    def __init__(self,identity,settings,segment,cancellation,*,source_sha256,inputs_sha256,resources_sha256,registration_id):
        try:
            _local_settings(settings)
            if (type(identity) is not Identity or type(segment) is not AudioSegment or type(cancellation) is not Cancellation
                    or not all(_sha(v) for v in (source_sha256,inputs_sha256,resources_sha256))
                    or not identifier(registration_id,64)):raise PreparedSTTDenied()
            self._lock=threading.Lock();self._invalidated=False
            self._identity=identity;self._token=cancellation;self._clock=cancellation._clock
            self._event=cancellation._event;self._deadline=cancellation._deadline
            now=self._clock()
            if (type(now) not in (int,float) or not math.isfinite(now) or now<0
                    or type(self._deadline) not in (int,float) or not math.isfinite(self._deadline)
                    or not now<self._deadline<=now+5 or self._event.is_set()):raise PreparedSTTDenied()
            self._last=now
            self._raw=encode_request(STTProcessRequest(identity,segment,settings,'a'*32,1,5000))
            self._metadata=(source_sha256,inputs_sha256,resources_sha256,registration_id)
            self.binding_sha256=hashlib.sha256(json.dumps([self.purpose,self.input_kind,
                hashlib.sha256(self._raw).hexdigest(),*self._metadata],separators=(',',':')).encode()).hexdigest()
        except Exception:raise PreparedSTTDenied() from None
    def matches(self,identity,settings,segment,cancellation):
        """Readiness check only; callers still need real admission and final commit."""
        with self._lock:
            if identity is not self._identity or cancellation is not self._token:return False
            if self._invalidated:return False
            try:
                if cancellation._clock is not self._clock or cancellation._event is not self._event or cancellation._deadline!=self._deadline:
                    self._invalidated=True;return False
                now=self._clock()
                if (type(now) not in (int,float) or not math.isfinite(now) or now<self._last
                        or now>=self._deadline or self._event.is_set()):
                    self._invalidated=True;return False
                self._last=now;_local_settings(settings)
                raw=encode_request(STTProcessRequest(identity,segment,settings,'a'*32,1,5000))
                if raw!=self._raw:return False
                # Encoding/accessors must not silently gain a new request budget.
                now=self._clock()
                if type(now) not in (int,float) or not math.isfinite(now) or now<self._last or now>=self._deadline or self._event.is_set():
                    self._invalidated=True;return False
                self._last=now;return True
            except Exception:self._invalidated=True;return False
    def __repr__(self):return '<PreparedLocalSTTRequest: data binding, no execution authority>'

def valid_candidate_stt_info(info,settings,execution_class):
    """Validate claimed metadata. This never establishes that the claim is true."""
    try:
        if (type(execution_class) is not STTExecutionClass or type(info) is not ProviderInfo
                or type(settings) is not STTSettings):return False
        settings.__post_init__()
        if (type(info.provider) is not STTEngine or info.provider is not settings.provider or info.model!=settings.model
                or info.revision!=settings.revision or info.configured_device!=settings.device or type(info.simulated) is not bool):return False
        if execution_class is STTExecutionClass.SIMULATION:
            return info.simulated is True and info.actual_device=='simulated'
        _local_settings(settings)
        return info.simulated is False and info.actual_device=='CPU'
    except Exception:return False

def valid_candidate_stt_reply(reply,settings,segment,capabilities,*,execution_class):
    """Migration candidate preserves the old event grammar without relabelling info."""
    try:
        if (type(reply) not in (STTReply,STTNoSpeech) or type(segment) is not AudioSegment
                or not valid_candidate_stt_info(reply.info,settings,execution_class)
                or type(capabilities) is not STTCapabilities
                or any(type(v) is not bool for v in (capabilities.partial_transcripts,capabilities.timestamps,capabilities.confidence))):return False
        segment.__post_init__()
        if type(reply) is STTNoSpeech:return identifier(reply.segment_id,64) and reply.segment_id==segment.segment_id
        if type(reply.events) is not tuple or not 1<=len(reply.events)<=4:return False
        previous=0;final=False
        for event in reply.events:
            if (type(event) is not TranscriptEvent or event.segment_id!=segment.segment_id
                    or type(event.revision) is not int or not previous<event.revision<=2**31-1
                    or type(event.is_final) is not bool or final or not bounded_text(event.text,2000)
                    or not event.is_final and not capabilities.partial_transcripts):return False
            if capabilities.timestamps:
                if (type(event.start_sample) is not int or type(event.end_sample) is not int
                        or not segment.start_sample<=event.start_sample<event.end_sample<=segment.end_sample):return False
            elif event.start_sample is not None or event.end_sample is not None:return False
            if event.confidence is not None:
                if (not capabilities.confidence or type(event.confidence) not in (float,int)
                        or not math.isfinite(event.confidence) or not 0<=event.confidence<=1):return False
            previous=event.revision;final=event.is_final
        return final
    except Exception:return False
