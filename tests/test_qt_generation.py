from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from threading import Event,current_thread
import time
import unittest
from unittest.mock import patch
AVAILABLE=importlib.util.find_spec('PySide6') is not None
if AVAILABLE:
    os.environ['QT_QPA_PLATFORM']='offscreen'
    from PySide6.QtCore import QEvent,QCoreApplication
    from PySide6.QtWidgets import QApplication
    from apps.windows.livecue_desktop.window import LiveCueWindow
import test_synthetic_generation as fixtures
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.application.material_editor import MaterialEditor
from backend.livecue.application.experience_editor import ExperienceEditor
from backend.livecue.application.manual_input_editor import ManualInputEditor
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.domain.engines import LLMEngine,LLMSettings


@unittest.skipUnless(AVAILABLE,'Dedicated Qt environment required')
class QtGenerationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.fx=fixtures.SyntheticGenerationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.controller=DesktopController(self.fx.session,publish_interval=.05,material_editor=MaterialEditor(self.fx.p),
            experience_editor=ExperienceEditor(self.fx.i),manual_input_editor=ManualInputEditor(self.fx.p,self.fx.i),
            generation=self.fx.service,review_projectors=(PresentationCardProjector(self.fx.p),InterviewCardProjector(self.fx.i)))
        self.window=LiveCueWindow(self.controller);self.addCleanup(self.cleanup)
    def cleanup(self):
        self.fx.session.stop();self.controller._generation.cancel(close=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            if self.controller._thread is not None:self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
            if self.controller._generation.read().started:self.assertTrue(pool.submit(self.controller._generation.wait_stopped,3).result(4))
        self.window._timer.stop();self.window.close();self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            self.app.processEvents();self.window.refresh()
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Synthetic generation Qt timeout')
    def start(self,*,speech=True):
        if speech:self.fx.speech()
        self.window.start_button.click()
        self.until(lambda:self.controller.read().status.controls_enabled)
        if not speech:
            self.window.resume_button.click();self.until(lambda:self.window.pause_button.isEnabled())
        self.window.generation_query.setText('배터리')
        self.until(lambda:self.window.generation_button.isEnabled())
    def settled(self):self.until(lambda:self.window._generation_ticket is None and not self.controller.read().generation.busy)
    def test_explicit_requests_three_difficulties_show_actual_verified_manual_evidence(self):
        self.assertFalse(self.controller.read().generation.started);self.assertEqual(self.fx.provider.calls,0)
        self.start();self.assertEqual(self.fx.provider.calls,0)
        for index,label in enumerate(('쉬움','보통','어려움')):
            self.window.generation_difficulty.setCurrentIndex(index);self.window.generation_button.click();self.settled()
            self.until(lambda:self.window.cards['presentation'][2].isEnabled())
            heading,body,_=self.window.cards['presentation'];self.assertIn(label,heading.text())
            self.assertIn('합성 예시:',body.toPlainText());self.assertIn('직접 입력 · 사용자 확인 · 녹음 아님',body.toPlainText())
        self.assertEqual(self.fx.provider.calls,3)
    def test_interview_mode_disables_presentation_fields_and_shows_registered_action_only(self):
        e=self.fx.seed_interview();self.start(speech=False)
        self.window.generation_mode.setCurrentIndex(1)
        self.assertFalse(self.window.generation_query.isEnabled());self.assertFalse(self.window.generation_difficulty.isEnabled())
        self.window.generation_button.click();self.settled();self.until(lambda:self.window.cards['interview'][2].isEnabled())
        body=self.window.cards['interview'][1].toPlainText();self.assertIn(e.quote('action'),body)
        self.assertNotIn('미등록 메모',body);self.assertEqual(self.fx.provider.calls,1)
    def test_missing_speech_rejects_without_synthetic_provider_admission(self):
        self.start(speech=False);self.window.generation_button.click();self.settled()
        self.assertEqual(self.fx.provider.calls,0);self.assertFalse(self.window.cards['presentation'][2].isEnabled())
    def test_generation_and_session_backend_never_run_on_gui_thread(self):
        self.start();owner=current_thread();run=self.fx.service.run;snapshot=self.fx.session.snapshot
        def check_run(*a,**k):self.assertIsNot(current_thread(),owner);self.assertIsNot(current_thread(),self.controller._thread);return run(*a,**k)
        def check_snapshot():self.assertIsNot(current_thread(),owner);return snapshot()
        with patch.object(self.fx.service,'run',side_effect=check_run),patch.object(self.fx.session,'snapshot',side_effect=check_snapshot):
            self.window.generation_button.click();self.settled();self.until(lambda:self.window.cards['presentation'][2].isEnabled())
    def test_cancel_button_pauses_responsive_control_worker_and_hides_late_card(self):
        self.start();entered=Event();release=Event();render=self.fx.provider._render
        def block(data):entered.set();release.wait(2);return render(data)
        with patch.object(self.fx.provider,'_render',side_effect=block):
            self.window.generation_button.click()
            try:
                self.assertTrue(entered.wait(1));self.window.refresh();self.assertTrue(self.window.generation_cancel_button.isEnabled())
                self.assertFalse(self.window.generation_mode.isEnabled())
                self.window.generation_cancel_button.click();self.until(lambda:self.window.resume_button.isEnabled())
                self.assertFalse(self.window.cards['presentation'][2].isEnabled())
            finally:release.set()
            self.settled()
        self.assertFalse(self.fx.p._drafts);self.assertFalse(self.window.cards['presentation'][2].isEnabled())
    def test_input_editor_remains_available_during_generation_and_invalidates_result(self):
        self.start();entered=Event();release=Event();render=self.fx.provider._render
        def block(data):entered.set();release.wait(2);return render(data)
        with patch.object(self.fx.provider,'_render',side_effect=block):
            self.window.generation_button.click()
            try:
                self.assertTrue(entered.wait(1));self.until(lambda:self.window.manual_input_button.isEnabled())
                self.window.manual_input_button.click();d=self.window._manual_input_dialog
                d.question_body.setPlainText('수정한 합성 질문');d.save_question_button.click()
                self.until(lambda:d._pending is None and self.controller.read().status.phase is SessionPhase.PAUSED)
            finally:release.set()
            self.settled()
        self.assertFalse(self.window.cards['presentation'][2].isEnabled());self.assertFalse(self.fx.p._drafts)
    def test_failed_regeneration_does_not_restore_previous_result(self):
        self.start();self.window.generation_button.click();self.settled();self.until(lambda:self.window.cards['presentation'][2].isEnabled())
        with patch.object(self.fx.provider,'_render',return_value='{bad'):
            self.window.generation_button.click();self.settled()
        time.sleep(.07);self.window.refresh();self.assertFalse(self.window.cards['presentation'][2].isEnabled())
        self.assertNotIn('합성 예시:',self.window.cards['presentation'][1].toPlainText())
    def test_cloud_setting_disables_generation_without_fallback_calls(self):
        self.start();self.controller.post(SessionControl.SET_LLM,settings=LLMSettings(LLMEngine.GEMINI,'synthetic','revision','cloud'),user_confirmed=True)
        self.until(lambda:self.window.resume_button.isEnabled());self.window.resume_button.click();self.until(lambda:self.window.pause_button.isEnabled())
        self.assertFalse(self.window.generation_button.isEnabled());self.assertIn('클라우드',self.window.generation_status_label.text())
        self.assertEqual(self.fx.provider.calls,0)
    def test_window_close_waits_for_actual_generation_worker_exit(self):
        self.start();entered=Event();release=Event();render=self.fx.provider._render
        def block(data):entered.set();release.wait(2);return render(data)
        with patch.object(self.fx.provider,'_render',side_effect=block):
            self.window.generation_button.click()
            try:
                self.assertTrue(entered.wait(1));self.window.close()
                self.until(lambda:self.controller.read().session_closed_observed)
                self.assertTrue(self.controller.read().generation.alive);self.assertFalse(self.window._safe_to_close(self.controller.read()))
            finally:release.set()
            self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.until(lambda:not self.window._timer.isActive());self.assertTrue(self.controller.read().generation_cleanup_confirmed)
        self.assertFalse(self.controller.read().generation.alive);self.assertFalse(self.window.generation_query.text())


if __name__=='__main__':unittest.main()
