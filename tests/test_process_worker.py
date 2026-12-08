"""Bounded synthetic process protocol and actual Windows child lifecycle."""
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import io
import json
import os
import struct
import threading
import time
import unittest
from unittest.mock import patch
from backend.livecue.workers import process_protocol as p
from backend.livecue.workers.synthetic_process import (
    ProcessContext, SyntheticProcessWorker, SyntheticFault, ProcessWorkerDenied)


class ProcessProtocolTests(unittest.TestCase):
    def hello(self):
        return dict(v=1,type='hello',instance='1'*32,pid=1,mode='synthetic-hash-v1',
                    sdk_free=True,env_keys=['PATH','SYSTEMROOT'])

    def test_strict_json_roundtrip(self):
        message=self.hello()
        self.assertEqual(p.decode(p.encode(message)),message)

    def test_duplicate_unknown_and_boolean_version_rejected(self):
        raw=p.encode(self.hello())
        for value in (raw[:-1]+b',"v":1}',raw[:-1]+b',"extra":1}',raw.replace(b'"v":1',b'"v":true')):
            with self.subTest(value=value),self.assertRaises(p.ProcessProtocolError):p.decode(value)

    def test_numbers_depth_utf8_and_size_rejected(self):
        for value in (b'{"v":1.0}',b'{"v":NaN}',b'{"v":12345678901234567890}',
                      b'[[[[[]]]]]',b'\xff',b' '*(p.MAX_FRAME+1)):
            with self.subTest(value=value[:30]),self.assertRaises(p.ProcessProtocolError):p.decode(value)

    def test_quote_scanner_does_not_treat_escaped_quote_as_end(self):
        # Invalid identifier still rejected by schema; brackets inside this quoted
        # string must not trigger the structural depth limit before schema checks.
        text='{"v":1,"type":"stop","instance":"'+('1'*32)+'","x":"\\\"[[[[[["}'
        with self.assertRaises(p.ProcessProtocolError):p.decode(text.encode())
        self.assertEqual(p.decode(p.encode(dict(v=1,type='stop',instance='1'*32)))['type'],'stop')

    def test_context_types_and_limits(self):
        for values in (('x',True,1,1),('x',1,0,1),('bad id',1,1,1),('x',1,1,2**31)):
            with self.assertRaises(p.ProcessProtocolError):ProcessContext(*values)

    def test_base64_is_canonical_and_bounded(self):
        for value in ('AB==','?',base64.b64encode(b'x'*(p.MAX_PAYLOAD+1)).decode()):
            with self.assertRaises(p.ProcessProtocolError):p.payload_bytes(value)
        self.assertEqual(p.payload_bytes('AA=='),b'\x00')

    def test_oversized_prefix_rejected_before_body_read(self):
        calls=[]
        def read(n):
            calls.append(n)
            if len(calls)>1:self.fail('oversized frame body requested')
            return struct.pack('!I',p.MAX_FRAME+1)
        with self.assertRaises(p.ProcessProtocolError):p.read_frame(read)
        self.assertEqual(calls,[4])

    def test_partial_pipe_reads_and_writes(self):
        target=bytearray()
        def write(data):target.extend(data[:2]);return min(2,len(data))
        p.write_frame(write,self.hello())
        stream=io.BytesIO(target)
        self.assertEqual(p.read_frame(lambda n:stream.read(min(3,n))),self.hello())

    def test_truncated_frame_and_zero_write(self):
        with self.assertRaises(EOFError):p.read_frame(io.BytesIO(b'\0\0').read)
        with self.assertRaises(p.ProcessProtocolError):p.write_frame(lambda data:0,self.hello())


class SyntheticProcessTests(unittest.TestCase):
    def setUp(self):
        self.context=ProcessContext('synthetic-test',1,1,1)
        self.workers=[]

    def tearDown(self):
        for worker in self.workers:
            worker.close()
            with ThreadPoolExecutor(1) as pool:
                self.assertTrue(pool.submit(worker.wait_stopped,3).result(timeout=4))
            view=worker.read()
            self.assertFalse(view.supervisor_alive)
            self.assertFalse(view.io_threads_alive)
            self.assertTrue(view.cleanup_confirmed)
            if view.pid is not None:
                self.assertTrue(view.child_exit_confirmed)
                self.assertFalse(view.child_alive_observed)

    def until(self,predicate,timeout=4):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            if predicate():return
            time.sleep(.005)
        self.fail('bounded synthetic process observation timeout')

    def make(self,fault=SyntheticFault.NONE,start=True):
        w=SyntheticProcessWorker(self.context,synthetic_mode=True,fault=fault)
        self.workers.append(w)
        if start:
            w.start(user_confirmed=True)
            self.until(lambda:w.read().ready or w.read().cleanup_confirmed)
            self.assertTrue(w.read().ready,w.read())
        return w

    def submit(self,w,name='request',**options):
        return w.submit(name,b'synthetic-only',expected=self.context,user_confirmed=True,**options)

    def outcome(self,w):
        self.until(lambda:not w.read().busy)
        result=w.drain_results()
        self.assertEqual(len(result),1)
        return result[0]

    def started(self,w):
        self.until(lambda:w.read().active_stage=='started')

    def test_cold_and_explicit_start_required(self):
        with self.assertRaises(ProcessWorkerDenied):SyntheticProcessWorker(self.context)
        with self.assertRaises(ProcessWorkerDenied):SyntheticProcessWorker(self.context,synthetic_mode=True,fault='arbitrary-command')
        w=self.make(start=False)
        self.assertIsNone(w.read().pid)
        self.assertFalse(w.read().supervisor_alive)
        with self.assertRaises(ProcessWorkerDenied):w.start()
        with self.assertRaises(ProcessWorkerDenied):self.submit(w)

    def test_child_roundtrip_pid_sdk_and_minimal_environment(self):
        # Set only a fresh synthetic canary; never enumerate/copy parent secrets.
        key='LIVECUE_SYNTHETIC_PROCESS_CANARY_7F1'
        self.assertNotIn(key,os.environ)
        os.environ[key]='synthetic-not-a-key'
        try:w=self.make()
        finally:del os.environ[key]
        view=w.read()
        self.assertNotEqual(view.pid,os.getpid())
        self.assertTrue(view.sdk_free)
        self.assertEqual(view.env_keys,('PATH','SYSTEMROOT'))
        ticket=self.submit(w)
        result=self.outcome(w)
        self.assertIs(result.ticket,ticket)
        self.assertEqual(result.status,'completed')
        self.assertEqual(result.digest,hashlib.sha256(b'synthetic-only').hexdigest())
        self.assertNotIn('synthetic-only',repr(result))
        self.assertEqual(result.size,14)

    def test_single_outstanding_and_replay_refused(self):
        w=self.make();self.submit(w,delay_ms=100)
        with self.assertRaises(ProcessWorkerDenied):self.submit(w,'other')
        self.outcome(w)
        with self.assertRaises(ProcessWorkerDenied):self.submit(w)

    def test_result_backpressure_keeps_close_admissible(self):
        w=self.make()
        for n in range(8):
            self.submit(w,str(n));self.until(lambda:not w.read().busy)
        self.assertEqual(w.read().results_pending,8)
        with self.assertRaises(ProcessWorkerDenied):self.submit(w,'ninth')
        w.close()
        self.assertTrue(w.read().closing)

    def test_cancel_requires_original_ticket_and_discards(self):
        w=self.make();ticket=self.submit(w,delay_ms=500);self.started(w)
        with self.assertRaises(ProcessWorkerDenied):w.cancel(replace(ticket),user_confirmed=True)
        with self.assertRaises(ProcessWorkerDenied):w.cancel(ticket)
        w.cancel(ticket,user_confirmed=True)
        result=self.outcome(w)
        self.assertEqual((result.status,result.code,result.digest),('discarded','cancelled',None))
        self.submit(w,'second');self.assertEqual(self.outcome(w).status,'completed')

    def test_late_result_after_cancel_never_exposes_digest(self):
        w=self.make(SyntheticFault.IGNORE_CANCEL)
        ticket=self.submit(w,delay_ms=150);self.started(w)
        w.cancel(ticket,user_confirmed=True)
        result=self.outcome(w)
        self.assertEqual(result.code,'cancelled')
        self.assertIsNone(result.digest)
        self.assertTrue(w.read().ready)

    def test_context_advance_invalidates_started_job(self):
        w=self.make(SyntheticFault.IGNORE_CANCEL)
        self.submit(w,delay_ms=100);self.started(w)
        new=ProcessContext(self.context.session_id,2,3,2)
        w.advance(new,user_confirmed=True)
        with self.assertRaises(ProcessWorkerDenied):self.submit(w,'stale')
        result=self.outcome(w)
        self.assertEqual((result.code,result.digest),('context_changed',None))
        w.submit('new',b'new-synthetic',expected=new,user_confirmed=True)
        self.assertEqual(self.outcome(w).status,'completed')
        with self.assertRaises(ProcessWorkerDenied):w.advance(self.context,user_confirmed=True)

    def test_queued_cancel_context_and_stop_drop_before_native_job_write(self):
        import backend.livecue.workers.synthetic_process as module
        for action in ('cancel','context','stop'):
            with self.subTest(action=action):
                w=self.make(start=False)
                obtained=threading.Event();release=threading.Event();written=[]
                original_get=w._out.get;original_write=module.write_frame
                def get(*args,**kwargs):
                    message=original_get(*args,**kwargs)
                    if message['type']=='job':
                        obtained.set()
                        if not release.wait(1):raise AssertionError('test writer gate timeout')
                    return message
                def write(write_fn,message):
                    written.append(message['type'])
                    return original_write(write_fn,message)
                with patch.object(w._out,'get',get),patch.object(module,'write_frame',write):
                    try:
                        w.start(user_confirmed=True);self.until(lambda:w.read().ready)
                        ticket=self.submit(w)
                        self.assertTrue(obtained.wait(1))
                        self.assertEqual(w.read().active_stage,'enqueued')
                        if action=='cancel':w.cancel(ticket,user_confirmed=True)
                        elif action=='context':w.advance(ProcessContext(self.context.session_id,1,2,2),user_confirmed=True)
                        else:w.close()
                        release.set()
                        result=self.outcome(w)
                        self.assertEqual(result.code,'context_changed' if action=='context' else 'cancelled')
                        self.assertNotIn('job',written)
                    finally:
                        release.set();w.close()
                        with ThreadPoolExecutor(1) as pool:self.assertTrue(pool.submit(w.wait_stopped,3).result())

    def test_completed_but_undelivered_result_cancel_is_fenced(self):
        w=self.make();ticket=self.submit(w)
        self.until(lambda:not w.read().busy)
        with self.assertRaises(ProcessWorkerDenied):w.cancel(replace(ticket),user_confirmed=True)
        w.cancel(ticket,user_confirmed=True)
        result=w.drain_results()[0]
        self.assertEqual((result.status,result.code,result.digest),('discarded','cancelled',None))

    def test_completed_but_undelivered_result_context_is_fenced(self):
        w=self.make();self.submit(w);self.until(lambda:not w.read().busy)
        w.advance(ProcessContext(self.context.session_id,1,2,2),user_confirmed=True)
        result=w.drain_results()[0]
        self.assertEqual((result.code,result.digest),('context_changed',None))

    def test_completed_but_undelivered_result_stop_is_fenced(self):
        w=self.make();self.submit(w);self.until(lambda:not w.read().busy)
        w.close();result=w.drain_results()[0]
        self.assertEqual((result.code,result.digest),('cancelled',None))

    def test_expired_request_is_discarded(self):
        w=self.make();self.submit(w,ttl_ms=40,delay_ms=200)
        result=self.outcome(w)
        self.assertEqual(result.code,'expired');self.assertIsNone(result.digest)

    def test_completed_result_expired_before_consumer_is_discarded(self):
        w=self.make();ticket=self.submit(w,ttl_ms=100)
        self.until(lambda:not w.read().busy)
        self.until(lambda:time.monotonic_ns()>=ticket.deadline_ns)
        result=w.drain_results()[0]
        self.assertEqual((result.code,result.digest),('expired',None))

    def test_stalled_child_cancel_forces_owned_exit(self):
        w=self.make(SyntheticFault.STALL)
        ticket=self.submit(w);self.started(w);w.cancel(ticket,user_confirmed=True)
        self.until(lambda:w.read().cleanup_confirmed)
        self.assertTrue(w.read().forced)
        self.assertEqual(w.read().error_code,'child_cancel_timeout')
        self.assertEqual(self.outcome(w).code,'cancelled')
        with self.assertRaises(ProcessWorkerDenied):w.start(user_confirmed=True)

    def test_stalled_child_stop_reaped_without_ui_join(self):
        w=self.make(SyntheticFault.STALL)
        self.submit(w);self.started(w)
        before=time.monotonic();w.close()
        self.assertLess(time.monotonic()-before,.05)
        self.until(lambda:w.read().cleanup_confirmed)
        self.assertTrue(w.read().forced)
        self.assertEqual(self.outcome(w).code,'cancelled')

    def test_crash_does_not_restart(self):
        w=self.make(SyntheticFault.CRASH);pid=w.read().pid
        self.submit(w);self.until(lambda:w.read().cleanup_confirmed)
        self.assertEqual(w.read().pid,pid)
        self.assertEqual(w.read().exit_code,7)
        self.assertEqual(w.read().error_code,'child_exited_unexpectedly')
        self.assertFalse(w.read().forced)
        self.assertEqual(self.outcome(w).status,'failed')
        with self.assertRaises(ProcessWorkerDenied):self.submit(w,'again')

    def test_wrong_instance_result_rejected(self):
        w=self.make(SyntheticFault.BAD_INSTANCE);self.submit(w)
        self.until(lambda:w.read().cleanup_confirmed)
        self.assertEqual(w.read().error_code,'child_protocol_rejected')
        self.assertIsNone(self.outcome(w).digest)

    def test_oversized_child_frame_rejected(self):
        w=self.make(SyntheticFault.OVERSIZED);self.submit(w)
        self.until(lambda:w.read().cleanup_confirmed)
        self.assertEqual(w.read().error_code,'child_protocol_rejected')
        self.assertIsNone(self.outcome(w).digest)

    def test_ui_reads_do_not_poll_native_process(self):
        w=self.make()
        process=w._process;original=process.poll;owner=threading.current_thread()
        def poll():
            if threading.current_thread() is owner:self.fail('native poll from owner/UI')
            return original()
        with patch.object(process,'poll',poll):
            for _ in range(10):self.assertTrue(w.read().ready)
            with self.assertRaises(ProcessWorkerDenied):w.wait_stopped()

    def test_request_history_cap_and_metadata_fences(self):
        w=self.make();w.MAX_REQUEST_IDS=1
        self.submit(w);self.outcome(w)
        with self.assertRaises(ProcessWorkerDenied):self.submit(w,'second')
        for opts in ({'ttl_ms':True},{'delay_ms':1001},{'ttl_ms':3001}):
            with self.assertRaises(ProcessWorkerDenied):self.submit(w,'invalid',**opts)
        with self.assertRaises(ProcessWorkerDenied):w.advance(ProcessContext(self.context.session_id,2,1,1),user_confirmed=True)
        with self.assertRaises(ProcessWorkerDenied):w.advance(ProcessContext('another',1,1,2),user_confirmed=True)

    def test_stop_before_start_is_cleanup_without_false_child_exit(self):
        w=self.make(start=False);w.close()
        self.assertTrue(w.read().cleanup_confirmed)
        self.assertFalse(w.read().child_exit_confirmed)
        with self.assertRaises(ProcessWorkerDenied):w.start(user_confirmed=True)


if __name__=='__main__':unittest.main()
