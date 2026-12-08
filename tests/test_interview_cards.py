from dataclasses import FrozenInstanceError,replace
import json
from threading import Event,Thread
import unittest
from unittest.mock import patch

import test_experience_interview as fixtures
from backend.livecue.application.interview_cards import InterviewCardProjector,InterviewCardDenied
from backend.livecue.application.experience_interview import InterviewDenied,ReviewedInterview
from backend.livecue.domain.experiences import RegisteredFact,STARSection


class InterviewCardTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.ExperienceInterviewTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.projector=InterviewCardProjector(self.fx.flow);self.provider_count=None;self.question=None;self.experience=None
    def tearDown(self):
        self.fx.tearDown()
        if self.provider_count is not None:self.assertEqual(self.fx.provider.calls,self.provider_count)
    def draft(self,seed=True):
        if seed:self.question,self.experience=self.fx.seed()
        result=self.fx.flow.run(self.fx.ticket(),self.fx.token());self.assertEqual(result.status,'completed')
        self.provider_count=self.fx.provider.calls;return self.fx.flow.drafts()[-1]
    def project(self,draft,token=None):return self.projector.project(draft,token or self.fx.token())
    def test_owned_current_card_uses_only_registered_fact_excerpts(self):
        draft=self.draft();card=self.project(draft);group=card.experiences[0];fact=group.facts[0]
        self.assertEqual(card.question_text,self.question.text);self.assertEqual(card.question_revision,self.question.revision)
        self.assertTrue(card.review_required);self.assertEqual(card.render_mode,'plain_text')
        self.assertEqual((group.experience_id,group.revision,group.content_sha256),
            (self.experience.experience_id,self.experience.revision,self.experience.content_sha256))
        self.assertEqual(fact.text,self.experience.text[fact.start_char:fact.end_char]);self.assertEqual(fact.tags,('testing',))
        self.assertNotIn('미등록 메모 표식',fact.text);self.assertEqual(fact.offset_unit,'unicode_codepoint')
    def test_missing_star_sections_are_not_invented(self):
        card=self.project(self.draft());group=card.experiences[0]
        self.assertEqual(group.missing_sections,(STARSection.SITUATION,STARSection.TASK,STARSection.RESULT))
        self.assertEqual(tuple(fact.section for fact in group.facts),(STARSection.ACTION,))
        self.assertFalse(hasattr(card,'answer_text'))
    def test_full_star_is_sorted_by_framework_not_model_order(self):
        q=self.fx.flow.set_question('합성 작업 경험을 설명해 주세요.')
        text='합성 상황. 합성 과제. 합성 행동. 합성 결과. 미등록 표식.'
        phrases={STARSection.SITUATION:'합성 상황.',STARSection.TASK:'합성 과제.',STARSection.ACTION:'합성 행동.',STARSection.RESULT:'합성 결과.'}
        facts=tuple(RegisteredFact(section.value,section,text.index(phrases[section]),text.index(phrases[section])+len(phrases[section]),('testing',))
            for section in reversed(tuple(STARSection)))
        e=self.fx.flow.put_experience('e',text,facts);self.fx.flow.confirm_experience('e',e.revision,user_confirmed=True)
        self.fx.flow.select_experiences((('e',e.revision),),user_confirmed=True)
        self.fx.flow.confirm_question(q.revision,user_confirmed=True);self.fx.session.resume()
        group=self.project(self.draft(False)).experiences[0]
        self.assertEqual(tuple(fact.section for fact in group.facts),tuple(STARSection));self.assertEqual(group.missing_sections,())
    def test_multiple_selected_experiences_remain_separate(self):
        self.question,self.experience=self.fx.seed()
        e=self.fx.flow.put_experience('experience-2','두번째 합성 점검.',(RegisteredFact('a',STARSection.ACTION,0,10,('testing',)),))
        self.fx.flow.confirm_experience(e.experience_id,e.revision,user_confirmed=True)
        self.fx.flow.select_experiences(((self.experience.experience_id,self.experience.revision),(e.experience_id,e.revision)),user_confirmed=True)
        self.fx.session.resume();card=self.project(self.draft(False))
        self.assertEqual({group.experience_id for group in card.experiences},{'experience-1','experience-2'})
        for group in card.experiences:
            source=self.fx.flow.get_experience(group.experience_id)
            for fact in group.facts:self.assertEqual(source.text[fact.start_char:fact.end_char],fact.text)
    def test_copied_and_foreign_same_id_drafts_are_not_owned(self):
        draft=self.draft()
        with self.assertRaises(InterviewCardDenied):self.project(replace(draft))
        other,session,_=self.fx.new_flow();self.fx.seed(other,session)
        with self.assertRaises(InterviewCardDenied):InterviewCardProjector(other).project(draft,self.fx.token())
    def test_question_edit_and_confirmation_revoke_remove_old_review(self):
        draft=self.draft();self.fx.flow.revoke_question()
        with self.assertRaises(InterviewCardDenied):self.project(draft)
        self.fx.flow.confirm_question(self.question.revision,user_confirmed=True);self.fx.session.resume()
        with self.assertRaises(InterviewCardDenied):self.project(draft)
    def test_question_text_change_requires_new_review(self):
        draft=self.draft();self.fx.flow.set_question('다른 합성 질문',expected_revision=self.question.revision)
        with self.assertRaises(InterviewCardDenied):self.project(draft)
    def test_experience_edit_removes_old_fact_authority(self):
        draft=self.draft();e=self.experience
        self.fx.flow.put_experience(e.experience_id,e.text,e.facts,expected_revision=e.revision)
        with self.assertRaises(InterviewCardDenied):self.project(draft)
    def test_confirmation_revoke_and_reconfirm_do_not_restore_old_review(self):
        draft=self.draft();e=self.experience;self.fx.flow.revoke_experience(e.experience_id,e.revision)
        with self.assertRaises(InterviewCardDenied):self.project(draft)
        self.fx.flow.confirm_experience(e.experience_id,e.revision,user_confirmed=True)
        self.fx.flow.select_experiences(((e.experience_id,e.revision),),user_confirmed=True);self.fx.session.resume()
        with self.assertRaises(InterviewCardDenied):self.project(draft)
    def test_delete_recreate_same_id_cannot_reuse_review(self):
        draft=self.draft();e=self.experience;self.fx.flow.delete_experience(e.experience_id,expected_revision=e.revision)
        new=self.fx.flow.put_experience(e.experience_id,e.text,e.facts)
        self.fx.flow.confirm_experience(new.experience_id,new.revision,user_confirmed=True)
        self.fx.flow.select_experiences(((new.experience_id,new.revision),),user_confirmed=True);self.fx.session.resume()
        with self.assertRaises(InterviewCardDenied):self.project(draft)
    def test_selection_change_invalidates_review(self):
        draft=self.draft();self.fx.flow.select_experiences((),user_confirmed=True)
        with self.assertRaises(InterviewCardDenied):self.project(draft)
    def test_pause_resume_and_terminal_stop_do_not_restore_review(self):
        draft=self.draft();self.fx.session.pause()
        with self.assertRaises(InterviewCardDenied):self.project(draft)
        self.fx.session.resume()
        with self.assertRaises(InterviewCardDenied):self.project(draft)
        self.fx.session.stop()
        with self.assertRaises(InterviewCardDenied):self.project(draft)
    def test_initial_and_final_cancellation_return_no_card(self):
        draft=self.draft();cancel=self.fx.token();cancel.cancel()
        with self.assertRaises(InterviewCardDenied):self.project(draft,cancel)
        token=self.fx.token();original=self.fx.session.commit_if_current
        def cancelled(*args):token.cancel();return original(*args)
        with patch.object(self.fx.session,'commit_if_current',side_effect=cancelled):
            with self.assertRaises(InterviewCardDenied):self.project(draft,token)
    def test_final_context_change_returns_no_card(self):
        draft=self.draft();original=self.fx.session.commit_if_current
        def changed(*args):self.fx.session.update_context(expected_revision=self.fx.session.snapshot().context_revision);return original(*args)
        with patch.object(self.fx.session,'commit_if_current',side_effect=changed):
            with self.assertRaises(InterviewCardDenied):self.project(draft)
    def test_reentrant_fact_revoke_during_projection_returns_no_card(self):
        draft=self.draft();original=self.projector._project
        def revoked(*args):
            card=original(*args);self.fx.flow.revoke_experience(self.experience.experience_id,self.experience.revision);return card
        with patch.object(self.projector,'_project',side_effect=revoked):
            with self.assertRaises(InterviewCardDenied):self.project(draft)
    def test_emoji_offsets_are_codepoints_and_unregistered_notes_not_exposed(self):
        card=self.project(self.draft());fact=card.experiences[0].facts[0]
        self.assertIn('😀',fact.text);self.assertEqual(len(fact.text),fact.end_char-fact.start_char)
        self.assertNotEqual(len(fact.text.encode('utf-8')),fact.end_char-fact.start_char)
        self.assertNotIn('미등록',fact.text);self.assertNotIn('미등록',repr(card))
    def test_card_fact_text_is_plain_and_repr_hides_private_fields(self):
        draft=self.draft();card=self.project(draft);fact=card.experiences[0].facts[0]
        self.assertNotIn(card.question_text,repr(card));self.assertNotIn(fact.text,repr(fact));self.assertEqual(card.render_mode,'plain_text')
        with self.assertRaises(FrozenInstanceError):fact.text='허구'
    def test_malformed_body_unknown_keys_and_freeform_answer_are_rejected(self):
        draft=self.draft();original=draft.body;body=json.loads(original)
        try:
            for changes in ({'answer_text':'매출 99억'},{'mode':'presentation'},{'config_revision':True},
                            {'review_required':False},{'experiences':[]}):
                object.__setattr__(draft,'body',json.dumps({**body,**changes},ensure_ascii=False))
                with self.assertRaises(InterviewCardDenied):self.project(draft)
        finally:object.__setattr__(draft,'body',original)
    def test_wrong_fact_text_section_revision_positions_and_locator_are_rejected(self):
        draft=self.draft();original=draft.body
        changes=({'text':'허구의 성과 99억'},{'section':'result'},{'fact_id':'invented'},{'revision':999},
            {'start':True},{'end':999},{'locator':'invented'},{'offset_unit':'utf8_bytes'})
        try:
            for change in changes:
                body=json.loads(original);body['experiences'][0]['items'][0].update(change)
                object.__setattr__(draft,'body',json.dumps(body,ensure_ascii=False))
                with self.assertRaises(InterviewCardDenied):self.project(draft)
        finally:object.__setattr__(draft,'body',original)
    def test_duplicate_groups_facts_and_false_missing_sections_are_rejected(self):
        draft=self.draft();original=draft.body
        try:
            for kind in ('group','fact','missing'):
                body=json.loads(original);group=body['experiences'][0]
                if kind=='group':body['experiences'].append(group)
                elif kind=='fact':group['items'].append(group['items'][0])
                else:group['missing_sections']=[]
                object.__setattr__(draft,'body',json.dumps(body,ensure_ascii=False))
                with self.assertRaises(InterviewCardDenied):self.project(draft)
        finally:object.__setattr__(draft,'body',original)
    def test_corrupt_registered_fact_use_is_rechecked_by_workflow_fence(self):
        draft=self.draft();original=draft.facts
        object.__setattr__(draft,'facts',(replace(original[0],quote='허구'),))
        try:
            with self.assertRaises(InterviewCardDenied):self.project(draft)
        finally:object.__setattr__(draft,'facts',original)
    def test_duplicate_json_depth_size_and_surrogate_are_rejected(self):
        draft=self.draft();original=draft.body
        try:
            for body in ('{"mode":"interview","mode":"interview"}','['*7+'0'+']'*7,'x'*16385,'\ud800'):
                object.__setattr__(draft,'body',body)
                with self.assertRaises(InterviewCardDenied) as caught:self.project(draft)
                self.assertEqual(str(caught.exception),'interview_card_unavailable')
        finally:object.__setattr__(draft,'body',original)
    def test_wrong_types_and_unowned_review_never_invoke_consumer(self):
        with self.assertRaises(InterviewCardDenied):InterviewCardProjector(object())
        draft=self.draft()
        with self.assertRaises(InterviewCardDenied):self.projector.project(draft,None)
        called=[]
        with self.assertRaises(InterviewDenied):self.fx.flow.with_current_review(replace(draft),self.fx.token(),lambda *args:called.append(True))
        self.assertEqual(called,[])
    def test_model_clarification_does_not_create_direction_card(self):
        self.fx.seed();self.fx.provider.mutate=lambda body:body.update(decision='clarify',star=[],limitations=['missing_experience_facts'])
        ticket=self.fx.ticket();self.assertEqual(self.fx.flow.run(ticket,self.fx.token()).status,'clarify')
        self.provider_count=self.fx.provider.calls;self.assertEqual(self.fx.flow.drafts(),())
        with self.assertRaises(InterviewCardDenied):self.project(ReviewedInterview(ticket.identity,'{}',()))
    def test_concurrent_revoke_waits_then_returned_card_is_only_historical(self):
        draft=self.draft();entered=Event();release=Event();revoked=Event();cards=[];errors=[];original=self.projector._project
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        def project():
            try:cards.append(self.project(draft))
            except Exception as exc:errors.append(type(exc).__name__)
        def revoke():
            self.fx.flow.revoke_experience(self.experience.experience_id,self.experience.revision);revoked.set()
        with patch.object(self.projector,'_project',side_effect=blocked):
            worker=Thread(target=project);worker.start();revoker=None
            try:
                self.assertTrue(entered.wait(2));revoker=Thread(target=revoke);revoker.start();self.assertFalse(revoked.wait(.03));release.set()
            finally:
                release.set();worker.join(4)
                if revoker is not None:revoker.join(4)
        self.assertFalse(worker.is_alive());self.assertFalse(revoker.is_alive());self.assertEqual(errors,[])
        self.assertEqual(len(cards),1);self.assertTrue(revoked.is_set())
        with self.assertRaises(InterviewCardDenied):self.project(draft)


if __name__=='__main__':unittest.main()
