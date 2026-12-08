"""Speech recognition on/off, separate from the session and from question generation.

User field report (2026-11-05): during Q&A after a talk the room's questions were transcribed, became
the "recent speech" and the next "make a question" built a question from someone else's question.
Turning recognition off keeps the session and generation running on the speech already confirmed.
"""
import unittest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
import test_dictation_qt as fixture
from test_dictation_pc import until, TEXT
from test_groq_stt import response
from test_groq_llm import completion, QUESTION
from backend.livecue.providers.contracts import AudioSegment

AUDIENCE = '청중 질문입니다 이 부분은 왜 그렇게 했나요'


class MicToggleTests(unittest.TestCase):
    setUpClass = classmethod(lambda cls: fixture.DictationQtTests.setUpClass.__func__(cls))
    setUp = fixture.DictationQtTests.setUp
    cleanup = fixture.DictationQtTests.cleanup
    ready = fixture.DictationQtTests.ready

    def choose(self):
        self.w.generation_mode.setCurrentIndex(self.w.generation_mode.findData('presentation'))

    def start(self):
        self.ready()
        self.w.start_button.click()
        until(lambda: self.source.status().state == 'on', self.app)
        until(lambda: self.w.mic_button.text() == '음성 인식 끄기', self.app)

    def feed(self, text=TEXT, index=0):
        self.http.plans.append(response(text))
        self.source.feed(AudioSegment('mic-toggle-' + str(index), 1600 * index, b'\0\1' * 1600))
        until(lambda: text in self.w.live_text.toPlainText(), self.app)

    def mic_off(self):
        self.w.mic_button.click()
        until(lambda: self.w.live.listening() == 'off', self.app)
        self.w.refresh()

    def test_button_is_off_before_the_session_runs_then_offers_to_turn_recognition_off(self):
        self.ready()
        self.assertFalse(self.w.mic_button.isEnabled())
        self.assertEqual(self.w.mic_button.text(), '음성 인식 꺼짐')
        self.start()
        until(lambda: self.w.mic_button.text() == '음성 인식 끄기', self.app)
        self.assertTrue(self.w.mic_button.isEnabled())
        self.assertTrue(self.w.mic_button.property('listening'))

    def test_turning_recognition_off_keeps_the_session_and_question_generation(self):
        self.start()
        self.feed()
        self.mic_off()
        self.assertEqual(self.source.status().state, 'off')
        self.assertFalse(self.f_session().paused)
        self.assertTrue(self.w.stop_button.isEnabled())
        self.assertEqual(self.w.mic_button.text(), '음성 인식 켜기')
        until(lambda: self.w.generation_button.isEnabled(), self.app)
        self.http.plans.append(completion(QUESTION))
        self.w.generation_button.click()
        until(lambda: any(label.text() for label in self.w.card_latency.values()), self.app)
        self.assertEqual(self.w.live.listening(), 'off')

    def f_session(self):
        return self.access.session.snapshot()

    def test_nothing_said_while_off_can_enter_the_question_basis(self):
        self.start()
        self.feed()
        self.mic_off()
        with self.assertRaises(ValueError):
            self.source.feed(AudioSegment('audience', 1600 * 5, b'\0\1' * 1600))
        self.w.refresh()
        self.assertNotIn(AUDIENCE, self.w.basis_label.text())
        self.assertIn(TEXT, self.w.basis_label.text())
        self.assertEqual(len(self.w.live.read().rows), 1)

    def test_a_result_still_in_flight_is_dropped_when_recognition_is_turned_off(self):
        self.start()
        self.http.block = True
        self.http.release.clear()
        self.http.plans.append(response(AUDIENCE))
        self.source.feed(AudioSegment('inflight', 0, b'\0\1' * 1600))
        self.assertTrue(self.http.entered.wait(2))
        self.w.mic_button.click()
        self.http.release.set()
        until(lambda: self.w.live.listening() == 'off', self.app)
        self.w.refresh()
        self.assertEqual(self.w.live.read().rows, ())
        self.assertNotIn(AUDIENCE, self.w.live_text.toPlainText())
        self.assertNotIn(AUDIENCE, self.w.basis_label.text())

    def test_recognition_can_be_turned_back_on_and_new_speech_is_used_again(self):
        self.start()
        self.feed()
        self.mic_off()
        self.w.mic_button.click()
        until(lambda: self.w.live.listening() == 'on' and self.source.status().state == 'on', self.app)
        self.feed(AUDIENCE, index=3)
        until(lambda: AUDIENCE in self.w.basis_label.text(), self.app)
        self.assertEqual(len(self.w.live.read().rows), 2)
        self.assertEqual(self.w.mic_button.text(), '음성 인식 끄기')

    def test_pause_disables_the_button_and_resume_brings_recognition_back(self):
        self.start()
        self.mic_off()
        self.w.pause_button.click()
        until(lambda: self.w.resume_button.isEnabled(), self.app)
        self.w.refresh()
        self.assertFalse(self.w.mic_button.isEnabled())
        self.assertEqual(self.w.mic_button.text(), '음성 인식 꺼짐')
        self.w.resume_button.click()
        until(lambda: self.w.live.listening() == 'on', self.app)

    def test_a_real_mouse_click_that_spans_refresh_ticks_toggles_recognition(self):
        self.start()
        self.assertTrue(self.w.mic_button.isEnabled())
        QTest.mousePress(self.w.mic_button, Qt.MouseButton.LeftButton)
        for _ in range(3):
            self.app.processEvents()
            self.w.refresh()
        QTest.mouseRelease(self.w.mic_button, Qt.MouseButton.LeftButton)
        until(lambda: self.w.live.listening() == 'off', self.app)

    def test_status_line_tells_the_session_is_running_with_recognition_off(self):
        self.ready()
        self.assertIn('시작을 누르면', self.w.live_status.text())
        self.start()
        self.mic_off()
        self.assertIn('음성 인식이 꺼져 있어요', self.w.live_status.text())
        self.assertNotIn('시작을 누르면', self.w.live_status.text())

    def test_basis_label_shows_the_last_confirmed_speech(self):
        self.start()
        self.assertIn('아직 없어요', self.w.basis_label.text())
        self.feed()
        until(lambda: TEXT in self.w.basis_label.text(), self.app)

    def test_auto_generation_is_not_cancelled_by_turning_recognition_off(self):
        self.start()
        self.w.auto_toggle.setChecked(True)
        self.feed()
        self.mic_off()
        self.assertTrue(self.w.live.auto_generation_enabled())
        self.assertEqual(self.w.live.auto_generation_summary().cancelled, 0)


if __name__ == '__main__':
    unittest.main()
