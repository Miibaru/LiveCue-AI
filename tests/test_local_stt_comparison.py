"""Same-root PCM comparison; synthetic samples and fake inference only."""
from concurrent.futures import ThreadPoolExecutor
from array import array
import threading,time,unittest
from backend.livecue.application.local_stt_comparison import PCMComparison,ComparisonError
from backend.livecue.providers.contracts import Cancellation

class PCMComparisonTests(unittest.TestCase):
    def pair(self):return PCMComparison(array('f',[.02]*4800+[.01]*16000),trim_samples=4800)
    def token(self):return Cancellation(time.monotonic()+10,time.monotonic)
    def run_worker(self,pair,infer,token=None,**kw):
        with ThreadPoolExecutor(1) as pool:return pool.submit(pair.run,infer,token or self.token(),**kw).result(2)
    def test_same_root_overlap_identical_and_owned_buffers_erased(self):
        pair=self.pair();copies={};borrowed=[];token=self.token()
        def infer(label,pcm,cancellation,*,timeout):
            self.assertIs(cancellation,token);self.assertLessEqual(timeout,5);self.assertTrue(pcm.readonly)
            copies[label]=bytes(pcm);borrowed.append(pcm);return 'synthetic private '+label
        result=self.run_worker(pair,infer,token)
        self.assertEqual(copies['candidate'][9600:],copies['baseline'])
        self.assertTrue(pair.erased);self.assertTrue(all(not any(view) for view in borrowed))
        self.assertNotIn('synthetic private',repr(result));self.assertEqual(result.metadata['calls'],2)
        result.clear();self.assertFalse(result.texts)
    def test_invalid_or_unbounded_inputs_are_rejected(self):
        for samples,trim in (([0.]*192001,0),([.1]*9600,800),([.1]*16000,True),([.1]*16000,4801),([float('nan')]*9600,0),([float('inf')]*9600,0),([2.]*9600,0),([0.]*9600,0)):
            with self.subTest(trim=trim),self.assertRaises(ComparisonError):PCMComparison(samples,trim_samples=trim)
    def test_pre_cancel_never_calls_inference(self):
        pair=self.pair();token=self.token();token.cancel();calls=[]
        with self.assertRaisesRegex(ComparisonError,'comparison_cancelled'):
            self.run_worker(pair,lambda *a,**k:calls.append(1),token)
        self.assertEqual(calls,[]);self.assertTrue(pair.erased)
    def test_stop_during_first_call_discards_late_reply_and_second_call(self):
        pair=self.pair();entered=threading.Event();calls=[];token=self.token()
        def infer(label,pcm,cancel,**kw):
            calls.append(label);entered.set()
            while not cancel.cancelled:cancel._event.wait(.005)
            return 'synthetic late reply'
        with ThreadPoolExecutor(1) as pool:
            future=pool.submit(pair.run,infer,token);self.assertTrue(entered.wait(1));pair.stop()
            with self.assertRaisesRegex(ComparisonError,'comparison_cancelled'):future.result(1)
        self.assertEqual(calls,['baseline']);self.assertTrue(pair.erased)
    def test_original_deadline_is_not_reset_for_second_call(self):
        pair=self.pair();clock=[0.];token=Cancellation(1.,lambda:clock[0]);calls=[]
        def infer(label,*a,**kw):calls.append(label);clock[0]=2.;return 'synthetic'
        with self.assertRaisesRegex(ComparisonError,'comparison_cancelled'):self.run_worker(pair,infer,token)
        self.assertEqual(calls,['baseline']);self.assertTrue(pair.erased)
    def test_second_call_failure_returns_no_partial_result_or_private_error(self):
        for error in (ValueError('synthetic private error'),ComparisonError('synthetic private error')):
            pair=self.pair()
            def infer(label,*a,**kw):
                if label=='candidate':raise error
                return 'synthetic private text'
            with self.assertRaisesRegex(ComparisonError,'^comparison_failed$'):self.run_worker(pair,infer)
            self.assertTrue(pair.erased)
    def test_reverse_order_and_one_shot_budget(self):
        pair=self.pair();calls=[]
        def infer(label,*a,**kw):calls.append(label);return ''
        result=self.run_worker(pair,infer,order=('candidate','baseline'))
        self.assertEqual(calls,['candidate','baseline']);self.assertEqual(result.metadata['calls'],2)
        with self.assertRaisesRegex(ComparisonError,'comparison_consumed'):self.run_worker(pair,infer)
        self.assertEqual(len(calls),2)
    def test_main_thread_cannot_run_inference(self):
        pair=self.pair()
        with self.assertRaisesRegex(ComparisonError,'worker_required'):pair.run(lambda *a,**k:'',self.token())
        pair.stop();self.assertTrue(pair.erased)
    def test_worker_with_running_async_event_loop_cannot_infer(self):
        import asyncio
        pair=self.pair();calls=[]
        async def task():
            with self.assertRaisesRegex(ComparisonError,'worker_required'):
                pair.run(lambda *a,**k:calls.append(1) or '',self.token())
        try:
            with ThreadPoolExecutor(1) as pool:pool.submit(asyncio.run,task()).result(2)
        finally:pair.stop()
        self.assertEqual(calls,[]);self.assertTrue(pair.erased)
    def test_invalid_text_is_not_returned(self):
        pair=self.pair()
        with self.assertRaisesRegex(ComparisonError,'invalid_result'):self.run_worker(pair,lambda *a,**k:'x'*2001)
        self.assertTrue(pair.erased)
    def test_unconnected_core_needs_no_socket_or_process(self):
        from unittest.mock import patch
        with patch('socket.socket',side_effect=AssertionError('no socket')),patch('subprocess.Popen',side_effect=AssertionError('no process')):
            result=self.run_worker(self.pair(),lambda *a,**k:'synthetic')
        self.assertFalse(result.metadata['engine_verified'])
    def test_context_exit_erases_unstarted_buffers(self):
        pair=self.pair()
        with self.assertRaisesRegex(ValueError,'synthetic failure'):
            with pair:raise ValueError('synthetic failure')
        self.assertTrue(pair.erased)
    def test_zero_trim_control_and_deadline_budget_refusal(self):
        pair=PCMComparison([.01]*16000,trim_samples=0);seen=[]
        self.run_worker(pair,lambda label,pcm,*a,**k:seen.append(bytes(pcm)) or '')
        self.assertEqual(seen[0],seen[1])
        pair=self.pair()
        with pair,self.assertRaisesRegex(ComparisonError,'invalid_deadline'):
            self.run_worker(pair,lambda *a,**k:self.fail('must not infer'),Cancellation(time.monotonic()+20,time.monotonic))
        self.assertTrue(pair.erased)
