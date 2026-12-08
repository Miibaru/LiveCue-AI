"""Editor snapshot admission and final worker CAS without Qt dependencies."""
from dataclasses import replace
from threading import Event
import time
import unittest
from unittest.mock import patch
from backend.livecue.application.engine_session import EngineSession, SimulationRegistry, SessionControl
from backend.livecue.application.desktop_controller import DesktopController, DesktopControllerDenied
from backend.livecue.domain.engines import STTSettings


class DesktopExpectedControlTests(unittest.TestCase):
    def setUp(self):
        self.session=EngineSession('synthetic-editor-fence',SimulationRegistry())
        self.controller=DesktopController(self.session,publish_interval=.05)
        self.controller.start();self.addCleanup(self.cleanup)
        self.until(lambda:self.controller.read().status.expected is not None)

    def cleanup(self):
        self.session.stop()
        self.controller._thread.join(3)
        self.assertFalse(self.controller._thread.is_alive())

    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Synthetic control timeout')

    def result(self,ticket):
        results=[]
        def find():
            results.extend(self.controller.drain_results())
            return next((r for r in results if r.ticket==ticket),None)
        return self.until(find)

    def test_exact_editor_snapshot_is_admitted_and_applied(self):
        state=self.controller.read().status.expected
        ticket=self.controller.post(SessionControl.SET_STT,settings=STTSettings(device='CPU'),expected=state,user_confirmed=True)
        self.assertEqual(self.result(ticket).status,'completed')

    def test_mismatched_snapshot_rejected_without_queue_or_version_side_effect(self):
        state=self.controller.read().status.expected;version=self.controller._review_version
        with self.assertRaises(DesktopControllerDenied):
            self.controller.post(SessionControl.SET_STT,settings=STTSettings(device='CPU'),expected=replace(state,epoch=state.epoch+1),user_confirmed=True)
        self.assertEqual(self.controller._commands.pending_count,0)
        self.assertEqual(self.controller._review_version,version)

    def test_wrong_snapshot_type_is_rejected(self):
        with self.assertRaises(DesktopControllerDenied):
            self.controller.post(SessionControl.PAUSE,expected=object(),user_confirmed=True)

    def test_editor_admission_does_not_query_backend_on_gui(self):
        state=self.controller.read().status.expected
        with patch.object(self.session,'snapshot',side_effect=AssertionError('UI backend query')):
            ticket=self.controller.post(SessionControl.PAUSE,expected=state,user_confirmed=True)
        self.assertIsNotNone(ticket)

    def test_actual_session_change_after_admission_is_rejected_by_worker_cas(self):
        state=self.controller.read().status.expected;entered=Event();release=Event()
        original=self.session.apply_control
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return original(*args,**kwargs)
        with patch.object(self.session,'apply_control',side_effect=blocked):
            try:
                ticket=self.controller.post(SessionControl.SET_STT,settings=STTSettings(device='CPU'),expected=state,user_confirmed=True)
                self.assertTrue(entered.wait(2))
                self.session.pause()
            finally:release.set()
            self.assertEqual(self.result(ticket).status,'rejected')
        self.assertEqual(self.session.snapshot().settings.stt.device,'GPU.0')

    def test_legacy_stop_without_editor_snapshot_still_closes(self):
        ticket=self.controller.post(SessionControl.STOP,user_confirmed=True)
        self.assertEqual(self.result(ticket).status,'completed')
        self.until(lambda:not self.controller.read().worker_alive)
        self.assertTrue(self.controller.read().session_closed_observed)

    def test_stop_with_old_bound_snapshot_still_wins_over_stale_revisions(self):
        old=self.controller.read().status.expected
        self.session.pause()
        self.until(lambda:self.controller.read().status.expected.epoch>old.epoch)
        ticket=self.controller.post(SessionControl.STOP,expected=old,user_confirmed=True)
        self.assertEqual(self.result(ticket).status,'completed')
        self.until(lambda:not self.controller.read().worker_alive)
        self.assertTrue(self.controller.read().session_closed_observed)
