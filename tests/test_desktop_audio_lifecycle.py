from concurrent.futures import ThreadPoolExecutor
from threading import Event,current_thread
import time
import unittest
from unittest.mock import patch

import test_device_audio as fixtures
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.desktop_controller import DesktopController,DesktopControllerDenied,WorkerPhase
from backend.livecue.application.desktop_status import SessionPhase,RuntimeActivity
from backend.livecue.application.offline_audio_ingress import OfflineAudioIngress
from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio,PCM_BYTES
from backend.livecue.security.pairing import DeviceScope
from backend.livecue.providers.fakes import FakeLLMProvider
from backend.livecue.domain.engines import LLMEngine


class DesktopAudioLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.DeviceAudioGateTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.connect(frozenset({DeviceScope.AUDIO,DeviceScope.CONTROL}))
        self.provider=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.session=EngineSession('synthetic-session',SimulationRegistry(llm=(self.provider,)));self.session.resume()
        self.clock=[100.0];self.audio=OfflineAudioIngress(self.session,self.fx.registry,clock=lambda:self.clock[0])
        self.controller=DesktopController(self.session,publish_interval=.05,audio_ingress=self.audio)
        self.executor=ThreadPoolExecutor(max_workers=1);self.addCleanup(self.cleanup)
    def cleanup(self):
        self.session.stop()
        if self.controller._thread is not None:
            if self.controller._thread.is_alive():self.controller._thread.join(3)
            self.assertFalse(self.controller._thread.is_alive())
        self.audio.close();self.executor.shutdown()
    def tearDown(self):self.fx.tearDown();self.assertEqual(self.provider.calls,0)
    def execute(self,call,*args,**kwargs):return self.executor.submit(call,*args,**kwargs).result(4)
    def until(self,predicate):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            result=predicate()
            if result:return result
            time.sleep(.002)
        self.fail('Synthetic desktop audio timeout')
    def queue(self):
        state=self.session.snapshot();frame=DeviceAudioFrame(self.fx.connection.connection_id,'synthetic-session','frame-1','stream-1',1,0,
            state.config_revision,state.context_revision,state.epoch,b'\0'*PCM_BYTES)
        self.execute(self.audio.start_synthetic,self.fx.gate,frame,state,self.fx.token(),user_confirmed=True)
        self.execute(self.audio.push_synthetic,self.fx.gate,encode_device_audio(frame),self.fx.token())
    def start(self):
        self.controller.start();self.until(lambda:self.controller.read().worker_phase is WorkerPhase.RUNNING)
    def inactive(self):
        self.until(lambda:(self.controller.read().synthetic_audio is not None and not self.controller.read().synthetic_audio.active))
        self.assertEqual(self.audio.status().buffer.queued_frames,0)
    def joined(self):self.assertTrue(self.execute(self.controller.wait_stopped,3))
    def post(self,action):return self.controller.post(action,user_confirmed=True)

    def test_constructor_does_not_query_or_stop_ingress_on_gui_thread(self):
        with (patch.object(self.audio,'status',side_effect=AssertionError('GUI query')),
                patch.object(self.audio,'poll_synthetic',side_effect=AssertionError('GUI poll')),
                patch.object(self.audio,'stop_synthetic',side_effect=AssertionError('GUI stop'))):
            controller=DesktopController(self.session,audio_ingress=self.audio)
            self.assertIsNone(controller.read().synthetic_audio)

    def test_poll_is_owned_by_worker_and_synthetic_data_not_capture_proof(self):
        self.queue();caller=current_thread();observed=[];original=self.audio.poll_synthetic
        def poll(*args):observed.append(current_thread());return original(*args)
        with patch.object(self.audio,'poll_synthetic',side_effect=poll):
            self.start();self.until(lambda:len(observed)>=2)
        self.assertTrue(all(thread is not caller for thread in observed))
        view=self.controller.read();self.assertTrue(view.synthetic_audio.active);self.assertTrue(view.synthetic_audio_fresh)
        self.assertEqual(view.status.microphone,RuntimeActivity.UNAVAILABLE)

    def test_idle_timeout_is_polled_without_new_commands(self):
        self.queue();self.start();self.clock[0]=110;self.inactive()
        self.assertEqual(self.controller.read().synthetic_audio.reason,'input_timeout')

    def test_revoke_is_polled_without_new_audio(self):
        self.queue();self.start();self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True);self.inactive()

    def test_expiry_is_polled_without_new_audio(self):
        self.queue();self.start();self.fx.clock[0]=110;self.inactive()

    def test_local_pause_discards_before_paused_status_publication(self):
        self.queue();self.start();self.post(SessionControl.PAUSE)
        self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED);self.inactive()

    def test_context_change_is_polled_without_new_audio(self):
        self.queue();self.start();self.execute(self.session.update_context,expected_revision=1);self.inactive()

    def test_local_stop_confirms_synthetic_cleanup_before_worker_exit(self):
        self.queue();self.start();self.post(SessionControl.STOP);self.joined();view=self.controller.read()
        self.assertEqual(view.worker_phase,WorkerPhase.EXITED);self.assertTrue(view.session_closed_observed)
        self.assertTrue(view.synthetic_audio_cleanup_confirmed);self.assertFalse(view.synthetic_audio.active)
        self.assertFalse(view.synthetic_audio_fresh);self.assertEqual(self.audio.status().buffer.queued_frames,0)

    def test_external_session_stop_cleans_before_worker_exit(self):
        self.queue();self.start();self.execute(self.session.stop);self.joined()
        self.assertTrue(self.controller.read().synthetic_audio_cleanup_confirmed)

    def test_publisher_failure_cleans_pending_audio_without_false_session_close(self):
        self.queue()
        with patch.object(self.controller._status,'publish_current',side_effect=OSError('synthetic private detail')):
            self.controller.start();self.joined()
        view=self.controller.read();self.assertEqual(view.error_code,'status_publication_failed')
        self.assertTrue(view.synthetic_audio_cleanup_confirmed);self.assertFalse(view.session_closed_observed)
        self.assertEqual(self.audio.status().buffer.queued_frames,0);self.assertNotIn('private',repr(view))

    def test_poll_failure_cleans_without_retry(self):
        self.queue()
        with patch.object(self.audio,'poll_synthetic',side_effect=OSError('synthetic private detail')) as poll:
            self.controller.start();self.joined();self.assertEqual(poll.call_count,1)
        view=self.controller.read();self.assertEqual(view.error_code,'synthetic_audio_poll_failed')
        self.assertTrue(view.synthetic_audio_cleanup_confirmed);self.assertFalse(view.synthetic_audio_fresh)

    def test_invalid_poll_status_fails_closed_and_cleans(self):
        self.queue()
        with patch.object(self.audio,'poll_synthetic',return_value=None):self.controller.start();self.joined()
        self.assertEqual(self.controller.read().error_code,'synthetic_audio_poll_failed')
        self.assertTrue(self.controller.read().synthetic_audio_cleanup_confirmed)

    def test_stop_failure_still_discards_audio_without_false_session_close(self):
        self.queue();self.start();original=self.session.apply_control
        def failed(action,**kwargs):
            if action is SessionControl.STOP:raise OSError('synthetic private detail')
            return original(action,**kwargs)
        with patch.object(self.session,'apply_control',side_effect=failed):self.post(SessionControl.STOP);self.joined()
        view=self.controller.read();self.assertEqual(view.error_code,'stop_not_confirmed')
        self.assertFalse(view.session_closed_observed);self.assertTrue(view.synthetic_audio_cleanup_confirmed)
        self.assertEqual(self.audio.status().buffer.queued_frames,0)

    def test_cleanup_failure_preserves_primary_error_and_reports_unconfirmed(self):
        self.queue()
        with (patch.object(self.controller._status,'publish_current',side_effect=OSError('publisher private')),
                patch.object(self.audio,'stop_synthetic',side_effect=OSError('cleanup private'))):
            self.controller.start();self.joined()
        view=self.controller.read();self.assertEqual(view.error_code,'status_publication_failed')
        self.assertEqual(view.synthetic_audio_error,'synthetic_audio_cleanup_failed')
        self.assertFalse(view.synthetic_audio_cleanup_confirmed);self.assertEqual(self.audio.status().buffer.queued_frames,1)
        self.assertNotIn('private',repr(view))

    def test_thread_start_failure_does_not_run_backend_cleanup_on_gui(self):
        self.queue()
        with (patch('backend.livecue.application.desktop_controller.Thread.start',side_effect=OSError('private')),
                patch.object(self.audio,'stop_synthetic',side_effect=AssertionError('GUI cleanup')) as stop):
            with self.assertRaises(DesktopControllerDenied):self.controller.start()
            self.assertEqual(stop.call_count,0)
        view=self.controller.read();self.assertFalse(view.synthetic_audio_cleanup_confirmed)
        self.assertEqual(view.error_code,'worker_start_failed');self.assertEqual(self.audio.status().buffer.queued_frames,1)
        self.execute(self.audio.stop_synthetic)

    def test_different_actual_session_with_same_id_is_rejected(self):
        other=EngineSession('synthetic-session',SimulationRegistry());self.addCleanup(other.stop)
        with self.assertRaises(DesktopControllerDenied):DesktopController(other,audio_ingress=self.audio)
        with self.assertRaises(DesktopControllerDenied):DesktopController(self.session,audio_ingress=object())

    def test_unexpected_command_base_exception_still_cleans_audio(self):
        self.queue()
        with patch.object(self.controller._commands,'execute_next',side_effect=SystemExit('private')):
            self.controller.start();self.joined()
        self.assertEqual(self.controller.read().error_code,'desktop_worker_failed')
        self.assertTrue(self.controller.read().synthetic_audio_cleanup_confirmed)

    def test_gui_read_and_stop_post_remain_nonblocking_during_slow_audio_poll(self):
        self.queue();self.start();entered=Event();release=Event();original=self.audio.poll_synthetic
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        with patch.object(self.audio,'poll_synthetic',side_effect=blocked):
            try:
                self.assertTrue(entered.wait(2));view=self.controller.read();self.assertTrue(view.worker_alive)
                with patch.object(self.controller._status,'_clock',return_value=time.monotonic()+4):
                    self.assertFalse(self.controller.read().synthetic_audio_fresh)
                self.post(SessionControl.STOP);self.assertFalse(release.is_set())
            finally:release.set()
        self.joined();self.assertTrue(self.controller.read().synthetic_audio_cleanup_confirmed)


if __name__=='__main__':unittest.main()
