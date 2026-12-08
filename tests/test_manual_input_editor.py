from dataclasses import replace
import time
from threading import Event,Thread
import unittest
import test_material_presentation as presentation_fixtures
import test_experience_interview as interview_fixtures
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.manual_input_editor import (ManualInputAction as A,ManualInputCommand as C,
    ManualInputEditor,ManualInputDenied,validate_manual_input)
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.providers.contracts import Cancellation,TranscriptEvent
from apps.windows.livecue_desktop.view_text import _presentation


def unavailable(*a,**k):raise AssertionError('No implicit provider call')


class ManualInputEditorTests(unittest.TestCase):
    def setUp(self):
        self.session=EngineSession('synthetic-manual',SimulationRegistry())
        self.p=MaterialPresentation(self.session,encoder=unavailable,validator=unavailable)
        self.i=ExperienceInterview(self.session,encoder=unavailable,validator=unavailable)
        self.editor=ManualInputEditor(self.p,self.i)
        self.addCleanup(self.i.close);self.addCleanup(self.p.close)
    def token(self):return Cancellation(time.monotonic()+3,time.monotonic)
    def apply(self,command,**changes):
        values=dict(expected=self.session.snapshot(),cancellation=self.token(),user_confirmed=True);values.update(changes)
        return self.editor.apply(command,**values)
    def question(self,text='합성 질문😀을 설명해 주세요.',revision=None):
        return self.apply(C(A.SET_QUESTION,expected_revision=revision,text=text))
    def test_no_implicit_mutation_or_start_on_snapshot(self):
        before=self.session.snapshot();catalog=self.editor.snapshot()
        self.assertEqual(catalog.expected,before);self.assertEqual(catalog.speech,());self.assertIsNone(catalog.question)
        self.assertTrue(catalog.expected.paused)
    def test_explicit_action_required_and_snapshot_is_not_authority(self):
        before=self.editor.snapshot()
        with self.assertRaises(ManualInputDenied):self.apply(C(A.SET_QUESTION,text='합성'),user_confirmed=False)
        with self.assertRaises(ManualInputDenied):self.apply(before)
        self.assertEqual(self.editor.snapshot(),before)
    def test_manual_speech_preserves_unicode_and_revision_and_pause(self):
        self.session.resume();first=self.apply(C(A.PUT_SPEECH,'s',text='합성😀\n직접 발언'))
        self.assertEqual((first.speech[0].text,first.speech[0].origin),('합성😀\n직접 발언','manual_confirmed'))
        second=self.apply(C(A.PUT_SPEECH,'s',1,'수정한 합성 발언'))
        self.assertEqual(second.speech[0].revision,2);self.assertTrue(second.expected.paused)
        self.assertGreater(second.expected.epoch,first.expected.epoch)
    def test_manual_origin_is_lost_after_regular_replacement_and_delete(self):
        self.apply(C(A.PUT_SPEECH,'s',text='합성 수동'))
        self.p.put_transcript(TranscriptEvent('s',2,'합성 다른 출처'),expected_revision=1)
        self.assertEqual(self.editor.snapshot().speech[0].origin,'transcript')
        self.apply(C(A.DELETE_SPEECH,'s',2));self.assertFalse(self.p._manual_speech)
        self.p.put_transcript(TranscriptEvent('s',1,'새 합성 입력'))
        self.assertEqual(self.editor.snapshot().speech[0].origin,'transcript')
    def test_speech_limit_rejects_third_without_changing_session(self):
        for id in ('s1','s2'):self.apply(C(A.PUT_SPEECH,id,text='합성'))
        before=self.editor.snapshot()
        with self.assertRaises(ManualInputDenied):self.apply(C(A.PUT_SPEECH,'s3',text='합성'))
        self.assertEqual(self.editor.snapshot(),before)
    def test_old_revision_cannot_overwrite_or_delete_current_speech(self):
        self.apply(C(A.PUT_SPEECH,'s',text='합성 첫 입력'));self.apply(C(A.PUT_SPEECH,'s',1,'합성 수정'))
        before=self.editor.snapshot()
        for command in (C(A.PUT_SPEECH,'s',1,'오래된 합성'),C(A.DELETE_SPEECH,'s',1)):
            with self.assertRaises(ManualInputDenied):self.apply(command)
        self.assertEqual(self.editor.snapshot(),before)
    def test_question_set_is_unconfirmed_and_confirm_is_separate(self):
        first=self.question();self.assertFalse(first.question.confirmed);self.assertEqual(first.question.origin,'manual')
        confirmed=self.apply(C(A.CONFIRM_QUESTION,expected_revision=1))
        self.assertTrue(confirmed.question.confirmed);self.assertTrue(confirmed.expected.paused)
        self.assertIsNone(self.i._selection)
        with self.assertRaises(ManualInputDenied):self.apply(C(A.CONFIRM_QUESTION,expected_revision=1))
    def test_question_edit_invalidates_confirmation_selection_tickets_and_drafts(self):
        self.question();self.apply(C(A.CONFIRM_QUESTION,expected_revision=1))
        self.i._selection=object();self.i._tickets['synthetic']=object();self.i._drafts.append(object())
        value=self.question('다른 합성 질문',1)
        self.assertEqual(value.question.revision,2);self.assertFalse(value.question.confirmed)
        self.assertIsNone(self.i._selection);self.assertFalse(self.i._tickets);self.assertFalse(self.i._drafts)
    def test_revoke_clears_selection_and_requires_fresh_confirmation(self):
        self.question();self.apply(C(A.CONFIRM_QUESTION,expected_revision=1));self.i._selection=object()
        value=self.apply(C(A.REVOKE_QUESTION,expected_revision=1));self.assertFalse(value.question.confirmed)
        self.assertIsNone(self.i._selection)
        with self.assertRaises(ManualInputDenied):self.apply(C(A.REVOKE_QUESTION,expected_revision=1))
        self.apply(C(A.CONFIRM_QUESTION,expected_revision=1));self.assertIsNone(self.i._selection)
    def test_external_question_is_not_mislabeled_as_manual(self):
        self.question();self.i.set_question('합성 다른 입력',expected_revision=1)
        self.assertEqual(self.editor.snapshot().question.origin,'question')
        self.apply(C(A.CONFIRM_QUESTION,expected_revision=2))
        self.assertEqual(self.editor.snapshot().question.origin,'question')
    def test_old_question_revision_cannot_confirm_revoke_or_replace(self):
        self.question();self.question('새 합성 질문',1);before=self.editor.snapshot()
        for command in (C(A.CONFIRM_QUESTION,expected_revision=1),C(A.REVOKE_QUESTION,expected_revision=1),
                C(A.SET_QUESTION,expected_revision=1,text='낡은 합성 질문')):
            with self.assertRaises(ManualInputDenied):self.apply(command)
        self.assertEqual(self.editor.snapshot(),before)
    def test_stale_cross_mode_snapshot_and_cancel_are_rejected(self):
        old=self.session.snapshot();self.question();before=self.editor.snapshot()
        for expected,token in ((old,self.token()),(before.expected,self.token())):
            if expected is before.expected:token.cancel()
            with self.assertRaises(ManualInputDenied):self.apply(C(A.PUT_SPEECH,'s',text='합성'),expected=expected,cancellation=token)
        self.assertEqual(self.editor.snapshot(),before)
    def test_stop_wins_while_worker_waits_for_workflow_lock(self):
        expected=self.session.snapshot();entered=Event();results=[]
        def run():
            entered.set()
            try:self.editor.apply(C(A.PUT_SPEECH,'s',text='합성'),expected,self.token(),user_confirmed=True)
            except ManualInputDenied:results.append('rejected')
        with self.p._lock:
            thread=Thread(target=run);thread.start();self.assertTrue(entered.wait(1));self.session.stop()
        thread.join(2);self.assertFalse(thread.is_alive());self.assertEqual(results,['rejected']);self.assertFalse(self.p._speech)
    def test_cancel_wins_while_worker_waits_for_workflow_lock(self):
        expected=self.session.snapshot();token=self.token();entered=Event();results=[]
        def run():
            entered.set()
            try:self.editor.apply(C(A.SET_QUESTION,text='합성'),expected,token,user_confirmed=True)
            except ManualInputDenied:results.append('rejected')
        with self.i._lock:
            thread=Thread(target=run);thread.start();self.assertTrue(entered.wait(1));token.cancel()
        thread.join(2);self.assertFalse(thread.is_alive());self.assertEqual(results,['rejected']);self.assertIsNone(self.i._question)
    def test_malformed_and_oversized_commands_have_no_mutation(self):
        before=self.editor.snapshot()
        bad=[C('set_question',text='합성'),C(A.SET_QUESTION,'irrelevant',text='합성'),C(A.SET_QUESTION,text=' '),
            C(A.SET_QUESTION,text='\ud800'),C(A.SET_QUESTION,text='가'*1001),C(A.PUT_SPEECH,'s',text='가'*2001),
            C(A.PUT_SPEECH,'s',True,'합성'),C(A.PUT_SPEECH,'s',2**31-1,'합성'),C(A.DELETE_SPEECH,'s',1,'불필요'),
            C(A.CONFIRM_QUESTION),C(A.REVOKE_QUESTION,expected_revision=True),C(A.SET_QUESTION,text='<b>합성</b>\x00')]
        for command in bad:
            with self.subTest(action=command.action):
                with self.assertRaises(ManualInputDenied):self.apply(command)
        self.assertEqual(self.editor.snapshot(),before)
    def test_private_text_is_not_in_repr_and_exception_is_fixed(self):
        value='합성 비공개 본문 표식';command=C(A.SET_QUESTION,text=value);snapshot=self.apply(command)
        self.assertNotIn(value,repr(command));self.assertNotIn(value,repr(snapshot));self.assertNotIn(value,repr(snapshot.question))
        with self.assertRaisesRegex(ManualInputDenied,'^manual_input_unavailable$'):self.apply(C(A.SET_QUESTION,text=value))
    def test_different_session_workflows_cannot_be_combined(self):
        other=EngineSession('other-synthetic',SimulationRegistry());flow=ExperienceInterview(other,encoder=unavailable,validator=unavailable)
        self.addCleanup(flow.close)
        with self.assertRaises(ManualInputDenied):ManualInputEditor(self.p,flow)
    def test_manual_speech_reaches_actual_validated_card_with_manual_display(self):
        fx=presentation_fixtures.MaterialPresentationTests();fx.setUp()
        try:
            interview=ExperienceInterview(fx.session,encoder=unavailable,validator=unavailable)
            editor=ManualInputEditor(fx.flow,interview)
            editor.apply(C(A.PUT_SPEECH,'manual',text='합성 배터리 충전 발표'),fx.session.snapshot(),fx.token(),user_confirmed=True)
            self.assertEqual(fx.provider.calls,0);fx.session.resume()
            ticket=fx.flow.prepare('manual-card','배터리',difficulty='easy')
            self.assertEqual(fx.flow.run(ticket,fx.token()).status,'completed')
            card=PresentationCardProjector(fx.flow).project(fx.flow.drafts()[0],fx.token())
            self.assertEqual(card.transcript_evidence[0].origin,'manual_confirmed')
            self.assertIn('직접 입력 · 사용자 확인 · 녹음 아님',_presentation(card)[1])
            self.assertIsNone(card.transcript_evidence[0].segment_start_sample)
        finally:fx.tearDown();fx.doCleanups()
    def test_question_edit_revokes_actual_prior_direction_until_confirm_and_reselect(self):
        fx=interview_fixtures.ExperienceInterviewTests();fx.setUp()
        try:
            _,experience=fx.seed();ticket=fx.ticket();self.assertEqual(fx.flow.run(ticket,fx.token()).status,'completed')
            p=MaterialPresentation(fx.session,encoder=unavailable,validator=unavailable);editor=ManualInputEditor(p,fx.flow)
            editor.apply(C(A.SET_QUESTION,expected_revision=1,text='수정한 합성 경험 질문'),fx.session.snapshot(),fx.token(),user_confirmed=True)
            self.assertFalse(fx.flow.drafts());self.assertEqual(fx.provider.calls,1)
            editor.apply(C(A.CONFIRM_QUESTION,expected_revision=2),fx.session.snapshot(),fx.token(),user_confirmed=True)
            fx.session.resume()
            with self.assertRaises(interview_fixtures.InterviewDenied):fx.ticket('after-edit')
            fx.flow.select_experiences(((experience.experience_id,experience.revision),),user_confirmed=True);fx.session.resume()
            self.assertEqual(fx.flow.run(fx.ticket('after-edit'),fx.token()).status,'completed')
        finally:fx.tearDown();fx.doCleanups()


if __name__=='__main__':unittest.main()
