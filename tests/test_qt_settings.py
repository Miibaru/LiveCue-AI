"""Real offscreen settings controls with actual synthetic session commands."""
import unittest
from unittest.mock import patch
import test_qt_window as qt_fixtures
from backend.livecue.domain.engines import STTEngine, LLMEngine
from backend.livecue.application.desktop_status import SessionPhase


@unittest.skipUnless(qt_fixtures.AVAILABLE, 'Requires the authorized .venv-app Qt environment')
class QtSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        qt_fixtures.QtWindowTests.setUpClass()

    def setUp(self):
        self.fx = qt_fixtures.QtWindowTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.fx.start()
        self.window = self.fx.window
        self.window.settings_button.click()
        self.dialog = self.window._settings_dialog

    def applied(self, predicate):
        return self.fx.until(predicate)

    def change_device(self, kind, device):
        editor = self.dialog.editors[kind]
        editor[3].setCurrentIndex(editor[3].findData(device))
        editor[4].click()

    def test_editing_drafts_does_not_apply_and_dialog_is_modeless(self):
        state = self.fx.fx.session.snapshot()
        self.dialog.editors['stt'][1].setText('synthetic-edited')
        self.assertEqual(self.fx.fx.session.snapshot(), state)
        self.assertFalse(self.dialog.isModal())
        self.assertEqual(self.dialog.editors['stt'][1].maxLength(), 128)

    def test_stt_only_applies_and_pauses_without_changing_llm(self):
        llm = self.fx.controller.read().status.configured_llm
        self.change_device('stt', 'CPU')
        self.applied(lambda: self.fx.controller.read().status.configured_stt.device == 'CPU')
        self.assertEqual(self.fx.controller.read().status.configured_llm, llm)
        self.assertEqual(self.fx.controller.read().status.phase, SessionPhase.PAUSED)
        self.assertNotIn('발언 근거', self.window.cards['presentation'][1].toPlainText())

    def test_llm_only_applies_without_changing_stt(self):
        stt = self.fx.controller.read().status.configured_stt
        self.change_device('llm', 'CPU')
        self.applied(lambda: self.fx.controller.read().status.configured_llm.device == 'CPU')
        self.assertEqual(self.fx.controller.read().status.configured_stt, stt)

    def test_cloud_stt_selection_needs_explicit_ids_and_does_not_call_provider(self):
        editor = self.dialog.editors['stt']
        editor[0].setCurrentIndex(editor[0].findData(STTEngine.GEMINI_LIVE))
        self.assertEqual(editor[1].text(), '')
        self.assertEqual(editor[2].text(), '')
        self.assertEqual(editor[3].count(), 1)
        editor[4].click()
        self.assertEqual(self.fx.controller.read().status.configured_stt.provider, STTEngine.OPENVINO_WHISPER)
        editor[1].setText('synthetic-stt'); editor[2].setText('r1'); editor[4].click()
        self.applied(lambda: self.fx.controller.read().status.configured_stt.provider is STTEngine.GEMINI_LIVE)
        self.assertEqual(self.fx.controller.read().status.configured_llm.provider, LLMEngine.LLAMA_CPP_GEMMA)

    def test_cloud_llm_configuration_does_not_change_stt_or_call_provider(self):
        editor = self.dialog.editors['llm']
        editor[0].setCurrentIndex(editor[0].findData(LLMEngine.GEMINI))
        editor[1].setText('synthetic-llm'); editor[2].setText('r1'); editor[4].click()
        self.applied(lambda: self.fx.controller.read().status.configured_llm.provider is LLMEngine.GEMINI)
        self.assertEqual(self.fx.controller.read().status.configured_stt.provider, STTEngine.OPENVINO_WHISPER)

    def test_invalid_path_and_empty_revision_never_admitted(self):
        state = self.fx.fx.session.snapshot()
        editor = self.dialog.editors['stt']
        editor[1].setText('../bad'); editor[4].click()
        self.assertEqual(self.fx.fx.session.snapshot(), state)
        editor[1].setText('valid-id'); editor[2].clear(); editor[4].click()
        self.assertEqual(self.fx.fx.session.snapshot(), state)

    def test_stop_remains_accessible_while_settings_are_open(self):
        self.window.stop_button.click()
        self.applied(lambda: not self.fx.controller.read().worker_alive)
        self.assertFalse(self.dialog.editors['stt'][4].isEnabled())
        self.assertTrue(self.fx.controller.read().session_closed_observed)

    def test_admission_failure_is_fixed_text_not_success(self):
        with patch.object(self.fx.controller, 'post', side_effect=ValueError('PRIVATE')):
            self.change_device('stt', 'CPU')
        self.assertIn('접수하지 못했습니다', self.dialog.message.text())
        self.assertNotIn('PRIVATE', self.dialog.message.text())
