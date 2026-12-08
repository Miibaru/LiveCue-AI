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
    from PySide6.QtCore import Qt,QEvent,QCoreApplication
    from PySide6.QtWidgets import QApplication
    from apps.windows.livecue_desktop.window import LiveCueWindow
import test_experience_interview as fixtures
from backend.livecue.application.experience_editor import ExperienceEditor
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.domain.experiences import ExperienceLibrary,RegisteredFact,STARSection


@unittest.skipUnless(AVAILABLE,'Dedicated Qt environment required')
class QtExperienceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.fx=fixtures.ExperienceInterviewTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.editor=ExperienceEditor(self.fx.flow)
        self.controller=DesktopController(self.fx.session,publish_interval=.05,experience_editor=self.editor,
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
        self.fail('Synthetic Qt experience timeout')
    def start(self):
        self.window.start_button.click();self.until(lambda:self.window.experiences_button.isEnabled())
        self.window.experiences_button.click();return self.window._experience_dialog
    def settled(self,dialog):self.until(lambda:dialog._pending is None and self.controller.read().experiences is not None)
    def put(self,dialog):
        dialog.title.setText('합성 점검 경험');dialog.table.cellWidget(2,1).setPlainText('합성 점검 3개를 직접 수행했다.')
        dialog.notes.setPlainText('미등록 합성 메모');dialog.save_button.click();self.settled(dialog)
    def load(self,dialog):dialog.reload_button.click();dialog.list.setCurrentRow(0)
    def test_actual_register_confirm_select_revoke_delete(self):
        dialog=self.start();self.put(dialog);source=self.controller.read().experiences.items[0].source
        self.assertFalse(source.confirmed);self.assertFalse(self.controller.read().experiences.selection)
        self.load(dialog);self.assertTrue(dialog.confirm_button.isEnabled())
        dialog.confirm_button.click();self.settled(dialog);self.load(dialog)
        self.assertTrue(self.controller.read().experiences.items[0].source.confirmed)
        dialog.list.item(0).setCheckState(Qt.CheckState.Checked);dialog.select_button.click();self.settled(dialog)
        self.assertTrue(self.controller.read().experiences.items[0].selected)
        self.load(dialog);dialog.revoke_button.click();self.settled(dialog)
        self.assertFalse(self.controller.read().experiences.selection)
        self.load(dialog);dialog.delete_button.click();self.settled(dialog)
        self.assertFalse(self.controller.read().experiences.items)
    def test_dirty_unapplied_fact_cannot_confirm_or_select_old_registration(self):
        dialog=self.start();self.put(dialog);self.load(dialog)
        dialog.table.cellWidget(0,1).setPlainText('아직 등록하지 않은 합성 변경')
        self.assertFalse(dialog.confirm_button.isEnabled());self.assertFalse(dialog.select_button.isEnabled())
        dialog._operate(__import__('backend.livecue.application.experience_editor',fromlist=['ExperienceEditAction']).ExperienceEditAction.CONFIRM)
        self.assertFalse(self.controller.read().experiences.items[0].source.confirmed)
    def test_ui_backend_snapshot_and_apply_never_called_on_gui_thread(self):
        dialog=self.start();owner=current_thread();snapshot=self.editor.snapshot;apply=self.editor.apply
        def guard(function):
            def checked(*args,**kw):self.assertIsNot(current_thread(),owner);return function(*args,**kw)
            return checked
        with patch.object(self.editor,'snapshot',side_effect=guard(snapshot)),patch.object(self.editor,'apply',side_effect=guard(apply)):
            self.put(dialog)
    def test_external_control_preserves_typed_text_and_invalidates_confirmation(self):
        dialog=self.start();dialog.table.cellWidget(2,1).setPlainText('보존할 합성 입력')
        self.window.resume_button.click();self.until(lambda:dialog._invalid)
        self.assertEqual(dialog.table.cellWidget(2,1).toPlainText(),'보존할 합성 입력')
        self.assertFalse(dialog.save_button.isEnabled())
    def test_all_sixteen_existing_facts_notes_and_ids_preserved_on_load(self):
        text=' '.join('fact'+str(i) for i in range(16));facts=[]
        for i in range(16):
            start=text.index('fact'+str(i)+' ' if i<15 else 'fact15')
            facts.append(RegisteredFact('f'+str(i),STARSection.ACTION,start,start+len('fact'+str(i))))
        self.fx.flow.put_experience('existing',text,tuple(facts))
        dialog=self.start();dialog.list.setCurrentRow(0)
        self.assertEqual(dialog.table.rowCount(),16);self.assertEqual(dialog._ids,['f'+str(i) for i in range(16)])
        self.assertFalse(dialog.add_button.isEnabled())
    def test_close_cancels_pending_registration_and_clears_private_widgets(self):
        dialog=self.start();entered=Event();release=Event();put=ExperienceLibrary.put
        def blocked(*args,**kw):entered.set();release.wait(2);return put(*args,**kw)
        with patch.object(ExperienceLibrary,'put',blocked):
            dialog.title.setText('Synthetic');dialog.table.cellWidget(2,1).setPlainText('Synthetic action');dialog.save_button.click()
            try:self.assertTrue(entered.wait(1));dialog.close();self.assertEqual(dialog.table.rowCount(),0)
            finally:release.set()
            self.until(lambda:self.controller.read().experiences)
        self.assertFalse(self.controller.read().experiences.items)
    def test_edit_removes_existing_review_and_keeps_provider_call_count(self):
        self.fx.seed();self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed');self.calls=self.fx.provider.calls
        dialog=self.start();self.until(lambda:self.window.cards['interview'][2].isEnabled())
        dialog.list.setCurrentRow(0);dialog.table.cellWidget(0,1).setPlainText('수정된 합성 본인 행동')
        dialog.save_button.click();self.window.refresh();self.assertFalse(self.window.cards['interview'][2].isEnabled())
        self.settled(dialog);self.assertFalse(self.fx.flow.drafts());self.assertFalse(self.controller.read().experiences.items[0].source.confirmed)
    def test_actual_window_close_waits_for_worker_and_cache_cleanup(self):
        dialog=self.start();self.window.close();self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.until(lambda:not dialog.isVisible());self.assertTrue(self.controller.read().experience_cleanup_confirmed)
        self.assertIsNone(self.controller.read().experiences)


    def test_closed_editor_never_reacquires_private_snapshot_on_later_publication(self):
        dialog=self.start();dialog.title.setText('합성 임시 경험');dialog.notes.setPlainText('합성 임시 메모')
        dialog.close();self.window.refresh()
        self.assertIsNone(dialog._latest);self.assertIsNone(dialog._baseline);self.assertIsNone(dialog._current)
        self.assertFalse(dialog.title.text());self.assertFalse(dialog.save_button.isEnabled());self.assertFalse(dialog.reload_button.isEnabled())


if __name__=='__main__':unittest.main()
