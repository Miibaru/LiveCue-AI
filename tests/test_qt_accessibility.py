"""Synthetic Qt viewport/focus/key events; no native keyboard or real AI."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from threading import Event
import time
import unittest
from unittest.mock import patch
AVAILABLE=importlib.util.find_spec('PySide6') is not None
if AVAILABLE:
    os.environ['QT_QPA_PLATFORM']='offscreen'
    from PySide6.QtCore import Qt,QEvent,QCoreApplication,QPoint,QRect
    from PySide6.QtGui import QFont,QKeyEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication,QWidget,QLineEdit
    from apps.windows.livecue_desktop.window import LiveCueWindow
import test_synthetic_generation as fixtures
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.application.material_editor import MaterialEditor
from backend.livecue.application.experience_editor import ExperienceEditor
from backend.livecue.application.manual_input_editor import ManualInputEditor
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector


@unittest.skipUnless(AVAILABLE,'Dedicated Qt environment required')
class QtAccessibilityTests(unittest.TestCase):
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
        self.fail('Synthetic Qt accessibility timeout')
    def start(self):
        self.fx.speech();self.window.resize(640,480);self.window.show();self.window.activateWindow()
        self.window.start_button.click();self.until(lambda:self.window.pause_button.isEnabled())
        self.window.generation_query.setText('배터리');self.until(lambda:self.window.generation_button.isEnabled())
    def focus(self,widget):
        self.window.activateWindow();widget.setFocus(Qt.FocusReason.TabFocusReason)
        self.until(lambda:self.app.focusWidget() is widget)
    def visible_in_scroll(self,widget):
        view=self.window.viewport_scroll.viewport()
        rect=QRect(widget.mapTo(view,QPoint(0,0)),widget.size())
        return view.rect().contains(rect)
    def key(self,widget,key,modifiers=None):
        QTest.keyClick(widget,key,Qt.KeyboardModifier.NoModifier if modifiers is None else modifiers)
    def settled(self):self.until(lambda:self.window._generation_ticket is None and not self.controller.read().generation.busy)
    def test_requested_small_viewports_and_large_font_keep_pinned_stop_visible(self):
        self.start()
        for points in (11,18):
            font=QFont(self.window.font());font.setPointSize(points);self.window.setFont(font)
            for width,height in ((480,360),(640,480),(1024,768)):
                with self.subTest(points=points,size=(width,height)):
                    self.window.resize(width,height);self.app.processEvents()
                    self.assertEqual((self.window.width(),self.window.height()),(width,height))
                    bar=self.window.viewport_scroll.verticalScrollBar();self.assertGreater(bar.maximum(),0);bar.setValue(bar.maximum())
                    self.assertTrue(self.window.rect().contains(self.window.stop_button.geometry()))
                    self.assertTrue(self.window.stop_button.isVisible());self.assertTrue(self.window.stop_button.isEnabled())
                    self.assertEqual(self.window.stop_button.font().pointSize(),points)
        self.assertEqual(self.fx.provider.calls,0)
    def test_tab_reaches_both_evidence_views_and_reveals_focus_without_manual_scroll(self):
        self.start();self.focus(self.window.stop_button);visited=set()
        wanted={self.window.generation_query,self.window.generation_button,self.window.cards['presentation'][1],self.window.cards['interview'][1]}
        for _ in range(35):
            widget=self.app.focusWidget();visited.add(widget)
            if widget in wanted:self.assertTrue(self.visible_in_scroll(widget))
            self.key(widget,Qt.Key.Key_Tab);self.app.processEvents()
        self.assertTrue(wanted<=visited);self.assertEqual(self.fx.provider.calls,0)
    def test_shift_tab_moves_back_from_query_and_keeps_control_visible(self):
        self.start();self.focus(self.window.generation_query)
        self.key(self.window.generation_query,Qt.Key.Key_Backtab,Qt.KeyboardModifier.ShiftModifier);self.app.processEvents()
        self.assertIs(self.app.focusWidget(),self.window.generation_difficulty)
        self.assertTrue(self.visible_in_scroll(self.window.generation_difficulty))
    def test_ctrl_enter_generates_and_auto_repeat_does_not_generate_again(self):
        self.start();self.focus(self.window.generation_query)
        self.key(self.window.generation_query,Qt.Key.Key_Return,Qt.KeyboardModifier.ControlModifier)
        self.settled();self.until(lambda:self.window.cards['presentation'][2].isEnabled())
        self.assertEqual(self.fx.provider.calls,1)
        repeat=QKeyEvent(QEvent.Type.KeyPress,Qt.Key.Key_Return,Qt.KeyboardModifier.ControlModifier,'',True,1)
        QCoreApplication.sendEvent(self.window.generation_query,repeat);self.app.processEvents();self.window.refresh()
        self.assertEqual(self.fx.provider.calls,1);self.assertFalse(self.window._shortcuts['request'].autoRepeat())
    def test_keyboard_cancel_pauses_while_generation_is_delayed(self):
        self.start();self.focus(self.window.generation_query);entered=Event();release=Event();render=self.fx.provider._render
        def block(data):entered.set();release.wait(2);return render(data)
        with patch.object(self.fx.provider,'_render',side_effect=block):
            self.key(self.window.generation_query,Qt.Key.Key_Return,Qt.KeyboardModifier.ControlModifier)
            try:
                self.assertTrue(entered.wait(1));self.window.refresh();self.focus(self.window.stop_button)
                self.key(self.window.stop_button,Qt.Key.Key_X,Qt.KeyboardModifier.ControlModifier|Qt.KeyboardModifier.ShiftModifier)
                self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED)
                self.assertFalse(self.controller.read().session_closed_observed)
            finally:release.set()
            self.settled()
        self.assertFalse(self.window.cards['presentation'][2].isEnabled());self.assertFalse(self.fx.p._drafts)
    def test_ctrl_shift_s_stops_from_scrolled_evidence_view(self):
        self.start();body=self.window.cards['interview'][1];self.focus(body)
        self.assertGreater(self.window.viewport_scroll.verticalScrollBar().value(),0)
        self.key(body,Qt.Key.Key_S,Qt.KeyboardModifier.ControlModifier|Qt.KeyboardModifier.ShiftModifier)
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.assertTrue(self.controller.read().generation_cleanup_confirmed)
    def test_owned_dialog_does_not_generate_via_main_shortcut_but_can_stop(self):
        self.start();self.window.manual_input_button.click();d=self.window._manual_input_dialog
        d.activateWindow();d.question_body.setFocus();self.until(lambda:self.app.activeWindow() is d)
        self.key(d.question_body,Qt.Key.Key_Return,Qt.KeyboardModifier.ControlModifier);self.app.processEvents()
        self.assertEqual(self.fx.provider.calls,0);self.assertIsNone(self.window._generation_ticket)
        self.key(d.question_body,Qt.Key.Key_S,Qt.KeyboardModifier.ControlModifier|Qt.KeyboardModifier.ShiftModifier)
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
    def test_other_top_level_window_does_not_trigger_shortcuts(self):
        self.start();other=QWidget();edit=QLineEdit(other);other.show();edit.show();other.activateWindow();edit.setFocus()
        try:
            self.until(lambda:self.app.activeWindow() is other)
            self.key(edit,Qt.Key.Key_Return,Qt.KeyboardModifier.ControlModifier)
            self.key(edit,Qt.Key.Key_S,Qt.KeyboardModifier.ControlModifier|Qt.KeyboardModifier.ShiftModifier)
            self.app.processEvents();self.assertEqual(self.fx.provider.calls,0)
            self.assertFalse(self.controller.read().status.stop_requested)
        finally:other.close();other.deleteLater()
    def test_accessibility_names_and_evidence_tab_behavior(self):
        self.assertTrue(self.window.generation_query.accessibleName());self.assertTrue(self.window.generation_mode.accessibleName())
        self.assertTrue(self.window.generation_difficulty.accessibleName());self.assertEqual(self.window.stop_button.accessibleName(),'세션 중지')
        for _,body,_ in self.window.cards.values():self.assertTrue(body.accessibleName());self.assertTrue(body.tabChangesFocus())
    def test_disabled_shortcuts_do_not_start_workers_or_provider(self):
        self.window.show();self.window.activateWindow();self.app.processEvents()
        self.window.generation_query.setFocus()
        self.key(self.window.generation_query,Qt.Key.Key_Return,Qt.KeyboardModifier.ControlModifier);self.app.processEvents()
        self.assertEqual(self.fx.provider.calls,0);self.assertFalse(self.controller.read().worker_alive)


    def test_large_font_tab_access_on_smallest_supported_viewport(self):
        self.start();font=QFont(self.window.font());font.setPointSize(18);self.window.setFont(font)
        self.window.resize(480,360);self.app.processEvents();self.focus(self.window.stop_button)
        visited=set();wanted={self.window.generation_query,self.window.generation_button,self.window.cards['presentation'][1],self.window.cards['interview'][1]}
        for _ in range(35):
            widget=self.app.focusWidget();visited.add(widget)
            if widget in wanted:self.assertTrue(self.visible_in_scroll(widget),'18pt 480x360 focused '+widget.accessibleName())
            self.key(widget,Qt.Key.Key_Tab);self.app.processEvents()
        self.assertTrue(wanted<=visited);self.assertEqual(self.fx.provider.calls,0)


    def editor_stop(self,button_name,dialog_name):
        self.start();getattr(self.window,button_name).click();dialog=getattr(self.window,dialog_name)
        dialog.activateWindow();self.until(lambda:self.app.activeWindow() is dialog)
        self.key(dialog,Qt.Key.Key_S,Qt.KeyboardModifier.ControlModifier|Qt.KeyboardModifier.ShiftModifier)
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.assertTrue(self.controller.read().generation_cleanup_confirmed);self.assertEqual(self.fx.provider.calls,0)
    def test_stop_shortcut_in_engine_settings_dialog(self):self.editor_stop('settings_button','_settings_dialog')
    def test_stop_shortcut_in_material_dialog(self):self.editor_stop('materials_button','_material_dialog')
    def test_stop_shortcut_in_experience_dialog(self):self.editor_stop('experiences_button','_experience_dialog')


    def editor_escape(self,button_name,dialog_name,field_name):
        self.start();getattr(self.window,button_name).click();d=getattr(self.window,dialog_name)
        d.activateWindow();self.until(lambda:self.app.activeWindow() is d);field=getattr(d,field_name)
        field.setPlainText('합성 Escape 취소 초안');self.key(d,Qt.Key.Key_Escape);self.app.processEvents();self.window.refresh()
        self.assertFalse(d.isVisible());self.assertTrue(d._closed);self.assertFalse(field.toPlainText())
        self.assertIsNone(d._latest);self.assertIsNone(d._baseline);self.assertEqual(self.fx.provider.calls,0)
    def test_escape_discards_material_draft_and_snapshot(self):self.editor_escape('materials_button','_material_dialog','body')
    def test_escape_discards_experience_draft_and_snapshot(self):self.editor_escape('experiences_button','_experience_dialog','notes')
    def test_escape_discards_manual_draft_and_snapshot(self):self.editor_escape('manual_input_button','_manual_input_dialog','question_body')
    def test_escape_cancels_uncommitted_pending_manual_input(self):
        self.start();self.window.manual_input_button.click();d=self.window._manual_input_dialog
        d.activateWindow();self.until(lambda:self.app.activeWindow() is d)
        editor=self.controller._manual_input.editor;apply=editor.apply;entered=Event();release=Event()
        def block(*args,**kwargs):entered.set();release.wait(2);return apply(*args,**kwargs)
        with patch.object(editor,'apply',side_effect=block):
            d.question_body.setPlainText('합성 대기 질문');d.save_question_button.click()
            try:self.assertTrue(entered.wait(1));self.key(d,Qt.Key.Key_Escape)
            finally:release.set()
            self.until(lambda:not self.controller._manual_input.busy)
        self.assertIsNone(self.fx.i._question);self.assertIsNone(d._latest);self.assertFalse(d.question_body.toPlainText())


if __name__=='__main__':unittest.main()
