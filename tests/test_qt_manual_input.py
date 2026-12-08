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
import test_experience_interview as fixtures
from backend.livecue.application.manual_input_editor import ManualInputEditor
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.material_editor import MaterialEditor
from backend.livecue.application.experience_editor import ExperienceEditor
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.interview_cards import InterviewCardProjector


@unittest.skipUnless(AVAILABLE,'Dedicated Qt environment required')
class QtManualInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.fx=fixtures.ExperienceInterviewTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        def denied(*a,**k):raise AssertionError('No generation connected')
        self.p=MaterialPresentation(self.fx.session,encoder=denied,validator=denied);self.addCleanup(self.p.close)
        self.editor=ManualInputEditor(self.p,self.fx.flow)
        self.controller=DesktopController(self.fx.session,publish_interval=.05,material_editor=MaterialEditor(self.p),
            experience_editor=ExperienceEditor(self.fx.flow),manual_input_editor=self.editor,
            review_projectors=(InterviewCardProjector(self.fx.flow),))
        self.window=LiveCueWindow(self.controller);self.calls=0;self.addCleanup(self.cleanup)
    def cleanup(self):
        self.fx.session.stop()
        if self.controller._thread is not None:
            with ThreadPoolExecutor(max_workers=1) as pool:self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
        self.window._timer.stop();self.window.close();self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        self.assertEqual(self.fx.provider.calls,self.calls);self.fx.tearDown()
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            self.app.processEvents();self.window.refresh()
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Synthetic Qt manual input timeout')
    def start(self):
        self.window.start_button.click();self.until(lambda:self.window.manual_input_button.isEnabled())
        self.window.manual_input_button.click();return self.window._manual_input_dialog
    def settled(self,dialog):self.until(lambda:dialog._pending is None and self.controller.read().manual_input is not None)
    def put_question(self,dialog,text='합성😀 질문을 설명해 주세요.'):
        dialog.question_body.setPlainText(text);dialog.save_question_button.click();self.settled(dialog)
    def test_question_put_confirm_revoke_and_dirty_text_guard(self):
        d=self.start();self.assertFalse(d.isModal());self.put_question(d)
        self.assertFalse(self.controller.read().manual_input.question.confirmed)
        d.reload_button.click();self.assertTrue(d.confirm_question_button.isEnabled())
        d.question_body.setPlainText('반영 전 합성 편집')
        self.assertFalse(d.confirm_question_button.isEnabled());d.confirm_question_button.click()
        self.assertFalse(self.controller.read().manual_input.question.confirmed)
        d.reload_button.click();d.confirm_question_button.click();self.settled(d)
        self.assertTrue(self.controller.read().manual_input.question.confirmed)
        d.reload_button.click();d.revoke_question_button.click();self.settled(d)
        self.assertFalse(self.controller.read().manual_input.question.confirmed)
    def test_manual_speech_register_edit_delete_origin_and_pause(self):
        d=self.start();text='합성😀 직접 입력 발언\n두 번째 줄'
        d.speech_body.setPlainText(text);d.save_speech_button.click();self.settled(d)
        entry=self.controller.read().manual_input.speech[0];self.assertEqual(entry.text,text);self.assertEqual(entry.origin,'manual_confirmed')
        self.assertTrue(self.controller.read().manual_input.expected.paused)
        d.reload_button.click();d.speech_list.setCurrentRow(0);d.speech_body.setPlainText('수정한 합성 발언')
        d.save_speech_button.click();self.settled(d);self.assertEqual(self.controller.read().manual_input.speech[0].revision,2)
        d.reload_button.click();d.speech_list.setCurrentRow(0);d.delete_speech_button.click();self.settled(d)
        self.assertFalse(self.controller.read().manual_input.speech)
    def test_external_control_preserves_unsaved_both_modes_and_invalidates_admission(self):
        d=self.start();d.speech_body.setPlainText('보존할 합성 발언');d.question_body.setPlainText('보존할 합성 질문')
        self.window.resume_button.click();self.until(lambda:d._invalid)
        self.assertEqual(d.speech_body.toPlainText(),'보존할 합성 발언');self.assertEqual(d.question_body.toPlainText(),'보존할 합성 질문')
        self.assertFalse(d.save_speech_button.isEnabled());self.assertFalse(d.save_question_button.isEnabled())
    def test_actual_question_edit_hides_old_direction_and_resets_experience_choice(self):
        self.fx.seed();self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed');self.calls=self.fx.provider.calls
        d=self.start();self.until(lambda:self.window.cards['interview'][2].isEnabled())
        self.put_question(d,'수정한 합성 경험 질문')
        self.assertFalse(self.window.cards['interview'][2].isEnabled());self.assertFalse(self.fx.flow.drafts())
        self.assertFalse(self.controller.read().manual_input.question.confirmed)
        self.assertFalse(self.controller.read().experiences.selection)
        d.reload_button.click();d.confirm_question_button.click();self.settled(d)
        self.assertFalse(self.controller.read().experiences.selection);self.assertTrue(self.controller.read().manual_input.expected.paused)
    def test_gui_reads_never_call_session_or_edit_service(self):
        d=self.start();owner=current_thread()
        def guard(function):
            def checked(*a,**k):self.assertIsNot(current_thread(),owner);return function(*a,**k)
            return checked
        with patch.object(self.fx.session,'snapshot',side_effect=guard(self.fx.session.snapshot)),\
                patch.object(self.editor,'apply',side_effect=guard(self.editor.apply)),\
                patch.object(self.editor,'snapshot',side_effect=guard(self.editor.snapshot)):
            self.put_question(d)
    def test_close_cancels_pending_and_clears_private_widgets_and_cache(self):
        d=self.start();entered=Event();release=Event();apply=self.editor.apply
        def blocked(*a,**k):entered.set();release.wait(2);return apply(*a,**k)
        with patch.object(self.editor,'apply',blocked):
            d.question_body.setPlainText('합성 취소 질문');d.speech_body.setPlainText('합성 취소 발언');d.save_question_button.click()
            try:self.assertTrue(entered.wait(1));d.close()
            finally:release.set()
            self.until(lambda:self.controller.read().manual_input)
        self.assertIsNone(self.fx.flow._question);self.assertIsNone(d._baseline);self.assertIsNone(d._latest)
        self.window.refresh();self.assertFalse(d.question_body.toPlainText());self.assertFalse(d.speech_body.toPlainText());self.assertIsNone(d._latest)
    def test_speech_row_navigation_does_not_drop_unsaved_draft(self):
        d=self.start();d.speech_body.setPlainText('등록할 합성 발언');d.save_speech_button.click();self.settled(d)
        d.reload_button.click();d.speech_body.setPlainText('미적용 합성 발언');d.speech_list.setCurrentRow(0)
        self.assertEqual(d.speech_body.toPlainText(),'미적용 합성 발언');self.assertEqual(d.speech_list.currentRow(),-1)
    def test_oversized_inputs_are_not_admitted(self):
        d=self.start();d.speech_body.setPlainText('가'*2001);d.question_body.setPlainText('가'*1001)
        self.assertFalse(d.save_speech_button.isEnabled());self.assertFalse(d.save_question_button.isEnabled())
        d.save_question_button.click();d.save_speech_button.click();self.window.refresh()
        self.assertIsNone(d._pending);self.assertIsNone(self.controller.read().manual_input.question)
    def test_actual_window_close_waits_for_manual_cache_cleanup(self):
        d=self.start();d.question_body.setPlainText('닫을 합성 질문');self.window.close()
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED);self.until(lambda:not d.isVisible())
        self.assertTrue(self.controller.read().manual_input_cleanup_confirmed)
        self.assertIsNone(self.controller.read().manual_input);self.assertFalse(d.question_body.toPlainText())
    def test_stale_snapshot_rejects_post_even_when_display_was_not_refreshed(self):
        d=self.start();d.question_body.setPlainText('오래된 합성 질문')
        self.fx.session.resume();d.save_question_button.click();self.settled(d)
        self.assertIsNone(self.fx.flow._question);self.assertEqual(d.question_body.toPlainText(),'오래된 합성 질문')


if __name__=='__main__':unittest.main()
