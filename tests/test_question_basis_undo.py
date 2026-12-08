"""One-step exclusion undo: fake audio/providers, bounded memory, no credentials or device IO."""
import unittest
from threading import Event,Thread
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
import test_manual_input_editor as manual
import test_question_basis_exclusion as exclusion
from test_dictation_pc import until,TEXT
from test_groq_llm import completion,QUESTION
from backend.livecue.application.manual_input_editor import ManualInputAction as A,ManualInputCommand as C,ManualInputDenied,ManualInputEditor
from backend.livecue.application.manual_input_channel import ManualInputChannel
from backend.livecue.providers.contracts import TranscriptEvent


class ExclusionUndoEditorTests(unittest.TestCase):
    setUp=manual.ManualInputEditorTests.setUp
    token=manual.ManualInputEditorTests.token
    apply=manual.ManualInputEditorTests.apply
    def seed(self):
        self.apply(C(A.PUT_SPEECH,'first',text='합성 첫 발언'))
        self.apply(C(A.PUT_SPEECH,'second',text='합성 두 번째 발언'))
    def exclude(self,segment='first'):return self.apply(C(A.EXCLUDE_SPEECH,segment,1))
    def undo(self,**changes):return self.apply(C(A.UNDO_EXCLUSION),**changes)
    def test_restore_preserves_order_identity_origin_and_running_choice(self):
        self.seed();original=dict(self.p._speech);self.session.resume()
        excluded=self.exclude();self.assertTrue(excluded.can_undo_exclusion)
        result=self.undo()
        self.assertEqual([s.segment_id for s in result.speech],['first','second'])
        self.assertTrue(all(self.p._speech[key] is event for key,event in original.items()))
        self.assertEqual([s.origin for s in result.speech],['manual_confirmed','manual_confirmed'])
        self.assertFalse(result.expected.paused);self.assertFalse(result.can_undo_exclusion)
        self.assertGreater(result.expected.context_revision,excluded.expected.context_revision)
    def test_undo_of_paused_exclusion_does_not_resume(self):
        self.seed();self.exclude();self.assertTrue(self.undo().expected.paused)
    def test_last_exclusion_only_and_undo_is_one_shot(self):
        self.seed();self.exclude('first');self.exclude('second')
        result=self.undo();self.assertEqual([s.segment_id for s in result.speech],['second'])
        with self.assertRaises(ManualInputDenied):self.undo()
    def test_origin_maps_are_restored_without_reclassifying_transcripts(self):
        for name in ('_manual_speech','_stt_speech','_local_speech','_android_speech'):
            with self.subTest(origin=name):
                event=TranscriptEvent('source',1,'합성 출처 보존')
                self.p.put_transcript(event);getattr(self.p,name)['source']=event
                origin=self.p.transcript_origin(event);self.exclude('source');self.undo()
                self.assertIs(self.p._speech['source'],event)
                self.assertIs(getattr(self.p,name)['source'],event)
                self.assertEqual(self.p.transcript_origin(event),origin)
                self.apply(C(A.DELETE_SPEECH,'source',1))
    def test_new_context_cannot_be_overwritten_by_undo(self):
        self.seed();self.exclude();self.p.put_transcript(TranscriptEvent('new',1,'新しい合成発言'))
        current=self.editor.snapshot();self.assertFalse(current.can_undo_exclusion)
        with self.assertRaises(ManualInputDenied):self.undo()
        self.assertEqual(self.editor.snapshot(),current);self.assertIsNone(self.editor._undo_exclusion)
    def test_pause_resume_and_stop_invalidate_undo(self):
        self.seed();self.session.resume();self.exclude();self.session.pause();self.session.resume()
        self.assertFalse(self.editor.snapshot().can_undo_exclusion)
        with self.assertRaises(ManualInputDenied):self.undo()
        self.exclude('second');expected=self.session.snapshot();self.session.stop()
        with self.assertRaises(ManualInputDenied):self.undo(expected=expected)
    def test_snapshot_cancel_confirmation_and_payload_are_checked(self):
        self.seed();before=self.session.snapshot();self.exclude();current=self.editor.snapshot()
        token=self.token();token.cancel()
        for changes in ({'expected':before},{'cancellation':token},{'user_confirmed':False}):
            with self.assertRaises(ManualInputDenied):self.undo(**changes)
        for command in (C(A.UNDO_EXCLUSION,'first'),C(A.UNDO_EXCLUSION,expected_revision=1),C(A.UNDO_EXCLUSION,text='合成')):
            with self.assertRaises(ManualInputDenied):self.apply(command)
        self.assertEqual(self.editor.snapshot(),current);self.assertTrue(self.undo().speech)
    def test_stop_wins_while_restore_waits_for_flow_lock(self):
        self.seed();self.exclude();expected=self.session.snapshot();entered=Event();outcomes=[]
        def run():
            entered.set()
            try:self.editor.apply(C(A.UNDO_EXCLUSION),expected,self.token(),user_confirmed=True)
            except ManualInputDenied:outcomes.append('rejected')
        with self.p._lock:
            worker=Thread(target=run);worker.start();self.assertTrue(entered.wait(1));self.session.stop()
        worker.join(2);self.assertFalse(worker.is_alive());self.assertEqual(outcomes,['rejected'])
        self.assertEqual(list(self.p._speech),['second'])
    def test_other_editor_does_not_own_the_undo_and_repr_has_no_text(self):
        self.seed();self.exclude();other=ManualInputEditor(self.p,self.i)
        self.assertFalse(other.snapshot().can_undo_exclusion)
        with self.assertRaises(ManualInputDenied):other.apply(C(A.UNDO_EXCLUSION),self.session.snapshot(),self.token(),user_confirmed=True)
        self.assertNotIn('합성 첫 발언',repr(self.editor._undo_exclusion))
        self.assertNotIn('합성',repr(self.editor.snapshot()))
    def test_channel_close_clears_and_seals_the_raw_undo_record(self):
        self.seed();self.exclude();channel=ManualInputChannel(self.editor)
        self.assertIsNotNone(self.editor._undo_exclusion);channel.cancel(close=True)
        self.assertIsNone(self.editor._undo_exclusion)
        self.assertFalse(self.editor.snapshot().can_undo_exclusion)
        with self.assertRaises(ManualInputDenied):self.undo()


class ExclusionUndoQtTests(unittest.TestCase):
    setUpClass=classmethod(lambda cls:exclusion.BasisExclusionQtTests.setUpClass.__func__(cls))
    setUp=exclusion.BasisExclusionQtTests.setUp
    cleanup=exclusion.BasisExclusionQtTests.cleanup
    ready=exclusion.BasisExclusionQtTests.ready
    choose=exclusion.BasisExclusionQtTests.choose
    start=exclusion.BasisExclusionQtTests.start
    feed=exclusion.BasisExclusionQtTests.feed
    mic_off=exclusion.BasisExclusionQtTests.mic_off
    seeded=exclusion.BasisExclusionQtTests.seeded
    audience_ready=exclusion.BasisExclusionQtTests.audience_ready
    choose_audience=exclusion.BasisExclusionQtTests.choose_audience
    exclude=exclusion.BasisExclusionQtTests.exclude
    def undo(self):
        until(lambda:self.w.undo_basis_button.isEnabled(),self.app)
        self.w.undo_basis_button.click()
        until(lambda:self.w._exclude_ticket is None and not self.w.undo_basis_button.isEnabled(),self.app)
    def test_button_is_in_the_basis_row_and_disabled_before_any_exclusion(self):
        self.ready();button=self.w.undo_basis_button
        self.assertEqual(button.text(),'마지막 제외 취소')
        self.assertIs(button.parentWidget(),self.w.exclude_basis_button.parentWidget())
        self.assertTrue(button.isVisibleTo(self.w));self.assertFalse(button.isEnabled())
    def test_exclude_then_undo_restores_visible_order_without_restarting_microphone(self):
        self.seeded();original=self.w._view.manual_input.speech;rows=self.w.live.read().rows
        self.exclude();self.undo()
        until(lambda:self.w._view.manual_input.speech==original,self.app)
        self.assertEqual([self.w.basis_choices.itemText(i) for i in range(2)],[s.text for s in original])
        self.assertEqual(self.w.live.read().rows,rows)
        self.assertEqual(self.source.status().state,'off');self.assertFalse(self.access.session.snapshot().paused)
        self.assertEqual(len(self.http.calls),2)
    def test_last_remaining_basis_can_be_restored_when_selection_is_empty(self):
        self.start();self.feed();self.mic_off();until(lambda:self.w.exclude_basis_button.isEnabled(),self.app)
        self.w.exclude_basis_button.click();until(lambda:self.w.undo_basis_button.isEnabled(),self.app)
        self.assertEqual(self.w.basis_choices.count(),0);self.assertFalse(self.w.exclude_basis_button.isEnabled())
        self.undo();until(lambda:self.w.generation_button.isEnabled(),self.app)
        self.assertIn(TEXT,self.w.basis_label.text());self.assertEqual(len(self.w.live.read().rows),1)
    def test_new_confirmed_speech_disables_undo_and_cannot_resurrect_old_context(self):
        self.seeded();self.exclude();until(lambda:self.w.undo_basis_button.isEnabled(),self.app)
        self.w.mic_button.click();until(lambda:self.source.status().state=='on',self.app)
        self.feed('새 합성 발언',3);self.mic_off()
        self.assertFalse(self.w.undo_basis_button.isEnabled())
        with self.assertRaises(ManualInputDenied):
            self.controller._manual_input.editor.apply(C(A.UNDO_EXCLUSION),self.access.session.snapshot(),self.token(),user_confirmed=True)
    token=manual.ManualInputEditorTests.token
    def test_physical_undo_click_survives_refresh_and_is_one_shot(self):
        self.seeded();self.exclude();until(lambda:self.w.undo_basis_button.isEnabled(),self.app)
        QTest.mousePress(self.w.undo_basis_button,Qt.MouseButton.LeftButton)
        for _ in range(3):self.app.processEvents();self.w.refresh()
        QTest.mouseRelease(self.w.undo_basis_button,Qt.MouseButton.LeftButton)
        until(lambda:self.w._exclude_ticket is None and self.w.basis_choices.count()==2,self.app)
        self.assertFalse(self.w.undo_basis_button.isEnabled());self.assertEqual(len(self.http.calls),2)
    def test_undo_clears_a_card_generated_from_the_excluded_context(self):
        self.seeded();self.exclude();self.http.plans.append(completion(QUESTION))
        until(lambda:self.w.generation_button.isEnabled(),self.app);self.w.generation_button.click()
        until(lambda:bool(self.w._retained_cards),self.app)
        self.undo();self.assertFalse(self.w._retained_cards);self.assertFalse(self.w._card_values)
    def test_undo_cancels_inflight_generation(self):
        self.seeded();self.exclude();self.http.entered.clear();self.http.block=True;self.http.release.clear()
        self.http.plans.append(completion(QUESTION));self.w.generation_button.click()
        self.assertTrue(self.http.entered.wait(1));self.undo();self.http.release.set()
        until(lambda:not self.controller.read().generation.busy,self.app);self.w.refresh()
        self.assertFalse(self.w._card_values);self.assertFalse(self.w._retained_cards)
    def test_microphone_and_both_edit_buttons_are_locked_while_undo_is_pending(self):
        self.seeded();self.exclude();until(lambda:self.w.undo_basis_button.isEnabled(),self.app)
        editor=self.controller._manual_input.editor;original=editor.apply;entered=Event();release=Event()
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise AssertionError('synthetic undo release timeout')
            return original(*args,**kwargs)
        with patch.object(editor,'apply',side_effect=blocked):
            try:
                self.w.undo_basis_button.click();self.assertTrue(entered.wait(1));self.w.refresh()
                self.assertEqual(self.w.mic_button.text(),'근거 복원 중…')
                for button in (self.w.mic_button,self.w.undo_basis_button,self.w.exclude_basis_button,self.w.generation_button):
                    self.assertFalse(button.isEnabled())
                with patch.object(self.w.mic_button,'isEnabled',return_value=True),patch.object(self.w.live,'start') as start:
                    self.w._toggle_mic();start.assert_not_called()
            finally:release.set()
            until(lambda:self.w._exclude_ticket is None,self.app)
        self.assertEqual(self.source.status().state,'off')
    def test_stop_clears_the_undo_record_and_disables_the_button(self):
        self.seeded();self.exclude();until(lambda:self.w.undo_basis_button.isEnabled(),self.app)
        editor=self.controller._manual_input.editor;self.w.stop_button.click()
        until(lambda:self.w.live.read().finished,self.app);self.w.refresh()
        self.assertFalse(self.w.undo_basis_button.isEnabled());self.assertIsNone(editor._undo_exclusion)

if __name__=='__main__':unittest.main()
