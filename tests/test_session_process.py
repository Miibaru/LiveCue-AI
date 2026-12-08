"""Current EngineSession -> owned synthetic child integration; no real model."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import threading
import time
import unittest
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.session_synthetic_process import SessionSyntheticProcess,SessionProcessDenied
from backend.livecue.domain.engines import STTSettings,STTEngine,LLMSettings,LLMEngine
from backend.livecue.providers.contracts import Cancellation,Identity
from backend.livecue.workers.synthetic_process import SyntheticFault


class SessionProcessTests(unittest.TestCase):
    def setUp(self):
        self.session=EngineSession('synthetic.session:7f2',SimulationRegistry())
        self.bridge=SessionSyntheticProcess(self.session,synthetic_mode=True)
        self.owner=ThreadPoolExecutor(1,thread_name_prefix='SyntheticSessionProbe')
        self.started=False

    def tearDown(self):
        if self.started:
            self.owner.submit(self.bridge.close).result(timeout=4)
            with ThreadPoolExecutor(1) as joiner:
                self.assertTrue(joiner.submit(self.bridge.wait_stopped,3).result(timeout=4))
            self.assertTrue(self.bridge.read().cleanup_confirmed)
            self.assertFalse(self.bridge.read().supervisor_alive)
        self.owner.shutdown(wait=True)

    def start(self,fault=None):
        if fault is not None:self.bridge=SessionSyntheticProcess(self.session,synthetic_mode=True,fault=fault)
        self.started=True
        self.owner.submit(self.bridge.start,user_confirmed=True).result(timeout=4)

    def run_job(self,request='synthetic.request:one',**options):
        cancellation=options.pop('cancellation',Cancellation(time.monotonic()+4,time.monotonic))
        expected=options.pop('expected',self.session.snapshot())
        return self.owner.submit(self.bridge.run,request,b'synthetic-session-payload',expected=expected,
            cancellation=cancellation,user_confirmed=True,**options)

    def ready_running(self,**options):
        self.start(**options);return self.session.resume()

    def until(self,predicate,timeout=3):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            if predicate():return
            time.sleep(.005)
        self.fail('synthetic session observation timeout')

    def consume(self,receipt):
        return self.owner.submit(self.bridge.consume,receipt,user_confirmed=True).result(timeout=4)

    def test_constructor_cold_and_explicit_mode(self):
        self.assertIsNone(self.bridge.read())
        with self.assertRaises(SessionProcessDenied):SessionSyntheticProcess(self.session)
        with self.assertRaises(SessionProcessDenied):self.bridge.start(user_confirmed=True)
        self.assertTrue(self.session.snapshot().paused)

    def test_event_loop_execution_rejected(self):
        async def attempt():
            with self.assertRaises(SessionProcessDenied):self.bridge.start(user_confirmed=True)
        self.owner.submit(lambda:asyncio.run(attempt())).result(timeout=3)
        self.assertIsNone(self.bridge.read())

    def test_paused_start_does_not_resume_or_admit(self):
        self.start()
        result=self.run_job().result(timeout=4)
        self.assertEqual(result.status,'rejected')
        self.assertTrue(self.session.snapshot().paused)
        self.assertFalse(self.session._active)

    def test_actual_child_hash_and_single_consume(self):
        self.ready_running();receipt=self.run_job().result(timeout=4)
        self.assertEqual(receipt.status,'completed')
        self.assertEqual(receipt.identity.session_id,'synthetic.session:7f2')
        with self.assertRaises(SessionProcessDenied):self.consume(replace(receipt))
        result=self.consume(receipt)
        self.assertEqual(result.digest,hashlib.sha256(b'synthetic-session-payload').hexdigest())
        self.assertTrue(result.simulated)
        self.assertNotIn('synthetic-session-payload',repr(result))
        with self.assertRaises(SessionProcessDenied):self.consume(receipt)
        self.assertFalse(self.session._active)

    def test_stale_snapshot_refused(self):
        old=self.ready_running();self.session.pause();self.session.resume()
        self.assertEqual(self.run_job(expected=old).result(timeout=4).status,'rejected')
        self.assertFalse(self.bridge.read().busy)

    def test_stop_during_started_job_cancels_actual_slot(self):
        self.ready_running(fault=SyntheticFault.IGNORE_CANCEL)
        future=self.run_job(delay_ms=150)
        self.until(lambda:self.bridge.read().active_stage=='started')
        self.assertIn('llm',self.session._active)
        self.session.stop()
        result=future.result(timeout=4)
        self.assertNotEqual(result.status,'completed')
        self.assertTrue(self.session.snapshot().closed)
        self.assertFalse(self.session._active)

    def test_pause_and_explicit_resume_with_new_epoch(self):
        self.ready_running(fault=SyntheticFault.IGNORE_CANCEL)
        future=self.run_job(delay_ms=100)
        self.until(lambda:self.bridge.read().active_stage=='started')
        self.session.pause();self.assertNotEqual(future.result(timeout=4).status,'completed')
        self.assertTrue(self.session.snapshot().paused)
        self.session.resume()
        receipt=self.run_job('new-request').result(timeout=4)
        self.assertEqual(receipt.status,'completed');self.consume(receipt)

    def test_context_edit_cancels_and_retains_no_current_digest(self):
        self.ready_running(fault=SyntheticFault.IGNORE_CANCEL)
        future=self.run_job(delay_ms=100)
        self.until(lambda:self.bridge.read().active_stage=='started')
        state=self.session.snapshot();self.session.update_context(expected_revision=state.context_revision)
        self.assertNotEqual(future.result(timeout=4).status,'completed')
        self.assertTrue(self.session.snapshot().paused)
        self.assertIsNone(self.bridge._retained)

    def test_final_consumption_rechecks_context(self):
        self.ready_running();receipt=self.run_job().result(timeout=4)
        state=self.session.snapshot();self.session.update_context(expected_revision=state.context_revision)
        with self.assertRaises(SessionProcessDenied):self.consume(receipt)
        self.assertIsNone(self.bridge._retained)

    def test_final_consumption_rechecks_stop(self):
        self.ready_running();receipt=self.run_job().result(timeout=4);self.session.stop()
        with self.assertRaises(SessionProcessDenied):self.consume(receipt)

    def test_settings_changes_are_independent_and_invalidate(self):
        self.ready_running(fault=SyntheticFault.IGNORE_CANCEL)
        before=self.session.snapshot()
        future=self.run_job(delay_ms=100);self.until(lambda:self.bridge.read().active_stage=='started')
        after=self.session.update_stt(STTSettings(device='CPU'),expected_revision=before.config_revision)
        self.assertEqual(after.settings.llm,before.settings.llm)
        self.assertNotEqual(future.result(timeout=4).status,'completed')
        self.session.resume()
        before=self.session.snapshot()
        after=self.session.update_llm(LLMSettings(device='CPU'),expected_revision=before.config_revision)
        self.assertEqual(after.settings.stt,before.settings.stt)
        self.assertEqual(self.run_job().result(timeout=4).status,'rejected')

    def test_cloud_llm_does_not_call_local_child(self):
        self.ready_running();state=self.session.snapshot()
        self.session.update_llm(LLMSettings(provider=LLMEngine.GEMINI,model='synthetic',revision='fixed',device='cloud'),expected_revision=state.config_revision)
        self.session.resume()
        result=self.run_job().result(timeout=4)
        self.assertEqual(result.status,'rejected');self.assertFalse(self.bridge.read().busy)
        self.assertFalse(self.session._active)

    def test_cloud_stt_does_not_disable_independent_local_llm_probe(self):
        self.ready_running();state=self.session.snapshot()
        self.session.update_stt(STTSettings(provider=STTEngine.GEMINI_LIVE,model='synthetic',revision='fixed',device='cloud'),expected_revision=state.config_revision)
        self.session.resume();receipt=self.run_job().result(timeout=4)
        self.assertEqual(receipt.status,'completed');self.consume(receipt)

    def test_external_cancel_during_job(self):
        self.ready_running(fault=SyntheticFault.IGNORE_CANCEL)
        token=Cancellation(time.monotonic()+4,time.monotonic)
        future=self.run_job(cancellation=token,delay_ms=100)
        self.until(lambda:self.bridge.read().active_stage=='started');token.cancel()
        self.assertNotEqual(future.result(timeout=4).status,'completed')

    def test_external_cancel_after_ready_blocks_consume(self):
        self.ready_running();token=Cancellation(time.monotonic()+4,time.monotonic)
        receipt=self.run_job(cancellation=token).result(timeout=4);token.cancel()
        with self.assertRaises(SessionProcessDenied):self.consume(receipt)

    def test_session_cancel_uses_real_llm_reservation(self):
        self.ready_running(fault=SyntheticFault.IGNORE_CANCEL)
        future=self.run_job(delay_ms=100);self.until(lambda:self.bridge.read().active_stage=='started')
        self.assertTrue(self.session.cancel('llm','synthetic.request:one'))
        self.assertNotEqual(future.result(timeout=4).status,'completed')
        self.assertFalse(self.session._active)

    def test_deadline_and_expired_ready_consumption(self):
        self.ready_running()
        self.assertNotEqual(self.run_job(ttl_ms=30,delay_ms=150).result(timeout=4).status,'completed')
        receipt=self.run_job('second',ttl_ms=100).result(timeout=4)
        self.assertEqual(receipt.status,'completed');time.sleep(.11)
        with self.assertRaises(SessionProcessDenied):self.consume(receipt)

    def test_duplicate_and_latest_only_receipt(self):
        self.ready_running();old=self.run_job().result(timeout=4)
        receipt=self.run_job('second').result(timeout=4)
        with self.assertRaises(SessionProcessDenied):self.consume(old)
        self.consume(receipt)
        self.assertEqual(self.run_job('second').result(timeout=4).status,'rejected')

    def test_shared_slot_blocks_other_llm_dispatch(self):
        self.ready_running(fault=SyntheticFault.IGNORE_CANCEL)
        future=self.run_job(delay_ms=100);self.until(lambda:self.bridge.read().active_stage=='started')
        other=self.session.generate('other','synthetic',snapshot=self.session.snapshot())
        self.assertEqual(other.code,'busy')
        future.result(timeout=4)
        self.assertFalse(self.session._active)

    def test_discard_and_child_failure_release(self):
        self.ready_running();receipt=self.run_job().result(timeout=4)
        self.owner.submit(self.bridge.discard,receipt,user_confirmed=True).result(timeout=3)
        with self.assertRaises(SessionProcessDenied):self.consume(receipt)
        with self.assertRaises(SessionProcessDenied):self.bridge.wait_stopped()

    def test_crash_has_no_restart_or_replay(self):
        self.ready_running(fault=SyntheticFault.CRASH);pid=self.bridge.read().pid
        result=self.run_job().result(timeout=4)
        self.assertEqual(result.status,'failed');self.assertFalse(self.session._active)
        self.assertEqual(self.run_job('second').result(timeout=4).status,'rejected')
        self.assertEqual(self.bridge.read().pid,pid)

    def test_oversized_input_rejected_before_reservation(self):
        self.ready_running()
        future=self.owner.submit(self.bridge.run,'large',b'x'*2049,expected=self.session.snapshot(),
            cancellation=Cancellation(time.monotonic()+4,time.monotonic),user_confirmed=True)
        with self.assertRaises(SessionProcessDenied):future.result(timeout=3)
        self.assertFalse(self.session._active)


if __name__=='__main__':unittest.main()
