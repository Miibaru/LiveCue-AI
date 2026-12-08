"""Microphone failures use fake capture/HTTP only, including stalled native open."""
from threading import Event, current_thread
from unittest.mock import Mock, patch
import unittest

import test_dictation_qt as fixture
from test_dictation_pc import until
from test_local_capture_mode import fake_sd
from backend.livecue.application.dictation import DictationDenied, GroqMicSource, MicStartTiming
from backend.livecue.workers.local_capture_mode import CaptureStopped, open_capture, reset_raw_state

PRIVATE = '합성 장치 이름과 비공개 오류 본문'


class MicOpenFailureQtTests(unittest.TestCase):
    setUpClass = classmethod(lambda cls: fixture.DictationQtTests.setUpClass.__func__(cls))
    setUp = fixture.DictationQtTests.setUp
    cleanup = fixture.DictationQtTests.cleanup
    ready = fixture.DictationQtTests.ready
    choose = fixture.DictationQtTests.choose
    start = fixture.DictationQtTests.start

    def failed_open(self):
        self.ready()
        self.source.start = Mock(side_effect=RuntimeError(PRIVATE, -9985))
        self.w.start_button.click()
        until(lambda: self.factory.call_count == 1 and not self.w.live.read().active, self.app)
        self.w.refresh()

    def test_failure_retry_hint_tracks_available_control_and_session_end(self):
        self.failed_open()
        hint = '우측의 [음성 인식 켜기]로 다시 시도할 수 있어요'
        for label in (self.w.live_status, self.w.message_label):
            self.assertIn(hint, label.text()); self.assertIn('-9985', label.text())
        with patch.object(self.w, '_mic_button_state', return_value=('음성 인식 꺼짐', False, False)):
            self.w.refresh()
            for label in (self.w.live_status, self.w.message_label): self.assertNotIn(hint, label.text())
        self.w.refresh(); self.assertIn(hint, self.w.live_status.text())
        self.w.stop_button.click()
        until(lambda: self.w.live.read().finished, self.app); self.w.refresh()
        for label in (self.w.live_status, self.w.message_label): self.assertNotIn(hint, label.text())
        self.assertIn('-9985', self.w.live_status.text())

    def test_read_failure_also_explains_how_to_retry(self):
        self.start(); self.source.read = Mock(side_effect=RuntimeError(PRIVATE, -9985))
        until(lambda: not self.w.live.read().active, self.app)
        until(lambda: self.w.mic_button.isEnabled(), self.app); self.w.refresh()
        self.assertIn('우측의 [음성 인식 켜기]로 다시 시도', self.w.live_status.text())
        self.assertIn('-9985', self.w.live_status.text())

    def test_healthy_capture_hides_stage_but_failure_keeps_stage_and_code(self):
        self.start(); until(lambda: self.w.live.start_timing.stage()=='read', self.app)
        self.w.refresh(); self.assertNotIn('단계 ', self.w.start_timing_label.text())
        self.source.read = Mock(side_effect=RuntimeError(PRIVATE, -9985))
        until(lambda: not self.w.live.read().active, self.app); self.w.refresh()
        self.assertIn('단계 read', self.w.start_timing_label.text())
        self.assertIn('실패 read -9985', self.w.start_timing_label.text())

    def test_stalled_open_keeps_current_stage_without_a_failure_record(self):
        self.ready(); entered = Event(); release = Event(); original = self.source.start
        def opening(**kwargs):
            entered.set()
            if not release.wait(2): raise AssertionError('synthetic open release missing')
            original(**kwargs)
        self.source.start = Mock(side_effect=opening)
        try:
            self.w.start_button.click(); until(entered.is_set, self.app); self.w.refresh()
            self.assertEqual(self.w.live.start_timing.failures(), ())
            self.assertIn('단계 default_open', self.w.start_timing_label.text())
        finally:
            release.set()

    def test_failed_open_clears_opening_and_enables_visible_manual_retry(self):
        self.failed_open()
        self.assertFalse(self.w._mic_opening)
        self.assertEqual(self.w.live.listening(), 'off')
        self.assertTrue(self.w.mic_button.isVisibleTo(self.w))
        self.assertTrue(self.w.mic_button.isEnabled())
        self.assertEqual(self.w.mic_button.text(), '음성 인식 켜기')
        self.assertIn('마이크를 열 수 없어요', self.w.live_status.text())
        self.assertIn('-9985', self.w.live_status.text())
        self.assertIn('default_open -9985', self.w.start_timing_label.text())
        self.assertNotIn(PRIVATE, self.w.live_status.text() + self.w.start_timing_label.text())
        # A single explicit retry may succeed; there is no automatic reopen.
        self.assertEqual(self.factory.call_count, 1)
        self.source.start.side_effect = lambda **kwargs: setattr(self.source, '_on', True)
        self.w.mic_button.click()
        until(lambda: self.w.live.listening() == 'on', self.app)
        self.w.refresh()
        self.assertEqual(self.factory.call_count, 2)
        self.assertNotIn('-9985', self.w.start_timing_label.text())

    def test_toggle_never_claims_success_before_open_finishes_or_after_failure(self):
        self.start()
        until(lambda: self.w.mic_button.isEnabled() and self.w.mic_button.text()=='음성 인식 끄기', self.app)
        self.w.mic_button.click()
        until(lambda: self.w.live.listening() == 'off', self.app)
        until(lambda: self.w.mic_button.isEnabled() and self.w.mic_button.text()=='음성 인식 켜기', self.app)
        entered = Event(); release = Event()
        def opening(**kwargs):
            entered.set()
            if not release.wait(2): raise AssertionError('synthetic open release missing')
            raise RuntimeError(PRIVATE, -9985)
        self.source.start = Mock(side_effect=opening)
        try:
            self.w.mic_button.click(); self.assertTrue(entered.wait(1)); self.w.refresh()
            self.assertNotIn('켰어요', self.w.message_label.text())
            self.assertIn('여는 중', self.w.live_status.text())
            self.assertNotIn('마이크 입력 중', self.w.live_status.text())
        finally:
            release.set()
        until(lambda: not self.w.live.read().active, self.app); self.w.refresh()
        self.assertNotIn('켰어요', self.w.message_label.text())
        self.assertIn('-9985', self.w.message_label.text())

    def test_success_notice_waits_for_the_open_result(self):
        self.ready(); original = self.source.start
        entered = Event(); release = Event()
        def opening(**kwargs):
            entered.set()
            if not release.wait(2): raise AssertionError('synthetic open release missing')
            original(**kwargs)
        self.source.start = Mock(side_effect=opening)
        try:
            self.w.start_button.click(); until(entered.is_set, self.app)
            self.assertNotIn('켰어요', self.w.message_label.text())
            self.assertIn('여는 중', self.w.live_status.text())
        finally:
            release.set()
        until(lambda: self.w.live.listening() == 'on', self.app); self.w.refresh()
        self.assertIn('켰어요', self.w.message_label.text())

    def test_slow_open_warns_without_closing_on_gui_and_stop_discards_late_open(self):
        self.ready(); entered = Event(); release = Event(); owners = []; reads = []
        original_start = self.source.start; original_stop = self.source.stop
        def opening(**kwargs):
            entered.set()
            if not release.wait(2): raise AssertionError('synthetic open release missing')
            original_start(**kwargs)
        def stop(): owners.append(current_thread().name); original_stop()
        self.source.start = Mock(side_effect=opening); self.source.stop = Mock(side_effect=stop)
        self.source.read = Mock(side_effect=lambda *args: reads.append(True))
        try:
            self.w.start_button.click(); until(entered.is_set, self.app)
            self.w._mic_open_deadline = 0.
            self.w.refresh()
            self.assertIn('늦어지고', self.w.live_status.text())
            self.assertIn('중지', self.w.live_status.text())
            self.assertTrue(self.w.stop_button.isEnabled())
            self.assertFalse(self.w.mic_button.isEnabled())
            self.source.stop.assert_not_called()
            self.w.stop_button.click()
            until(lambda: self.access.session.snapshot().closed, self.app)
            self.source.stop.assert_not_called()
        finally:
            release.set()
        until(lambda: self.w.live.read().finished, self.app); self.w.refresh()
        self.assertEqual(owners, ['LiveCueDictation']); self.assertEqual(reads, [])
        self.assertFalse(self.w._mic_opening)
        self.assertNotIn('켰어요', self.w.message_label.text())
        self.assertEqual(self.http.calls, [])

    def test_late_success_clears_the_slow_open_warning(self):
        self.ready(); original = self.source.start
        entered = Event(); release = Event()
        def opening(**kwargs):
            entered.set()
            if not release.wait(2): raise AssertionError('synthetic open release missing')
            original(**kwargs)
        self.source.start = Mock(side_effect=opening)
        try:
            self.w.start_button.click(); until(entered.is_set, self.app)
            self.w._mic_open_deadline = 0.; self.w.refresh()
            self.assertIn('늦어지고', self.w.live_status.text())
        finally:
            release.set()
        until(lambda: self.w.live.listening() == 'on', self.app); self.w.refresh()
        self.assertFalse(self.w._mic_opening); self.assertFalse(self.w._mic_open_slow)
        self.assertIsNone(self.w._mic_open_deadline)
        self.assertIn('켰어요', self.w.message_label.text())
        self.assertNotIn('늦어지고', self.w.live_status.text())

    def test_read_failure_records_a_code_without_private_exception_text(self):
        self.start()
        self.source.read = Mock(side_effect=RuntimeError(PRIVATE, -9985))
        until(lambda: not self.w.live.read().active, self.app); self.w.refresh()
        self.assertNotIn(PRIVATE, self.w.live_status.text() + self.w.start_timing_label.text())
        self.assertEqual(self.w.live.start_timing.failures(), (('read', -9985),))
        self.assertIn('-9985', self.w.live_status.text())

    def fail_provider(self, segment_type):
        """Audit ⑥: a live session ends only after MAX_SKIPPED_SEGMENTS provider failures in a row."""
        for index in range(self.w.live.MAX_SKIPPED_SEGMENTS):
            calls = len(self.http.calls)
            self.http.plans.append(RuntimeError(PRIVATE))
            self.source.feed(segment_type(f'provider-failure-{index}', index * 1600, b'\0\1' * 1600))
            until(lambda: len(self.http.calls) > calls or not self.w.live.read().active, self.app)

    def test_provider_failure_does_not_report_a_microphone_read_error(self):
        from backend.livecue.providers.contracts import AudioSegment
        self.start()
        self.fail_provider(AudioSegment)
        until(lambda: not self.w.live.read().active, self.app); self.w.refresh()
        self.assertNotIn(PRIVATE, self.w.live_status.text() + self.w.start_timing_label.text())
        self.assertEqual(self.w.live.start_timing.failures(), ())
        self.assertNotIn('입력을 읽지 못해', self.w.live_status.text())

    # Review follow-ups (WORKLOG 278).
    HINT = '우측의 [음성 인식 켜기]로 다시 시도할 수 있어요'

    def stalled_open(self, after=None):
        """Start with a synthetic open that waits; returns (entered, release)."""
        self.ready(); entered = Event(); release = Event()
        def opening(**kwargs):
            entered.set()
            if not release.wait(2): raise AssertionError('synthetic open release missing')
            if after is not None: after(**kwargs)
        self.source.start = Mock(side_effect=opening)
        self.w.start_button.click(); until(entered.is_set, self.app)
        return entered, release

    def test_raw_fallback_success_is_not_treated_as_a_failure(self):
        self.ready(); original = self.source.start
        def opening(**kwargs):
            timing = self.w.live.start_timing
            timing.set_stage('raw_open'); timing.failed(RuntimeError(PRIVATE, -9985))
            original(**kwargs)
        self.source.start = Mock(side_effect=opening)
        self.w.start_button.click()
        until(lambda: self.w.live.start_timing.stage() == 'read', self.app); self.w.refresh()
        self.assertIn('실패 raw_open -9985', self.w.start_timing_label.text())
        self.assertNotIn('단계 ', self.w.start_timing_label.text())
        self.fail_provider(fixture.AudioSegment)
        until(lambda: not self.w.live.read().active, self.app)
        until(lambda: self.w.mic_button.isEnabled(), self.app); self.w.refresh()
        self.assertTrue(self.w.live.read().notice)
        for label in (self.w.live_status, self.w.message_label): self.assertNotIn(self.HINT, label.text())
        self.assertNotIn('단계 ', self.w.start_timing_label.text())

    def test_open_that_ends_without_a_notice_clears_the_opening_message(self):
        _, release = self.stalled_open()
        try:
            self.assertIn('여는 중', self.w.message_label.text())
            self.w.live.interrupt()  # e.g. a capture limit: not routed through the window's Stop
        finally:
            release.set()
        until(lambda: not self.w.live.read().active, self.app); self.w.refresh()
        self.assertFalse(self.w._mic_opening); self.assertEqual(self.w.live.read().notice, '')
        self.assertEqual(self.w.message_label.text(), '음성 인식이 꺼졌어요.')

    def test_slow_open_warning_is_not_shown_while_stopping(self):
        _, release = self.stalled_open()
        try:
            self.w.live.interrupt(); self.assertEqual(self.w.live.listening(), 'stopping')
            self.w._mic_open_deadline = 0.; self.w.refresh()
            self.assertFalse(self.w._mic_open_slow)
            for label in (self.w.live_status, self.w.message_label): self.assertNotIn('늦어지고', label.text())
        finally:
            release.set()
        until(lambda: not self.w.live.read().active, self.app)

    def test_refused_retry_keeps_the_previous_failure_diagnostics(self):
        self.failed_open()
        with patch.object(self.w.live, 'start', side_effect=DictationDenied('dictation_start_denied')):
            self.w.mic_button.click()
        self.w.refresh()
        self.assertEqual(self.w.live.start_timing.failures(), (('default_open', -9985),))
        self.assertIn('실패 default_open -9985', self.w.start_timing_label.text())
        self.assertIn(self.HINT, self.w.live_status.text())
        self.assertEqual(self.factory.call_count, 1)

    def test_failure_status_line_is_set_once_per_refresh(self):
        self.failed_open(); expected = self.w.live.read().notice + ' · ' + self.HINT + '.'
        self.w._timer.stop()
        with patch.object(self.w.live_status, 'setText', wraps=self.w.live_status.setText) as setter:
            self.w.refresh()
        # A refresh may run its body more than once; the text must never flip to the bare notice.
        self.assertEqual({call.args[0] for call in setter.call_args_list}, {expected})


class MicFailureDiagnosticTests(unittest.TestCase):
    def setUp(self): reset_raw_state()

    def test_raw_and_default_failures_keep_both_numeric_codes_and_failed_timings(self):
        sd = fake_sd(); sd.InputStream.side_effect = RuntimeError(PRIVATE, -9985)
        timing = MicStartTiming()
        with self.assertRaises(RuntimeError):
            with open_capture(sd, timing=timing): self.fail('unexpected open')
        self.assertEqual(timing.failures(), (('raw_open', -9985), ('default_open', -9985)))
        self.assertIsNotNone(timing.get('raw_open_ms'))
        self.assertIsNotNone(timing.get('default_open_ms'))
        self.assertIsNone(timing.mode())
        self.assertNotIn(PRIVATE, repr(timing.failures()) + repr(timing.snapshot()))
        self.assertEqual(sd.InputStream.call_count, 2)

    def test_import_select_and_read_failures_have_distinct_safe_stages(self):
        for phase in ('import', 'select', 'read'):
            with self.subTest(phase=phase):
                sd = fake_sd(); stream = Mock(); stream.__enter__ = Mock(); stream.__exit__ = Mock()
                stream.read.side_effect = RuntimeError(PRIVATE, -9985); sd.InputStream.return_value = stream
                def loader():
                    if phase == 'import': raise ImportError(PRIVATE)
                    return sd
                if phase == 'select': sd.query_devices.side_effect = RuntimeError(PRIVATE, -9985)
                timing = MicStartTiming(); source = GroqMicSource(loader=loader, timing=timing)
                try:
                    with self.assertRaises((ImportError, RuntimeError)):
                        source.start(user_started=True)
                        source.read()
                    self.assertEqual(timing.failures()[-1], (phase, None if phase == 'import' else -9985))
                    self.assertNotIn(PRIVATE, repr(timing.failures()))
                finally:
                    source.stop()

    def test_failure_codes_are_strict_bounded_and_reset_with_the_attempt(self):
        timing = MicStartTiming()
        for code in (True, '-9985', -9985., -10001, 0, 42, ('private', -9985)):
            timing.set_stage('default_open'); timing.failed(RuntimeError(PRIVATE, code))
            self.assertEqual(timing.failures(), (('default_open', None),))
        timing.set_stage(PRIVATE); timing.failed(RuntimeError(PRIVATE, -9985))
        self.assertEqual(timing.failures(), (('default_open', -9985),))
        timing.reset(); self.assertEqual(timing.failures(), ())

    def test_raw_failure_then_default_success_remains_usable(self):
        sd = fake_sd(); stream = Mock(); stream.__enter__ = Mock(); stream.__exit__ = Mock()
        sd.InputStream.side_effect = [RuntimeError(PRIVATE, -9985), stream]
        timing = MicStartTiming()
        with open_capture(sd, timing=timing) as (opened, _, mode):
            self.assertIs(opened, stream); self.assertEqual(mode, 'default')
        self.assertEqual(timing.failures(), (('raw_open', -9985),))
        self.assertEqual(timing.mode(), 'default'); stream.__exit__.assert_called_once()

    def test_user_stop_during_open_is_not_recorded_as_a_failure(self):
        sd = fake_sd(); stopped = []; stream = Mock()
        def construct(**options): stopped.append(True); return stream
        sd.InputStream.side_effect = construct; timing = MicStartTiming()
        with self.assertRaises(CaptureStopped):
            with open_capture(sd, cancelled=lambda: bool(stopped), timing=timing): self.fail('unexpected open')
        self.assertEqual(timing.failures(), ()); stream.close.assert_called_once()

    def test_setup_and_import_failures_are_not_reported_as_windows_microphone_errors(self):
        sd = fake_sd(); stream = Mock(); stream.__enter__ = Mock(); stream.__exit__ = Mock()
        sd.InputStream.return_value = stream; timing = MicStartTiming()
        source = GroqMicSource(loader=lambda: sd, timing=timing)
        try:
            with patch('backend.livecue.workers.local_vad.LocalVAD', side_effect=RuntimeError(PRIVATE)):
                with self.assertRaises(RuntimeError): source.start(user_started=True)
            self.assertEqual(timing.failures(), (('prepare', None),))
            self.assertIn('준비하지 못해', timing.failure_notice())
            self.assertNotIn('Windows', timing.failure_notice())
        finally:
            source.stop()
        stream.__exit__.assert_called_once()
        timing = MicStartTiming(); timing.set_stage('import'); timing.failed(ImportError(PRIVATE))
        self.assertIn('준비하지 못해', timing.failure_notice()); self.assertNotIn('Windows', timing.failure_notice())
        timing.set_stage('default_open'); self.assertIn('Windows', timing.failure_notice())

    def test_outer_layer_report_never_erases_a_recorded_code(self):
        timing = MicStartTiming(); timing.set_stage('read')
        timing.failed(RuntimeError(PRIVATE, -9985)); timing.failed(DictationDenied('microphone_gap'))
        self.assertEqual(timing.failures(), (('read', -9985),))
