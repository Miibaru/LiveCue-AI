"""Actual offscreen Qt and actual synthetic controller, no model/capture/server."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import importlib.util
import os
from threading import Event, current_thread
import time
import unittest
from unittest.mock import patch

AVAILABLE = importlib.util.find_spec('PySide6') is not None
if AVAILABLE:
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    from PySide6.QtCore import QTimer, Qt, QEvent, QCoreApplication
    from PySide6.QtWidgets import QApplication
    from apps.windows.livecue_desktop.window import LiveCueWindow

import test_material_presentation as fixtures
from backend.livecue.application.desktop_controller import DesktopController, WorkerPhase
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.engine_session import SessionControl


@unittest.skipUnless(AVAILABLE, 'Requires the authorized .venv-app Qt environment')
class QtWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.fx = fixtures.MaterialPresentationTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.fx.seed()
        self.assertEqual(self.fx.flow.run(self.fx.ticket(), self.fx.token()).status, 'completed')
        self.calls = self.fx.provider.calls
        self.controller = DesktopController(self.fx.session, publish_interval=.05,
            review_projectors=(PresentationCardProjector(self.fx.flow),))
        self.window = LiveCueWindow(self.controller)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.fx.session.stop()
        if self.controller._thread is not None:
            with ThreadPoolExecutor(max_workers=1) as executor:
                self.assertTrue(executor.submit(self.controller.wait_stopped, 3).result(4))
        self.window._timer.stop()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(self.fx.provider.calls, self.calls)
        self.fx.tearDown()

    def until(self, predicate):
        end = time.monotonic() + 3
        while time.monotonic() < end:
            self.app.processEvents()
            self.window.refresh()
            if value := predicate():
                return value
            time.sleep(.002)
        self.fail('Synthetic Qt/controller timeout')

    def start(self):
        self.window.start_button.click()
        self.until(lambda: self.controller.read().worker_phase is WorkerPhase.RUNNING)
        self.until(lambda: self.window.cards['presentation'][2].isEnabled())

    def test_constructor_has_no_implicit_start_or_capture(self):
        self.assertIsNone(self.controller._thread)
        self.assertTrue(self.window.start_button.isEnabled())
        self.assertFalse(self.window.resume_button.isEnabled())
        self.assertFalse(self.window.stop_button.isEnabled())
        self.assertEqual(self.app.platformName(), 'offscreen')

    def test_existing_windows_font_has_korean_glyphs(self):
        from PySide6.QtGui import QFontMetrics
        self.assertEqual(self.window.font().family(), 'NanumGothic')
        self.assertGreaterEqual(self.window.font().pointSize(), 11)
        metrics = QFontMetrics(self.window.cards['presentation'][1].font())
        self.assertTrue(all(metrics.inFontUcs4(ord(c)) for c in '발표면접근거'))

    def test_explicit_start_displays_actual_projected_card_and_separated_evidence(self):
        self.start()
        heading, body, button = self.window.cards['presentation']
        self.assertEqual(heading.text(), '발표 질문 · 어려움')
        self.assertIn('발언 근거', body.toPlainText())
        self.assertIn('자료 근거', body.toPlainText())
        self.assertTrue(body.isReadOnly())
        self.assertTrue(button.isEnabled())
        self.assertFalse(self.window.start_button.isEnabled())

    def test_activity_not_inferred_from_engine_settings(self):
        self.start()
        self.assertEqual(self.window.activity_label.text().count('확인 불가'), 4)
        self.assertIn('로컬 Whisper', self.window.stt_label.text())
        self.assertIn('로컬 Gemma', self.window.llm_label.text())

    def test_unchanged_card_poll_preserves_reader_selection(self):
        from PySide6.QtGui import QTextCursor
        self.start()
        body = self.window.cards['presentation'][1]
        cursor = body.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        body.setTextCursor(cursor)
        selected = body.textCursor().selectedText()
        self.window.refresh()
        self.assertTrue(selected)
        self.assertEqual(body.textCursor().selectedText(), selected)

    def test_actual_interview_projector_displays_only_registered_facts(self):
        import test_experience_interview as interview_fixtures
        from backend.livecue.application.interview_cards import InterviewCardProjector
        fx = interview_fixtures.ExperienceInterviewTests()
        fx.setUp()
        controller = None
        window = None
        try:
            fx.seed()
            self.assertEqual(fx.flow.run(fx.ticket(), fx.token()).status, 'completed')
            controller = DesktopController(fx.session, publish_interval=.05,
                review_projectors=(InterviewCardProjector(fx.flow),))
            window = LiveCueWindow(controller)
            window.start_button.click()
            def ready():
                window.refresh()
                return window.cards['interview'][2].isEnabled()
            self.until(ready)
            body = window.cards['interview'][1].toPlainText()
            self.assertIn('등록 경험', body)
            self.assertIn('본인 행동', body)
            self.assertIn('보완 필요', body)
            self.assertNotIn('미등록 메모 표식', body)
        finally:
            fx.session.stop()
            if controller is not None and controller._thread is not None:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    self.assertTrue(executor.submit(controller.wait_stopped, 3).result(4))
            if window is not None:
                window._timer.stop()
                window.deleteLater()
            fx.tearDown()
            fx.doCleanups()

    def test_pause_hides_card_and_worker_applies_control(self):
        self.start()
        self.window.pause_button.click()
        self.assertNotIn('발언 근거', self.window.cards['presentation'][1].toPlainText())
        self.until(lambda: self.controller.read().status.phase is SessionPhase.PAUSED)
        self.until(lambda: self.window.resume_button.isEnabled())
        self.assertFalse(self.window.pause_button.isEnabled())

    def test_resume_requires_explicit_click(self):
        self.fx.session.pause()
        self.window.start_button.click()
        self.until(lambda: self.window.resume_button.isEnabled())
        self.assertTrue(self.fx.session.snapshot().paused)
        self.window.resume_button.click()
        self.until(lambda: self.controller.read().status.phase is SessionPhase.RUNNING)

    def test_stop_observes_closed_session_and_actual_worker_exit(self):
        self.start()
        self.window.stop_button.click()
        self.until(lambda: not self.controller.read().worker_alive)
        self.assertTrue(self.controller.read().session_closed_observed)
        self.assertFalse(self.window.stop_button.isEnabled())
        self.assertNotIn('발언 근거', self.window.cards['presentation'][1].toPlainText())

    def test_dismiss_button_removes_actual_owned_outbox_draft(self):
        self.start()
        self.window.cards['presentation'][2].click()
        self.until(lambda: self.window.message_label.text() == '초안을 버렸습니다.')
        self.assertEqual(self.fx.flow.drafts(), ())
        self.assertFalse(self.window.cards['presentation'][2].isEnabled())

    def test_expired_status_hides_body_and_dismiss(self):
        self.start()
        view = self.controller.read()
        stale = replace(view, status=replace(view.status, fresh=False, expected=None, controls_enabled=False))
        with patch.object(self.controller, 'read', return_value=stale):
            self.window.refresh()
            self.assertNotIn('발언 근거', self.window.cards['presentation'][1].toPlainText())
            self.assertFalse(self.window.cards['presentation'][2].isEnabled())

    def test_literal_model_text_uses_plain_widgets(self):
        self.start()
        view = self.controller.read()
        literal = '<b>합성</b><script>미실행</script>'
        card = replace(view.review_cards[0].card, text=literal)
        modified = replace(view, review_cards=(replace(view.review_cards[0], card=card),))
        with patch.object(self.controller, 'read', return_value=modified):
            self.window.refresh()
            self.assertIn(literal, self.window.cards['presentation'][1].toPlainText())
            self.assertEqual(self.window.status_label.textFormat(), Qt.TextFormat.PlainText)

    def test_gui_refresh_and_button_admission_never_query_backend(self):
        self.start()
        snapshot = self.fx.session.snapshot
        gui = current_thread()
        def guarded():
            if current_thread() is gui:
                raise AssertionError('GUI queried backend')
            return snapshot()
        with patch.object(self.fx.session, 'snapshot', side_effect=guarded):
            for _ in range(4):
                self.window.refresh()
                self.app.processEvents()
            self.window.pause_button.click()
            self.until(lambda: self.controller.read().status.phase is SessionPhase.PAUSED)
            self.assertFalse(self.window._fault)

    def test_blocked_worker_does_not_block_qt_timer_or_close_event(self):
        self.start()
        entered = Event(); release = Event()
        apply = self.fx.session.apply_control
        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise RuntimeError('synthetic timeout')
            return apply(*args, **kwargs)
        with patch.object(self.fx.session, 'apply_control', side_effect=blocked), \
                patch.object(self.controller, 'wait_stopped', side_effect=AssertionError('GUI joined')):
            try:
                self.window.pause_button.click()
                self.until(entered.is_set)
                ticks = []
                QTimer.singleShot(0, lambda: ticks.append(True))
                self.window.close()
                self.until(lambda: ticks)
                self.assertTrue(self.window._closing)
                self.assertTrue(self.window._timer.isActive())
                self.assertTrue(self.controller.read().worker_alive)
            finally:
                release.set()
            self.until(lambda: not self.window._timer.isActive())
            self.assertTrue(self.controller.read().session_closed_observed)
            self.assertFalse(self.controller.read().worker_alive)

    def test_close_before_start_never_starts_controller(self):
        self.window.close()
        self.assertFalse(self.window._timer.isActive())
        self.assertIsNone(self.controller._thread)

    def test_failed_cleanup_keeps_window_open_and_does_not_retry_stop(self):
        self.start()
        view = replace(self.controller.read(), worker_phase=WorkerPhase.FAILED,
            worker_alive=False, error_code='synthetic_private_error', review_cleanup_confirmed=False)
        with patch.object(self.controller, 'read', return_value=view), \
                patch.object(self.controller, 'post', side_effect=ValueError('PRIVATE')) as post:
            self.window.refresh()
            self.window.close()
            for _ in range(3):
                self.window.refresh()
            self.assertTrue(self.window._timer.isActive())
            self.assertEqual(post.call_count, 1)
            self.assertNotIn('PRIVATE', self.window.message_label.text())

    def test_read_failure_hides_body_and_raw_exception(self):
        self.start()
        with patch.object(self.controller, 'read', side_effect=RuntimeError('PRIVATE BODY')):
            self.window.refresh()
        self.assertTrue(self.window._fault)
        self.assertNotIn('PRIVATE', self.window.message_label.text())
        self.assertNotIn('발언 근거', self.window.cards['presentation'][1].toPlainText())
        self.assertFalse(self.window.pause_button.isEnabled())
