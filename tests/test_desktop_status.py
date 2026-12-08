from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from threading import Event,Thread
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.session_control_mailbox import SessionControlMailbox
from backend.livecue.application.desktop_status import DesktopStatusChannel,DesktopStatusDenied,SessionPhase,RuntimeActivity
from backend.livecue.domain.engines import LLMEngine,LLMSettings


class DesktopStatusTests(unittest.TestCase):
    def setUp(self):
        self.session=EngineSession('synthetic-status',SimulationRegistry());self.addCleanup(self.session.stop)
        self.commands=SessionControlMailbox(self.session);self.clock=[10.0]
        self.channel=DesktopStatusChannel(self.session,self.commands,clock=lambda:self.clock[0])
        self.worker=ThreadPoolExecutor(max_workers=1);self.addCleanup(self.worker.shutdown)
    def publish(self):return self.worker.submit(self.channel.publish_current).result(2)
    def command(self,action):
        self.commands.submit(action,self.session.snapshot(),user_confirmed=True)
        return self.worker.submit(self.commands.execute_next).result(2)

    def test_initial_status_is_unknown_with_only_terminal_stop_fallback(self):
        view=self.channel.read();self.assertFalse(view.fresh);self.assertEqual(view.phase,SessionPhase.UNKNOWN)
        self.assertEqual(view.reason,'not_published');self.assertIsNone(view.expected);self.assertFalse(view.controls_enabled)
        self.assertEqual(view.stop_expected,self.session.snapshot());self.assertEqual(view.status_text,'상태 확인 필요')

    def test_current_worker_publication_yields_immutable_metadata_only(self):
        self.assertEqual(self.publish(),1);view=self.channel.read()
        self.assertTrue(view.fresh);self.assertEqual(view.phase,SessionPhase.PAUSED);self.assertTrue(view.controls_enabled)
        with self.assertRaises(FrozenInstanceError):view.sequence=3
        self.assertNotIn('Snapshot(',repr(view));self.assertEqual(view.status_text,'일시정지')

    def test_gui_read_does_not_call_backend_even_after_publish(self):
        self.publish()
        with patch.object(self.session,'snapshot',side_effect=AssertionError('Backend on UI')):
            self.assertTrue(self.channel.read().fresh)

    def test_gui_cannot_publish_or_inject_ack_snapshot(self):
        with self.assertRaises(DesktopStatusDenied):self.channel.publish_current()
        with self.assertRaises(TypeError):self.channel.publish_current(self.session.snapshot())
        self.assertFalse(self.channel.read().fresh)

    def test_publication_is_bound_to_one_worker_thread(self):
        self.publish();errors=[]
        def foreign():
            try:self.channel.publish_current()
            except DesktopStatusDenied:errors.append(True)
        thread=Thread(target=foreign);thread.start();thread.join(2)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[True]);self.assertTrue(self.channel.read().fresh)

    def test_only_latest_publication_is_retained(self):
        for _ in range(50):self.publish()
        first=self.channel.read();second=self.channel.read()
        self.assertEqual(first.sequence,50);self.assertEqual(first,second)
        self.assertIs(self.channel._snapshot,first.expected)

    def test_age_expiry_disables_nonterminal_controls(self):
        self.publish();self.clock[0]=13.0;self.assertTrue(self.channel.read().fresh)
        self.clock[0]=13.001;view=self.channel.read()
        self.assertFalse(view.fresh);self.assertEqual(view.reason,'expired');self.assertIsNone(view.expected)
        self.assertFalse(view.controls_enabled);self.assertEqual(view.phase,SessionPhase.UNKNOWN)
        self.commands.submit(SessionControl.STOP,view.stop_expected,user_confirmed=True)
        self.worker.submit(self.commands.execute_next).result(2);self.assertTrue(self.session.snapshot().closed)

    def test_resume_ack_is_not_current_status_until_worker_publication(self):
        self.publish();self.command(SessionControl.RESUME);ack,=self.commands.drain_results()
        self.assertFalse(ack.snapshot.paused);self.assertEqual(self.channel.read().phase,SessionPhase.PAUSED)
        self.publish();self.assertEqual(self.channel.read().phase,SessionPhase.RUNNING)

    def test_old_ack_cannot_override_newer_published_phase(self):
        self.command(SessionControl.RESUME);old_ack,=self.commands.drain_results();self.publish()
        self.command(SessionControl.PAUSE);self.publish();view=self.channel.read()
        self.assertFalse(old_ack.snapshot.paused);self.assertEqual(view.phase,SessionPhase.PAUSED)
        self.assertNotEqual(view.expected,old_ack.snapshot)

    def test_stop_request_is_distinct_from_closed_session(self):
        self.command(SessionControl.RESUME);self.commands.drain_results();self.publish()
        self.commands.submit(SessionControl.STOP,self.session.snapshot(),user_confirmed=True)
        view=self.channel.read();self.assertTrue(view.stop_requested);self.assertFalse(view.controls_enabled)
        self.assertEqual(view.phase,SessionPhase.RUNNING);self.assertEqual(view.status_text,'중지 요청됨')
        self.worker.submit(self.commands.execute_next).result(2);self.publish()
        view=self.channel.read();self.assertEqual(view.phase,SessionPhase.CLOSED);self.assertEqual(view.status_text,'세션 종료')

    def test_failed_stop_does_not_render_closed(self):
        self.command(SessionControl.RESUME);self.commands.drain_results();self.publish()
        self.commands.submit(SessionControl.STOP,self.session.snapshot(),user_confirmed=True)
        with patch.object(self.session,'apply_control',side_effect=OSError('synthetic private failure')):
            self.worker.submit(self.commands.execute_next).result(2)
        self.publish();view=self.channel.read();ack,=self.commands.drain_results()
        self.assertEqual(ack.status,'error');self.assertEqual(view.phase,SessionPhase.RUNNING);self.assertTrue(view.stop_requested)

    def test_engine_configuration_never_implies_runtime_activity(self):
        self.session.update_llm(LLMSettings(LLMEngine.GEMINI,'synthetic-model','fixed-revision','cloud'),expected_revision=1)
        self.session.resume();self.publish();view=self.channel.read()
        self.assertEqual(view.configured_llm.provider,LLMEngine.GEMINI)
        for field in ('microphone','audio_storage','external_stt','external_llm'):
            self.assertIs(getattr(view,field),RuntimeActivity.UNAVAILABLE)

    def test_ui_cache_read_is_available_while_backend_snapshot_waits(self):
        self.publish();entered=Event();release=Event();snapshot=self.session.snapshot
        def blocked():
            entered.set()
            if not release.wait(2):raise RuntimeError('synthetic timeout')
            return snapshot()
        with patch.object(self.session,'snapshot',side_effect=blocked):
            future=self.worker.submit(self.channel.publish_current)
            try:
                self.assertTrue(entered.wait(2));view=self.channel.read()
                self.assertTrue(view.fresh);self.assertEqual(view.sequence,1);self.assertFalse(release.is_set())
            finally:release.set()
            self.assertEqual(future.result(2),2)

    def test_publisher_failure_is_sanitized_and_sticky_without_refresh(self):
        self.publish()
        with patch.object(self.session,'snapshot',side_effect=OSError('synthetic secret path')):
            with self.assertRaises(DesktopStatusDenied) as caught:self.publish()
        self.assertNotIn('secret',str(caught.exception));view=self.channel.read()
        self.assertFalse(view.fresh);self.assertEqual(view.reason,'publisher_failed');self.assertEqual(view.sequence,1)
        with self.assertRaises(DesktopStatusDenied):self.publish()

    def test_nonfinite_or_backward_read_clock_fails_closed(self):
        self.publish()
        for invalid in (float('nan'),float('inf'),True,9.0):
            self.clock[0]=invalid;view=self.channel.read()
            self.assertFalse(view.fresh);self.assertFalse(view.controls_enabled);self.assertIsNone(view.expected)

    def test_backward_publication_clock_does_not_extend_freshness(self):
        self.publish();self.clock[0]=9.0
        with self.assertRaises(DesktopStatusDenied):self.publish()
        self.clock[0]=10.5;self.assertFalse(self.channel.read().fresh)

    def test_mismatched_session_or_invalid_freshness_budget_denied(self):
        other=EngineSession('other-session',SimulationRegistry());self.addCleanup(other.stop)
        with self.assertRaises(DesktopStatusDenied):DesktopStatusChannel(other,self.commands)
        for invalid in (True,0,31,float('inf')):
            with self.assertRaises(DesktopStatusDenied):DesktopStatusChannel(self.session,self.commands,max_age=invalid)

    def test_sequence_exhaustion_is_failed_not_wrapped(self):
        self.channel._sequence=self.channel.MAX_SEQUENCE
        with self.assertRaises(DesktopStatusDenied):self.publish()
        view=self.channel.read();self.assertFalse(view.fresh);self.assertEqual(view.reason,'publisher_failed')


if __name__=='__main__':unittest.main()
