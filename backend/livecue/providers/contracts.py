"""Bounded per-segment ports; streaming transport and model workers come later."""

from dataclasses import dataclass, field
from enum import StrEnum
import math
from threading import Event
from typing import Callable, Protocol

from ..domain.engines import LLMEngine, LLMSettings, STTEngine, STTSettings, identifier


@dataclass(frozen=True)
class Identity:
    session_id: str
    config_revision: int
    context_revision: int
    epoch: int
    request_id: str


@dataclass(frozen=True)
class AudioSegment:
    segment_id: str
    start_sample: int
    pcm16: bytes = field(repr=False)

    def __post_init__(self):
        if (not identifier(self.segment_id, 64) or type(self.start_sample) is not int
                or not 0 <= self.start_sample <= 16000 * 3600
                or type(self.pcm16) is not bytes or not 0 < len(self.pcm16) <= 12 * 16000 * 2
                or len(self.pcm16) % 2):
            raise ValueError('Expected bounded mono 16kHz PCM16LE segment')

    @property
    def end_sample(self):
        return self.start_sample + len(self.pcm16) // 2


@dataclass(frozen=True)
class ProviderInfo:
    provider: STTEngine | LLMEngine
    model: str
    revision: str
    configured_device: str
    actual_device: str = 'simulated'
    simulated: bool = True


@dataclass(frozen=True)
class FileAudioSegment:
    """Separate file-upload port; live AudioSegment keeps its twelve-second cap."""
    segment_id:str
    start_sample:int
    pcm16:bytes=field(repr=False)
    prompt:str=field(default='',repr=False)
    @property
    def end_sample(self):return self.start_sample+len(self.pcm16)//2
    def __post_init__(self):
        if (not identifier(self.segment_id,64) or type(self.start_sample) is not int or not 0<=self.start_sample<=16000*7200
                or type(self.pcm16) is not bytes or not 0<len(self.pcm16)<=360*32000 or len(self.pcm16)%2
                or type(self.prompt) is not str or len(self.prompt.encode('utf-8'))>224):raise ValueError('invalid_file_audio')


@dataclass(frozen=True)
class STTCapabilities:
    partial_transcripts: bool = False
    timestamps: bool = False
    confidence: bool = False


@dataclass(frozen=True)
class TranscriptEvent:
    segment_id: str
    revision: int
    text: str = field(repr=False)
    is_final: bool = True
    start_sample: int | None = None
    end_sample: int | None = None
    confidence: float | None = None


@dataclass(frozen=True)
class STTReply:
    info: ProviderInfo
    events: tuple[TranscriptEvent, ...]


@dataclass(frozen=True)
class STTNoSpeech:
    """Explicit no-speech result for one input segment; never a transcript event."""
    info: ProviderInfo
    segment_id: str


class GenerationCause(StrEnum):
    MODEL_HOLD='model_hold'
    INPUT_MISSING='input_missing'
    PROVIDER_REJECTED='provider_rejected'
    RATE_LIMITED='rate_limited'
    PROVIDER_UNAVAILABLE='provider_unavailable'
    PROVIDER_LIMIT='provider_limit'
    REQUEST_TOO_LARGE='request_too_large'
    TRANSPORT='transport'
    LOCAL_LIMIT='local_limit'
    RESPONSE_TOO_LARGE='response_too_large'
    INVALID_RESPONSE='invalid_response'


@dataclass(frozen=True)
class LLMReply:
    info: ProviderInfo
    raw_json: str = field(repr=False)
    # Provider-owned metadata, never decoded from model JSON or sent on the card wire.
    cause: GenerationCause | None = None

    def __post_init__(self):
        if self.cause is not None and type(self.cause) is not GenerationCause:
            raise ValueError('invalid_generation_cause')

    @property
    def requires_grounding_validation(self):
        return True


class Cancellation:
    def __init__(self, deadline: float, clock: Callable[[], float]):
        self._event = Event()
        self._deadline = deadline
        self._clock = clock

    @property
    def cancelled(self):
        return self._event.is_set() or self._clock() >= self._deadline

    def cancel(self):
        self._event.set()


class STTProvider(Protocol):
    engine: STTEngine
    simulated: bool
    capabilities: STTCapabilities

    def transcribe(self, settings: STTSettings, identity: Identity, segment: AudioSegment,
                   cancellation: Cancellation) -> STTReply | STTNoSpeech: ...


class LLMProvider(Protocol):
    engine: LLMEngine
    simulated: bool

    def generate(self, settings: LLMSettings, identity: Identity, payload: str,
                 cancellation: Cancellation) -> LLMReply: ...


def bounded_text(value, limit):
    return (type(value) is str and bool(value.strip()) and len(value) <= limit
            and not any(0xD800 <= ord(c) <= 0xDFFF or ord(c) < 32 and c not in '\r\n\t' for c in value))


def valid_info(info, settings, *, local=False):
    """Simulated info must say 'simulated'; local info must name a real allowed device."""
    base = (type(info) is ProviderInfo and type(info.provider) is type(settings.provider)
            and info.provider == settings.provider and info.model == settings.model
            and info.revision == settings.revision and info.configured_device == settings.device)
    if not base:
        return False
    if local:
        return (info.simulated is False and type(info.actual_device) is str
                and info.actual_device == settings.device)
    return info.simulated is True and info.actual_device == 'simulated'


def valid_stt_reply(reply, settings, segment, capabilities, *, local=False):
    if (type(reply) not in (STTReply, STTNoSpeech) or not valid_info(reply.info, settings, local=local)
            or type(capabilities) is not STTCapabilities
            or any(type(value) is not bool for value in (capabilities.partial_transcripts, capabilities.timestamps, capabilities.confidence))):
        return False
    if type(reply) is STTNoSpeech:
        return identifier(reply.segment_id, 64) and reply.segment_id == segment.segment_id
    if type(reply.events) is not tuple or not 1 <= len(reply.events) <= 4:
        return False
    last_revision = 0
    final_seen = False
    for event in reply.events:
        if (type(event) is not TranscriptEvent or event.segment_id != segment.segment_id
                or type(event.revision) is not int or not last_revision < event.revision <= 2**31 - 1
                or type(event.is_final) is not bool or final_seen or not bounded_text(event.text, 32000 if type(segment) is FileAudioSegment else 2000)
                or not event.is_final and not capabilities.partial_transcripts):
            return False
        if capabilities.timestamps:
            if (type(event.start_sample) is not int or type(event.end_sample) is not int
                    or not segment.start_sample <= event.start_sample < event.end_sample <= segment.end_sample):
                return False
        elif event.start_sample is not None or event.end_sample is not None:
            return False
        if event.confidence is not None:
            if (not capabilities.confidence or type(event.confidence) not in {float, int}
                    or not math.isfinite(event.confidence) or not 0 <= event.confidence <= 1):
                return False
        last_revision = event.revision
        final_seen = event.is_final
    # This bounded per-segment port completes with a final; a live partial stream
    # requires its own transport lifecycle, not an invented final/timestamp.
    return final_seen
