"""Field report 2026-11-05: a green Start button needed 10+ clicks.

The 100 ms refresh toggled buttons False -> True within one call. Qt cancels a mouse press in
progress when its button is disabled, so a real click (press ... release) that spanned a refresh
tick never produced `clicked`. Tests used `button.click()`, which cannot show this. These tests
use real mouse press/release events with a refresh in between.
"""
import unittest
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtTest import QTest
import test_dictation_qt as fixture
from test_dictation_pc import until
from test_groq_session import SYNTHETIC_KEY


class EnableChanges(QObject):
    def __init__(self):
        super().__init__()
        self.count = 0

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.EnabledChange:
            self.count += 1
        return False


class ClickSurvivesRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.DictationQtTests.setUpClass()
        cls.app = fixture.DictationQtTests.app

    def setUp(self):
        self.f = fixture.DictationQtTests()
        self.f.app = self.app
        self.addCleanup(lambda: self.assertTrue(self.f.doCleanups(), 'click cleanup'))
        self.f.setUp()
        self.w = self.f.w
        self.w.show()
        self.app.processEvents()
        self.w.key_edit.setText(SYNTHETIC_KEY)
        self.w.key_save.click()
        until(lambda: self.w.start_button.isEnabled(), self.app)

    def human_click(self, button, ticks=1):
        """Press, let `ticks` refresh passes run (a human click lasts ~100 ms), then release."""
        clicks = []
        button.clicked.connect(lambda *_: clicks.append(1))
        QTest.mousePress(button, Qt.MouseButton.LeftButton)
        for _ in range(ticks):
            self.app.processEvents()
            self.w.refresh()
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        return len(clicks)

    def test_refresh_never_toggles_an_unchanged_button(self):
        watcher = EnableChanges()
        buttons = (self.w.start_button, self.w.pause_button, self.w.resume_button, self.w.stop_button)
        for button in buttons:
            button.installEventFilter(watcher)
        for _ in range(5):
            self.w.refresh()
        self.assertEqual(watcher.count, 0)

    def test_start_click_that_spans_refresh_ticks_still_registers(self):
        self.assertTrue(self.w.start_button.isEnabled())
        self.assertEqual(self.human_click(self.w.start_button, ticks=3), 1)

    def test_start_click_starts_the_microphone_once(self):
        self.human_click(self.w.start_button, ticks=2)
        until(lambda: self.f.source.status().state == 'on', self.app)
        self.f.finish()

    def test_button_state_changes_still_apply_after_refresh(self):
        self.f.ready()
        self.w.start_button.click()
        until(lambda: self.f.source.status().state == 'on', self.app)
        until(lambda: not self.w.start_button.isEnabled() and self.w.stop_button.isEnabled(), self.app)
        self.f.finish()
        self.w.refresh()
        self.assertFalse(self.w.stop_button.isEnabled())


if __name__ == '__main__':
    unittest.main()
