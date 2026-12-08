"""Real mouse presses on every main-window button, with refresh ticks in between.

Follow-up to tests/test_button_click_survives_refresh.py (WORKLOG 246). That file covers the Start
button. A human click lasts about 100 ms, so it usually spans a 100 ms refresh; if the refresh
disables and re-enables the button, Qt cancels the press and `clicked` never fires. `button.click()`
cannot show this, so these tests use real press/release events.

Two kinds of checks:
- Sweep: in each session state, press every visible, enabled button of the window, run refresh
  ticks, and require that the press is still held and the button saw no EnabledChange. The press is
  then released outside the button, which Qt treats as a cancelled click, so nothing is triggered.
- Effect: for the buttons that drive the session, a real click that spans refresh ticks must do
  its job exactly as `click()` would.
"""
import unittest
from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QToolButton
import test_dictation_qt as fixture
from test_dictation_pc import until, TEXT
from test_groq_stt import response
from test_groq_llm import completion, QUESTION
from backend.livecue.providers.contracts import AudioSegment

TICKS = 3


class EnableChanges(QObject):
    def __init__(self):
        super().__init__()
        self.count = 0

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.EnabledChange:
            self.count += 1
        return False


class RealClickFixture(unittest.TestCase):
    setUpClass = classmethod(lambda cls: fixture.DictationQtTests.setUpClass.__func__(cls))
    setUp = fixture.DictationQtTests.setUp
    cleanup = fixture.DictationQtTests.cleanup
    choose = fixture.DictationQtTests.choose
    ready = fixture.DictationQtTests.ready
    finish = fixture.DictationQtTests.finish

    def start(self):
        self.ready()
        self.w.start_button.click()
        until(lambda: self.source.status().state == 'on', self.app)
        until(lambda: self.w.mic_button.text() == '음성 인식 끄기', self.app)

    def feed(self):
        self.http.plans.append(response(TEXT))
        self.source.feed(AudioSegment('real-click', 0, b'\0\1' * 1600))
        until(lambda: TEXT in self.w.live_text.toPlainText(), self.app)

    def settle(self):
        for _ in range(3):
            self.app.processEvents()
            self.w.refresh()

    def human_click(self, button):
        """Press, let refresh ticks run, release on the button. Returns how many `clicked` fired."""
        clicks = []
        slot = lambda *_: clicks.append(1)
        button.clicked.connect(slot)
        try:
            QTest.mousePress(button, Qt.MouseButton.LeftButton)
            for _ in range(TICKS):
                self.app.processEvents()
                self.w.refresh()
            QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
            self.app.processEvents()
        finally:
            button.clicked.disconnect(slot)
        return len(clicks)


class PressSurvivesRefreshSweep(RealClickFixture):
    def pressable(self):
        found = []
        for button in self.w.findChildren(QAbstractButton):
            if button.window() is not self.w or not button.isVisible() or not button.isEnabled():
                continue
            if isinstance(button, QToolButton) and button.menu() is not None:
                continue  # a press would open a blocking menu
            found.append(button)
        return found

    def sweep(self, required):
        """Every pressable button keeps a real press across refresh ticks. Triggers nothing."""
        self.settle()
        buttons = self.pressable()
        for name in required:
            self.assertIn(getattr(self.w, name), buttons, name + ' is not pressable in this state')
        outside = QPoint(-20, -20)
        for button in buttons:
            label = button.text() or button.objectName() or type(button).__name__
            with self.subTest(button=label):
                fired = []
                slot = lambda *_: fired.append(1)
                watcher = EnableChanges()
                button.clicked.connect(slot)
                button.installEventFilter(watcher)
                try:
                    QTest.mousePress(button, Qt.MouseButton.LeftButton)
                    self.assertTrue(button.isDown(), 'press was not accepted')
                    for _ in range(TICKS):
                        self.app.processEvents()
                        self.w.refresh()
                    self.assertEqual(watcher.count, 0, 'refresh toggled the button during a press')
                    self.assertTrue(button.isDown(), 'refresh cancelled the press')
                finally:
                    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, outside)
                    self.app.processEvents()
                    button.removeEventFilter(watcher)
                    button.clicked.disconnect(slot)
                self.assertEqual(fired, [], 'release outside the button must not click')
        return len(buttons)

    def test_before_a_key_is_registered(self):
        self.choose()
        self.assertGreaterEqual(self.sweep(('settings_toggle', 'audio_file_button', 'materials_button')), 4)

    def test_ready_to_start(self):
        self.ready()
        self.assertGreaterEqual(self.sweep(('start_button', 'settings_toggle', 'audio_file_button', 'materials_button')), 4)

    def test_running_with_recognition_on(self):
        self.start()
        self.feed()
        until(lambda: self.w.generation_button.isEnabled(), self.app)
        self.sweep(('pause_button', 'stop_button', 'mic_button', 'generation_button'))
        self.finish()

    def test_running_with_recognition_off(self):
        self.start()
        self.w.mic_button.click()
        until(lambda: self.w.live.listening() == 'off', self.app)
        self.sweep(('pause_button', 'stop_button', 'mic_button'))
        self.finish()

    def test_paused(self):
        self.start()
        self.w.pause_button.click()
        until(lambda: self.w.resume_button.isEnabled() and not self.w.live.read().active, self.app)
        self.sweep(('resume_button', 'stop_button'))
        self.finish()

    def test_after_stop(self):
        self.start()
        self.finish()
        until(lambda: self.w.new_session_button.isEnabled(), self.app)
        self.sweep(('new_session_button',))


class RealClickEffects(RealClickFixture):
    def test_pause_then_resume(self):
        self.start()
        self.assertEqual(self.human_click(self.w.pause_button), 1)
        until(lambda: self.w.resume_button.isEnabled() and not self.w.live.read().active, self.app)
        self.assertEqual(self.human_click(self.w.resume_button), 1)
        until(lambda: self.w.live.listening() == 'on', self.app)
        self.finish()

    def test_stop_ends_the_session(self):
        self.start()
        self.assertEqual(self.human_click(self.w.stop_button), 1)
        until(lambda: self.w.live.read().finished, self.app)
        self.w.refresh()
        self.assertFalse(self.w.stop_button.isEnabled())

    def test_make_a_question_sends_one_request(self):
        self.start()
        self.feed()
        until(lambda: self.w.generation_button.isEnabled(), self.app)
        self.http.plans.append(completion(QUESTION))
        self.assertEqual(self.human_click(self.w.generation_button), 1)
        until(lambda: any(label.text() for label in self.w.card_latency.values()), self.app)
        self.w.refresh()
        self.assertEqual(len(self.w.cards_log.rows()), 1)
        self.finish()

    def test_mode_choice(self):
        self.choose('presentation')
        self.assertEqual(self.human_click(self.w.mode_buttons['interview']), 1)
        self.w.refresh()
        self.assertEqual(self.w.generation_mode.currentData(), 'interview')


if __name__ == '__main__':
    unittest.main()
