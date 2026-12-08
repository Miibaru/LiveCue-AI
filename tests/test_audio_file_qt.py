"""File chooser and explicit confirmation, offscreen with synthetic files."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import test_dictation_qt as fixture
from test_audio_file_pc import wav
from test_dictation_pc import until
from qt_lifecycle import application
from PySide6.QtWidgets import QMessageBox

class FileQtTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixture.DictationQtTests();self.fx.app=application()
        self.addCleanup(lambda:self.assertTrue(self.fx.doCleanups()));self.fx.setUp()
        self.w=self.fx.w;self.fx.ready()
    def test_preview_never_uploads_and_confirmation_is_required_then_reuses_save(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'synthetic.wav';wav(path,2)
            with patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getOpenFileName',return_value=(str(path),'')):
                self.w.choose_audio_file.click()
            until(lambda:self.w.file_preparation.finished(),self.fx.app);self.w.refresh()
            self.assertIn('2.0초',self.w.file_notice.text());self.assertIn('1회',self.w.file_notice.text())
            self.assertEqual(self.fx.http.calls,[]);self.fx.factory.assert_not_called()
            with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.No):self.w.confirm_audio_file.click()
            self.assertEqual(self.fx.http.calls,[])
            self.assertIsNone(self.w.file_preparation.plan);self.assertTrue(self.w.start_button.isEnabled())
            with patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getOpenFileName',return_value=(str(path),'')):
                self.w.choose_audio_file.click()
            until(lambda:self.w.file_preparation.finished(),self.fx.app);self.w.refresh()
            with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes):self.w.confirm_audio_file.click()
            self.assertTrue(self.fx.access.dictation_only)
            until(lambda:self.w.dictation.read().finished,self.fx.app);self.w.refresh()
            self.assertFalse(self.fx.access.dictation_only)
            self.assertEqual(len(self.fx.http.calls),1);self.fx.factory.assert_not_called()
            self.assertFalse(self.w._file_running);self.assertEqual(self.w.dictation.file_progress,(0,0))
            self.assertNotIn('완료 ',self.w.file_notice.text());self.assertIs(self.w.dictation.source_factory,self.fx.factory)
            self.assertTrue(self.w.save_transcript.isEnabled());self.assertIn('꺼짐',self.w.activity_label.text())
            self.assertEqual(list(Path(folder).iterdir()),[path])
    def preview(self,path):
        with patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getOpenFileName',return_value=(str(path),'')):
            self.w.choose_audio_file.click()
        until(lambda:self.w.file_preparation.finished(),self.fx.app);self.w.refresh()
        self.assertIsNotNone(self.w.file_preparation.plan);self.assertTrue(self.w.cancel_audio_file.isEnabled())
        self.assertFalse(self.w.start_button.isEnabled())
    def test_preview_decline_restores_microphone_start_without_transmission(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'synthetic.wav';wav(path,1);self.preview(path)
            with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.No):self.w.confirm_audio_file.click()
            self.assertIsNone(self.w.file_preparation.plan);self.assertTrue(self.w.start_button.isEnabled())
            self.assertEqual(self.fx.http.calls,[]);self.fx.factory.assert_not_called()
    def test_preview_cancel_restores_microphone_start_without_transmission(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'synthetic.wav';wav(path,1);self.preview(path);self.w.cancel_audio_file.click()
            self.assertIsNone(self.w.file_preparation.plan);self.assertTrue(self.w.start_button.isEnabled())
            self.assertEqual(self.fx.http.calls,[]);self.fx.factory.assert_not_called()
    def test_running_file_cancel_clears_latch_progress_and_drops_late_reply(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'synthetic.wav';wav(path,1);self.preview(path)
            self.fx.http.block=True;self.fx.http.release.clear();self.fx.http.entered.clear()
            with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes):self.w.confirm_audio_file.click()
            until(lambda:self.fx.http.entered.is_set(),self.fx.app)
            self.assertTrue(self.w._file_running);self.w.cancel_audio_file.click();self.fx.http.release.set()
            until(lambda:self.w.dictation.read().finished,self.fx.app);self.w.refresh()
            self.assertFalse(self.w._file_running);self.assertEqual(self.w.dictation.file_progress,(0,0))
            self.assertNotIn('완료 ',self.w.file_notice.text());self.assertFalse(self.w.dictation.read().rows)
            self.assertIs(self.w.dictation.source_factory,self.fx.factory)
    def test_mp3_is_pending_without_upload(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'synthetic.mp3';path.write_bytes(b'synthetic')
            with patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getOpenFileName',return_value=(str(path),'')):
                self.w.choose_audio_file.click()
            until(lambda:self.w.file_preparation.finished(),self.fx.app);self.w.refresh()
            self.assertIn('지원 준비 중',self.w.file_notice.text());self.assertFalse(self.w.confirm_audio_file.isEnabled())
            self.assertEqual(self.fx.http.calls,[])
