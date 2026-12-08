from backend.livecue.application.audio_source import FakeAudioSource
"""Offscreen settings/control/teardown with a fake credential store; no SDK IO."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os,subprocess,sys,tempfile,time,unittest
from unittest.mock import patch,Mock
from types import SimpleNamespace
os.environ['QT_QPA_PLATFORM']='offscreen'
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QCoreApplication,QEvent
from apps.windows.livecue_desktop.groq_window import GroqWindow
from apps.windows.livecue_desktop.provider_composition import compose
from apps.windows.livecue_desktop.bootstrap import parse_options
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.providers.groq_llm import GROQ_LLM
from scripts.launch_app import launch
from test_groq_session import FakeStore,SYNTHETIC_KEY


class GroqDesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        with patch('socket.socket',side_effect=AssertionError('no socket')):
            self.controller,self.access=compose(store=FakeStore())
            self.controller.start();self.window=GroqWindow(self.controller,self.access,dictation_source_factory=FakeAudioSource)
        self.addCleanup(self.cleanup)
    def cleanup(self):
        self.access.close()
        with ThreadPoolExecutor(1) as pool:self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
        self.window._timer.stop();self.window._focus_reveal_timer.stop();self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            self.app.processEvents();self.window.refresh()
            if predicate():return
            time.sleep(.005)
        self.fail('offscreen timeout')
    def configured(self):
        w=self.window;w.key_edit.setText(SYNTHETIC_KEY);w.key_save.click()
        self.until(lambda:w.start_button.isEnabled() or w.resume_button.isEnabled())
    def test_initial_setup_blocks_start_and_masks_only_last_four(self):
        w=self.window;self.assertEqual('키 등록 후 [시작]을 누르면 전송이 켜져요.',w.cloud_label.text())
        # Start without a key never enables transfer; it points to the settings strip instead.
        self.until(lambda:w.start_button.isEnabled() or w.resume_button.isEnabled())
        (w.start_button if w.start_button.isEnabled() else w.resume_button).click()
        self.assertFalse(self.access.view().ready);self.assertIn('키가 없어요',w.message_label.text())
        self.assertTrue(w.settings_frame.isVisibleTo(w))
        self.configured();self.assertEqual(w.key_edit.text(),'');self.assertIn('Z9X8',w.key_label.text())
        self.assertNotIn(SYNTHETIC_KEY,w.key_label.text()+w.usage_label.text()+w.cloud_label.text())
        self.assertIn('Groq',w.stt_label.text()+w.llm_label.text())
    def test_start_pause_and_consent_revoke_have_correct_transfer_text(self):
        w=self.window;self.configured()
        button=w.start_button if w.start_button.isEnabled() else w.resume_button;button.click()
        self.until(lambda:'클라우드 전송 중' in w.cloud_label.text())
        w.pause_button.click();self.until(lambda:'클라우드 전송 중' not in w.cloud_label.text())
        w.key_delete.click();self.window.refresh()
        self.assertFalse(self.access.view().ready);self.assertEqual('키 등록 후 [시작]을 누르면 전송이 켜져요.',w.cloud_label.text())
    def test_quota_notice_and_totals_are_displayed_without_secrets(self):
        ticket=self.access.usage.reserve_tokens(GROQ_LLM.model,10,10);self.access.usage.settle_tokens(ticket,20)
        self.access.notice='오늘 무료 한도 소진';self.window.refresh()
        self.assertIn('오늘 요청 1회',self.window.usage_label.text());self.assertIn('토큰 20개',self.window.usage_label.text())
        self.assertIn('오늘 무료 한도 소진',self.window.usage_label.text());self.assertIn('UTC',self.window.usage_label.text())
    def test_key_error_never_echoes_input_and_clears_password_field(self):
        w=self.window;self.access.store.save=Mock(side_effect=RuntimeError(SYNTHETIC_KEY))
        w.key_edit.setText(SYNTHETIC_KEY);w.key_save.click()
        self.assertEqual(w.key_edit.text(),'');self.assertNotIn(SYNTHETIC_KEY,w.message_label.text())
        # A failed save leaves no key; Start then explains instead of enabling transfer. The old
        # "start disabled" came from register_key's unconditional revoke (first-start bug, 2026-11-05).
        self.assertFalse(self.access.has_key());self.assertFalse(self.access.view().ready)


class ProviderChoiceTests(unittest.TestCase):
    def test_default_groq_offscreen_smoke_has_clean_process_exit(self):
        row=subprocess.run([sys.executable,'-B','-m','apps.windows.livecue_desktop','--provider','groq','--offscreen-smoke'],
            cwd=Path(__file__).resolve().parents[1],capture_output=True,timeout=15,
            env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1','QT_QPA_PLATFORM':'offscreen'})
        self.assertEqual(row.returncode,0,row.stderr.decode('utf-8',errors='replace'))
    def test_default_and_explicit_local_route_never_fall_back(self):
        with patch('socket.socket',side_effect=AssertionError('no socket')):
            c,a=compose(store=FakeStore());self.assertEqual(a.session.snapshot().settings.llm.provider.value,'groq');a.close()
            with self.assertRaises(ValueError):compose('local')
            with self.assertRaises(ValueError):compose('cloudflare')
        self.assertEqual(parse_options(['--provider','groq']).provider,'groq')
        with self.assertRaises(SystemExit):parse_options(['--provider','local'])
    def test_default_launcher_needs_no_model_files_and_preserves_exit_code(self):
        with tempfile.TemporaryDirectory(prefix='fake-groq-launch-') as directory:
            root=Path(directory);python=root/'.venv-app/Scripts/python.exe';python.parent.mkdir(parents=True);python.touch()
            run=Mock(return_value=SimpleNamespace(returncode=17))
            self.assertEqual(launch(root,run=run),17)
            self.assertEqual(run.call_args.args[0],[str(python),'-B','-m','apps.windows.livecue_desktop','--provider','groq'])
            self.assertEqual(run.call_args.kwargs['cwd'],root)


if __name__=='__main__':unittest.main()
