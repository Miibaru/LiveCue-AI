"""Real byte-limit/short IO checks for shared process framing."""
import io
import struct
import unittest
from backend.livecue.workers.bounded_frame import read_packet,write_packet,BoundedFrameError,HARD_LIMIT


class BoundedFrameTests(unittest.TestCase):
    def test_small_and_full_grounded_capacity_roundtrip(self):
        for size in (1,4096,32768,HARD_LIMIT):
            with self.subTest(size=size):
                target=bytearray()
                def write(data):target.extend(data[:333]);return min(333,len(data))
                raw=b's'*size;write_packet(write,raw,limit=HARD_LIMIT)
                stream=io.BytesIO(target)
                self.assertEqual(read_packet(lambda n:stream.read(min(123,n)),limit=HARD_LIMIT),raw)

    def test_oversize_prefix_does_not_read_body(self):
        calls=[]
        def read(n):calls.append(n);return struct.pack('!I',32769)
        with self.assertRaises(BoundedFrameError):read_packet(read,limit=32768)
        self.assertEqual(calls,[4])

    def test_invalid_limit_before_io(self):
        for limit in (True,0,-1,HARD_LIMIT+1,1.5):
            with self.assertRaises(BoundedFrameError):read_packet(lambda n:self.fail('unexpected IO'),limit=limit)
            with self.assertRaises(BoundedFrameError):write_packet(lambda n:self.fail('unexpected IO'),b's',limit=limit)

    def test_empty_and_oversized_outbound_before_io(self):
        for raw in (b'',b'x'*4097,'text'):
            with self.assertRaises(BoundedFrameError):write_packet(lambda n:self.fail('unexpected IO'),raw,limit=4096)

    def test_truncated_header_body_and_zero_length(self):
        for raw in (b'',b'\0\0',struct.pack('!I',2)+b'x'):
            with self.assertRaises(EOFError):read_packet(io.BytesIO(raw).read,limit=32)
        with self.assertRaises(BoundedFrameError):read_packet(io.BytesIO(b'\0'*4).read,limit=32)

    def test_invalid_short_write_count(self):
        for count in (None,True,0,-1,999):
            with self.assertRaises(BoundedFrameError):write_packet(lambda n:count,b's',limit=32)

    def test_read_callback_must_respect_requested_length(self):
        with self.assertRaises(BoundedFrameError):read_packet(lambda n:b'0'*(n+1),limit=32)
        with self.assertRaises(BoundedFrameError):read_packet(lambda n:None,limit=32)

    def test_hash_protocol_remains_at_original_4096_limit(self):
        from backend.livecue.workers.process_protocol import read_frame,ProcessProtocolError
        with self.assertRaises(ProcessProtocolError):read_frame(io.BytesIO(struct.pack('!I',4097)).read)


if __name__=='__main__':unittest.main()
