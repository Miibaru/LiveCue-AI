"""Offscreen origin labels and edit dialog using actual owned synthetic ingress."""
import importlib.util
import os
import unittest
from dataclasses import replace
from test_stt_workflow import HandoffFixture
from backend.livecue.application.manual_input_editor import ManualInputEditor
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.presentation_cards import PresentationCardProjector
from apps.windows.livecue_desktop.view_text import _presentation
AVAILABLE=importlib.util.find_spec('PySide6') is not None
if AVAILABLE:
    os.environ['QT_QPA_PLATFORM']='offscreen'
    from PySide6.QtWidgets import QApplication,QLabel,QPlainTextEdit,QWidget,QVBoxLayout
    from PySide6.QtCore import QCoreApplication,QEvent
    from apps.windows.livecue_desktop.manual_input_dialog import ManualInputDialog

@unittest.skipUnless(AVAILABLE,'Dedicated Qt environment required')
class QtSTTOriginTests(HandoffFixture):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def dialog(self):
        self.ingest();i=ExperienceInterview(self.session,encoder=lambda *a:None,validator=lambda *a:None);self.addCleanup(i.close)
        editor=ManualInputEditor(self.flow,i);d=ManualInputDialog(editor.snapshot(),lambda *a:None,lambda *a:None)
        def cleanup_dialog():
            import shiboken6
            d.close();d.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
            self.assertFalse(shiboken6.isValid(d))
        self.addCleanup(cleanup_dialog);return d
    def test_real_snapshot_list_selection_shows_simulation_and_non_recording(self):
        d=self.dialog();d.speech_list.setCurrentRow(0);self.app.processEvents()
        self.assertIn('합성 STT',d.speech_list.item(0).text());self.assertIn('실제 녹음 아님',d.speech_status.text())
        self.assertEqual(d.speech_body.toPlainText(),self.flow._speech['segment1'].text)
    def test_stop_observation_disables_editor_and_clears_private_text(self):
        d=self.dialog();d.speech_list.setCurrentRow(0);d.observe(None);self.app.processEvents()
        self.assertTrue(d.speech_body.isReadOnly());d.close();self.assertFalse(d.speech_body.toPlainText())
    def test_card_plain_text_retains_label_and_blocks_rich_markup(self):
        self.ingest();_,draft=self.draft();card=PresentationCardProjector(self.flow).project(draft,self.token())
        _,body=_presentation(card);view=QPlainTextEdit();self.addCleanup(view.close);view.setReadOnly(True);view.setPlainText(body)
        self.assertIn('합성 STT · 실제 녹음 아님',view.toPlainText());self.assertTrue(view.isReadOnly())

    def test_actual_window_stop_closes_and_erases_owned_speech_dialog(self):
        import time
        from test_stt_workflow import worker
        from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
        from apps.windows.livecue_desktop.window import LiveCueWindow
        self.ingest();interview=ExperienceInterview(self.session,encoder=lambda *a:None,validator=lambda *a:None);self.addCleanup(interview.close)
        controller=DesktopController(self.session,publish_interval=.05,manual_input_editor=ManualInputEditor(self.flow,interview))
        window=LiveCueWindow(controller)
        def until(predicate):
            deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                self.app.processEvents();window.refresh()
                if predicate():return
                time.sleep(.002)
            self.fail('offscreen STOP observation timeout')
        def cleanup():
            self.session.stop()
            if controller._thread is not None:self.assertTrue(worker(lambda:controller.wait_stopped(3)))
            window._timer.stop();window.close();window.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        self.addCleanup(cleanup);window.start_button.click();until(lambda:window.manual_input_button.isEnabled())
        window.manual_input_button.click();d=window._manual_input_dialog;d.speech_list.setCurrentRow(0)
        self.assertTrue(d.speech_body.toPlainText());window.stop_button.click();until(lambda:d._closed)
        self.assertFalse(d.speech_body.toPlainText());self.assertIsNone(d._baseline)
        until(lambda:controller.read().worker_phase is WorkerPhase.EXITED)
