from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import unittest
from unittest.mock import patch

import test_material_presentation as presentation_fixtures
import test_experience_interview as interview_fixtures
from apps.windows.livecue_desktop.view_text import build_desktop_text
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.application.review_card_channel import LocalReviewCardView
from backend.livecue.application.desktop_controller import DesktopControllerView,WorkerPhase
from backend.livecue.application.desktop_status import DesktopStatusChannel,SessionPhase
from backend.livecue.application.session_control_mailbox import SessionControlMailbox
from backend.livecue.domain.engines import LLMSettings,LLMEngine


class DesktopViewTextTests(unittest.TestCase):
    def setUp(self):
        self.fx=presentation_fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.seed();self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed')
        self.executor=ThreadPoolExecutor(max_workers=1);self.addCleanup(self.executor.shutdown)
        self.card=self.executor.submit(PresentationCardProjector(self.fx.flow).project,self.fx.flow.drafts()[0],self.fx.token()).result(4)
        self.view=self.make_view(self.fx.session,self.card,'presentation');self.calls=self.fx.provider.calls
    def tearDown(self):self.fx.tearDown();self.assertEqual(self.fx.provider.calls,self.calls)
    def make_view(self,session,card,mode):
        commands=SessionControlMailbox(session);channel=DesktopStatusChannel(session,commands)
        self.executor.submit(channel.publish_current).result(4)
        return DesktopControllerView(channel.read(),WorkerPhase.RUNNING,True,False,
            review_cards=(LocalReviewCardView(1,True,'current',mode,card),))
    def render(self,card=None,view=None):
        value=view or self.view
        if card is not None:value=replace(value,review_cards=(replace(value.review_cards[0],card=card),))
        return build_desktop_text(value)
    def assert_hidden(self,view):
        result=self.render(view=view)
        self.assertTrue(all(not c.dismiss_enabled and c.dismiss_identity is None and self.card.text not in c.body for c in result.cards))
        return result

    def test_presentation_shows_separate_speech_and_reference_with_exact_quotes(self):
        result=self.render();card=result.cards[0]
        self.assertEqual(card.title,'발표 질문 · 어려움');self.assertIn(self.card.text,card.body)
        self.assertLess(card.body.index('발언 근거'),card.body.index('자료 근거'))
        self.assertIn(self.card.transcript_evidence[0].quote,card.body);self.assertIn(self.card.reference_evidence[0].quote,card.body)
        self.assertIn('doc-1 · 1~1행',card.body);self.assertTrue(card.dismiss_enabled);self.assertEqual(card.dismiss_identity,self.card.identity)
    def test_difficulty_labels_are_korean(self):
        for difficulty,label in [('easy','쉬움'),('medium','보통'),('hard','어려움')]:
            self.assertEqual(self.render(card=replace(self.card,difficulty=difficulty)).cards[0].title,'발표 질문 · '+label)
    def test_missing_reference_is_explicit(self):
        card=self.render(card=replace(self.card,reference_evidence=(),limitations=('related_reference_missing',))).cards[0]
        self.assertIn('관련 자료 근거 없음',card.body);self.assertIn('발언 근거',card.body)
    def test_no_timestamp_does_not_invent_zero_seconds(self):
        body=self.render().cards[0].body;self.assertIn('구간 시각 정보 없음',body);self.assertNotIn('구간 약 0.00',body)
    def test_segment_time_is_labeled_as_segment_not_quote_alignment(self):
        evidence=replace(self.card.transcript_evidence[0],segment_start_sample=16000,segment_end_sample=32000)
        body=self.render(card=replace(self.card,transcript_evidence=(evidence,))).cards[0].body
        self.assertIn('구간 약 1.00~2.00초',body)
    def test_ambiguous_speech_quote_is_marked(self):
        evidence=replace(self.card.transcript_evidence[0],quote_position_ambiguous=True,start_char=None,end_char=None)
        self.assertIn('인용 위치 모호',self.render(card=replace(self.card,transcript_evidence=(evidence,))).cards[0].body)
    def test_stale_status_hides_even_if_cached_card_claims_fresh(self):
        self.assert_hidden(replace(self.view,status=replace(self.view.status,fresh=False,expected=None)))
    def test_stale_card_body_is_never_copied_to_display(self):
        self.assert_hidden(replace(self.view,review_cards=(replace(self.view.review_cards[0],fresh=False),)))
    def test_pause_or_stop_request_hides_body_and_disables_dismiss(self):
        for status in (replace(self.view.status,stop_requested=True),replace(self.view.status,phase=SessionPhase.PAUSED),
                replace(self.view.status,phase=SessionPhase.CLOSED)):
            self.assert_hidden(replace(self.view,status=status))
    def test_worker_failure_exit_or_dead_thread_hides_cards(self):
        for view in (replace(self.view,worker_phase=WorkerPhase.FAILED,error_code='private marker'),
                replace(self.view,worker_phase=WorkerPhase.EXITED),replace(self.view,worker_alive=False)):
            result=self.assert_hidden(view);self.assertNotIn('private',repr(result));self.assertNotIn('private',result.error_text)
    def test_revision_mismatch_hides_late_card(self):
        card=replace(self.card,identity=replace(self.card.identity,epoch=self.card.identity.epoch+1))
        result=self.render(card=card);self.assertFalse(result.cards[0].dismiss_enabled);self.assertNotIn(self.card.text,result.cards[0].body)
    def test_unverified_review_html_mode_or_wrong_typed_card_stays_hidden(self):
        for card in (replace(self.card,review_required=False),replace(self.card,render_mode='html'),{'text':self.card.text}):
            result=self.render(card=card);self.assertTrue(all(self.card.text not in c.body for c in result.cards))
    def test_html_like_question_is_literal_plain_text_for_future_plain_widget(self):
        text='<b>합성 질문</b><script>never-execute()</script>'
        self.assertIn(text,self.render(card=replace(self.card,text=text)).cards[0].body)
    def test_runtime_activity_is_unavailable_not_inferred_from_synthetic_data(self):
        result=self.render();self.assertEqual(len(result.activity_lines),4)
        self.assertTrue(all('확인 불가' in line for line in result.activity_lines));self.assertNotIn('녹음 중',str(result))
    def test_cloud_setting_does_not_become_cloud_transmission_activity(self):
        status=replace(self.view.status,configured_llm=LLMSettings(provider=LLMEngine.GEMINI,model='synthetic-model',device='cloud'))
        result=self.render(view=replace(self.view,status=status));self.assertIn('Gemini LLM',result.llm_setting)
        self.assertIn('외부 LLM 전송: 확인 불가',result.activity_lines);self.assertIn('로컬 Whisper',result.stt_setting)
    def test_pause_resume_stop_button_hints_follow_current_worker_state(self):
        result=self.render();self.assertTrue(result.pause_enabled);self.assertFalse(result.resume_enabled);self.assertTrue(result.stop_enabled)
        state=replace(self.view.status.expected,paused=True)
        status=replace(self.view.status,phase=SessionPhase.PAUSED,expected=state)
        result=self.render(view=replace(self.view,status=status));self.assertTrue(result.resume_enabled);self.assertFalse(result.pause_enabled)
    def test_starting_worker_can_request_stop_but_has_no_current_card_actions(self):
        result=self.render(view=replace(self.view,worker_phase=WorkerPhase.STARTING,status=replace(self.view.status,controls_enabled=False)))
        self.assertTrue(result.stop_enabled);self.assertFalse(result.pause_enabled);self.assertFalse(result.cards[0].dismiss_enabled)
    def test_unconfirmed_cleanup_is_distinct_from_clean_exit(self):
        view=replace(self.view,worker_phase=WorkerPhase.EXITED,worker_alive=False,review_cleanup_confirmed=False)
        self.assertIn('확인하지 못했습니다',self.render(view=view).error_text)
    def test_duplicate_modes_and_oversized_or_unknown_input_fail_without_body(self):
        for view in (None,{},replace(self.view,review_cards=self.view.review_cards*2),
                replace(self.view,review_cards=(replace(self.view.review_cards[0],mode='unknown'),))):
            result=build_desktop_text(view);self.assertEqual(result.cards,());self.assertFalse(result.pause_enabled)
        result=self.render(card=replace(self.card,text='합성'*1000));self.assertEqual(result.cards,())
    def test_empty_speech_evidence_and_invalid_source_position_fail_closed(self):
        result=self.render(card=replace(self.card,transcript_evidence=()));self.assertEqual(result.cards,())
        evidence=replace(self.card.reference_evidence[0],line_start=0)
        self.assertEqual(self.render(card=replace(self.card,reference_evidence=(evidence,))).cards,())
    def test_display_mapping_never_queries_backend(self):
        with (patch.object(self.fx.session,'snapshot',side_effect=AssertionError('GUI backend query')),
                patch.object(self.fx.flow,'drafts',side_effect=AssertionError('GUI outbox query')),
                patch.object(self.fx.flow,'with_current_review',side_effect=AssertionError('GUI source consumption'))):
            self.assertTrue(self.render().cards[0].dismiss_enabled)
    def test_display_repr_omits_question_quotes_and_action_identity(self):
        result=self.render();self.assertNotIn(self.card.text,repr(result));self.assertNotIn(self.card.text,repr(result.cards[0]))
        self.assertNotIn(self.card.identity.request_id,repr(result.cards[0]))
    def test_interview_uses_registered_star_facts_and_explicit_missing_sections(self):
        other=interview_fixtures.ExperienceInterviewTests();other.setUp();self.addCleanup(other.doCleanups);other.seed()
        self.assertEqual(other.flow.run(other.ticket(),other.token()).status,'completed')
        card=self.executor.submit(InterviewCardProjector(other.flow).project,other.flow.drafts()[0],other.token()).result(4)
        result=self.render(view=self.make_view(other.session,card,'interview'));body=result.cards[0].body
        self.assertIn(card.question_text,body);self.assertIn('본인 행동',body);self.assertIn(card.experiences[0].facts[0].text,body)
        self.assertIn('보완 필요: 상황 · 과제 · 결과',body);self.assertNotIn('미등록 메모 표식',body)
        self.assertEqual(other.provider.calls,1);other.tearDown()


if __name__=='__main__':unittest.main()
