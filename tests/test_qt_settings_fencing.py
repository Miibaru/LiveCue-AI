"""Real settings widgets: stale edits, publication races and four combinations."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import time
import unittest
from unittest.mock import patch
import test_qt_settings as fixtures
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.domain.engines import STTSettings, LLMSettings, STTEngine, LLMEngine


@unittest.skipUnless(fixtures.qt_fixtures.AVAILABLE, 'Requires authorized .venv-app Qt')
class QtSettingsFencingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.QtSettingsTests.setUpClass()

    def setUp(self):
        self.base = fixtures.QtSettingsTests();self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.window = self.base.window;self.dialog = self.base.dialog
        self.controller = self.base.fx.controller;self.session = self.base.fx.fx.session
        self.executor = ThreadPoolExecutor(max_workers=1);self.addCleanup(self.executor.shutdown)

    def external(self, action, settings=None):
        state = self.controller.read().status.expected
        return self.executor.submit(self.session.apply_control, action, expected=state, settings=settings).result(3)

    def published_without_gui(self, expected):
        end = time.monotonic()+2
        while time.monotonic()<end:
            if self.controller.read().status.expected == expected:return
            time.sleep(.002)
        self.fail('Synthetic publication timeout')

    def remote_stt(self):
        state = self.external(SessionControl.SET_STT, STTSettings(model='synthetic-remote-whisper',device='GPU.0'))
        self.published_without_gui(state)
        return state

    def test_stale_dialog_cannot_overwrite_new_config_even_before_gui_poll(self):
        self.remote_stt()
        self.base.change_device('stt','CPU')
        self.base.applied(lambda: not self.window._pending)
        self.assertEqual(self.controller.read().status.configured_stt.model,'synthetic-remote-whisper')
        self.assertIn('다시',self.dialog.message.text())

    def test_change_between_gui_decision_and_controller_admission_is_rejected(self):
        post = self.controller.post
        def change_then_post(*args, **kwargs):
            self.remote_stt()
            return post(*args, **kwargs)
        with patch.object(self.controller,'post',side_effect=change_then_post):
            self.base.change_device('stt','CPU')
        self.base.applied(lambda: not self.window._pending)
        self.assertEqual(self.controller.read().status.configured_stt.model,'synthetic-remote-whisper')

    def test_observed_change_disables_both_apply_buttons_and_preserves_drafts(self):
        self.dialog.editors['llm'][1].setText('synthetic-unsaved-draft')
        self.remote_stt();self.window.refresh()
        self.assertFalse(self.dialog.editors['stt'][4].isEnabled())
        self.assertFalse(self.dialog.editors['llm'][4].isEnabled())
        self.assertEqual(self.dialog.editors['llm'][1].text(),'synthetic-unsaved-draft')
        self.assertIn('다시',self.dialog.message.text())

    def test_reopen_after_remote_change_reads_actual_current_settings(self):
        self.remote_stt();self.window.refresh();self.window.settings_button.click()
        current=self.window._settings_dialog
        self.assertIsNot(current,self.dialog)
        self.assertEqual(current.editors['stt'][1].text(),'synthetic-remote-whisper')
        self.assertTrue(current.editors['stt'][4].isEnabled())

    def test_four_local_cloud_combinations_do_not_dispatch_models(self):
        self.window.pause_button.click()
        self.base.applied(lambda:self.controller.read().status.expected is not None and self.controller.read().status.expected.paused)
        for stt,llm in ((STTEngine.OPENVINO_WHISPER,LLMEngine.LLAMA_CPP_GEMMA),
                (STTEngine.GEMINI_LIVE,LLMEngine.LLAMA_CPP_GEMMA),
                (STTEngine.OPENVINO_WHISPER,LLMEngine.GEMINI),
                (STTEngine.GEMINI_LIVE,LLMEngine.GEMINI)):
            for kind,engine in (('stt',stt),('llm',llm)):
                self.window.refresh();self.window.settings_button.click()
                dialog=self.window._settings_dialog;editor=dialog.editors[kind]
                editor[0].setCurrentIndex(editor[0].findData(engine))
                if engine in (STTEngine.GEMINI_LIVE,LLMEngine.GEMINI):
                    editor[1].setText('synthetic-cloud-'+kind);editor[2].setText('synthetic-r1')
                expected_before=self.controller.read().status.expected
                other_before=self.controller.read().status.configured_llm if kind=='stt' else self.controller.read().status.configured_stt
                editor[4].click()
                self.base.applied(lambda: self.controller.read().status.expected is not None and
                    self.controller.read().status.expected.config_revision>=expected_before.config_revision and not self.window._pending
                    and self.window.message_label.text()=='요청이 적용됐습니다.')
                other_after=self.controller.read().status.configured_llm if kind=='stt' else self.controller.read().status.configured_stt
                self.assertEqual(other_before,other_after)
            view=self.controller.read()
            self.assertEqual((view.status.configured_stt.provider,view.status.configured_llm.provider),(stt,llm))
            self.assertTrue(view.status.expected.paused)

    def test_stop_while_settings_command_is_in_flight_closes_without_retry(self):
        entered=Event();release=Event();apply=self.session.apply_control
        def blocked(*args,**kwargs):
            if args[0] is SessionControl.SET_STT:
                entered.set()
                if not release.wait(3):raise RuntimeError('synthetic timeout')
            return apply(*args,**kwargs)
        with patch.object(self.session,'apply_control',side_effect=blocked):
            try:
                self.base.change_device('stt','CPU');self.base.applied(entered.is_set)
                self.window.stop_button.click()
                self.assertTrue(self.controller.read().worker_alive)
                self.assertFalse(self.dialog.editors['stt'][4].isEnabled())
            finally:release.set()
            self.base.applied(lambda:not self.controller.read().worker_alive)
        self.assertTrue(self.controller.read().session_closed_observed)

    def test_context_change_invalidates_open_draft_even_if_engines_unchanged(self):
        state=self.external(SessionControl.PAUSE);self.published_without_gui(state);self.window.refresh()
        self.assertFalse(self.dialog.editors['stt'][4].isEnabled())

    def test_stale_cached_status_disables_apply_without_erasing_text(self):
        self.dialog.editors['stt'][1].setText('synthetic-unsaved')
        view=self.controller.read()
        with patch.object(self.controller,'read',return_value=replace(view,status=replace(view.status,fresh=False,expected=None,controls_enabled=False))):
            self.window.refresh()
            self.assertFalse(self.dialog.editors['stt'][4].isEnabled())
            self.assertEqual(self.dialog.editors['stt'][1].text(),'synthetic-unsaved')

    def test_parent_close_hides_modeless_settings_after_observed_worker_exit(self):
        self.assertTrue(self.dialog.isVisible())
        self.window.close()
        self.base.applied(lambda:not self.window._timer.isActive())
        self.assertFalse(self.dialog.isVisible())
        self.assertFalse(self.controller.read().worker_alive)
        self.assertTrue(self.controller.read().session_closed_observed)
