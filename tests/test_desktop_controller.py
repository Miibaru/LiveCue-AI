from concurrent.futures import ThreadPoolExecutor
from threading import Event,Thread
import time
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.desktop_controller import DesktopController,DesktopControllerDenied,WorkerPhase
from backend.livecue.application.desktop_status import SessionPhase,RuntimeActivity
from backend.livecue.domain.engines import STTSettings,LLMEngine
from backend.livecue.providers.fakes import FakeLLMProvider


class DesktopControllerTests(unittest.TestCase):
    def setUp(self):
        self.provider=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.session=EngineSession('synthetic-desktop-worker',SimulationRegistry(llm=(self.provider,)))
        self.controller=DesktopController(self.session,publish_interval=.05);self.addCleanup(self.cleanup)
    def cleanup(self):
        thread=self.controller._thread
        if thread is not None and thread.is_alive():
            try:self.post(SessionControl.STOP)
            except Exception:pass
            thread.join(2)
        self.session.stop()
        if thread is not None:self.assertFalse(thread.is_alive())
    def until(self,predicate):
        deadline=time.monotonic()+2
        while time.monotonic()<deadline:
            value=predicate()
            if value:return value
            time.sleep(.002)
        self.fail('synthetic worker timeout')
    def start(self):
        self.controller.start();return self.until(lambda:self.controller.read().worker_phase is WorkerPhase.RUNNING)
    def post(self,action,**kwargs):return self.controller.post(action,user_confirmed=True,**kwargs)
    def joined(self):
        with ThreadPoolExecutor(max_workers=1) as executor:return executor.submit(self.controller.wait_stopped,2).result(3)
    def results(self,ticket):
        collected=[]
        def find():
            collected.extend(self.controller.drain_results())
            return next((r for r in collected if r.ticket==ticket),None)
        return self.until(find)

    def test_constructor_starts_no_thread_or_backend_activity(self):
        view=self.controller.read();self.assertEqual(view.worker_phase,WorkerPhase.NEW)
        self.assertFalse(view.worker_alive);self.assertFalse(view.status.controls_enabled);self.assertEqual(self.provider.calls,0)
        with self.assertRaises(DesktopControllerDenied):self.post(SessionControl.RESUME)

    def test_explicit_start_publishes_paused_state_without_resuming_or_provider(self):
        self.start();view=self.controller.read()
        self.assertTrue(view.worker_alive);self.assertEqual(view.status.phase,SessionPhase.PAUSED)
        self.assertTrue(view.status.controls_enabled);self.assertEqual(self.provider.calls,0)

    def test_command_ack_and_current_status_are_connected_by_worker_publication(self):
        self.start();ticket=self.post(SessionControl.RESUME);result=self.results(ticket)
        self.assertEqual(result.status,'completed')
        self.until(lambda:self.controller.read().status.phase is SessionPhase.RUNNING)
        self.assertEqual(self.provider.calls,0)

    def test_independent_engine_setting_applies_without_implicit_resume(self):
        self.start();old=self.controller.read().status.configured_llm
        result=self.results(self.post(SessionControl.SET_STT,settings=STTSettings(device='CPU')))
        self.assertEqual(result.status,'completed')
        self.until(lambda:self.controller.read().status.configured_stt.device=='CPU')
        self.assertEqual(self.controller.read().status.configured_llm,old)
        self.assertEqual(self.controller.read().status.phase,SessionPhase.PAUSED)

    def test_stop_closes_session_then_exits_actual_worker(self):
        self.start();ticket=self.post(SessionControl.STOP)
        self.assertTrue(self.joined());result=self.results(ticket);self.assertEqual(result.status,'completed')
        view=self.controller.read();self.assertEqual(view.worker_phase,WorkerPhase.EXITED)
        self.assertFalse(view.worker_alive);self.assertTrue(view.session_closed_observed)
        self.assertEqual(view.status.phase,SessionPhase.CLOSED)

    def test_gui_cannot_block_join_or_restart_same_worker(self):
        self.start()
        with self.assertRaises(DesktopControllerDenied):self.controller.wait_stopped(0)
        with self.assertRaises(DesktopControllerDenied):self.controller.start()

    def test_gui_post_and_read_do_not_query_backend_when_worker_is_busy(self):
        self.start();entered=Event();release=Event();snapshot=self.session.snapshot
        def blocked():
            entered.set()
            if not release.wait(2):raise RuntimeError('synthetic timeout')
            return snapshot()
        with patch.object(self.session,'snapshot',side_effect=blocked):
            try:
                self.assertTrue(entered.wait(2));view=self.controller.read();ticket=self.post(SessionControl.STOP)
                self.assertTrue(view.status.fresh);self.assertEqual(self.controller.read().worker_phase,WorkerPhase.STOP_REQUESTED)
                self.assertFalse(release.is_set())
            finally:release.set()
        self.assertTrue(self.joined());self.assertEqual(self.results(ticket).status,'completed')

    def test_idle_worker_refreshes_status_without_new_commands(self):
        self.start();sequence=self.controller.read().status.sequence
        self.until(lambda:self.controller.read().status.sequence>sequence)
        self.assertEqual(self.controller.drain_results(),());self.assertEqual(self.provider.calls,0)

    def test_external_session_stop_is_observed_and_worker_exits(self):
        self.start();self.session.stop();self.assertTrue(self.joined())
        view=self.controller.read();self.assertTrue(view.session_closed_observed);self.assertEqual(view.worker_phase,WorkerPhase.EXITED)

    def test_shutdown_queued_before_first_status_is_processed(self):
        entered=Event();release=Event();publish=self.controller._status.publish_current
        def blocked():
            entered.set()
            if not release.wait(2):raise RuntimeError('synthetic timeout')
            return publish()
        with patch.object(self.controller._status,'publish_current',side_effect=blocked):
            self.controller.start()
            try:
                self.assertTrue(entered.wait(2));ticket=self.post(SessionControl.STOP)
                self.assertFalse(self.controller.read().status.fresh)
            finally:release.set()
            self.assertTrue(self.joined())
        self.assertEqual(self.results(ticket).status,'completed')

    def test_stop_failure_exits_worker_without_false_session_close_or_retry(self):
        self.start();apply=self.session.apply_control;attempts=[]
        def failing(action,**kwargs):
            if action is SessionControl.STOP:attempts.append(True);raise OSError('synthetic private stop failure')
            return apply(action,**kwargs)
        with patch.object(self.session,'apply_control',side_effect=failing):
            ticket=self.post(SessionControl.STOP);self.assertTrue(self.joined())
        result=self.results(ticket);view=self.controller.read()
        self.assertEqual(result.status,'error');self.assertEqual(view.worker_phase,WorkerPhase.FAILED)
        self.assertEqual(view.error_code,'stop_not_confirmed');self.assertFalse(view.session_closed_observed)
        self.assertFalse(self.session.snapshot().closed);self.assertFalse(view.status.controls_enabled)
        self.assertEqual(attempts,[True]);self.assertNotIn('private',repr(view))

    def test_publisher_failure_is_reported_and_worker_is_not_restarted(self):
        with patch.object(self.controller._status,'publish_current',side_effect=OSError('synthetic secret')):
            self.controller.start();self.assertTrue(self.joined())
        view=self.controller.read();self.assertEqual(view.error_code,'status_publication_failed')
        self.assertFalse(view.status.controls_enabled);self.assertFalse(view.session_closed_observed)
        with self.assertRaises(DesktopControllerDenied):self.post(SessionControl.STOP)

    def test_unexpected_worker_base_exception_does_not_escape_or_restart(self):
        with patch.object(self.controller._commands,'execute_next',side_effect=SystemExit('synthetic secret')):
            self.controller.start();self.assertTrue(self.joined())
        view=self.controller.read();self.assertEqual(view.worker_phase,WorkerPhase.FAILED)
        self.assertEqual(view.error_code,'desktop_worker_failed');self.assertNotIn('secret',repr(view))

    def test_thread_start_failure_is_sanitized_and_not_false_closed(self):
        with patch('backend.livecue.application.desktop_controller.Thread.start',side_effect=OSError('synthetic private')):
            with self.assertRaises(DesktopControllerDenied) as caught:self.controller.start()
        self.assertNotIn('private',str(caught.exception));view=self.controller.read()
        self.assertEqual(view.error_code,'worker_start_failed');self.assertFalse(view.session_closed_observed)

    def test_invalid_poll_intervals_are_rejected(self):
        for value in (True,0,.01,2,float('nan')):
            with self.assertRaises(DesktopControllerDenied):DesktopController(self.session,publish_interval=value)

    def test_start_and_post_are_owned_by_composing_ui_thread(self):
        errors=[]
        def foreign():
            for action in (self.controller.start,lambda:self.post(SessionControl.STOP)):
                try:action()
                except DesktopControllerDenied:errors.append(True)
        thread=Thread(target=foreign);thread.start();thread.join(2)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[True,True])

    def test_unconnected_runtime_activity_is_never_reported_as_active(self):
        self.start();view=self.controller.read().status
        for field in ('microphone','audio_storage','external_stt','external_llm'):
            self.assertEqual(getattr(view,field),RuntimeActivity.UNAVAILABLE)

    def test_commands_after_worker_exit_are_rejected_without_restart(self):
        self.start();self.post(SessionControl.STOP);self.assertTrue(self.joined())
        with self.assertRaises(DesktopControllerDenied):self.post(SessionControl.RESUME)
        with self.assertRaises(DesktopControllerDenied):self.controller.start()


if __name__=='__main__':unittest.main()
