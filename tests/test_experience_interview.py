from dataclasses import replace
import json
from pathlib import Path
import sys
from threading import Event,Thread
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'scripts'))
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.experience_interview import ExperienceInterview,InterviewDenied
from backend.livecue.domain.engines import LLMEngine,LLMSettings,STTSettings
from backend.livecue.domain.experiences import RegisteredFact,STARSection,ExperienceDenied
from backend.livecue.providers.contracts import Cancellation
from experience_contract_v2 import encode,validate
from synthetic_interview import SyntheticInterviewProvider


class ExperienceInterviewTests(unittest.TestCase):
    def new_flow(self,engine=LLMEngine.LLAMA_CPP_GEMMA):
        p=SyntheticInterviewProvider(engine);s=EngineSession('synthetic-session',SimulationRegistry(llm=(p,)))
        f=ExperienceInterview(s,encoder=encode,validator=validate);self.addCleanup(f.close);return f,s,p
    def setUp(self):
        self.flow,self.session,self.provider=self.new_flow();self.network=[]
        def deny(*a,**k):self.network.append(True);raise AssertionError('Network forbidden')
        for target in ['socket.create_connection','socket.socket.connect','socket.socket.connect_ex','socket.getaddrinfo']:
            p=patch(target,side_effect=deny);p.start();self.addCleanup(p.stop)
    def tearDown(self):self.assertEqual(self.network,[])
    def seed(self,f=None,s=None):
        f=f or self.flow;s=s or self.session
        q=f.set_question('검증 작업 경험을 설명해 주세요.')
        text='합성😀 점검 3개를 수행했다. 미등록 메모 표식.';end=text.index('.')+1
        facts=(RegisteredFact('action',STARSection.ACTION,0,end,('testing',)),)
        e=f.put_experience('experience-1',text,facts)
        f.confirm_experience(e.experience_id,e.revision,user_confirmed=True)
        f.select_experiences(((e.experience_id,e.revision),),user_confirmed=True)
        f.confirm_question(q.revision,user_confirmed=True);s.resume();return q,e
    def token(self):return Cancellation(time.monotonic()+20,time.monotonic)
    def ticket(self,id='r1',f=None):return (f or self.flow).prepare(id,required_tags=('testing',))
    def test_registered_facts_only_direction_with_missing_star_and_exact_positions(self):
        _,e=self.seed();ticket=self.ticket();result=self.flow.run(ticket,self.token())
        self.assertEqual(result.status,'completed');draft,=self.flow.drafts();card=json.loads(draft.body)
        self.assertTrue(draft.review_required);self.assertEqual(card['experiences'][0]['missing_sections'],['result','situation','task'])
        self.assertEqual(draft.facts[0].quote,e.quote('action'));self.assertNotIn(e.text,repr(draft));self.assertNotIn(e.text,repr(ticket))
        payload=json.dumps(self.provider.payloads[0],ensure_ascii=False)
        self.assertNotIn('미등록 메모 표식',payload);self.assertNotIn('"text": "'+e.text,payload)
    def test_question_confirmation_is_separate_and_required_before_admission(self):
        q,e=self.seed();self.flow.revoke_question();self.session.resume()
        with self.assertRaises(InterviewDenied):self.ticket()
        with self.assertRaises(InterviewDenied):self.flow.confirm_question(q.revision)
        self.assertEqual(self.provider.calls,0)
    def test_no_experience_or_unconfirmed_selection_calls_no_fake(self):
        q=self.flow.set_question('합성 질문');self.flow.confirm_question(q.revision,user_confirmed=True);self.session.resume()
        with self.assertRaises(InterviewDenied):self.flow.prepare('r')
        e=self.flow.put_experience('e','합성 행동',(RegisteredFact('a',STARSection.ACTION,0,5),))
        with self.assertRaises(ExperienceDenied):self.flow.select_experiences((('e',e.revision),),user_confirmed=True)
        self.assertEqual(self.provider.calls,0)
    def test_missing_required_tags_and_invalid_tags_block_before_provider(self):
        self.seed()
        for tags in [('unregistered',),('testing','testing'),('UPPER',),['testing']]:
            with self.assertRaises(InterviewDenied):self.flow.prepare('r',required_tags=tags)
        self.assertEqual(self.provider.calls,0)
    def test_unselected_experience_is_never_in_payload(self):
        q,e=self.seed()
        other=self.flow.put_experience('not-selected','합성 비선택 표식',(RegisteredFact('a',STARSection.ACTION,0,8),))
        self.flow.confirm_experience(other.experience_id,other.revision,user_confirmed=True)
        self.flow.select_experiences(((e.experience_id,e.revision),),user_confirmed=True);self.session.resume()
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'completed')
        self.assertNotIn('합성 비선택 표식',json.dumps(self.provider.payloads[0],ensure_ascii=False))
    def test_wrong_fact_section_new_text_numbers_and_identity_are_rejected(self):
        mutations=[lambda v:v['star'][0]['items'][0].update(fact_id='invented-99'),
            lambda v:v['star'][0]['items'][0].update(section='result'),lambda v:v.update(text='매출 99억 원을 올렸다.'),
            lambda v:v['star'][0]['items'][0].update(text='새 성과'),lambda v:v.update(session_id='wrong'),
            lambda v:v['star'][0].update(revision=999)]
        for mutation in mutations:
            f,s,p=self.new_flow();self.seed(f,s);p.mutate=mutation
            self.assertEqual(f.run(self.ticket(f=f),self.token()).status,'rejected');self.assertEqual(f.drafts(),())
    def test_copied_and_other_flow_ticket_with_same_ids_denied(self):
        self.seed();ticket=self.ticket();f,s,p=self.new_flow();self.seed(f,s)
        for flow,value in [(self.flow,replace(ticket)),(f,ticket)]:
            with self.assertRaises(InterviewDenied):flow.run(value,self.token())
        self.assertEqual(self.provider.calls,0);self.assertEqual(p.calls,0)
    def test_ticket_consumption_and_bounds_before_call(self):
        self.seed();ticket=self.ticket();self.flow.run(ticket,self.token())
        with self.assertRaises(InterviewDenied):self.flow.run(ticket,self.token())
        with self.assertRaises(InterviewDenied):self.ticket()
        with patch.object(ExperienceInterview,'MAX_TICKETS',1):
            with self.assertRaises(InterviewDenied):self.ticket('other')
        with patch.object(ExperienceInterview,'MAX_DRAFTS',1):
            next_ticket=self.ticket('next')
            with self.assertRaises(InterviewDenied):self.flow.run(next_ticket,self.token())
        self.assertEqual(self.provider.calls,1)
    def test_question_edit_requires_reconfirmation_reselection_and_revokes_ticket(self):
        q,e=self.seed();ticket=self.ticket();new=self.flow.set_question('다른 합성 질문',expected_revision=q.revision)
        self.assertFalse(new.confirmed);self.assertTrue(self.session.snapshot().paused)
        with self.assertRaises(InterviewDenied):self.flow.run(ticket,self.token())
        self.flow.confirm_question(new.revision,user_confirmed=True);self.session.resume()
        with self.assertRaises(InterviewDenied):self.ticket('new')
        self.flow.select_experiences(((e.experience_id,e.revision),),user_confirmed=True);self.session.resume()
        self.assertEqual(self.flow.run(self.ticket('new'),self.token()).status,'completed')
    def test_experience_edit_confirmation_revoke_delete_and_selection_clear_revoke_ticket(self):
        for action in ['edit','revoke','delete','deselect']:
            f,s,p=self.new_flow();_,e=self.seed(f,s);ticket=self.ticket(f=f)
            if action=='edit':f.put_experience(e.experience_id,e.text,e.facts,expected_revision=e.revision)
            elif action=='revoke':f.revoke_experience(e.experience_id,e.revision)
            elif action=='delete':f.delete_experience(e.experience_id,expected_revision=e.revision)
            else:f.select_experiences((),user_confirmed=True)
            with self.assertRaises(InterviewDenied):f.run(ticket,self.token())
            self.assertEqual(p.calls,0)
    def test_generation_inflight_question_revoke_cancels_fake_result(self):
        self.seed();self.provider.before_return=lambda _:self.flow.revoke_question()
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'discarded');self.assertEqual(self.flow.drafts(),())
    def test_config_context_pause_stop_after_validation_never_commits(self):
        for action in ['stt','llm','context','pause','stop']:
            f,s,_=self.new_flow();self.seed(f,s);original=f._validate
            def invalidate(ticket,raw):
                value=original(ticket,raw);state=s.snapshot()
                if action=='stt':s.update_stt(STTSettings(device='CPU'),expected_revision=state.config_revision)
                elif action=='llm':s.update_llm(LLMSettings(device='CPU'),expected_revision=state.config_revision)
                elif action=='context':s.update_context(expected_revision=state.context_revision)
                else:getattr(s,action)()
                return value
            f._validate=invalidate
            self.assertEqual(f.run(self.ticket(f=f),self.token()).status,'discarded');self.assertEqual(f._drafts,[])
    def test_cancel_before_and_after_response_no_result(self):
        self.seed();ticket=self.ticket();token=self.token();token.cancel()
        with self.assertRaises(InterviewDenied):self.flow.run(ticket,token)
        self.assertEqual(self.provider.calls,0)
        token=self.token();self.provider.before_return=lambda _:token.cancel()
        self.assertEqual(self.flow.run(ticket,token).status,'discarded');self.assertEqual(self.flow.drafts(),())
    def test_model_clarification_has_no_direction_card(self):
        self.seed()
        self.provider.mutate=lambda v:v.update(decision='clarify',star=[],limitations=['missing_experience_facts'])
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'clarify');self.assertEqual(self.flow.drafts(),())
    def test_late_clarification_is_discarded_when_question_changes(self):
        self.seed();self.provider.mutate=lambda v:v.update(decision='clarify',star=[],limitations=['missing_experience_facts'])
        original=self.flow._validate
        def stale(ticket,raw):self.flow.revoke_question();return original(ticket,raw)
        self.flow._validate=stale
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'discarded')
    def test_final_session_fence_checks_again(self):
        self.seed();original=self.session.commit_if_current
        def stop(*args):self.session.stop();return original(*args)
        with patch.object(self.session,'commit_if_current',side_effect=stop):
            self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'discarded')
        self.assertEqual(self.flow._drafts,[])
    def test_failed_update_preserves_context_and_ready_ticket(self):
        q,e=self.seed();ticket=self.ticket();before=self.session.snapshot()
        with self.assertRaises(InterviewDenied):self.flow.set_question('新合成',expected_revision=True)
        with self.assertRaises(ExperienceDenied):self.flow.put_experience(e.experience_id,'새 합성',expected_revision=999)
        self.assertEqual(self.session.snapshot(),before)
        self.assertEqual(self.flow.run(ticket,self.token()).status,'completed')
    def test_cloud_without_gate_never_admits_fake(self):
        f,s,p=self.new_flow(LLMEngine.GEMINI);self.seed(f,s)
        s.update_llm(LLMSettings(LLMEngine.GEMINI,'synthetic','synthetic','cloud'),expected_revision=s.snapshot().config_revision);s.resume()
        self.assertEqual(f.run(self.ticket(f=f),self.token()).status,'denied');self.assertEqual(p.calls,0)
    def test_concurrent_experience_revoke_during_validator_discards_without_deadlock(self):
        _,e=self.seed();ticket=self.ticket();entered=Event();release=Event();results=[];original=self.flow._validate
        def blocked(value,raw):
            output=original(value,raw);entered.set()
            if not release.wait(3):raise RuntimeError('Synthetic timeout')
            return output
        self.flow._validate=blocked;thread=Thread(target=lambda:results.append(self.flow.run(ticket,self.token())));thread.start()
        try:self.assertTrue(entered.wait(2));self.flow.revoke_experience(e.experience_id,e.revision)
        finally:release.set();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertEqual(results[0].status,'discarded');self.assertEqual(self.flow.drafts(),())
    def test_concurrent_question_edit_during_encoder_prevents_admission(self):
        q,_=self.seed();ticket=self.ticket();entered=Event();release=Event();results=[];original=self.flow._encode
        def blocked(value):
            entered.set()
            if not release.wait(3):raise RuntimeError('Synthetic timeout')
            return original(value)
        self.flow._encode=blocked;thread=Thread(target=lambda:results.append(self.flow.run(ticket,self.token())));thread.start()
        try:self.assertTrue(entered.wait(2));self.flow.set_question('다른 합성 질문',expected_revision=q.revision)
        finally:release.set();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertEqual(results[0].status,'discarded');self.assertEqual(self.provider.calls,0)
    def test_body_free_encoding_error_is_sanitized(self):
        self.seed()
        def fail(_):raise ValueError('합성 비공개 메모')
        self.flow._encode=fail;result=self.flow.run(self.ticket(),self.token())
        self.assertEqual(result.code,'interview_encoding_failed');self.assertNotIn('비공개',repr(result));self.assertEqual(self.provider.calls,0)
    def test_model_must_include_required_tag_facts_not_just_action(self):
        q=self.flow.set_question('합성 검증 질문');text='합성 행동. 합성 결과.';split=text.index('.')+1
        facts=(RegisteredFact('a',STARSection.ACTION,0,split),RegisteredFact('r',STARSection.RESULT,split+1,len(text),('testing',)))
        e=self.flow.put_experience('e',text,facts);self.flow.confirm_experience('e',e.revision,user_confirmed=True)
        self.flow.select_experiences((('e',e.revision),),user_confirmed=True);self.flow.confirm_question(q.revision,user_confirmed=True);self.session.resume()
        self.provider.mutate=lambda v:v['star'][0].update(items=v['star'][0]['items'][:1])
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'rejected');self.assertEqual(self.flow.drafts(),())
    def test_all_selected_experience_groups_required(self):
        _,e=self.seed();e2=self.flow.put_experience('experience-2','두 번째 합성 행동',(RegisteredFact('a2',STARSection.ACTION,0,10,('testing',)),))
        self.flow.confirm_experience(e2.experience_id,e2.revision,user_confirmed=True)
        self.flow.select_experiences(((e.experience_id,e.revision),(e2.experience_id,e2.revision)),user_confirmed=True);self.session.resume()
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'completed');self.assertEqual(len(self.flow.drafts()[0].facts),2)
        self.provider.mutate=lambda v:v.update(star=v['star'][:1])
        self.assertEqual(self.flow.run(self.ticket('r2'),self.token()).status,'rejected')
    def test_final_append_and_question_revocation_serialize_then_clear(self):
        self.seed();ticket=self.ticket();entered=Event();release=Event();attempt=Event();done=Event();results=[];errors=[]
        class BlockingOutbox(list):
            def append(self,draft):
                entered.set()
                if not release.wait(3):raise RuntimeError('Synthetic timeout')
                super().append(draft)
        self.flow._drafts=BlockingOutbox()
        run=Thread(target=lambda:results.append(self.flow.run(ticket,self.token())))
        def revoke():
            attempt.set()
            try:self.flow.revoke_question()
            except Exception as exc:errors.append(type(exc).__name__)
            finally:done.set()
        mutation=Thread(target=revoke);run.start()
        try:
            self.assertTrue(entered.wait(2));mutation.start();self.assertTrue(attempt.wait(2));self.assertFalse(done.wait(.03))
        finally:
            release.set();run.join(3)
            if mutation.ident is not None:mutation.join(3)
        self.assertFalse(run.is_alive());self.assertFalse(mutation.is_alive());self.assertEqual(errors,[])
        self.assertEqual(results[0].status,'completed');self.assertTrue(done.is_set());self.assertEqual(self.flow.drafts(),())


if __name__=='__main__':unittest.main()
