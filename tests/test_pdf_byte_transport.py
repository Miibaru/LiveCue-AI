"""Synthetic bounded byte transport; no PDF is parsed, no socket/user file."""
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import struct
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from pdf_byte_frame import MAX_INPUT, MAX_OUTPUT, PdfFrameError, decode_single, read_frame, write_frame
from pdf_transport_probe import run_probe
from windows_owned_job import OwnedJobError

AUDITS = []
APP_READY = (ROOT/'.venv-app/Lib/site-packages/pypdf/__init__.py').is_file()


class PdfFrameTests(unittest.TestCase):
    def test_short_reads_and_writes_preserve_binary(self):
        payload = b'\x00\xff\x80hello' * 10000
        raw = bytearray()
        def write(part): raw.extend(part[:3]); return min(3, len(part))
        write_frame(write, payload, limit=MAX_INPUT)
        stream = BytesIO(raw)
        self.assertEqual(read_frame(lambda n: stream.read(min(n, 2)), limit=MAX_INPUT), payload)

    def test_bad_header_size_and_truncation(self):
        for raw in (b'', b'LCP1', b'LCP1'+struct.pack('!I', 0), b'WRNG'+struct.pack('!I', 1)+b'a',
                    b'LCP1'+struct.pack('!I', MAX_OUTPUT+1), b'LCP1'+struct.pack('!I', 2)+b'a'):
            with self.subTest(raw=raw[:8]):
                with self.assertRaises(PdfFrameError): read_frame(BytesIO(raw).read, limit=MAX_OUTPUT)

    def test_oversized_header_rejected_before_body_read(self):
        reads = []
        def read(size): reads.append(size); return b'LCP1'+struct.pack('!I', MAX_INPUT+1)
        with self.assertRaises(PdfFrameError): read_frame(read, limit=MAX_INPUT)
        self.assertEqual(reads, [8])

    def test_multiple_frames_and_trailing_bytes_rejected(self):
        raw = b'LCP1'+struct.pack('!I', 1)+b'a'
        self.assertEqual(decode_single(raw, limit=MAX_OUTPUT), b'a')
        for extra in (b'x', raw):
            with self.assertRaises(PdfFrameError): decode_single(raw+extra, limit=MAX_OUTPUT)

    def test_strict_types_and_fixed_caps(self):
        for cap in (True, 1, -1, MAX_INPUT+1):
            with self.assertRaises(PdfFrameError): read_frame(BytesIO().read, limit=cap)
        for value in (b'', 'abc', bytearray(b'a'), memoryview(b'a')):
            with self.assertRaises(PdfFrameError): write_frame(lambda p: len(p), value, limit=MAX_INPUT)
        for count in (None, True, 0, -1, 100):
            with self.assertRaises(PdfFrameError): write_frame(lambda p: count, b'a', limit=MAX_INPUT)

    def test_admission_does_not_start_unconfirmed_or_invalid_requests(self):
        for kw in ({}, {'user_confirmed':1}, {'user_confirmed':True, 'mode':'exec'},
                   {'user_confirmed':True, 'timeout':float('nan')},
                   {'user_confirmed':True, 'timeout':True}, {'user_confirmed':True,'cancel':object()}):
            with self.assertRaises(OwnedJobError): run_probe(b'synthetic', **kw)
        for data in ('abc', b'', b'x'*(MAX_INPUT+1)):
            with self.assertRaises(OwnedJobError): run_probe(data, user_confirmed=True)


@unittest.skipUnless(os.name=='nt' and APP_READY, 'Approved Windows app pypdf runtime required')
class PdfTransportNativeTests(unittest.TestCase):
    def run_case(self, mode='runtime', *, payload=b'synthetic\x00\xff', **kwargs):
        result = run_probe(payload, mode=mode, user_confirmed=True, **kwargs)
        if result.audit:
            AUDITS.append(dict(case=self._testMethodName, **result.audit))
            row = result.audit
            self.assertTrue(row['cleanup_verified'], row)
            self.assertTrue(row['input_thread_stopped'])
            self.assertTrue(row['capture_threads_stopped'])
            self.assertEqual(row['final_accounting']['active'], 0)
            self.assertEqual(row['native_limits'], dict(flags=0x2308, active_process_limit=1,
                process_memory_bytes=512*1024*1024, job_memory_bytes=512*1024*1024))
            self.assertEqual(row['pre_resume_accounting']['active'], 1)
            self.assertTrue(row['job_assigned'])
            self.assertEqual(row['primary_resume']['previous_suspend_count'], 1)
        return result

    def test_real_app_package_import_after_resource_assignment(self):
        payload = b'synthetic-private-data\x00\xff'
        result = self.run_case(payload=payload)
        self.assertEqual(result.status, 'completed', result.audit)
        response = json.loads(result.response)
        self.assertEqual(response['version'], '6.21.1')
        self.assertEqual(response['digest'], hashlib.sha256(payload).hexdigest())
        self.assertNotIn('synthetic-private-data', repr(result))
        self.assertNotIn(response['digest'], json.dumps(result.audit))

    def test_maximum_input_is_sent_without_pipe_deadlock(self):
        result = self.run_case(payload=b'\xab'*MAX_INPUT)
        self.assertEqual(result.status, 'completed', result.audit)
        self.assertEqual(json.loads(result.response)['size'], MAX_INPUT)

    def test_blocked_large_input_has_deadline_and_writer_is_joined(self):
        result = self.run_case('no_read', payload=b'\xaa'*MAX_INPUT, timeout=.4)
        self.assertEqual(result.status, 'deadline', result.audit)
        self.assertIsNone(result.response)
        self.assertLess(result.audit['seconds'], 4)

    def test_cancellation_while_large_input_is_blocked(self):
        event = threading.Event()
        timer = threading.Timer(.3, event.set); timer.start()
        try: result = self.run_case('no_read', payload=b'\xaa'*MAX_INPUT, cancel=event)
        finally: timer.cancel(); timer.join()
        self.assertEqual(result.status, 'cancelled', result.audit)
        self.assertIsNone(result.response)

    def test_processing_deadline(self):
        result = self.run_case('stall', timeout=.4)
        self.assertEqual(result.status, 'deadline', result.audit)
        self.assertIsNone(result.response)

    def test_flood_has_bounded_capture_and_no_result(self):
        result = self.run_case('flood')
        self.assertEqual(result.status, 'output_limit', result.audit)
        self.assertIsNone(result.response)
        self.assertLessEqual(result.audit['output_captured_bytes'], MAX_OUTPUT+8)

    def test_invalid_frame_and_trailing_bytes_rejected(self):
        for mode in ('malformed', 'trailing'):
            with self.subTest(mode=mode):
                result = self.run_case(mode)
                self.assertEqual(result.status, 'invalid_response', result.audit)
                self.assertIsNone(result.response)

    def test_host_failure_redacts_stderr_and_response(self):
        result = self.run_case('failed')
        self.assertEqual(result.status, 'host_failed', result.audit)
        self.assertNotIn('synthetic-private-content', json.dumps(result.audit))
        self.assertNotIn('text', result.audit)
        self.assertIsNone(result.response)

    def test_pre_cancelled_request_creates_no_child(self):
        event = threading.Event(); event.set()
        result = self.run_case(cancel=event)
        self.assertEqual(result.status, 'cancelled')
        self.assertEqual(result.audit, {})

    def test_busy_is_not_queued(self):
        import pdf_transport_probe
        pdf_transport_probe._SINGLE.acquire()
        try: result = self.run_case()
        finally: pdf_transport_probe._SINGLE.release()
        self.assertEqual(result.status, 'busy')
        self.assertEqual(result.audit, {})
