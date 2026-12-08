from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import unittest
from unittest.mock import patch

import test_material_presentation as presentation_fixtures
import test_experience_interview as interview_fixtures
from backend.livecue.application.review_card_channel import LocalReviewCardChannel,ReviewCardChannelDenied
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.application.desktop_status import DesktopStatusChannel
from backend.livecue.application.session_control_mailbox import SessionControlMailbox
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl


class ReviewCardChannelTests(unittest.TestCase):
    def setUp(self):
        self.fx=presentation_fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.doc=self.fx.seed();self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed')
        self.draft=self.fx.flow.drafts()[0];self.provider_count=self.fx.provider.calls
        self.clock=[100.0];self.status_clock=[100.0];self.commands=SessionControlMailbox(self.fx.session)
        self.status=DesktopStatusChannel(self.fx.session,self.commands,clock=lambda:self.status_clock[0])
        self.projector=PresentationCardProjector(self.fx.flow)
        self.channel=LocalReviewCardChannel(self.projector,self.status,clock=lambda:self.clock[0]);self.addCleanup(self.channel.close)
        self.executor=ThreadPoolExecutor(max_workers=1);self.addCleanup(self.executor.shutdown)
    def tearDown(self):self.fx.tearDown();self.assertEqual(self.fx.provider.calls,self.provider_count)
    def execute(self,call,*args,**kwargs):return self.executor.submit(call,*args,**kwargs).result(4)
    def publish(self,draft=None,token=None):return self.execute(self.channel.publish_review,draft or self.draft,token or self.fx.token())
    def prime(self):self.execute(self.status.publish_current);self.publish();return self.channel.read()
    def assert_hidden(self):
        view=self.channel.read();self.assertFalse(view.fresh);self.assertIsNone(view.card)

    def test_default_empty_and_current_owned_publication(self):
        self.assert_hidden();view=self.prime();self.assertTrue(view.fresh);self.assertEqual(view.mode,'presentation')
        self.assertEqual(view.card.identity,self.draft.identity);self.assertTrue(view.card.review_required)
    def test_constructor_requires_exact_projector_and_same_actual_status_session(self):
        with self.assertRaises(ReviewCardChannelDenied):LocalReviewCardChannel(object(),self.status)
        other=EngineSession('synthetic-session',SimulationRegistry());self.addCleanup(other.stop)
        commands=SessionControlMailbox(other);status=DesktopStatusChannel(other,commands)
        with self.assertRaises(ReviewCardChannelDenied):LocalReviewCardChannel(self.projector,status)
        for age in (True,0,.01,31,float('nan')):
            with self.assertRaises(ReviewCardChannelDenied):LocalReviewCardChannel(self.projector,self.status,max_age=age)
    def test_gui_cannot_publish_and_rejection_does_not_call_backend(self):
        self.prime()
        with patch.object(self.fx.flow,'with_current_review',side_effect=AssertionError('GUI backend')) as consume:
            with self.assertRaises(ReviewCardChannelDenied):self.channel.publish_review(self.draft,self.fx.token())
            self.assertEqual(consume.call_count,0);self.assertTrue(self.channel.read().fresh)
    def test_gui_read_clear_and_close_do_not_query_workflow_or_session(self):
        self.prime()
        with (patch.object(self.fx.session,'snapshot',side_effect=AssertionError('GUI backend')),
                patch.object(self.fx.flow,'with_current_review',side_effect=AssertionError('GUI backend')),
                patch.object(self.projector,'_project',side_effect=AssertionError('GUI projection'))):
            self.assertTrue(self.channel.read().fresh);self.channel.clear();self.assert_hidden();self.channel.close();self.assert_hidden()
    def test_card_does_not_count_as_current_session_status(self):
        self.publish();self.assert_hidden()
        self.execute(self.status.publish_current);self.assertTrue(self.channel.read().fresh)
    def test_card_age_and_backwards_clock_hide_body(self):
        self.prime();self.clock[0]=104;self.assert_hidden();self.assertEqual(self.channel.read().reason,'expired')
        self.clock[0]=99;self.assert_hidden();self.assertEqual(self.channel.read().reason,'clock_unavailable')
    def test_stale_session_status_hides_body_even_when_card_cache_is_young(self):
        self.prime();self.status_clock[0]=104;self.assert_hidden()
    def test_stop_request_immediately_hides_without_backend_processing(self):
        self.prime();self.commands.submit(SessionControl.STOP,self.status.read().stop_expected,user_confirmed=True)
        self.assert_hidden();self.assertEqual(self.channel.read().reason,'stop_requested')
        self.assertFalse(self.fx.session.snapshot().closed)
    def test_new_session_revision_hides_previous_cached_card(self):
        self.prime();self.execute(self.fx.session.update_context,expected_revision=self.fx.session.snapshot().context_revision)
        self.execute(self.status.publish_current);self.assert_hidden()
    def test_stale_owned_review_publication_is_rejected_and_old_cache_dropped(self):
        self.prime();self.fx.flow.put_material('doc-1',self.doc.format,self.doc.text,expected_revision=self.doc.revision)
        with self.assertRaises(ReviewCardChannelDenied):self.publish()
        self.assert_hidden();self.assertEqual(self.channel.read().reason,'publication_rejected')
    def test_copied_review_rejected_and_explicit_fresh_retry_can_recover(self):
        self.prime()
        with self.assertRaises(ReviewCardChannelDenied):self.publish(replace(self.draft))
        self.assert_hidden();self.publish();self.assertTrue(self.channel.read().fresh)
    def test_latest_one_replaces_previous_without_an_unbounded_queue(self):
        first=self.prime();self.fx.provider.mutate=lambda body:body.update(text='두번째 합성 질문입니다.')
        ticket=self.fx.flow.prepare('r2','배터리 충전',difficulty='medium')
        self.assertEqual(self.fx.flow.run(ticket,self.fx.token()).status,'completed');self.provider_count=self.fx.provider.calls
        draft=self.fx.flow.drafts()[-1];self.publish(draft);view=self.channel.read()
        self.assertGreater(view.sequence,first.sequence);self.assertEqual(view.card.identity.request_id,'r2')
        self.assertEqual(view.card.text,'두번째 합성 질문입니다.');self.assertEqual(len(self.channel._entry),2)
    def test_clear_cancels_inflight_publication_without_waiting_for_workflow(self):
        self.prime();entered=Event();release=Event();original=self.projector._project
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        with patch.object(self.projector,'_project',side_effect=blocked):
            future=self.executor.submit(self.channel.publish_review,self.draft,self.fx.token())
            try:
                self.assertTrue(entered.wait(2));self.channel.clear();self.assert_hidden();self.assertFalse(release.is_set())
            finally:release.set()
            with self.assertRaises(ReviewCardChannelDenied):future.result(4)
        self.assert_hidden();self.assertEqual(self.channel.read().reason,'cleared')
    def test_close_cancels_inflight_publication_and_is_terminal(self):
        self.prime();entered=Event();release=Event();original=self.projector._project
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        with patch.object(self.projector,'_project',side_effect=blocked):
            future=self.executor.submit(self.channel.publish_review,self.draft,self.fx.token())
            try:self.assertTrue(entered.wait(2));self.channel.close()
            finally:release.set()
            with self.assertRaises(ReviewCardChannelDenied):future.result(4)
        with self.assertRaises(ReviewCardChannelDenied):self.publish()
        self.assert_hidden()
    def test_publisher_is_one_actual_worker_thread(self):
        self.prime()
        with ThreadPoolExecutor(max_workers=1) as foreign:
            with self.assertRaises(ReviewCardChannelDenied):foreign.submit(self.channel.publish_review,self.draft,self.fx.token()).result(4)
        self.assertTrue(self.channel.read().fresh)
    def test_cancelled_publication_drops_body(self):
        self.prime();token=self.fx.token();token.cancel()
        with self.assertRaises(ReviewCardChannelDenied):self.publish(token=token)
        self.assert_hidden()
    def test_final_cancellation_after_projection_prevents_cache_commit(self):
        self.prime();token=self.fx.token();original=self.fx.session.commit_if_current
        def cancelled(*args):token.cancel();return original(*args)
        with patch.object(self.fx.session,'commit_if_current',side_effect=cancelled):
            with self.assertRaises(ReviewCardChannelDenied):self.publish(token=token)
        self.assert_hidden()
    def test_unexpected_projection_exception_is_sanitized_and_cache_dropped(self):
        self.prime()
        with patch.object(self.projector,'_project',side_effect=SystemExit('synthetic private text')):
            with self.assertRaises(ReviewCardChannelDenied) as caught:self.publish()
        self.assertEqual(str(caught.exception),'review_card_channel_unavailable');self.assert_hidden()
    def test_invalid_projector_output_cannot_bypass_review_or_plain_text(self):
        card=self.prime().card
        for value in (None,replace(card,review_required=False),replace(card,render_mode='html')):
            with patch.object(self.projector,'_project',return_value=value):
                with self.assertRaises(ReviewCardChannelDenied):self.publish()
            self.assert_hidden()
    def test_invalid_clock_hides_cache_and_bad_publication_is_rejected(self):
        self.prime();self.clock[0]=float('nan');self.assert_hidden()
        with self.assertRaises(ReviewCardChannelDenied):self.publish()
        self.assert_hidden()
    def test_sequence_capacity_fails_closed_without_overflow(self):
        self.channel.MAX_SEQUENCE=1;self.prime()
        with self.assertRaises(ReviewCardChannelDenied):self.publish()
        self.assert_hidden();self.assertEqual(self.channel.read().sequence,1)
    def test_view_repr_does_not_contain_question_or_quote(self):
        view=self.prime();self.assertNotIn(view.card.text,repr(view))
        self.assertNotIn(view.card.reference_evidence[0].quote,repr(view))
    def test_interview_mode_uses_same_current_owned_cache_contract(self):
        other=interview_fixtures.ExperienceInterviewTests();other.setUp();self.addCleanup(other.doCleanups)
        other.seed();self.assertEqual(other.flow.run(other.ticket(),other.token()).status,'completed');draft=other.flow.drafts()[0]
        commands=SessionControlMailbox(other.session);status=DesktopStatusChannel(other.session,commands,clock=lambda:100.0)
        channel=LocalReviewCardChannel(InterviewCardProjector(other.flow),status,clock=lambda:100.0);self.addCleanup(channel.close)
        self.execute(status.publish_current);self.execute(channel.publish_review,draft,other.token());view=channel.read()
        self.assertTrue(view.fresh);self.assertEqual(view.mode,'interview');self.assertEqual(view.card.experiences[0].facts[0].section.value,'action')
        self.assertEqual(other.provider.calls,1);other.tearDown()


if __name__=='__main__':unittest.main()
