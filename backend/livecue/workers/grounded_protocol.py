"""Fixed grounded v2 transport profile; hash v1 limits remain unchanged."""
import base64
import hashlib
import json
from . import process_protocol as hash_protocol
from .bounded_frame import read_packet,write_packet,BoundedFrameError
from .grounded_operation import MAX_REQUEST_BYTES,MAX_RESPONSE_BYTES,_json,decode_request

MAX_FRAME=65536
MAX_PAYLOAD=MAX_REQUEST_BYTES
MODE='synthetic-grounded-v1'
VERSION=2
ProcessProtocolError=hash_protocol.ProcessProtocolError


def _bytes(value,maximum):
    if type(value) is not str or len(value)>4*((maximum+2)//3):raise ProcessProtocolError()
    raw=base64.b64decode(value,validate=True)
    if not 1<=len(raw)<=maximum or base64.b64encode(raw).decode('ascii')!=value:raise ProcessProtocolError()
    return raw


def payload_bytes(value):
    try:return _bytes(value,MAX_PAYLOAD)
    except Exception:raise ProcessProtocolError() from None


def response_bytes(value):
    try:return _bytes(value,MAX_RESPONSE_BYTES)
    except Exception:raise ProcessProtocolError() from None


def validate(message):
    try:
        if type(message) is not dict or type(message.get('v')) is not int or message['v']!=VERSION:
            raise ProcessProtocolError()
        metadata=dict(message);metadata['v']=1
        kind=metadata.get('type')
        if kind=='hello':
            if metadata.get('mode')!=MODE:raise ProcessProtocolError()
            metadata['mode']='synthetic-hash-v1'
        elif kind=='job':
            request=decode_request(payload_bytes(metadata['payload']))
            if (hashlib.sha256(request.session_id.encode('ascii')).hexdigest()!=metadata.get('session_id')
                    or hashlib.sha256(request.request_id.encode('ascii')).hexdigest()!=metadata.get('request_id')
                    or request.config_revision!=metadata.get('config_revision')
                    or request.context_revision!=metadata.get('context_revision')):
                raise ProcessProtocolError()
            metadata['payload']=''  # Validate unchanged, exact metadata schema.
        elif kind=='result':
            response=metadata.pop('response')
            if not hash_protocol.integer(metadata['size'],0,MAX_PAYLOAD):raise ProcessProtocolError()
            original_size=metadata['size'];metadata['size']=0
            if metadata.get('status')=='completed':
                raw=response_bytes(response)
                if hashlib.sha256(raw).hexdigest()!=metadata.get('digest'):raise ProcessProtocolError()
            elif response is not None or original_size!=0:raise ProcessProtocolError()
        hash_protocol.validate(metadata)
        return message
    except Exception:raise ProcessProtocolError() from None


def encode(message):
    validate(message)
    raw=json.dumps(message,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode('ascii')
    if len(raw)>MAX_FRAME:raise ProcessProtocolError()
    return raw


def decode(raw):
    try:return validate(_json(raw,MAX_FRAME))
    except Exception:raise ProcessProtocolError() from None


def read_frame(read):
    try:return decode(read_packet(read,limit=MAX_FRAME))
    except BoundedFrameError:raise ProcessProtocolError() from None


def write_frame(write,message):
    try:write_packet(write,encode(message),limit=MAX_FRAME)
    except BoundedFrameError:raise ProcessProtocolError() from None
