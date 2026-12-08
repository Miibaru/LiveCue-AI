"""Fixed STT byte framing; blocking IO belongs in owned workers/children."""
from io import BytesIO
import struct
from .stt_protocol import MAX_REQUEST, MAX_RESPONSE
MAGIC = b'LCT1'

class STTFrameDenied(ValueError):
    def __init__(self):super().__init__('invalid_stt_byte_frame')

def _limit(limit):
    if type(limit) is not int or limit not in (MAX_REQUEST,MAX_RESPONSE):raise STTFrameDenied()

def read_frame(read,*,limit):
    _limit(limit)
    def exact(size):
        result=bytearray()
        while len(result)<size:
            requested=min(65536,size-len(result));block=read(requested)
            if type(block) is not bytes or not 0<len(block)<=requested:raise STTFrameDenied()
            result.extend(block)
        return bytes(result)
    header=exact(8);size=struct.unpack('!I',header[4:])[0]
    if header[:4]!=MAGIC or not 1<=size<=limit:raise STTFrameDenied()
    return exact(size)

def write_frame(write,raw,*,limit):
    _limit(limit)
    if type(raw) is not bytes or not 1<=len(raw)<=limit:raise STTFrameDenied()
    for block in (MAGIC+struct.pack('!I',len(raw)),raw):
        pending=memoryview(block)
        while pending:
            count=write(pending[:65536])
            if type(count) is not int or not 1<=count<=min(65536,len(pending)):raise STTFrameDenied()
            pending=pending[count:]

def decode_single(raw,*,limit):
    _limit(limit)
    if type(raw) is not bytes or not 8<len(raw)<=limit+8:raise STTFrameDenied()
    stream=BytesIO(raw);result=read_frame(stream.read,limit=limit)
    if stream.read(1):raise STTFrameDenied()
    return result
