"""Shared bounded binary framing; callers separately validate message schemas."""
import struct

HARD_LIMIT=65536


class BoundedFrameError(ValueError):
    def __init__(self):super().__init__('invalid_bounded_process_frame')


def _limit(value):
    if type(value) is not int or not 1<=value<=HARD_LIMIT:raise BoundedFrameError()


def read_packet(read,*,limit):
    _limit(limit)
    def exact(size):
        result=bytearray()
        while len(result)<size:
            chunk=read(size-len(result))
            if chunk==b'':raise EOFError('process_pipe_closed')
            if type(chunk) is not bytes or len(chunk)>size-len(result):raise BoundedFrameError()
            result.extend(chunk)
        return bytes(result)
    size=struct.unpack('!I',exact(4))[0]
    if not 1<=size<=limit:raise BoundedFrameError()
    return exact(size)


def write_packet(write,raw,*,limit):
    _limit(limit)
    if type(raw) is not bytes or not 1<=len(raw)<=limit:raise BoundedFrameError()
    pending=memoryview(struct.pack('!I',len(raw))+raw)
    while pending:
        written=write(pending)
        if type(written) is not int or not 1<=written<=len(pending):raise BoundedFrameError()
        pending=pending[written:]
