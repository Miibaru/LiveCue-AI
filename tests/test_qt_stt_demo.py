"""Actual asynchronous Qt buttons -> native synthetic STT -> current transcript/card."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os,time,unittest
from test_stt_workflow import HandoffFixture,worker
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.interview_contract import encode,validate
from backend.livecue.application.manual_input_editor import ManualInputEditor
from backend.livecue.application.material_editor import MaterialEditor
from backend.livecue.application.synthetic_generation import SyntheticGeneration
from backend.livecue.application.presentation_cards import PresentationCardProjector
AVAILABLE=importlib.util.find_spec('PySide6') is not None
if AVAILABLE:
    os.environ['QT_QPA_PLATFORM']='offscreen'
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QCoreApplication,QEvent
    from apps.windows.livecue_desktop.window import LiveCueWindow

@unittest.skipUnless(AVAILABLE,'Dedicated Qt environment required')
class QtSTTDemoTests(unittest.TestCase):
    mode='transcribe'
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.fx=HandoffFixture();self.fx.native=True;self.fx.mode=self.mode;self.fx.setUp()
        self.interview=ExperienceInterview(self.fx.session,encoder=encode,validator=validate)
        self.controller=DesktopController(self.fx.session,publish_interval=.05,stt_demo=self.fx.bridge,
            material_editor=MaterialEditor(self.fx.flow),manual_input_editor=ManualInputEditor(self.fx.flow,self.interview),
            generation=SyntheticGeneration(self.fx.flow,self.interview,self.fx.llm,synthetic_mode=True),
            review_projectors=(PresentationCardProjector(self.fx.flow),))
        self.window=LiveCueWindow(self.controller);self.addCleanup(self.cleanup)
    def cleanup(self):
        self.fx.session.stop()
        if self.controller._thread is not None:self.assertTrue(worker(lambda:self.controller.wait_stopped(5)),self.controller.read())
        else:self.controller._stt_demo.cancel(close=True);self.assertTrue(worker(lambda:self.controller._stt_demo.wait_stopped(3)))
        self.window._timer.stop();self.window.close();self.window.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        self.interview.close();self.fx.tearDown();self.fx.doCleanups()
    def until(self,predicate):
        end=time.monotonic()+6
        while time.monotonic()<end:
            self.app.processEvents();self.window.refresh()
            if v:=predicate():return v
            time.sleep(.002)
        self.fail('native Qt STT demo timeout')
    def start(self):
        self.window.start_button.click();self.until(lambda:self.window.stt_demo_button.isEnabled())
    def ingest(self):
        self.window.stt_demo_button.click();self.until(lambda:self.window._stt_demo_ticket is None and not self.controller.read().stt_demo.busy)
        self.until(lambda:self.controller.read().manual_input is not None and len(self.controller.read().manual_input.speech)>0)
    def test_explicit_button_only_then_native_reuse_and_separate_question_request(self):
        self.assertFalse(self.fx.provider.status()['native']);self.start();self.assertFalse(self.fx.provider.status()['native']);self.ingest();self.ingest()
        self.assertEqual(len(self.fx.flow._speech),2);self.assertEqual(self.fx.llm.calls,0)
        self.window.manual_input_button.click();d=self.window._manual_input_dialog;d.speech_list.setCurrentRow(0)
        self.assertIn('합성 STT',d.speech_status.text());d.close()
        self.window.generation_query.setText('합성');self.until(lambda:self.window.generation_button.isEnabled());self.window.generation_button.click()
        self.until(lambda:'합성 STT · 실제 녹음 아님' in self.window.cards['presentation'][1].toPlainText());self.assertEqual(self.fx.llm.calls,1)
        self.window.stop_button.click();self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.assertTrue(self.controller.read().stt_demo_cleanup_confirmed);self.assertEqual(self.fx.provider.status()['native']['accepted'],2)
    def test_explicit_demo_end_is_terminal_and_does_not_stop_other_manual_work(self):
        self.start();self.ingest();self.window.stt_demo_cancel.click();self.until(lambda:self.controller.read().stt_demo.exited)
        self.assertFalse(self.window.stt_demo_button.isEnabled());self.assertTrue(self.fx.flow._speech);self.assertFalse(self.fx.session.snapshot().paused)
        self.assertTrue(self.window.manual_input_button.isEnabled())
    def test_window_close_waits_for_native_worker_cleanup_and_erases_views(self):
        self.start();self.ingest();self.window.close();self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.until(lambda:not self.window._timer.isActive());self.assertTrue(self.controller.read().stt_demo_cleanup_confirmed)
        self.assertFalse(self.window._card_values);self.assertFalse(self.controller.read().stt_demo.alive)
    def test_stop_button_during_native_wait_does_not_block_gui(self):
        # Change fixed test mode before any process has been created.
        self.fx.provider._mode='stall';self.start();self.window.stt_demo_button.click();self.until(lambda:self.fx.provider.status()['active'])
        start=time.monotonic();self.window.stop_button.click();self.assertLess(time.monotonic()-start,.15)
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.assertFalse(self.fx.flow._speech);self.assertTrue(self.controller.read().stt_demo_cleanup_confirmed)

    def test_completed_stt_epoch_blocks_an_old_cached_ui_snapshot(self):
        from dataclasses import replace
        from unittest.mock import patch
        from backend.livecue.application.desktop_controller import DesktopControllerDenied
        from backend.livecue.application.synthetic_generation import GenerationCommand,GenerationMode
        self.start();old=self.controller.read().status;self.ingest();self.assertFalse(self.controller.read().stt_demo.busy)
        stale=replace(old,controls_enabled=True)
        with patch.object(self.controller._status,'read',return_value=stale):
            self.assertIsNone(self.controller.read().status.expected)
            with self.assertRaises(DesktopControllerDenied):self.controller.post_stt_demo(old.expected,user_confirmed=True)
            with self.assertRaises(DesktopControllerDenied):self.controller.post_generation(GenerationCommand(GenerationMode.PRESENTATION,'합성','easy'),old.expected,user_confirmed=True)
        self.assertEqual(self.fx.llm.calls,0)
