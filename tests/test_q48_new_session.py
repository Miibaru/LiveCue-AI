"""Q48: a new session without restarting the app, carried usage/mode, and start-press accounting.

Fake microphone, memory HTTP and a fake credential store only. No real key, mic or network.
"""
import os,time,unittest
from dataclasses import replace
from unittest.mock import patch
os.environ['QT_QPA_PLATFORM']='offscreen'
from PySide6.QtCore import QEvent,QPointF,Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication,QMessageBox
from shiboken6 import isValid
from qt_lifecycle import application
from apps.windows.livecue_desktop import groq_bootstrap
from apps.windows.livecue_desktop.groq_window import GroqWindow
from apps.windows.livecue_desktop.provider_composition import compose
from backend.livecue.application.audio_source import FakeAudioSource
from backend.livecue.application.material_editor import MaterialEditAction,MaterialEditCommand
from backend.livecue.domain.materials import TextFormat
from backend.livecue.providers.groq_llm import GROQ_LLM,GroqLLMProvider
from backend.livecue.providers.groq_stt import GroqSTTProvider
from backend.livecue.security.credentials import WindowsCredentialStore
from test_dictation_pc import MemoryHTTP,until
from test_groq_session import FakeStore,SYNTHETIC_KEY
from test_groq_stt import response
from test_dictation_pc import TEXT


class NewSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=application()
    def setUp(self):
        for target in ('socket.socket','socket.create_connection','socket.getaddrinfo','subprocess.Popen','subprocess.run'):
            guard=patch(target,side_effect=AssertionError('offscreen fake session only'));guard.start();self.addCleanup(guard.stop)
        guard=patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('synthetic key only'))
        guard.start();self.addCleanup(guard.stop)
        self.http=MemoryHTTP();self.source=FakeAudioSource();self.store=FakeStore()
        self.cycle=groq_bootstrap.GroqSessions(self.app,external_enabled=False,source_factory=lambda:self.source,
            compose=lambda **kwargs:compose(store=self.store,stt=GroqSTTProvider(transport=self.http),
                llm=GroqLLMProvider(transport=self.http),**kwargs))
        self.addCleanup(self.cleanup)
        self.window=self.cycle.open()
        until(lambda:self.window._view is not None and self.window._view.status.expected is not None,self.app)
    def cleanup(self):
        self.http.release.set()
        window=self.cycle.window
        if window is not None and isValid(window) and window.isVisible():
            window.restart_requested=False;window.close()
            until(lambda:not isValid(window) or not window.isVisible(),self.app)
            self.cycle.settle()
        for _ in range(20):self.app.processEvents()
    def press(self,widget):
        time.sleep(.006)  # one physical press; the parent re-delivery of the same press is deduped
        point=QPointF(widget.rect().center())
        QApplication.sendEvent(widget,QMouseEvent(QEvent.Type.MouseButtonPress,point,
            QPointF(widget.mapToGlobal(widget.rect().center())),Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier))
    def release(self,widget):
        point=QPointF(widget.rect().center())
        QApplication.sendEvent(widget,QMouseEvent(QEvent.Type.MouseButtonRelease,point,
            QPointF(widget.mapToGlobal(widget.rect().center())),Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier))
    def click(self,widget):
        self.press(widget);self.release(widget);self.app.processEvents()
    def wait(self,predicate,timeout=6.):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            self.app.processEvents()
            if predicate():return
            time.sleep(.01)
        self.fail('synthetic wait timeout')
    def ready(self,window=None):
        window=self.window if window is None else window
        if not window.cloud.has_key():
            window.key_edit.setText(SYNTHETIC_KEY);window.key_save.click()
        window.refresh();until(lambda:window.start_button.isEnabled(),self.app)
    def start(self,window=None):
        window=self.window if window is None else window
        self.ready(window);window.start_button.click()
        until(lambda:self.source.status().state=='on',self.app)
    def stop(self,window=None):
        window=self.window if window is None else window
        window.stop_button.click();until(lambda:window.live.read().finished,self.app);window.refresh()
        until(lambda:window.new_session_button.isVisibleTo(window),self.app)

    def test_stop_offers_a_new_session_and_restart_keeps_usage_mode_and_key_rule(self):
        first=self.window
        first.mode_buttons['interview'].click();self.app.processEvents();first.refresh()
        self.assertEqual(first.live.mode,'interview')
        self.start(first)
        ticket=self.cycle.access.usage.reserve_tokens(GROQ_LLM.model,10,10)
        self.cycle.access.usage.settle_tokens(ticket,20)
        first.refresh();self.assertIn('토큰 20개',first.usage_label.text())
        self.stop(first)
        self.assertTrue(first.new_session_button.isVisibleTo(first))
        self.assertEqual(first.new_session_button.text(),'새 세션')
        self.assertFalse(first.start_button.isVisibleTo(first))
        old_access=self.cycle.access;old_controller=first._controller
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes) as question:
            first.new_session_button.click()
        until(lambda:not first.isVisible(),self.app)
        self.assertTrue(self.cycle.settle())
        second=self.cycle.window
        self.assertIsNot(second,first)
        self.assertFalse(isValid(first) and first.isVisible())
        self.assertNotEqual(id(second._controller),id(old_controller))
        self.assertEqual(question.call_count,1)
        self.assertIn('다시 등록해야 해요',question.call_args.args[2])
        # Same counter object: day totals and the day rule never restart with the session.
        self.assertIs(second.cloud.usage,old_access.usage)
        self.assertEqual(second.cloud.view().tokens,20)
        self.assertIn('토큰 20개',second.usage_label.text())
        # Mode carries into the new window; the key is still loaded only by Start.
        self.assertEqual(second.live.mode,'interview')
        self.assertEqual(second.generation_mode.currentData(),'interview')
        self.assertFalse(second.cloud.has_key())
        until(lambda:second.start_button.isEnabled(),self.app)
        # Start is what loads the stored key. Loading it no longer revokes an ungranted session
        # (2026-11-05 fix), so ONE press loads the key and starts the microphone, and nothing is
        # recorded as an unprocessed press. Before the fix this took a second press.
        second.start_button.click()
        self.wait(lambda:second.cloud.has_key())
        self.wait(lambda:self.source.status().state=='on')
        self.assertNotIn('처리 안 된 시작 누름',second.start_timing_label.text())
        self.stop(second)

    def test_restart_confirms_unsaved_transcript_and_starts_from_empty_materials(self):
        first=self.window;expected=first._view.status.expected
        command=MaterialEditCommand(MaterialEditAction.PUT,'doc-1',None,TextFormat.DIRECT,'합성 자료 문장입니다.','합성 자료')
        first._controller.post_material(command,expected,user_confirmed=True)
        until(lambda:first._view.materials is not None and bool(first._view.materials.items),self.app)
        self.start(first)
        self.http.plans.append(response(TEXT));self.feed_live(first)
        self.stop(first)
        self.assertTrue(first.live.read().rows)
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.No) as refused:
            first.new_session_button.click()
        self.app.processEvents()
        self.assertTrue(isValid(first) and first.isVisible());self.assertIs(self.cycle.window,first)
        self.assertIn('저장하지 않은 전사는 사라져요',refused.call_args.args[2])
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes):
            first.new_session_button.click()
        until(lambda:not first.isVisible(),self.app)
        self.assertTrue(self.cycle.settle())
        second=self.cycle.window
        self.assertEqual(second.live.read().rows,())
        self.assertEqual(second._view.materials.items,())
        self.assertEqual(second._view.experiences.items,())
        self.assertEqual(second.cards_log.rows(),())

    def feed_live(self,window):
        from backend.livecue.providers.contracts import AudioSegment
        self.source.feed(AudioSegment('q48-synthetic',0,b'\0\1'*1600))
        until(lambda:len(window.live.read().rows)>0,self.app)

    def test_closing_the_window_without_a_new_session_ends_the_app(self):
        first=self.window
        self.stop(first)
        # Qt ends the event loop when the last window closes, so run_groq returns after this.
        self.assertTrue(self.app.quitOnLastWindowClosed())
        first.close()
        until(lambda:not first.isVisible(),self.app)
        self.assertEqual([w for w in self.app.topLevelWidgets() if isinstance(w,GroqWindow) and w.isVisible()],[])
        self.assertFalse(self.cycle.settle())
        self.assertIsNone(self.cycle.window)

    def test_disabled_start_presses_are_counted_with_the_reason_and_the_label(self):
        w=self.window
        w._pending.add(object());w.refresh()
        self.assertFalse(w.start_button.isEnabled());self.assertEqual(w.start_button.text(),'요청 처리 중…')
        self.press(w.start_button);self.press(w.start_button)
        self.assertEqual(w._start_blocked,{'pending':2})
        self.assertIn('꺼진 시작 누름 2회(pending 2)',w.start_timing_label.text())
        w._pending.clear();w.refresh()
        self.assertTrue(w.start_button.isEnabled());self.assertEqual(w.start_button.text(),'시작')
        w._file_running=True;w.refresh()
        self.assertEqual(w.start_button.text(),'파일 전사 중…')
        self.press(w.start_button)
        self.assertEqual(w._start_blocked,{'pending':2,'file_running':1})
        self.assertIn('file_running 1',w.start_timing_label.text())
        w._file_running=False;w.refresh()
        self.assertEqual(w.start_button.text(),'시작')
        self.assertIsNone(w._start_press_at)

    def test_enabled_start_press_without_a_key_records_press_and_process_times(self):
        w=self.window
        until(lambda:w.start_button.isEnabled(),self.app)
        original=w._prepare_transfer
        def slow():time.sleep(.05);return original()
        w._prepare_transfer=slow
        self.click(w.start_button)
        self.assertEqual(w._unprocessed_starts,1)
        press,processed,why=w._unprocessed_last
        self.assertEqual(why,'no_key');self.assertGreaterEqual(processed-press,.045)
        self.assertEqual(w._ignored_starts,1);self.assertEqual(w._ignored_reason,'no_key')
        self.assertIn('Groq 키가 없어요',w.message_label.text())
        text=w.start_timing_label.text()
        self.assertIn('처리 안 된 시작 누름 1회(no_key)',text)
        self.assertIn('누름 ',text);self.assertIn('처리 ',text);self.assertIn(' ms)',text)

    def test_press_that_never_becomes_a_click_is_counted_once(self):
        w=self.window
        until(lambda:w.start_button.isEnabled(),self.app)
        self.press(w.start_button)
        self.assertIsNotNone(w._start_press_at)
        self.assertEqual(w._start_blocked,{})
        self.press(w.start_button)
        self.assertEqual(w._unprocessed_starts,1)
        press,processed,why=w._unprocessed_last
        self.assertEqual(why,'press_lost');self.assertIsNone(processed)
        self.assertIn('처리 없음',w.start_timing_label.text())
        w._start_press_at=None

    def test_restart_erases_old_material_and_experience_libraries(self):
        from concurrent.futures import ThreadPoolExecutor
        service=self.cycle.controller._generation.service
        material=service._presentation._library;experience=service._interview._library
        def seed():
            material.put('q48-old-material',TextFormat.DIRECT,'Synthetic material')
            experience.put('q48-old-experience','Synthetic experience')
        with ThreadPoolExecutor(1) as pool:pool.submit(seed).result(2)
        self.stop()
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes):
            self.window.new_session_button.click()
        until(lambda:not self.window.isVisible(),self.app)
        self.assertTrue(self.cycle.settle())
        self.assertEqual(material._documents,{})
        self.assertEqual(experience._entries,{})
        until(lambda:self.cycle.window._view.materials is not None,self.app)
        self.assertEqual(self.cycle.window._view.materials.items,())
        self.assertEqual(self.cycle.window._view.experiences.items,())

    def test_failed_finalization_never_opens_another_session(self):
        self.stop()
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes):
            self.window.new_session_button.click()
        until(lambda:not self.window.isVisible(),self.app)
        original=self.cycle.finalize
        def failed(window):
            self.assertTrue(original(window))
            return False
        with patch.object(self.cycle,'finalize',side_effect=failed),patch.object(self.cycle,'open') as reopen:
            self.assertFalse(self.cycle.settle())
        reopen.assert_not_called();self.assertFalse(self.cycle.clean)

    def test_worker_join_does_not_override_unconfirmed_cleanup(self):
        self.stop();self.window.close()
        until(lambda:not self.window.isVisible(),self.app)
        with patch.object(self.window,'_safe_to_close',return_value=False):
            self.assertFalse(self.cycle.settle())
        self.assertFalse(self.cycle.clean)

    def test_unsaved_file_transcript_also_warns_before_new_session(self):
        self.stop()
        view=self.window.dictation.read()
        with patch.object(self.window.dictation,'read',return_value=replace(view,rows=(object(),),saved_path=None)), \
             patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.No) as confirm:
            self.window.new_session_button.click()
        self.assertIn('저장하지 않은 전사는 사라져요',confirm.call_args.args[2])
        self.assertFalse(self.window.restart_requested);self.assertTrue(self.window.isVisible())


if __name__=='__main__':unittest.main()
