"""Actual synthetic process requests/cancel/close via offscreen Qt controls."""
from threading import Event
import unittest
from unittest.mock import patch
import test_qt_generation as qt
import test_process_generation_lifecycle as lifecycle
from backend.livecue.application.desktop_status import SessionPhase


@unittest.skipUnless(qt.AVAILABLE,'Requires authorized Qt environment')
class QtProcessGenerationTests(unittest.TestCase):
    setUpClass=classmethod(qt.QtGenerationTests.setUpClass.__func__)
    until=qt.QtGenerationTests.until
    start=qt.QtGenerationTests.start
    settled=qt.QtGenerationTests.settled
    def setUp(self):
        self.fx=lifecycle.ProcessGenerationLifecycleTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.controller=self.fx.controller;self.window=qt.LiveCueWindow(self.controller)
        self.addCleanup(self.cleanup)
    def cleanup(self):
        qt.QtGenerationTests.cleanup(self)
    def test_process_three_difficulties_visible_original_evidence(self):
        qt.QtGenerationTests.test_explicit_requests_three_difficulties_show_actual_verified_manual_evidence(self)
        self.assertTrue(self.controller.read().generation.process_status.sdk_free)
    def test_process_interview_uses_original_registered_action(self):
        qt.QtGenerationTests.test_interview_mode_disables_presentation_fields_and_shows_registered_action_only(self)
    def test_process_cancel_button_keeps_control_responsive(self):
        self.fx.provider._delay=600;self.start();self.window.generation_button.click()
        self.until(lambda:self.fx.provider.calls==1);self.window.generation_cancel_button.click()
        self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED);self.settled()
        self.assertFalse(self.window.cards['presentation'][2].isEnabled());self.assertFalse(self.fx.p._drafts)
    def test_process_window_close_requires_native_child_exit_and_pipe_cleanup(self):
        self.fx.provider._delay=600;self.start();self.window.generation_button.click();self.until(lambda:self.fx.provider.calls==1)
        self.window.close();self.until(lambda:not self.controller.read().worker_alive)
        self.until(lambda:not self.window._timer.isActive());v=self.controller.read()
        self.assertTrue(self.window._safe_to_close(v));self.assertTrue(v.generation_cleanup_confirmed)
        self.assertTrue(v.generation.process_status.child_exit_confirmed);self.assertFalse(v.generation.process_status.io_threads_alive)
    def test_close_during_warmup_retains_stop_until_confirmed_empty_cleanup(self):
        entered=Event();release=Event();start=self.fx.provider.start
        def hold(*a,**k):entered.set();release.wait(2);return start(*a,**k)
        with patch.object(self.fx.provider,'start',side_effect=hold):
            self.window.start_button.click()
            try:
                self.assertTrue(entered.wait(1));self.window.refresh()
                self.assertFalse(self.window.generation_button.isEnabled());self.window.close()
                self.until(lambda:self.controller.read().session_closed_observed)
                self.assertFalse(self.window._safe_to_close(self.controller.read()))
            finally:release.set()
            self.until(lambda:not self.window._timer.isActive())
        self.assertIsNone(self.fx.provider.read());self.assertTrue(self.controller.read().generation_cleanup_confirmed)
