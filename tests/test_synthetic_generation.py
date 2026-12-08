from dataclasses import replace
import json
from threading import Event,Thread
import time
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.presentation_contract import encode as pe,validate as pv
from backend.livecue.application.interview_contract import encode as ie,validate as iv
from backend.livecue.application.synthetic_generation import (SyntheticGeneration,SyntheticGenerationDenied,
    GenerationCommand as C,GenerationMode as M)
from backend.livecue.application.manual_speech import admit_manual_speech
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.domain.engines import LLMEngine,LLMSettings
from backend.livecue.domain.materials import TextFormat
from backend.livecue.domain.experiences import RegisteredFact,STARSection
from backend.livecue.providers.contracts import Cancellation,TranscriptEvent
from backend.livecue.providers.synthetic_grounded import SyntheticGroundedProvider


class SyntheticGenerationTests(unittest.TestCase):
    def setUp(self):
        self.provider=SyntheticGroundedProvider();self.session=EngineSession('synthetic-generation',SimulationRegistry(llm=(self.provider,)))
        self.p=MaterialPresentation(self.session,encoder=pe,validator=pv);self.i=ExperienceInterview(self.session,encoder=ie,validator=iv)
        self.service=SyntheticGeneration(self.p,self.i,self.provider,synthetic_mode=True)
        self.addCleanup(self.p.close);self.addCleanup(self.i.close)
    def token(self):return Cancellation(time.monotonic()+5,time.monotonic)
    def speech(self,text='합성 배터리 충전 조건을 발표합니다.'):
        admit_manual_speech(self.p,expected=self.session.snapshot(),cancellation=self.token(),segment_id='s',revision=1,
            text=text,user_confirmed=True)
        self.session.resume()
    def seed_interview(self):
        q=self.i.set_question('합성 점검 경험의 본인 행동을 설명해 주세요.')
        text='합성 점검 3개를 직접 수행했다. 미등록 메모 표식.';end=text.index('.')+1
        e=self.i.put_experience('experience',text,(RegisteredFact('action',STARSection.ACTION,0,end),))
        self.i.confirm_experience(e.experience_id,e.revision,user_confirmed=True)
        self.i.confirm_question(q.revision,user_confirmed=True)
        self.i.select_experiences(((e.experience_id,e.revision),),user_confirmed=True);self.session.resume();return e
    def run_command(self,command=None,**changes):
        values=dict(expected=self.session.snapshot(),cancellation=self.token(),user_confirmed=True);values.update(changes)
        return self.service.run(command or C(M.PRESENTATION,'배터리','medium'),**values)
    def test_explicit_composition_and_canonical_validators_required(self):
        with self.assertRaises(SyntheticGenerationDenied):SyntheticGeneration(self.p,self.i,self.provider)
        with self.assertRaises(SyntheticGenerationDenied):SyntheticGeneration(self.p,self.i,SyntheticGroundedProvider(),synthetic_mode=True)
        bad=MaterialPresentation(self.session,encoder=pe,validator=lambda *a:None);self.addCleanup(bad.close)
        with self.assertRaises(SyntheticGenerationDenied):SyntheticGeneration(bad,self.i,self.provider,synthetic_mode=True)
        self.assertEqual(self.provider.calls,0)
    def test_paused_and_unconfirmed_user_action_never_start_provider(self):
        with self.assertRaises(SyntheticGenerationDenied):self.run_command()
        self.speech()
        with self.assertRaises(SyntheticGenerationDenied):self.run_command(user_confirmed=False)
        self.assertEqual(self.provider.calls,0)
    def test_no_confirmed_speech_cannot_generate_from_material_only(self):
        doc=self.p.put_material('ref',TextFormat.DIRECT,'합성 배터리 자료')
        self.p.select_materials(((doc.document_id,doc.revision),),user_confirmed=True);self.session.resume()
        with self.assertRaises(SyntheticGenerationDenied):self.run_command()
        self.assertEqual(self.provider.calls,0)
    def test_all_three_difficulties_reach_actual_validated_manual_evidence_cards(self):
        self.speech()
        for difficulty in ('easy','medium','hard'):
            result=self.run_command(C(M.PRESENTATION,'배터리',difficulty));self.assertEqual(result.status,'completed')
            card=PresentationCardProjector(self.p).project(self.p.drafts()[0],self.token())
            self.assertEqual(card.difficulty,difficulty);self.assertEqual(card.transcript_evidence[0].origin,'manual_confirmed')
            self.assertIn('합성 예시:',card.text);self.assertEqual(card.limitations,('related_reference_missing',))
        self.assertEqual(self.provider.calls,3);self.assertFalse(hasattr(self.provider,'payloads'))
    def test_only_selected_reference_with_exact_quote_enters_card(self):
        doc=self.p.put_material('ref',TextFormat.DIRECT,'합성 배터리 충전 조건은 30분이다.')
        self.p.put_material('unselected',TextFormat.DIRECT,'비선택 합성 배터리 비밀 표식')
        self.p.select_materials(((doc.document_id,doc.revision),),user_confirmed=True);self.speech()
        self.assertEqual(self.run_command().status,'completed')
        card=PresentationCardProjector(self.p).project(self.p.drafts()[0],self.token())
        self.assertEqual(len(card.reference_evidence),1);self.assertEqual(card.reference_evidence[0].document_id,'ref')
        self.assertNotIn('비선택 합성',repr(card));self.assertEqual(card.reference_evidence[0].quote,doc.text)
    def test_long_speech_quote_stays_within_card_bound(self):
        text='합성 발언 '+('한글 배터리 조건을 설명합니다. '*100)
        self.speech(text[:2000]);self.assertEqual(self.run_command().status,'completed')
        card=PresentationCardProjector(self.p).project(self.p.drafts()[0],self.token())
        self.assertLessEqual(len(card.transcript_evidence[0].quote),400)
        self.assertIn(card.transcript_evidence[0].quote,text)
    def test_interview_requires_question_confirmation_and_experience_choice(self):
        q=self.i.set_question('합성 질문');self.session.resume()
        with self.assertRaises(SyntheticGenerationDenied):self.run_command(C(M.INTERVIEW))
        self.i.confirm_question(q.revision,user_confirmed=True);self.session.resume()
        with self.assertRaises(SyntheticGenerationDenied):self.run_command(C(M.INTERVIEW))
        self.assertEqual(self.provider.calls,0)
    def test_interview_card_uses_registered_facts_and_keeps_notes_out_of_payload(self):
        e=self.seed_interview();seen=[];render=self.provider._render
        def inspect(data):seen.append(json.dumps(data,ensure_ascii=False));return render(data)
        with patch.object(self.provider,'_render',side_effect=inspect):self.assertEqual(self.run_command(C(M.INTERVIEW)).status,'completed')
        card=InterviewCardProjector(self.i).project(self.i.drafts()[0],self.token())
        self.assertEqual(card.experiences[0].facts[0].text,e.quote('action'));self.assertNotIn('미등록 메모',seen[0])
        self.assertTrue(card.experiences[0].missing_sections)
    def test_action_registered_after_eight_other_facts_is_still_included(self):
        q=self.i.set_question('합성 질문');text=' '.join('fact'+str(i) for i in range(10));facts=[]
        for index in range(10):
            value='fact'+str(index);start=text.index(value)
            facts.append(RegisteredFact('f'+str(index),STARSection.ACTION if index==9 else STARSection.SITUATION,start,start+len(value)))
        e=self.i.put_experience('e',text,tuple(facts));self.i.confirm_experience('e',1,user_confirmed=True)
        self.i.confirm_question(q.revision,user_confirmed=True);self.i.select_experiences((('e',1),),user_confirmed=True);self.session.resume()
        self.assertEqual(self.run_command(C(M.INTERVIEW)).status,'completed')
        card=InterviewCardProjector(self.i).project(self.i.drafts()[0],self.token())
        self.assertEqual(len(card.experiences[0].facts),8)
        self.assertIn('f9',[f.fact_id for f in card.experiences[0].facts])
    def test_latest_replaces_old_outbox_beyond_previous_sixteen_draft_limit(self):
        self.speech();old=None
        for _ in range(18):
            self.assertEqual(self.run_command().status,'completed')
            self.assertEqual(len(self.p._drafts),1);self.assertEqual(len(self.p._tickets),1);self.assertEqual(len(self.p._used),1)
            if old is None:old=self.p._drafts[0]
        with self.assertRaises(ValueError):PresentationCardProjector(self.p).project(old,self.token())
        self.assertEqual(len(self.session._seen),18)
    def test_cloud_selection_does_not_call_fake_or_fall_back(self):
        self.speech();self.session.update_llm(LLMSettings(LLMEngine.GEMINI,'synthetic-gemini','revision','cloud'),expected_revision=1)
        self.session.resume()
        with self.assertRaises(SyntheticGenerationDenied):self.run_command()
        self.assertEqual(self.provider.calls,0);self.assertFalse(self.p._drafts)
    def test_stale_cancelled_or_stopped_snapshot_cannot_generate(self):
        self.speech();state=self.session.snapshot();token=self.token();token.cancel()
        for expected,cancel in ((replace(state,epoch=state.epoch-1),self.token()),(state,token)):
            with self.assertRaises(SyntheticGenerationDenied):self.run_command(expected=expected,cancellation=cancel)
        self.session.stop()
        with self.assertRaises(SyntheticGenerationDenied):self.run_command(expected=state)
        self.assertEqual(self.provider.calls,0)
    def test_wrong_command_fields_and_bounds_are_rejected_without_provider_calls(self):
        self.speech()
        for command in (C('presentation','합성','easy'),C(M.PRESENTATION,'합성','unknown'),C(M.PRESENTATION,'가'*257,'easy'),
                C(M.PRESENTATION,'\ud800','easy'),C(M.INTERVIEW,'unexpected'),C(M.INTERVIEW,difficulty='none')):
            with self.assertRaises(SyntheticGenerationDenied):self.run_command(command)
        self.assertEqual(self.provider.calls,0)
    def test_malformed_or_invented_grounding_response_is_not_published(self):
        self.speech()
        for raw in ('{bad',json.dumps({'synthetic':'untrusted'})):
            with patch.object(self.provider,'_render',return_value=raw):self.assertNotEqual(self.run_command().status,'completed')
            self.assertFalse(self.p._drafts);self.assertFalse(self.p._tickets);self.assertFalse(self.p._used)
    def test_provider_failure_has_fixed_code_and_no_private_exception_text(self):
        self.speech()
        with patch.object(self.provider,'_render',side_effect=RuntimeError('synthetic-private-sentinel')):
            result=self.run_command();self.assertEqual(result.status,'error');self.assertNotIn('sentinel',repr(result))
        self.assertFalse(self.p._drafts);self.assertFalse(self.p._tickets)
    def delayed(self,change):
        self.speech();entered=Event();release=Event();render=self.provider._render;results=[];expected=self.session.snapshot();token=self.token()
        def block(data):entered.set();release.wait(2);return render(data)
        def run():
            try:results.append(self.service.run(C(M.PRESENTATION,'배터리','hard'),expected,token,user_confirmed=True))
            except SyntheticGenerationDenied:results.append('denied')
        with patch.object(self.provider,'_render',side_effect=block):
            thread=Thread(target=run);thread.start()
            try:self.assertTrue(entered.wait(1));change(token)
            finally:release.set();thread.join(2)
        self.assertFalse(thread.is_alive());self.assertFalse(self.p._drafts);self.assertFalse(self.p._tickets)
        self.assertTrue(results and (results[0]=='denied' or results[0].status!='completed'))
    def test_stop_while_provider_is_delayed_discards_late_result(self):self.delayed(lambda token:self.session.stop())
    def test_cross_mode_question_edit_discards_delayed_presentation(self):self.delayed(lambda token:self.i.set_question('다른 합성 질문'))
    def test_cancellation_discards_delayed_result_even_without_session_change(self):self.delayed(lambda token:token.cancel())
    def test_one_service_execution_at_a_time_without_pending_queue(self):
        def change(token):
            with self.assertRaises(SyntheticGenerationDenied):self.run_command()
            token.cancel()
        self.delayed(change);self.assertEqual(self.provider.calls,1)
    def test_cancellation_after_workflow_commit_removes_unannounced_draft(self):
        self.speech();token=self.token();run=self.p.run
        def cancel_after(*args,**kwargs):result=run(*args,**kwargs);token.cancel();return result
        with patch.object(self.p,'run',side_effect=cancel_after):
            with self.assertRaises(SyntheticGenerationDenied):self.run_command(cancellation=token)
        self.assertFalse(self.p._drafts);self.assertFalse(self.p._tickets)
    def test_legacy_and_canonical_imports_share_contract_type_and_function_identity(self):
        import llm_contract,material_contract_v2,experience_contract_v2
        from backend.livecue.domain import generation_contract
        self.assertIs(llm_contract.Request,generation_contract.Request)
        self.assertIs(llm_contract.validate_output,generation_contract.validate_output)
        self.assertIs(material_contract_v2.encode,pe);self.assertIs(experience_contract_v2.validate,iv)


    def test_unpublished_cleanup_requires_exact_owned_result_not_copied_metadata(self):
        self.speech();result=self.run_command()
        self.assertFalse(self.service._discard_unpublished(replace(result)))
        self.assertEqual(len(self.p._drafts),1)
        self.assertTrue(self.service._discard_unpublished(result));self.assertFalse(self.p._drafts);self.assertFalse(self.p._tickets)
    def test_old_result_cleanup_cannot_remove_new_regeneration(self):
        self.speech();old=self.run_command();new=self.run_command()
        self.assertFalse(self.service._discard_unpublished(old))
        self.assertEqual(self.p._drafts[0].identity.request_id,new.request_id)


if __name__=='__main__':unittest.main()
