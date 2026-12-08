"""Explicit asynchronous SDK-free PCM, bounded metadata and current handoff."""
from dataclasses import replace
from threading import Event,current_thread
import time
import unittest
from unittest.mock import patch
from test_stt_workflow import HandoffFixture,worker
from backend.livecue.application.stt_demo_worker import SyntheticSTTDemoWorker,STTDemoDenied
from backend.livecue.providers.contracts import TranscriptEvent

class STTDemoWorkerTests(unittest.TestCase):
    native=False
    mode='transcribe'
    def setUp(self):
        self.fx=HandoffFixture();self.fx.native=self.native;self.fx.mode=self.mode;self.fx.setUp()
        self.demo=SyntheticSTTDemoWorker(self.fx.bridge,synthetic_confirmed=True)
        self.addCleanup(self.cleanup)
    def cleanup(self):
        self.demo.cancel(close=True);self.assertTrue(worker(lambda:self.demo.wait_stopped(10)),self.demo.read())
        self.fx.tearDown();self.fx.doCleanups()
    def until(self,predicate):
        end=time.monotonic()+5
        while time.monotonic()<end:
            if v:=predicate():return v
            time.sleep(.002)
        self.fail('synthetic STT worker timeout')
    def start(self):self.demo.start();self.until(lambda:self.demo.read().ready)
    def post(self):return self.demo.post(self.fx.session.snapshot(),user_confirmed=True)
    def result(self):return self.until(lambda:self.demo.drain_results())[-1]
    def test_explicit_composition_start_and_user_action_required_no_implicit_child(self):
        with self.assertRaises(STTDemoDenied):SyntheticSTTDemoWorker(self.fx.bridge)
        with self.assertRaises(STTDemoDenied):self.post()
        self.assertFalse(self.fx.provider.status()['native']);self.start()
        with self.assertRaises(STTDemoDenied):self.demo.post(self.fx.session.snapshot())
        self.assertFalse(self.fx.provider.status()['native']);self.assertEqual(self.fx.llm.calls,0)
    def test_explicit_fixture_commits_on_worker_and_does_not_generate(self):
        self.start();ticket=self.post();r=self.result()
        self.assertIs(r.ticket,ticket);self.assertEqual((r.status,r.disposition),('completed','confirmed'))
        self.assertEqual(self.fx.flow.transcript_origin(self.fx.flow._speech[r.segment_id]),'simulated_stt');self.assertEqual(self.fx.llm.calls,0)
    def test_ui_admission_never_reads_backend_or_waits_for_transcription(self):
        self.start();ui=current_thread();original=self.fx.session.snapshot
        def guarded():
            if current_thread() is ui:raise AssertionError('GUI backend read')
            return original()
        expected=original();held=Event();entered=Event();fake=self.fx.fake
        def slow(*args):entered.set();held.wait(2);return fake(*args)
        with patch.object(self.fx.session,'snapshot',side_effect=guarded),patch.object(self.fx.provider,'transcribe',side_effect=slow):
            start=time.monotonic();self.demo.post(expected,user_confirmed=True);self.assertLess(time.monotonic()-start,.1)
            self.assertTrue(entered.wait(1));self.assertTrue(self.demo.read().busy);held.set();self.result()
    def test_single_slot_denies_overlapping_request_without_queue(self):
        self.start();entered=Event();go=Event();fake=self.fx.fake
        def slow(*a):entered.set();go.wait(2);return fake(*a)
        with patch.object(self.fx.provider,'transcribe',side_effect=slow):
            self.post();self.assertTrue(entered.wait(1))
            with self.assertRaises(STTDemoDenied):self.post()
            go.set();self.result()
        self.assertEqual(len(self.fx.flow._speech),1)
    def test_wrong_thread_post_drain_and_ui_join_are_denied(self):
        self.start();state=self.fx.session.snapshot()
        for fn in (lambda:self.demo.post(state,user_confirmed=True),self.demo.drain_results,self.demo.start):
            with self.assertRaises(STTDemoDenied):worker(fn)
        with self.assertRaises(STTDemoDenied):self.demo.wait_stopped()
    def test_stale_expected_revision_is_rechecked_before_ingress(self):
        self.start();old=self.fx.session.snapshot();self.fx.session.pause();self.fx.session.resume()
        self.demo.post(old,user_confirmed=True);r=self.result();self.assertEqual(r.status,'discarded');self.assertFalse(self.fx.flow._speech)
        self.until(lambda:self.demo.read().exited)
        with self.assertRaises(STTDemoDenied):self.post()
    def test_pending_cancel_exact_ticket_and_metadata_only_record(self):
        self.start();self.demo._wake.clear()
        # Owner may observe at any point; active and pending cancel both fence write.
        entered=Event();go=Event();fake=self.fx.fake
        def slow(*a):entered.set();go.wait(2);return fake(*a)
        with patch.object(self.fx.provider,'transcribe',side_effect=slow):
            ticket=self.post();self.assertTrue(entered.wait(1));self.assertFalse(self.demo.cancel(replace(ticket)))
            self.assertTrue(self.demo.cancel(ticket));go.set();r=self.result()
        self.assertEqual(r.status,'discarded');self.assertFalse(self.fx.flow._speech)
        self.assertNotIn('합성 확정',repr(r));self.assertNotIn('pcm',repr(self.demo.read()).lower())
    def test_stop_during_provider_wait_discards_and_finishes_cleanup(self):
        self.start();entered=Event();go=Event();fake=self.fx.fake
        def slow(*a):entered.set();go.wait(2);return fake(*a)
        with patch.object(self.fx.provider,'transcribe',side_effect=slow):
            self.post();self.assertTrue(entered.wait(1));self.fx.session.stop();self.demo.cancel(close=True);go.set();r=self.result()
        self.assertEqual(r.status,'discarded');self.assertFalse(self.fx.flow._speech)
    def test_post_commit_cancel_does_not_falsely_claim_to_retract_confirmed_speech(self):
        self.start();committed=Event();go=Event();consume=self.fx.bridge.consume
        def held(*a):r=consume(*a);committed.set();go.wait(2);return r
        with patch.object(self.fx.bridge,'consume',side_effect=held):
            ticket=self.post();self.assertTrue(committed.wait(1));self.demo.cancel(ticket);go.set();r=self.result()
        self.assertEqual(r.status,'completed');self.assertEqual(r.disposition,'confirmed');self.assertIn(r.segment_id,self.fx.flow._speech)
    def test_backpressure_at_eight_results_until_drained(self):
        self.start()
        for _ in range(8):self.post();self.until(lambda:not self.demo.read().busy)
        with self.assertRaises(STTDemoDenied):self.post()
        self.assertEqual(len(self.demo.drain_results()),8);self.post();self.assertEqual(self.result().status,'completed')
    def test_cannot_resume_or_start_again_after_terminal_close(self):
        self.start();self.demo.cancel(close=True);self.assertTrue(worker(lambda:self.demo.wait_stopped(3)))
        self.fx.session.pause();self.fx.session.resume()
        with self.assertRaises(STTDemoDenied):self.demo.start()
        with self.assertRaises(STTDemoDenied):self.post()
    def test_queued_deadline_is_not_refreshed_before_final_consumption(self):
        self.start();entered=Event();go=Event();fake=self.fx.fake
        def slow(*a):entered.set();go.wait(2);return fake(*a)
        with patch.object(self.fx.provider,'transcribe',side_effect=slow):
            self.post();self.assertTrue(entered.wait(1));self.demo._active.cancellation._clock=lambda:self.demo._active.cancellation._deadline+1;go.set();r=self.result()
        self.assertEqual(r.status,'discarded');self.assertFalse(self.fx.flow._speech)

    def test_thread_start_failure_still_verifies_never_started_provider_cleanup(self):
        with patch('backend.livecue.application.stt_demo_worker.Thread.start',side_effect=RuntimeError('synthetic thread refusal')):
            with self.assertRaises(STTDemoDenied):self.demo.start()
        self.assertTrue(worker(lambda:self.demo.wait_stopped(3)))
        self.assertTrue(self.demo.read().cleanup_confirmed);self.assertFalse(self.demo.read().alive)
        self.assertEqual(self.fx.provider.status()['native']['reason'],'never_started')

class STTDemoNativeTests(unittest.TestCase):
    def test_multiple_explicit_requests_reuse_root_then_stop_cleans_all_resources(self):
        fx=STTDemoWorkerTests();fx.native=True;fx.setUp()
        try:
            fx.start();out=[]
            for _ in range(3):fx.post();out.append(fx.result())
            self.assertTrue(all(r.disposition=='confirmed' for r in out));self.assertEqual(len(fx.fx.flow._speech),2)
            fx.demo.cancel(close=True);self.assertTrue(worker(lambda:fx.demo.wait_stopped(10)))
            native=fx.fx.provider.status()['native'];self.assertEqual(native['accepted'],3);self.assertTrue(native['cleanup_verified']);self.assertEqual(native['final_accounting']['active'],0)
        finally:fx.doCleanups()
    def test_no_speech_preserves_context_and_does_not_insert(self):
        fx=STTDemoWorkerTests();fx.native=True;fx.mode='no_speech';fx.setUp()
        try:
            fx.start();before=fx.fx.session.snapshot();fx.post();r=fx.result()
            self.assertEqual(r.disposition,'no_speech');self.assertEqual(fx.fx.session.snapshot(),before);self.assertFalse(fx.fx.flow._speech)
        finally:fx.doCleanups()
    def test_stalled_native_cancel_remains_nonblocking_and_cleans_root(self):
        fx=STTDemoWorkerTests();fx.native=True;fx.mode='stall';fx.setUp()
        try:
            fx.start();fx.post();fx.until(lambda:fx.fx.provider.status()['active']);start=time.monotonic();fx.demo.cancel(close=True)
            self.assertLess(time.monotonic()-start,.1);self.assertTrue(worker(lambda:fx.demo.wait_stopped(10)))
            self.assertFalse(fx.fx.flow._speech);self.assertTrue(fx.fx.provider.status()['native']['cleanup_verified'])
        finally:fx.doCleanups()
