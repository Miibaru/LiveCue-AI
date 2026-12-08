"""Bounded local STT process contract; no launch, SDK, model or capture.

Reported device/mode are untrusted claims until a trusted owner verifies the
runtime. This codec grants no session admission or real inference permission.
"""
from dataclasses import dataclass, field
import hashlib
import json
import re
import struct

from ..domain.engines import STTEngine, STTSettings, identifier
from ..providers.contracts import AudioSegment, Identity, bounded_text

MODEL = 'whisper-base'
REVISION = '84fbe975a79a8c996fd32c036558f29e2db6670f'
MAX_PCM = 12 * 16000 * 2
MAX_HEADER = 2048
MAX_REQUEST = 6 + MAX_HEADER + MAX_PCM
MAX_RESPONSE = 16384
MAGIC = b'LCS1'
SCHEMA = 'livecue-local-stt-v1'
STATUSES = frozenset(('completed', 'no_speech', 'cancelled', 'expired',
                      'runtime_unavailable', 'inference_failed'))


class STTProtocolDenied(ValueError):
    def __init__(self):
        super().__init__('invalid_local_stt_process_message')


def _int(value, low=1, high=2**31-1):
    return type(value) is int and low <= value <= high


@dataclass(frozen=True, repr=False)
class STTProcessRequest:
    identity: Identity
    segment: AudioSegment = field(repr=False)
    settings: STTSettings
    instance: str
    sequence: int
    budget_ms: int

    def __post_init__(self):
        i, s = self.identity, self.settings
        if (type(i) is not Identity or not identifier(i.session_id, 64)
                or not identifier(i.request_id, 64)
                or not all(_int(x) for x in (i.config_revision, i.context_revision, i.epoch))
                or type(self.segment) is not AudioSegment
                or type(s) is not STTSettings or s.provider is not STTEngine.OPENVINO_WHISPER
                or s.model != MODEL or s.revision != REVISION or s.device not in ('CPU', 'GPU.0')
                or type(self.instance) is not str or not re.fullmatch('[0-9a-f]{32}', self.instance)
                or not _int(self.sequence) or not _int(self.budget_ms, 1, 10000)):
            raise STTProtocolDenied()


@dataclass(frozen=True, repr=False)
class STTProcessOutcome:
    status: str
    text: str = field(repr=False)
    simulated: bool
    reported_device: str

    def __post_init__(self):
        if (type(self.status) is not str or self.status not in STATUSES
                or type(self.simulated) is not bool or type(self.reported_device) is not str
                or type(self.text) is not str):
            raise STTProtocolDenied()
        success = self.status in ('completed', 'no_speech')
        devices = ('simulated',) if self.simulated else ('CPU', 'GPU.0')
        if (self.reported_device not in (devices if success else ('unverified',))
                or self.status == 'completed' and not bounded_text(self.text, 2000)
                or self.status != 'completed' and self.text != ''):
            raise STTProtocolDenied()


def _header(request):
    if type(request) is not STTProcessRequest:
        raise STTProtocolDenied()
    # Revalidate: this is a boundary even if an in-process caller forged a frozen object.
    request.__post_init__()
    i, a, s = request.identity, request.segment, request.settings
    try:
        a.__post_init__()
    except (ValueError, TypeError):
        raise STTProtocolDenied() from None
    return dict(v=1, schema=SCHEMA, session_id=i.session_id, request_id=i.request_id,
                config_revision=i.config_revision, context_revision=i.context_revision,
                epoch=i.epoch, segment_id=a.segment_id, start_sample=a.start_sample,
                pcm_bytes=len(a.pcm16), pcm_sha256=hashlib.sha256(a.pcm16).hexdigest(),
                sample_rate=16000, channels=1, encoding='pcm_s16le', model=s.model,
                revision=s.revision, device=s.device, language='ko', task='transcribe',
                instance=request.instance, sequence=request.sequence, budget_ms=request.budget_ms)


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise STTProtocolDenied()
        result[key] = value
    return result


def _invalid(value):
    raise STTProtocolDenied()


def _integer(value):
    if len(value) > 19:
        raise STTProtocolDenied()
    return int(value)


def _json(raw, maximum):
    if type(raw) is not bytes or not 1 <= len(raw) <= maximum:
        raise STTProtocolDenied()
    try:
        text = raw.decode('utf-8', 'strict')
        depth = 0
        quoted = escaped = False
        for char in text:
            if quoted:
                if escaped: escaped = False
                elif char == chr(92): escaped = True
                elif char == '"': quoted = False
            elif char == '"': quoted = True
            elif char in '{[':
                depth += 1
                if depth > 2: raise STTProtocolDenied()
            elif char in '}]': depth -= 1
        return json.loads(text, object_pairs_hook=_pairs, parse_int=_integer,
                          parse_float=_invalid, parse_constant=_invalid)
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise STTProtocolDenied() from None


def encode_request(request):
    header = _dump(_header(request))
    if len(header) > MAX_HEADER:
        raise STTProtocolDenied()
    return MAGIC + struct.pack('!H', len(header)) + header + request.segment.pcm16


def decode_request(raw):
    try:
        if type(raw) is not bytes or not 6 < len(raw) <= MAX_REQUEST or raw[:4] != MAGIC:
            raise STTProtocolDenied()
        size = struct.unpack('!H', raw[4:6])[0]
        if not 1 <= size <= MAX_HEADER or len(raw) < 6 + size:
            raise STTProtocolDenied()
        h = _json(raw[6:6+size], MAX_HEADER)
        if type(h) is not dict or any(type(h.get(k)) is not int for k in
                ('v', 'sample_rate', 'channels', 'pcm_bytes')):
            raise STTProtocolDenied()
        pcm = raw[6+size:]
        if len(pcm) != h['pcm_bytes']:
            raise STTProtocolDenied()
        request = STTProcessRequest(
            Identity(h['session_id'], h['config_revision'], h['context_revision'], h['epoch'], h['request_id']),
            AudioSegment(h['segment_id'], h['start_sample'], pcm),
            STTSettings(STTEngine.OPENVINO_WHISPER, h['model'], h['revision'], h['device']),
            h['instance'], h['sequence'], h['budget_ms'])
        # Exact keys, fixed format and canonical types; no paths/keys/URLs/extra settings.
        if h != _header(request):
            raise STTProtocolDenied()
        return request
    except (ValueError, TypeError, KeyError, struct.error, OverflowError):
        raise STTProtocolDenied() from None


def encode_response(request, outcome):
    if type(outcome) is not STTProcessOutcome:
        raise STTProtocolDenied()
    outcome.__post_init__()
    binding = hashlib.sha256(encode_request(request)).hexdigest()
    if not outcome.simulated and outcome.status in ('completed', 'no_speech') and outcome.reported_device != request.settings.device:
        raise STTProtocolDenied()
    raw = _dump(dict(v=1, schema=SCHEMA, request_sha256=binding, status=outcome.status,
                     text=outcome.text, simulated=outcome.simulated, reported_device=outcome.reported_device))
    if len(raw) > MAX_RESPONSE:
        raise STTProtocolDenied()
    return raw


def decode_response(raw, request, *, expected_simulated):
    try:
        if type(expected_simulated) is not bool:
            raise STTProtocolDenied()
        h = _json(raw, MAX_RESPONSE)
        if (type(h) is not dict or set(h) != {'v', 'schema', 'request_sha256', 'status',
                'text', 'simulated', 'reported_device'} or type(h['v']) is not int
                or h['v'] != 1 or h['schema'] != SCHEMA or h['simulated'] is not expected_simulated
                or h['request_sha256'] != hashlib.sha256(encode_request(request)).hexdigest()):
            raise STTProtocolDenied()
        outcome = STTProcessOutcome(h['status'], h['text'], h['simulated'], h['reported_device'])
        if not outcome.simulated and outcome.status in ('completed', 'no_speech') and outcome.reported_device != request.settings.device:
            raise STTProtocolDenied()
        return outcome
    except (ValueError, TypeError, KeyError):
        raise STTProtocolDenied() from None
