"""PDF-only bounded binary packets. No pickle, path, executable or JSON payload.

The caller owns deadlines and cancellation; blocking read/write belongs only in
owned IO threads/children, never in a GUI thread or the ASGI event loop.
"""
import struct

MAX_INPUT = 20 * 1024 * 1024
MAX_OUTPUT = 3 * 1024 * 1024
MAGIC = b'LCP1'


class PdfFrameError(ValueError):
    def __init__(self):
        super().__init__('invalid_pdf_byte_frame')


def _limit(limit):
    if type(limit) is not int or limit not in (MAX_INPUT, MAX_OUTPUT):
        raise PdfFrameError()


def read_frame(read, *, limit):
    _limit(limit)
    def exact(size):
        value = bytearray()
        while len(value) < size:
            requested = min(65536, size-len(value))
            chunk = read(requested)
            if type(chunk) is not bytes or not 0 < len(chunk) <= requested:
                raise PdfFrameError()
            value.extend(chunk)
        return bytes(value)
    header = exact(8)
    size = struct.unpack('!I', header[4:])[0]
    if header[:4] != MAGIC or not 1 <= size <= limit:
        raise PdfFrameError()
    return exact(size)


def write_frame(write, payload, *, limit):
    _limit(limit)
    if type(payload) is not bytes or not 1 <= len(payload) <= limit:
        raise PdfFrameError()
    for part in (MAGIC + struct.pack('!I', len(payload)), payload):
        pending = memoryview(part)
        while pending:
            count = write(pending[:65536])
            if type(count) is not int or not 1 <= count <= min(65536, len(pending)):
                raise PdfFrameError()
            pending = pending[count:]


def decode_single(raw, *, limit):
    from io import BytesIO
    _limit(limit)
    if type(raw) is not bytes or not 8 < len(raw) <= limit+8:
        raise PdfFrameError()
    stream = BytesIO(raw)
    value = read_frame(stream.read, limit=limit)
    if stream.read(1):
        raise PdfFrameError()
    return value
