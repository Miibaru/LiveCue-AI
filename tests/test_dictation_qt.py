"""Offscreen Groq window: fake PC microphone, memory HTTP, no credential IO.

P4 (2026-11-05) removed the standalone dictation mode. The microphone path is the live
presentation/interview session; recording-file transcription lives in its own dialog.
These tests therefore drive the live session, keep the older checks that still mean something,
and cover the new save row and file dialog.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import os,time,unittest
from dataclasses import replace
from unittest.mock import patch,Mock
os.environ['QT_QPA_PLATFORM']='offscreen'
from PySide6.QtCore import QCoreApplication,QEvent
from PySide6.QtWidgets import QMessageBox
from qt_lifecycle import application
from apps.windows.livecue_desktop.groq_window import GroqWindow
from apps.windows.livecue_desktop.provider_composition import compose
from backend.livecue.application.audio_source import FakeAudioSource
from backend.livecue.providers.contracts import AudioSegment
from backend.livecue.providers.groq_stt import GroqSTTProvider
from backend.livecue.providers.groq_llm import GroqLLMProvider
from backend.livecue.security.credentials import WindowsCredentialStore
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.application.dictation import GroqMicSource
from test_dictation_pc import MemoryHTTP,until,TEXT
from test_groq_session import FakeStore,SYNTHETIC_KEY


class DictationQtTests(unittest.TestCase):
    """Fixture shared by the layout, live and audio-file suites."""
    @classmethod
    def setUpClass(cls):cls.app=application()
    def setUp(self):
        for target in ('socket.socket','socket.create_connection','socket.getaddrinfo','subprocess.Popen','subprocess.run'):
            guard=patch(target,side_effect=AssertionError('offscreen fake dictation only'));guard.start();self.addCleanup(guard.stop)
        guard=patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('synthetic key only'))
        guard.start();self.addCleanup(guard.stop)
        self.http=MemoryHTTP();self.source=FakeAudioSource();self.factory=Mock(return_value=self.source)
        self.controller,self.access=compose(store=FakeStore(),stt=GroqSTTProvider(transport=self.http),llm=GroqLLMProvider(transport=self.http))
        self.controller.start();self.w=GroqWindow(self.controller,self.access,dictation_source_factory=self.factory)
        self.addCleanup(self.cleanup);self.w.show()
        until(lambda:self.w._view is not None and self.w._view.status.expected is not None,self.app)
    def cleanup(self):
        # Closing the sessions first leaves no unsaved transcript, so the window closes without asking.
        self.http.release.set();self.w.dictation.close();self.w.live.close();self.access.close()
        with ThreadPoolExecutor(1) as pool:self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
        self.assertTrue(self.w.dictation.wait_closed(3));self.assertTrue(self.w.live.wait_closed(3))
        self.w.refresh();self.w.close()
        self.w._timer.stop();self.w._focus_reveal_timer.stop();self.w.deleteLater()
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
    def choose(self,mode='presentation'):
        self.w.mode_buttons[mode].click();self.app.processEvents();self.w.refresh()
    def ready(self):
        self.choose()
        if not self.access.has_key():
            self.w.key_edit.setText(SYNTHETIC_KEY);self.w.key_save.click()
        self.w.refresh();until(lambda:self.w.start_button.isEnabled(),self.app)
    def start(self):
        self.ready();self.factory.assert_not_called();self.w.start_button.click()
        until(lambda:self.source.status().state=='on',self.app)
    def feed(self):self.source.feed(AudioSegment('synthetic-qt',0,b'\0\1'*1600))
    def finish(self):
        self.w.stop_button.click();until(lambda:self.w.live.read().finished,self.app);self.w.refresh()

    def test_initial_selection_never_activates_capture(self):
        self.w.refresh();self.assertEqual([value for value,_ in self.w.mode_buttons.items()],['presentation','interview'])
        self.assertEqual(self.w.generation_mode.count(),2)
        self.assertFalse(self.w.save_live_transcript.isEnabled());self.assertEqual(self.w.live_text.toPlainText(),'')
        self.assertFalse(self.w.audio_dialog.isVisible());self.assertTrue(self.w.audio_file_button.isEnabled())
        self.factory.assert_not_called();self.assertEqual(self.http.calls,[])
    def test_explicit_start_displays_only_confirmed_stt_with_zero_generation(self):
        self.start();self.feed();until(lambda:TEXT in self.w.live_text.toPlainText(),self.app)
        self.assertIn('켜짐',self.w.activity_label.text())
        self.assertFalse(self.w.save_live_transcript.isEnabled())
        self.assertFalse(self.w.audio_file_button.isEnabled())
        self.assertEqual(self.access.view().tokens,0);self.assertEqual(len(self.http.calls),1)
        self.finish();self.assertTrue(self.w.save_live_transcript.isEnabled())
    def test_mode_changes_are_refused_while_running_and_paused(self):
        self.start();self.assertFalse(self.w.generation_mode.isEnabled())
        self.w.generation_mode.setCurrentIndex(self.w.generation_mode.findData('interview'))
        self.assertEqual(self.w.generation_mode.currentData(),'presentation');self.assertIn('세션 중',self.w.mode_notice.text())
        self.w.pause_button.click();until(lambda:self.w.resume_button.isEnabled() and not self.w.live.read().active,self.app)
        self.w.generation_mode.setCurrentIndex(self.w.generation_mode.findData('interview'))
        self.assertEqual(self.w.generation_mode.currentData(),'presentation');self.assertFalse(self.w.generation_mode.isEnabled())
        self.finish();self.assertTrue(self.w.generation_mode.isEnabled())
        self.w.generation_mode.setCurrentIndex(self.w.generation_mode.findData('interview'))
        self.assertEqual(self.w.live.mode,'interview')
    def test_inflight_progress_is_grey_and_stop_never_shows_late_text(self):
        self.start();self.http.block=True;self.http.release.clear();self.feed()
        until(lambda:self.w.live_status.text()=='전사 중…',self.app)
        self.assertEqual(self.w.live_text.toPlainText(),'')
        self.finish();self.assertEqual(self.w.live_text.toPlainText(),'');self.assertFalse(self.w.save_live_transcript.isEnabled())
        self.assertIn('시작을 누르면',self.w.live_status.text())
    def test_save_button_only_after_stop_folder_cancel_and_repeated_export(self):
        self.start();self.feed();until(lambda:bool(self.w.live.read().rows),self.app)
        self.assertFalse(self.w.save_live_transcript.isEnabled())
        with TemporaryDirectory() as folder:
            self.finish();self.assertTrue(self.w.save_live_transcript.isEnabled());self.assertEqual(list(Path(folder).iterdir()),[])
            with patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getExistingDirectory',return_value=''):
                self.w.save_live_transcript.click()
            self.assertEqual(list(Path(folder).iterdir()),[])
            self.w.live_export_format.setCurrentIndex(1);self.w.live_export_times.setChecked(False)
            with patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getExistingDirectory',return_value=folder):
                for count in (1,2):
                    self.w.save_live_transcript.click();until(lambda:not self.w.live.read().saving,self.app);self.w.refresh()
                    self.assertEqual(len(list(Path(folder).iterdir())),count)
            for path in Path(folder).iterdir():
                self.assertEqual(path.suffix,'.md');self.assertIn(TEXT,path.read_text(encoding='utf-8'))
                self.assertNotIn('[00:',path.read_text(encoding='utf-8'))
            self.assertIn('저장 완료',self.w.live_status.text())
    def test_save_includes_displayed_cards_only_when_asked(self):
        from test_groq_llm import completion,QUESTION
        self.start();self.feed();until(lambda:bool(self.w.live.read().rows),self.app)
        until(lambda:self.w.generation_button.isEnabled(),self.app)
        self.http.plans.append(completion(QUESTION));self.w.generation_button.click()
        until(lambda:any(label.text() for label in self.w.card_latency.values()),self.app)
        self.w.refresh();self.assertEqual(len(self.w.cards_log.rows()),1)
        with TemporaryDirectory() as folder:
            self.finish()
            # A finished session with a recorded card still defaults to "no cards".
            self.assertTrue(self.w.include_cards.isEnabled());self.assertFalse(self.w.include_cards.isChecked())
            with patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getExistingDirectory',return_value=folder):
                self.w.save_live_transcript.click();until(lambda:not self.w.live.read().saving,self.app)
            plain=next(Path(folder).iterdir()).read_text(encoding='utf-8')
            self.assertIn(TEXT,plain);self.assertNotIn('발표 카드',plain)
            self.w.include_cards.setChecked(True)
            with patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getExistingDirectory',return_value=folder):
                self.w.save_live_transcript.click();until(lambda:not self.w.live.read().saving,self.app)
            files=sorted(Path(folder).iterdir())
            self.assertEqual(len(files),2);with_cards=files[1].read_text(encoding='utf-8')
            self.assertIn('발표 카드',with_cards);self.assertIn(str(QUESTION['question']),with_cards)
    def test_close_discards_text_and_waits_for_worker_before_widget_deletion(self):
        self.start();self.feed();until(lambda:TEXT in self.w.live_text.toPlainText(),self.app)
        with patch('apps.windows.livecue_desktop.groq_window.QMessageBox.question',return_value=QMessageBox.StandardButton.Yes) as asked:
            self.w.close();until(lambda:not self.w.isVisible(),self.app)
        self.assertEqual(asked.call_count,1)
        self.assertTrue(self.w.live.wait_closed(0));self.assertEqual(self.w.live.read().rows,())
        self.assertEqual(self.w.live_text.toPlainText(),'');self.assertEqual(self.source.status().state,'off')
        self.assertEqual(self.w.cards_log.rows(),())
    def test_close_with_unsaved_transcript_asks_and_no_keeps_everything(self):
        """Audit ②: an X press must not wipe an unsaved transcript without a yes."""
        no=QMessageBox.StandardButton.No
        self.start();self.feed();until(lambda:TEXT in self.w.live_text.toPlainText(),self.app)
        with patch('apps.windows.livecue_desktop.groq_window.QMessageBox.question',return_value=no) as asked:
            self.w.close();self.app.processEvents()
        self.assertEqual(asked.call_count,1);self.assertTrue(self.w.isVisible())
        self.assertEqual(len(self.w.live.read().rows),1);self.assertTrue(self.w.live.read().active)
        self.assertTrue(self.access.has_key())
        self.finish()
        with patch('apps.windows.livecue_desktop.groq_window.QMessageBox.question',return_value=no) as asked:
            self.w.close();self.app.processEvents()
        self.assertEqual(asked.call_count,1);self.assertTrue(self.w.isVisible())
        self.assertEqual(len(self.w.live.read().rows),1);self.assertTrue(self.w.save_live_transcript.isEnabled())
    def test_close_after_saving_does_not_ask(self):
        self.start();self.feed();until(lambda:TEXT in self.w.live_text.toPlainText(),self.app);self.finish()
        with TemporaryDirectory() as folder:
            with patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getExistingDirectory',return_value=folder):
                self.w.save_live_transcript.click();until(lambda:self.w.live.read().saved_path is not None,self.app)
            with patch('apps.windows.livecue_desktop.groq_window.QMessageBox.question') as asked:
                self.w.close();until(lambda:not self.w.isVisible(),self.app)
            asked.assert_not_called()
    def test_microphone_error_is_closed_text_and_never_leaks_exception(self):
        self.source.start=Mock(side_effect=RuntimeError(TEXT));self.ready();self.w.start_button.click()
        until(lambda:'멈췄어요' in self.w.live_status.text(),self.app)
        self.assertNotIn(TEXT,self.w.live_status.text());self.assertIn('꺼짐',self.w.activity_label.text())
        self.assertEqual(self.http.calls,[])
    def test_missing_capture_dependency_blocks_start_without_importing_sdk(self):
        from backend.livecue.application.dictation import GroqMicSource
        self.ready();self.w.live.source_factory=GroqMicSource
        with patch('importlib.util.find_spec',return_value=None) as find:
            self.w.refresh();self.assertFalse(self.w.start_button.isEnabled());self.assertFalse(self.w.resume_button.isEnabled())
            self.assertIn('입력 구성 요소가 없어요',self.w.live_status.text())
            from backend.livecue.application.engine_session import SessionControl
            self.assertFalse(self.w._send(SessionControl.RESUME));self.assertTrue(self.access.session.snapshot().paused)
            self.assertEqual(find.call_args.args,('sounddevice',))
            self.factory.assert_not_called();self.assertEqual(self.http.calls,[])
    def test_export_failure_shows_closed_notice_and_no_partial_file(self):
        self.start();self.feed();until(lambda:bool(self.w.live.read().rows),self.app);self.finish()
        with TemporaryDirectory() as folder,patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getExistingDirectory',return_value=folder),\
                patch('backend.livecue.application.transcript_export.os.link',side_effect=OSError(TEXT)),\
                patch('backend.livecue.application.transcript_export.os.open',side_effect=OSError(TEXT)):
            # Q45: a failed hard link now falls back to exclusive create; fail both to reach the save-failed path.
            self.w.save_live_transcript.click();until(lambda:not self.w.live.read().saving,self.app);self.w.refresh()
            self.assertIn('저장하지 못했어요',self.w.live_status.text());self.assertNotIn(TEXT,self.w.live_status.text())
            self.assertEqual(list(Path(folder).iterdir()),[])



    # P5: one start click must always end either with a microphone or a stated reason.
    def paused_reader(self,limit):
        real=self.controller.read;calls={'n':0}
        def read():
            view=real()
            expected=view.status.expected
            if expected is not None and calls['n']<limit:
                calls['n']+=1
                return replace(view,status=replace(view.status,expected=replace(expected,paused=True)))
            return view
        return read
    def test_start_click_survives_a_slow_resume(self):
        self.ready()
        patcher=patch.object(self.controller,'read',side_effect=self.paused_reader(100));patcher.start()
        try:
            self.w.start_button.click()
            until(lambda:not self.w._pending,self.app)  # the resume ticket drains; the view stays paused
            self.w.refresh()
            # The session still looks paused; the click must be kept, not dropped.
            self.assertTrue(self.w._live_requested);self.assertFalse(self.w.live.read().active)
        finally:patcher.stop()
        until(lambda:self.source.status().state=='on',self.app)
        self.assertEqual(self.factory.call_count,1);self.assertEqual(self.w._ignored_starts,0)
        self.assertIsNotNone(self.w.live.start_timing.get('button_to_ready_ms'))
        self.finish()
    def test_start_gives_up_after_the_wait_cap_with_a_message(self):
        self.ready()
        with patch.object(self.controller,'read',side_effect=self.paused_reader(10)):
            self.w.start_button.click()
            until(lambda:not self.w._pending,self.app)
            self.w._live_start_deadline=time.monotonic()-1
            self.w.refresh()
        self.assertEqual(self.w._ignored_starts,1);self.assertEqual(self.w._ignored_reason,'resume_timeout')
        self.assertIn('재개 확인이 늦어',self.w.message_label.text())
        self.assertFalse(self.w._live_requested);self.assertFalse(self.w._mic_opening)
        self.factory.assert_not_called()
    def test_double_click_opens_the_microphone_once(self):
        self.ready()
        self.w.start_button.click();self.w.start_button.click()
        until(lambda:self.source.status().state=='on',self.app)
        self.w.refresh();self.assertEqual(self.factory.call_count,1);self.assertEqual(self.w._ignored_starts,0)
        self.finish()
    def test_opening_button_says_so_and_stays_disabled(self):
        self.ready()
        original=self.source.start
        self.source.start=Mock(side_effect=lambda **kwargs:(time.sleep(.4),original(**kwargs))[1])
        self.w.start_button.click()
        self.assertFalse(self.w.start_button.isEnabled());self.assertEqual(self.w.start_button.text(),'마이크 여는 중…')
        until(lambda:self.source.status().state=='on',self.app)
        self.w.refresh()
        self.assertFalse(self.w._mic_opening);self.assertEqual(self.w.start_button.text(),'시작')
        self.finish();self.assertEqual(self.w.start_button.text(),'시작')
    def test_rejected_start_always_explains_and_is_counted(self):
        self.ready();view=self.access.view()
        with patch.object(self.w.cloud,'view',return_value=replace(view,ready=False)):
            self.assertFalse(self.w._send(SessionControl.RESUME))
        self.assertEqual(self.w._ignored_reason,'not_ready');self.assertIn('전송 준비가 끝나지 않았어요',self.w.message_label.text())
        self.w.live.source_factory=GroqMicSource
        with patch('importlib.util.find_spec',return_value=None):
            self.assertFalse(self.w._send(SessionControl.RESUME))
        self.assertEqual(self.w._ignored_reason,'no_capture');self.assertEqual(self.w._ignored_starts,2)
        self.w._file_running=True
        self.assertFalse(self.w._send(SessionControl.RESUME))
        self.assertEqual(self.w._ignored_reason,'file_running');self.assertEqual(self.w._ignored_starts,3)
        self.w._file_running=False
    def test_diagnostics_show_split_raw_timings_and_skipped_state(self):
        timing=self.w.live.start_timing
        timing.set(raw_open_ms=300.,default_open_ms=120.,raw_skipped=1.);timing.set_mode('default')
        self.w._ignored_starts=2;self.w._ignored_reason='not_ready'
        self.w._sync_start_timing()
        text=self.w.start_timing_label.text()
        for part in ('RAW 시도 300 ms','기본 재시도 120 ms','모드 default','RAW 건너뜀','무시된 시작 2회(not_ready)'):
            self.assertIn(part,text)


if __name__=='__main__':unittest.main()
