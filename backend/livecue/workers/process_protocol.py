"""Strict bounded JSON frames. No pickle, executable payload or model path."""
import base64
from dataclasses import dataclass
import json
import re
from .bounded_frame import read_packet, write_packet, BoundedFrameError

MAX_FRAME = 4096
MAX_PAYLOAD = 2048
_ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
_NONCE = re.compile(r'[0-9a-f]{32}\Z')
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')


class ProcessProtocolError(ValueError):
    def __init__(self):
        super().__init__('invalid_process_message')


def integer(value, low=1, high=2**31-1):
    return type(value) is int and low <= value <= high


def identifier(value):
    return type(value) is str and _ID.fullmatch(value) is not None


@dataclass(frozen=True)
class ProcessContext:
    session_id: str
    config_revision: int
    context_revision: int
    epoch: int

    def __post_init__(self):
        if not identifier(self.session_id) or not all(integer(v) for v in (
                self.config_revision, self.context_revision, self.epoch)):
            raise ProcessProtocolError()

    def fields(self):
        return dict(session_id=self.session_id, config_revision=self.config_revision,
                    context_revision=self.context_revision, epoch=self.epoch)


def payload_bytes(value):
    try:
        if type(value) is not str or len(value) > 4*((MAX_PAYLOAD+2)//3):
            raise ProcessProtocolError()
        raw = base64.b64decode(value, validate=True)
        if len(raw) > MAX_PAYLOAD or base64.b64encode(raw).decode('ascii') != value:
            raise ProcessProtocolError()
        return raw
    except (ValueError, UnicodeError):
        raise ProcessProtocolError() from None


def validate(message):
    if type(message) is not dict:
        raise ProcessProtocolError()
    common = {'v', 'type', 'instance'}
    context = {'sequence', 'request_id', 'session_id', 'config_revision', 'context_revision', 'epoch'}
    kind = message.get('type')
    extras = {'hello': {'pid', 'mode', 'sdk_free', 'env_keys'},
              'job': context | {'payload', 'deadline_ns', 'delay_ms'},
              'started': context, 'result': context | {'status', 'digest', 'size'},
              'cancel': {'sequence'}, 'stop': set(), 'stopped': set()}
    if (type(kind) is not str or kind not in extras or set(message) != common | extras[kind]
            or type(message['v']) is not int or message['v'] != 1
            or type(message['instance']) is not str or not _NONCE.fullmatch(message['instance'])):
        raise ProcessProtocolError()
    if kind in ('job', 'started', 'result'):
        ProcessContext(message['session_id'], message['config_revision'], message['context_revision'], message['epoch'])
        if not identifier(message['request_id']):
            raise ProcessProtocolError()
    if kind in ('job', 'started', 'result', 'cancel') and not integer(message['sequence']):
        raise ProcessProtocolError()
    if kind == 'hello':
        keys = message['env_keys']
        if (not integer(message['pid'], high=2**32-1) or message['mode'] != 'synthetic-hash-v1'
                or message['sdk_free'] is not True or type(keys) is not list or len(keys) > 8
                or any(type(k) is not str or len(k) > 40 or not re.fullmatch('[A-Z_]+', k) for k in keys)
                or keys != sorted(set(keys))):
            raise ProcessProtocolError()
    if kind == 'job':
        payload_bytes(message['payload'])
        if not integer(message['deadline_ns'], high=2**63-1) or not integer(message['delay_ms'], 0, 1000):
            raise ProcessProtocolError()
    if kind == 'result':
        status, digest, size = message['status'], message['digest'], message['size']
        if type(status) is not str or status not in ('completed', 'cancelled', 'expired') or not integer(size, 0, MAX_PAYLOAD):
            raise ProcessProtocolError()
        if status == 'completed':
            if type(digest) is not str or not _DIGEST.fullmatch(digest):
                raise ProcessProtocolError()
        elif digest is not None or size != 0:
            raise ProcessProtocolError()
    return message


def encode(message):
    validate(message)
    raw = json.dumps(message, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')
    if len(raw) > MAX_FRAME:
        raise ProcessProtocolError()
    return raw


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ProcessProtocolError()
        result[key] = value
    return result


def _number(value):
    if len(value) > 19:
        raise ProcessProtocolError()
    return int(value)


def _invalid(value):
    raise ProcessProtocolError()


def decode(raw):
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_FRAME:
        raise ProcessProtocolError()
    try:
        text = raw.decode('utf-8', errors='strict')
        depth, quoted, escaped = 0, False, False
        for c in text:
            if quoted:
                if escaped: escaped = False
                elif c == '\\': escaped = True
                elif c == '"': quoted = False
            elif c == '"': quoted = True
            elif c in '{[':
                depth += 1
                if depth > 3: raise ProcessProtocolError()
            elif c in '}]': depth -= 1
        return validate(json.loads(text, object_pairs_hook=_pairs, parse_int=_number,
                                   parse_float=_invalid, parse_constant=_invalid))
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise ProcessProtocolError() from None


def read_frame(read):
    try:return decode(read_packet(read,limit=MAX_FRAME))
    except BoundedFrameError:raise ProcessProtocolError() from None


def write_frame(write, message):
    raw=encode(message)
    try:write_packet(write,raw,limit=MAX_FRAME)
    except BoundedFrameError:raise ProcessProtocolError() from None
