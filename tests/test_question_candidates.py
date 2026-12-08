from dataclasses import replace
from pathlib import Path
import sys
import time
import unittest

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'scripts'))
from backend.livecue.application.question_candidates import RULE_VERSION,detect_final_question,apply_question_candidate
from backend.livecue.application.experience_interview import ExperienceInterview,InterviewDenied
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.domain.experiences import RegisteredFact,STARSection
from backend.livecue.providers.contracts import TranscriptEvent,Cancellation
from experience_contract_v2 import encode,validate
from synthetic_interview import SyntheticInterviewProvider


class QuestionCandidateTests(unittest.TestCase):
    def event(self,text='합성 경험을 설명해 주세요.'):return TranscriptEvent('synthetic-segment',1,text)
    def test_question_mark_endings_requests_are_unconfirmed_exact_spans(self):
        for text in ['왜 선택했나요?','어떻게 했습니까','경험을 설명해 주세요.','지원 동기를 말씀해 주십시오.','어떤가요？']:
            event=self.event(text);result=detect_final_question(event);self.assertEqual(result.status,'candidate')
            c=result.candidate;self.assertTrue(c.confirmation_required);self.assertEqual(event.text[c.start:c.end],c.text)
            self.assertNotIn(c.text,repr(c));self.assertNotIn(c.text,repr(result))
    def test_partial_invalid_revision_unicode_and_type_are_not_candidates(self):
        event=self.event()
        self.assertEqual(detect_final_question(replace(event,is_final=False)).status,'ignored')
        for value in [replace(event,revision=True),replace(event,text='\ud800'),replace(event,is_final=1),{},replace(event,segment_id='../path')]:
            self.assertEqual(detect_final_question(value).status,'hold')
    def test_long_input_is_held_without_truncation_or_invented_final(self):
        self.assertEqual(detect_final_question(self.event('가'*1001+'?')).status,'hold')
    def test_no_match_does_not_claim_semantic_nonquestion(self):
        result=detect_final_question(self.event('합성 안내입니다.'))
        self.assertEqual((result.status,result.code),('not_detected','no_rule_match'));self.assertIsNone(result.candidate)
    def test_v2_general_request_blurred_endings_and_rule_version(self):
        self.assertEqual(RULE_VERSION,'korean-question-rules-v5')
        cases=[
            ('핵심 경험을 간단히 알려주세요','explicit_request'),
            ('강점을 편하게 얘기해 줄래요','explicit_request'),
            ('배포는 직접 하셨고','blurred_question_ending'),
            ('자동화를 직접 하셨다는 거죠','blurred_question_ending'),
            ('테스트는 단위 중심이었나요 아니면','blurred_question_ending'),
            ('장애 원인은 어떤 식으로','blurred_question_ending'),
            ('핵심 역할은 무엇입니까','korean_question_ending'),
        ]
        for text,reason in cases:
            event=self.event(text);result=detect_final_question(event)
            self.assertEqual(result.status,'candidate',text);c=result.candidate
            self.assertEqual(c.reason,reason,text);self.assertEqual(c.rule_version,RULE_VERSION)
            self.assertTrue(c.confirmation_required);self.assertEqual((c.start,c.end,c.text),(0,len(text),text))
        result=detect_final_question(self.event('사례를 공유해 주실 수 있나요'))
        self.assertEqual(result.status,'candidate')
        for text in ['마이크로서비스 구조는 어떻게 구성하셨습니까','마이크를 어떻게 설정하셨나요','화면 공유 기능은 어떻게 구현하셨나요']:
            self.assertEqual(detect_final_question(self.event(text)).status,'candidate',text)
    def test_v2_clarification_and_technical_checks_are_not_content_questions(self):
        for text in [
            '제가 이 질문을 다시 여쭤봐도 괜찮을까요',
            '마이크 소리가 잘 들리나요',
            '이 부분은 설명해 드려도 될까요',
            '화면 공유가 잘 보이시나요',
            '혹시 제가 질문을 잘못 이해했을까요',
            '저는 배포를 직접 했고',
            '그렇게 했죠',
            '이해했습니다',
        ]:
            result=detect_final_question(self.event(text))
            self.assertEqual((result.status,result.code),('not_detected','no_rule_match'),text)
            self.assertIsNone(result.candidate)
    def test_nonbmp_and_newline_positions_remain_original(self):
        event=self.event('합성😀\r\n경험을 설명해 주세요.');candidate=detect_final_question(event).candidate
        self.assertEqual((candidate.start,candidate.end),(0,len(event.text)));self.assertEqual(candidate.text,event.text)
    def setup_flow(self):
        p=SyntheticInterviewProvider();s=EngineSession('synthetic-session',SimulationRegistry(llm=(p,)))
        f=ExperienceInterview(s,encoder=encode,validator=validate);self.addCleanup(f.close)
        e=f.put_experience('e','합성 점검',(RegisteredFact('a',STARSection.ACTION,0,5),))
        f.confirm_experience('e',e.revision,user_confirmed=True);return f,s,p,e
    def test_proposal_does_not_confirm_select_resume_or_call_provider(self):
        f,s,p,e=self.setup_flow();event=self.event();candidate=detect_final_question(event).candidate
        question=apply_question_candidate(f,event,candidate);self.assertFalse(question.confirmed);self.assertTrue(s.snapshot().paused)
        s.resume()
        with self.assertRaises(InterviewDenied):f.prepare('r')
        self.assertEqual(p.calls,0)
        f.confirm_question(question.revision,user_confirmed=True);f.select_experiences((('e',e.revision),),user_confirmed=True);s.resume()
        token=Cancellation(time.monotonic()+10,time.monotonic)
        self.assertEqual(f.run(f.prepare('r'),token).status,'completed');self.assertEqual(p.calls,1)
    def test_changed_revision_text_span_or_confirmation_flag_denied(self):
        f,_,p,_=self.setup_flow();event=self.event();c=detect_final_question(event).candidate
        for modified in [replace(c,source_revision=2),replace(c,text='새 질문'),replace(c,end=3),replace(c,confirmation_required=False)]:
            with self.assertRaises(InterviewDenied):apply_question_candidate(f,event,modified)
        with self.assertRaises(InterviewDenied):apply_question_candidate(f,replace(event,revision=2),c)
        self.assertEqual(p.calls,0)
    def test_false_positive_can_be_revoked_or_edited_without_automatic_generation(self):
        f,s,p,_=self.setup_flow();event=self.event('그 일을 누가 잊겠습니까?');c=detect_final_question(event).candidate
        q=apply_question_candidate(f,event,c);f.revoke_question()
        edited=f.set_question('사용자가 수정한 합성 질문',expected_revision=q.revision)
        self.assertFalse(edited.confirmed);self.assertTrue(s.snapshot().paused);self.assertEqual(p.calls,0)


if __name__=='__main__':unittest.main()
