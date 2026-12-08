"""Mode-focused Groq layout (2026-11-05): two live modes, transcript save in the footer.

P4 removed the dictation mode. The recording-file path now opens its own window, so the layout
tests check the two mode buttons, the live-only surfaces and that dialog's launch button.
"""
import unittest
import test_dictation_qt as fixture
from test_dictation_pc import until


class GroqLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):fixture.DictationQtTests.setUpClass();cls.app=fixture.DictationQtTests.app

    def setUp(self):
        self.f=fixture.DictationQtTests();self.f.app=self.app
        self.addCleanup(lambda:self.assertTrue(self.f.doCleanups(),'layout cleanup'))
        self.f.setUp();self.w=self.f.w;self.w.show();self.app.processEvents()

    def choose(self,mode):
        self.w.mode_buttons[mode].click();self.app.processEvents();self.w.refresh()

    def visible(self,widget):return widget.isVisibleTo(self.w)

    def test_narrow_window_stacks_workspace_and_wide_window_restores_columns(self):
        from PySide6.QtCore import Qt
        self.w.resize(900, 840);self.app.processEvents()
        self.assertLessEqual(self.w.minimumSizeHint().width(), 900)
        self.assertEqual(self.w.workspace_splitter.orientation(), Qt.Orientation.Vertical)
        self.assertTrue(self.visible(self.w.live_text))
        self.assertTrue(self.visible(self.w.generation_button))
        self.w.resize(1240, 840);self.app.processEvents()
        self.assertEqual(self.w.workspace_splitter.orientation(), Qt.Orientation.Horizontal)
        self.assertEqual(self.f.http.calls, [])
        self.f.factory.assert_not_called()

    def test_consent_panel_is_gone_and_settings_strip_toggles(self):
        for name in ('consent','free','zdr','allow','consent_time_label'):
            self.assertFalse(hasattr(self.w,name),name)
        self.assertFalse(self.visible(self.w.settings_frame))
        self.w.settings_toggle.click();self.assertTrue(self.visible(self.w.settings_frame))
        self.assertTrue(self.visible(self.w.key_edit))
        self.w.settings_toggle.click();self.assertFalse(self.visible(self.w.settings_frame))

    def test_modes_are_only_presentation_and_interview(self):
        self.assertEqual(list(self.w.mode_buttons),[ 'presentation','interview'])
        self.assertEqual(self.w.generation_mode.count(),2)
        self.assertEqual([self.w.generation_mode.itemData(i) for i in range(2)],['presentation','interview'])
        self.assertFalse(hasattr(self.w,'dictation_panel'))

    def test_recording_file_button_opens_its_own_window(self):
        self.assertTrue(self.visible(self.w.audio_file_button))
        self.assertFalse(self.w.audio_dialog.isVisible())
        self.w.audio_file_button.click();self.app.processEvents()
        self.assertTrue(self.w.audio_dialog.isVisible())
        self.assertTrue(self.w.audio_dialog.transcript.isVisible())
        self.w.audio_dialog.hide()

    def test_live_save_row_defaults_to_no_cards(self):
        self.assertTrue(self.visible(self.w.save_live_transcript))
        self.assertFalse(self.w.include_cards.isChecked())
        self.assertFalse(self.w.save_live_transcript.isEnabled())
        self.assertEqual(self.w.live_export_format.currentData(),'txt')

    def test_presentation_shows_only_presentation_tools(self):
        self.choose('presentation');w=self.w
        self.assertEqual(w.generation_mode.currentData(),'presentation')
        self.assertTrue(w.mode_buttons['presentation'].isChecked())
        for widget in (w.presentation_prep,w.materials_button,w.auto_toggle,w.live_text,w.generation_query,
                       w.cards['presentation'][1].parentWidget(),w.save_live_transcript):
            self.assertTrue(self.visible(widget),widget.objectName() or type(widget).__name__)
        for widget in (w.interview_prep,w.experiences_button,w.cards['interview'][1].parentWidget()):
            self.assertFalse(self.visible(widget),widget.objectName() or type(widget).__name__)
        self.assertFalse(w.audio_dialog.isVisible())
        self.assertEqual(w.generation_button.text(),'질문 만들기')

    def test_interview_shows_only_interview_tools(self):
        self.choose('interview');w=self.w
        self.assertEqual(w.generation_mode.currentData(),'interview')
        for widget in (w.interview_prep,w.experiences_button,w.manual_input_button,w.live_text,
                       w.cards['interview'][1].parentWidget()):
            self.assertTrue(self.visible(widget))
        for widget in (w.presentation_prep,w.auto_toggle,w.generation_query,w.cards['presentation'][1].parentWidget()):
            self.assertFalse(self.visible(widget))
        self.assertEqual(w.generation_button.text(),'답변 방향 만들기')

    def test_mode_buttons_follow_the_mode_lock(self):
        self.f.ready();self.choose('presentation');self.w.start_button.click()
        until(lambda:self.f.source.status().state=='on',self.app)
        self.w.mode_buttons['interview'].click();self.app.processEvents();self.w.refresh()
        self.assertEqual(self.w.live.mode,'presentation');self.assertTrue(self.w.mode_buttons['presentation'].isChecked())
        self.assertFalse(self.w.mode_buttons['interview'].isEnabled())
        self.f.finish()


if __name__=='__main__':unittest.main()
