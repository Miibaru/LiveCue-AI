"""Explicit question-basis exclusion; synthetic speech, keys and providers only."""
import unittest
from dataclasses import replace
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path
from threading import Event,Thread
from PySide6.QtCore import Qt,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox
import test_mic_toggle as mic
import test_manual_input_editor as manual
from test_dictation_pc import until,TEXT
from test_groq_llm import completion,QUESTION
from backend.livecue.application.manual_input_editor import ManualInputAction as A,ManualInputCommand as C,ManualInputDenied
from backend.livecue.application.live_auto_generation import AutoGenerationGate

AUDIENCE=mic.AUDIENCE

class BasisExclusionQtTests(unittest.TestCase):
    setUpClass=classmethod(lambda cls:mic.MicToggleTests.setUpClass.__func__(cls))
    setUp=mic.MicToggleTests.setUp
    cleanup=mic.MicToggleTests.cleanup
    ready=mic.MicToggleTests.ready
    choose=mic.MicToggleTests.choose
    start=mic.MicToggleTests.start
    feed=mic.MicToggleTests.feed
    mic_off=mic.MicToggleTests.mic_off
    def seeded(self):
        self.start();self.feed();self.feed(AUDIENCE,1);self.mic_off()
        self.audience_ready()
    def audience_ready(self):
        until(lambda:self.w.exclude_basis_button.isEnabled() and any(AUDIENCE in self.w.basis_choices.itemText(i)
            for i in range(self.w.basis_choices.count())),self.app)
    def choose_audience(self):
        self.audience_ready()
        index=next(i for i in range(self.w.basis_choices.count()) if AUDIENCE in self.w.basis_choices.itemText(i))
        self.w.basis_choices.setCurrentIndex(index)
    def exclude(self):
        self.choose_audience();self.w.exclude_basis_button.click()
        until(lambda:self.w._exclude_ticket is None and AUDIENCE not in self.w.basis_label.text(),self.app)
    def test_exclusion_removes_only_basis_and_keeps_session_and_original_transcript(self):
        self.seeded();before=self.access.session.snapshot();rows=self.w.live.read().rows
        self.exclude()
        self.assertIn(TEXT,self.w.basis_label.text());self.assertEqual(self.w.live.read().rows,rows)
        self.assertFalse(self.access.session.snapshot().paused)
        self.assertGreater(self.access.session.snapshot().context_revision,before.context_revision)
        self.assertEqual(self.w.live.listening(),'off');self.assertEqual(self.source.status().state,'off')
        self.assertEqual(len(self.http.calls),2)
    def test_audience_selection_waits_for_the_basis_publication_after_transcript_display(self):
        self.start();self.feed()
        until(lambda:TEXT in self.w.basis_label.text(),self.app)
        entered=Event();release=Event();publish=self.controller._status.publish_current
        def held_publish():
            if len(self.w.live.read().rows)==2 and not release.is_set():
                entered.set()
                if not release.wait(2):raise AssertionError('Synthetic status publication release missing')
            return publish()
        with patch.object(self.controller._status,'publish_current',side_effect=held_publish):
            try:
                self.feed(AUDIENCE,1);self.assertTrue(entered.wait(1));self.mic_off()
                self.assertIn(AUDIENCE,self.w.live_text.toPlainText())
                self.assertTrue(self.w.exclude_basis_button.isEnabled())
                self.assertFalse(any(AUDIENCE in self.w.basis_choices.itemText(i)
                    for i in range(self.w.basis_choices.count())))
                # The selection helper must yield to the GUI/worker before selecting.
                QTimer.singleShot(0,release.set);self.choose_audience()
                self.assertIn(AUDIENCE,self.w.basis_choices.currentText())
                self.w.exclude_basis_button.click()
                until(lambda:self.w._exclude_ticket is None and AUDIENCE not in self.w.basis_label.text(),self.app)
                self.assertEqual(len(self.w.live.read().rows),2)
            finally:release.set()
    def test_exclusion_is_disabled_while_microphone_is_on_or_session_is_closed(self):
        self.start();self.feed();self.assertFalse(self.w.exclude_basis_button.isEnabled())
        self.mic_off();until(lambda:self.w.exclude_basis_button.isEnabled(),self.app)
        self.w.stop_button.click();until(lambda:self.w.live.read().finished,self.app);self.w.refresh()
        self.assertFalse(self.w.exclude_basis_button.isEnabled())
    def test_microphone_stays_disabled_until_the_exclusion_finishes(self):
        self.seeded();entered=Event();release=Event()
        editor=self.controller._manual_input.editor;original=editor.apply
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise AssertionError('synthetic exclusion release timeout')
            return original(*args,**kwargs)
        with patch.object(editor,'apply',side_effect=blocked):
            try:
                self.choose_audience();self.w.exclude_basis_button.click()
                self.assertTrue(entered.wait(1));self.w.refresh()
                self.assertIsNotNone(self.w._exclude_ticket)
                self.assertFalse(self.w.mic_button.isEnabled())
                self.assertEqual(self.w.mic_button.text(),'근거 제외 중…')
                count=self.factory.call_count;self.w.mic_button.click()
                with patch.object(self.w.mic_button,'isEnabled',return_value=True), \
                     patch.object(self.w.live,'start',side_effect=AssertionError('unexpected mic restart')) as start:
                    self.w._toggle_mic()
                    start.assert_not_called()
                self.assertEqual(self.factory.call_count,count)
            finally:release.set()
            until(lambda:self.w._exclude_ticket is None,self.app)
        until(lambda:self.w.mic_button.isEnabled(),self.app)
        self.w.mic_button.click();until(lambda:self.source.status().state=='on',self.app)
    def test_default_query_is_recomputed_and_does_not_keep_excluded_text(self):
        self.seeded()
        self.http.plans.append(completion(QUESTION))
        until(lambda:self.w.generation_button.isEnabled(),self.app)
        self.w.generation_button.click()
        until(lambda:not self.controller.read().generation.busy,self.app)
        self.assertEqual(self.w.generation_query.text(),'')
        self.exclude()
        until(lambda:self.w.generation_button.isEnabled(),self.app)
        with patch.object(self.controller,'post_generation',wraps=self.controller.post_generation) as post:
            self.http.plans.append(completion(QUESTION));self.w.generation_button.click()
        self.assertIn(TEXT,post.call_args.args[0].query)
        self.assertNotIn(AUDIENCE,post.call_args.args[0].query)
    def test_excluding_last_speech_disables_generation_until_a_new_basis_exists(self):
        self.start();self.feed();self.mic_off()
        until(lambda:self.w.exclude_basis_button.isEnabled(),self.app)
        self.w.exclude_basis_button.click()
        until(lambda:self.w._exclude_ticket is None and self.w.basis_choices.count()==0,self.app)
        self.assertFalse(self.w.generation_button.isEnabled());self.assertIn('아직 없어요',self.w.basis_label.text())
        self.assertEqual(len(self.w.live.read().rows),1)
        self.w.mic_button.click();until(lambda:self.source.status().state=='on',self.app)
        self.feed('새 합성 발표 발언',2)
        until(lambda:'새 합성 발표 발언' in self.w.basis_label.text(),self.app)
    def test_physical_click_spanning_refresh_excludes_the_selected_row(self):
        self.seeded();self.choose_audience()
        QTest.mousePress(self.w.exclude_basis_button,Qt.MouseButton.LeftButton)
        for _ in range(3):self.app.processEvents();self.w.refresh()
        QTest.mouseRelease(self.w.exclude_basis_button,Qt.MouseButton.LeftButton)
        until(lambda:self.w._exclude_ticket is None and AUDIENCE not in self.w.basis_label.text(),self.app)
        self.assertIn(TEXT,self.w.basis_label.text())
    def test_inflight_generation_is_discarded_when_its_basis_is_excluded(self):
        self.seeded();self.http.entered.clear();self.http.block=True;self.http.release.clear()
        self.http.plans.append(completion(QUESTION));self.w.generation_button.click()
        self.assertTrue(self.http.entered.wait(2))
        self.exclude();self.http.release.set()
        until(lambda:not self.controller.read().generation.busy,self.app);self.w.refresh()
        self.assertFalse(self.w._card_values);self.assertFalse(self.w._retained_cards)
    def test_previously_displayed_card_is_cleared_after_exclusion(self):
        self.seeded();self.http.plans.append(completion(QUESTION));self.w.generation_button.click()
        until(lambda:bool(self.w._retained_cards),self.app)
        self.exclude()
        self.assertFalse(self.w._retained_cards);self.assertFalse(self.w._card_values)
    def test_close_clears_the_extra_basis_selection_cache(self):
        self.seeded();self.assertTrue(self.w._basis_items)
        with patch('apps.windows.livecue_desktop.groq_window.QMessageBox.question',return_value=QMessageBox.StandardButton.Yes):
            self.w.close();until(lambda:not self.w.isVisible(),self.app)
        self.assertEqual(self.w._basis_items,());self.assertEqual(self.w.basis_choices.count(),0)
    def test_markup_in_speech_is_literal_in_the_basis_and_tooltip(self):
        self.start();markup='<img src="file:///synthetic-only.png"> & 합성 발언'
        self.feed(markup);self.mic_off()
        until(lambda:self.w.basis_choices.count()==1,self.app)
        tooltip=self.w.basis_choices.itemData(0,Qt.ItemDataRole.ToolTipRole)
        self.assertIn('&lt;img',tooltip);self.assertIn('&amp;',tooltip)
        self.assertNotIn('<img',tooltip)
        self.assertEqual(self.w.basis_label.textFormat(),Qt.TextFormat.PlainText)
        self.assertIn(markup,self.w.basis_label.text())
    def test_saved_transcript_still_contains_the_excluded_speech(self):
        self.seeded();self.exclude();self.w.stop_button.click()
        until(lambda:self.w.live.read().finished,self.app)
        with TemporaryDirectory() as folder:
            self.w.live.save(folder,user_confirmed=True)
            until(lambda:self.w.live.read().saved_path is not None,self.app)
            self.assertIn(AUDIENCE,Path(self.w.live.read().saved_path).read_text())
    def test_stale_snapshot_rejection_does_not_remove_another_speech(self):
        self.seeded();self.choose_audience()
        self.access.session.pause()
        self.w._exclude_basis_speech()
        until(lambda:self.w._exclude_ticket is None,self.app)
        self.assertIn(AUDIENCE,[s.text for s in self.controller._manual_input.editor.snapshot().speech])


class BasisExclusionEditorTests(unittest.TestCase):
    setUp=manual.ManualInputEditorTests.setUp
    token=manual.ManualInputEditorTests.token
    apply=manual.ManualInputEditorTests.apply
    def seed(self):self.apply(C(A.PUT_SPEECH,'speech',text='합성 발언'))
    def test_explicit_exclusion_keeps_prior_paused_or_running_choice(self):
        for running in (False,True):
            with self.subTest(running=running):
                self.seed()
                if running:self.session.resume()
                old=self.session.snapshot()
                result=self.apply(C(A.EXCLUDE_SPEECH,'speech',1))
                self.assertEqual(result.speech,());self.assertEqual(result.expected.paused,not running)
                self.assertGreater(result.expected.epoch,old.epoch)
    def test_revision_expected_snapshot_and_confirmation_are_required(self):
        self.seed();old=self.editor.snapshot()
        attempts=[(C(A.EXCLUDE_SPEECH,'speech',2),{}),(C(A.EXCLUDE_SPEECH,'speech',1),{'user_confirmed':False}),
                  (C(A.EXCLUDE_SPEECH,'speech'),{}),(C(A.EXCLUDE_SPEECH,'speech',1),{'expected':replace(old.expected,epoch=0)})]
        for command,changes in attempts:
            with self.assertRaises(ManualInputDenied):self.apply(command,**changes)
        self.assertEqual(self.editor.snapshot(),old)
    def test_stop_wins_while_exclusion_waits_for_the_flow_lock(self):
        self.seed();expected=self.session.snapshot();entered=Event();outcomes=[]
        def run():
            entered.set()
            try:self.editor.apply(C(A.EXCLUDE_SPEECH,'speech',1),expected,self.token(),user_confirmed=True)
            except ManualInputDenied:outcomes.append('rejected')
        with self.p._lock:
            worker=Thread(target=run);worker.start();self.assertTrue(entered.wait(1));self.session.stop()
        worker.join(2);self.assertFalse(worker.is_alive());self.assertEqual(outcomes,['rejected'])
        self.assertIn('speech',self.p._speech)


class ExclusionAutoGateTests(unittest.TestCase):
    def test_exclusion_drops_deferred_transcript_and_preserves_cadence_and_limits(self):
        now=[100.];gate=AutoGenerationGate(clock=lambda:now[0]);gate.set_enabled(True)
        gate.transcript(0,1,2);claim,reason=gate.claim();self.assertIsNotNone(claim)
        gate.transcript(10,11,12);gate.discard_context()
        self.assertEqual(gate.summary().cancelled,1)
        now[0]=200.;self.assertIsNone(gate.claim()[0]);self.assertTrue(gate.enabled)
        gate.transcript(20,21,22);self.assertIsNotNone(gate.claim()[0])
        self.assertEqual(gate._issued,2)

if __name__=='__main__':unittest.main()
