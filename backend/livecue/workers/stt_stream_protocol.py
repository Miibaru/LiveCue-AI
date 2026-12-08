"""Fixed bounded persistent-STT control packets. No paths, loader or SDK."""
import re
import struct
from ..domain.engines import STTSettings
MAX_OPERATIONS=4096
LIFETIME_SECONDS=30

class STTStreamDenied(ValueError):
    def __init__(self):super().__init__('invalid_stt_stream_control')

def nonce(value):
    if type(value) is not str or re.fullmatch('[0-9a-f]{32}',value) is None:raise STTStreamDenied()
    return value.encode('ascii')

def open_packet(instance,device):
    if type(device) is not str or device not in ('CPU','GPU.0'):raise STTStreamDenied()
    return b'LCOP'+nonce(instance)+(b'C' if device=='CPU' else b'G')

def parse_open(raw):
    if type(raw) is not bytes or len(raw)!=37 or raw[:4]!=b'LCOP' or raw[-1:] not in (b'C',b'G'):raise STTStreamDenied()
    try:instance=raw[4:36].decode('ascii');nonce(instance)
    except (UnicodeError,ValueError):raise STTStreamDenied() from None
    return instance,STTSettings(device='CPU' if raw[-1:]==b'C' else 'GPU.0')

def ready_packet(instance):return b'LCRD'+nonce(instance)
def stop_packet(instance):return b'LCST'+nonce(instance)
def closed_packet(instance,count):
    if type(count) is not int or not 0<=count<=MAX_OPERATIONS:raise STTStreamDenied()
    return b'LCCL'+nonce(instance)+struct.pack('!H',count)+b'\x01\x01'

def require_ready(raw,instance):
    if type(raw) is not bytes or raw!=ready_packet(instance):raise STTStreamDenied()

def require_closed(raw,instance,count):
    if type(raw) is not bytes or raw!=closed_packet(instance,count):raise STTStreamDenied()
