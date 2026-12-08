"""Desktop layout and optional offscreen previews; fake audio, HTTP and credentials only."""
import os,unittest
from pathlib import Path
from PySide6.QtCore import QPoint, Qt
import test_dictation_qt as fixture
from test_dictation_pc import until
from test_groq_stt import response
from test_groq_llm import completion
from backend.livecue.providers.contracts import AudioSegment

SPEECH='예시 발표입니다. 고객 문의 처리 시간을 줄이기 위해 접수 절차를 정리했습니다.'
QUESTION={'question':'처리 시간 개선을 어떻게 검증했나요?','transcripts':[1],'references':[]}

class UiRedesignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):fixture.DictationQtTests.setUpClass();cls.app=fixture.DictationQtTests.app
    def setUp(self):
        self.f=fixture.DictationQtTests();self.f.app=self.app
        self.addCleanup(lambda:self.assertTrue(self.f.doCleanups(),'UI preview cleanup'))
        self.f.setUp();self.w=self.f.w
    def capture(self,name):
        directory=os.environ.get('LIVECUE_UI_CAPTURE_DIR')
        if not directory:return
        folder=Path(directory);folder.mkdir(parents=True,exist_ok=True)
        self.app.processEvents();self.w.grab().save(str(folder/(name+'.png')))
    def test_idle_presentation_has_no_implicit_capture_and_renders(self):
        self.w.resize(1240,840);self.app.processEvents();self.w.refresh()
        self.f.factory.assert_not_called();self.assertEqual(self.f.http.calls,[])
        self.assertTrue(self.w.start_button.isVisibleTo(self.w))
        self.capture('presentation-idle')
    def assert_inside(self, widget):
        rect = self.w.rect()
        self.assertTrue(rect.contains(widget.mapTo(self.w, QPoint(0, 0))), widget.accessibleName() or widget.text())
        self.assertTrue(rect.contains(widget.mapTo(self.w, widget.rect().bottomRight())), widget.accessibleName() or widget.text())

    def test_compact_windows_keep_session_and_export_controls_inside(self):
        for width, height in ((1240, 840), (900, 840), (760, 600)):
            with self.subTest(width=width, height=height):
                self.w.resize(width, height);self.app.processEvents();self.w.refresh()
                self.assertEqual((self.w.width(), self.w.height()), (width, height))
                for widget in (self.w.start_button, self.w.stop_button, self.w.mic_button,
                               self.w.settings_toggle, self.w.execution_mode_label, self.w.save_live_transcript):
                    self.assertTrue(widget.isVisibleTo(self.w))
                    self.assert_inside(widget)
                expected = Qt.Orientation.Vertical if width < 1000 else Qt.Orientation.Horizontal
                self.assertEqual(self.w.workspace_splitter.orientation(), expected)
                self.w.right_scroll.ensureWidgetVisible(self.w.generation_button)
                self.app.processEvents()
                self.assert_inside(self.w.generation_button)
                self.w.transcript_scroll.ensureWidgetVisible(self.w.undo_basis_button)
                self.app.processEvents()
                self.assert_inside(self.w.undo_basis_button)
                self.assertEqual(self.w.transcript_scroll.horizontalScrollBar().maximum(), 0)
                self.assertEqual(self.w.right_scroll.horizontalScrollBar().maximum(), 0)
                self.assertGreaterEqual(self.w.basis_help.mapTo(self.w.basis_controls, QPoint()).y(),
                    self.w.undo_basis_button.mapTo(self.w.basis_controls, self.w.undo_basis_button.rect().bottomLeft()).y())
                self.capture(f'presentation-{width}x{height}')
        self.w.resize(1240, 840);self.app.processEvents()
        self.assertEqual(self.w.workspace_splitter.orientation(), Qt.Orientation.Horizontal)

    def test_settings_leave_work_area_and_session_stop_accessible(self):
        self.w.settings_toggle.click();self.app.processEvents()
        self.assertLessEqual(self.w.settings_frame.height(), 260)
        self.assertGreater(self.w.workspace_splitter.height(), 150)
        self.assert_inside(self.w.stop_button)
        self.assert_inside(self.w.mic_button)

    def test_live_question_and_transcript_render_with_fake_input(self):
        self.f.ready();self.w.start_button.click();until(lambda:self.f.source.status().state=='on',self.app)
        self.f.http.plans.append(response(SPEECH))
        self.f.source.feed(AudioSegment('ui-preview',0,b'\0\1'*1600))
        until(lambda:SPEECH in self.w.live_text.toPlainText(),self.app)
        self.w.mic_button.click();until(lambda:self.w.live.listening()=='off',self.app)
        until(lambda:self.w.generation_button.isEnabled(),self.app)
        self.f.http.plans.append(completion(QUESTION));self.w.generation_button.click()
        until(lambda:bool(self.w._retained_cards),self.app)
        self.assertIn('처리 시간',self.w.cards['presentation'][1].toPlainText())
        self.capture('presentation-question')
    def test_interview_surface_and_settings_render(self):
        self.w.mode_buttons['interview'].click();self.app.processEvents();self.w.refresh()
        self.assertTrue(self.w.experiences_button.isVisibleTo(self.w))
        self.capture('interview-idle')
        self.w.settings_toggle.click();self.app.processEvents();self.w.refresh()
        self.assertTrue(self.w.key_edit.isVisibleTo(self.w))
        self.capture('settings')

if __name__=='__main__':unittest.main()
