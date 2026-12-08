"""Inert, fixed-size synthetic PCM wire codec. No capture/queue/STT admission.

Header integers use network byte order; the opaque PCM body is PCM16LE.
Connection sequencing and current permissions belong to OfflineMessageGate.
"""
from dataclasses import dataclass,field
import re
import struct

from .device_messages import DeviceMessage,DeviceMessageKind
from ..domain.engines import identifier

SAMPLE_RATE=16000
SAMPLE_COUNT=1600
PCM_BYTES=SAMPLE_COUNT*2
MAX_END_SAMPLE=SAMPLE_RATE*3600
MAGIC=b'LCUA'
VERSION=1
_HEADER=struct.Struct('!4sBBHIBBHQQQQQ16s64s64s64s')
HEADER_BYTES=_HEADER.size
WIRE_BYTES=HEADER_BYTES+PCM_BYTES


class DeviceAudioError(ValueError):
    def __init__(self):super().__init__('invalid_device_audio')


@dataclass(frozen=True)
class DeviceAudioFrame:
    connection_id:str=field(repr=False)
    session_id:str=field(repr=False)
    request_id:str=field(repr=False)
    stream_id:str=field(repr=False)
    sequence:int
    start_sample:int
    config_revision:int
    context_revision:int
    epoch:int
    pcm16:bytes=field(repr=False)

    def __post_init__(self):
        if (type(self.connection_id) is not str or re.fullmatch('[0-9a-f]{32}',self.connection_id) is None
                or not all(identifier(value,64) for value in (self.session_id,self.request_id,self.stream_id))
                or any(type(value) is not int or not 1<=value<=2**63-1 for value in
                    (self.sequence,self.config_revision,self.context_revision,self.epoch))
                or type(self.start_sample) is not int or not 0<=self.start_sample<=MAX_END_SAMPLE-SAMPLE_COUNT
                or self.start_sample%SAMPLE_COUNT!=0 or type(self.pcm16) is not bytes or len(self.pcm16)!=PCM_BYTES):
            raise DeviceAudioError()

    @property
    def end_sample(self):return self.start_sample+SAMPLE_COUNT


@dataclass(frozen=True)
class DecodedDeviceAudio:
    message:DeviceMessage=field(repr=False)
    frame:DeviceAudioFrame=field(repr=False)


def _unpad(value):
    # A single canonical ASCII representation; interior NUL/trailing garbage
    # must not create aliases for the same session/request/stream identifier.
    text=value.rstrip(b'\0').decode('ascii')
    if not identifier(text,64) or text.encode('ascii').ljust(64,b'\0')!=value:raise DeviceAudioError()
    return text


def decode_device_audio(data):
    try:
        if type(data) is not bytes or len(data)!=WIRE_BYTES:raise DeviceAudioError()
        (magic,version,flags,header_bytes,sample_rate,channels,sample_width,sample_count,
         sequence,start_sample,config_revision,context_revision,epoch,connection,session,request,stream)=_HEADER.unpack_from(data)
        if (magic!=MAGIC or version!=VERSION or flags!=0 or header_bytes!=HEADER_BYTES or sample_rate!=SAMPLE_RATE
                or channels!=1 or sample_width!=2 or sample_count!=SAMPLE_COUNT):raise DeviceAudioError()
        frame=DeviceAudioFrame(connection.hex(),_unpad(session),_unpad(request),_unpad(stream),sequence,start_sample,
            config_revision,context_revision,epoch,data[HEADER_BYTES:])
        message=DeviceMessage(frame.connection_id,frame.session_id,frame.request_id,frame.sequence,DeviceMessageKind.AUDIO,data)
        return DecodedDeviceAudio(message,frame)
    except Exception:raise DeviceAudioError() from None


def encode_device_audio(frame):
    try:
        if type(frame) is not DeviceAudioFrame:raise DeviceAudioError()
        # Revalidate even locally constructed frozen objects before serialization.
        frame.__post_init__()
        def padded(value):return value.encode('ascii').ljust(64,b'\0')
        wire=_HEADER.pack(MAGIC,VERSION,0,HEADER_BYTES,SAMPLE_RATE,1,2,SAMPLE_COUNT,
            frame.sequence,frame.start_sample,frame.config_revision,frame.context_revision,frame.epoch,
            bytes.fromhex(frame.connection_id),padded(frame.session_id),padded(frame.request_id),padded(frame.stream_id))+frame.pcm16
        if decode_device_audio(wire).frame!=frame:raise DeviceAudioError()
        return wire
    except Exception:raise DeviceAudioError() from None
