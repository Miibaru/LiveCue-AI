from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event,current_thread
import time
import unittest
import json
from unittest.mock import patch

import test_material_presentation as presentation_fixtures
import test_experience_interview as interview_fixtures
from backend.livecue.application.desktop_controller import DesktopController,DesktopControllerDenied,WorkerPhase
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.engine_session import SessionControl


class DesktopReviewDismissTests(unittest.TestCase):
    def setUp(self):
        self.fx=presentation_fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.seed();self.generate('first');self.projector=PresentationCardProjector(self.fx.flow)
        self.controller=DesktopController(self.fx.session,publish_interval=.05,review_projectors=(self.projector,))
        self.controllers=[self.controller];self.executor=ThreadPoolExecutor(max_workers=1);self.addCleanup(self.cleanup)
        self.controller.start();self.fresh()
    def cleanup(self):
        for c in self.controllers:
            c._status._session.stop()
            if c._thread is not None and c._thread.is_alive():c._thread.join(3)
            if c._thread is not None:self.assertFalse(c._thread.is_alive())
        self.executor.shutdown()
    def tearDown(self):self.fx.tearDown()
    def generate(self,id):
        self.assertEqual(self.fx.flow.run(self.fx.ticket(id),self.fx.token()).status,'completed')
        return self.fx.flow.drafts()[-1]
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            value=predicate()
            if value:return value
            time.sleep(.002)
        self.fail('Synthetic desktop dismiss timeout')
    def fresh(self,c=None):
        c=c or self.controller
        return self.until(lambda:(v if (v:=c.read().review_cards[0]).fresh else None))
    def post(self,identity=None,c=None,mode='presentation'):
        c=c or self.controller
        return c.post_review_dismiss(mode,identity or self.fresh(c).card.identity,user_confirmed=True)
    def results(self,c=None):return self.until((c or self.controller).drain_review_dismiss_results)
    def ticks(self,count=3):
        seq=self.controller.read().status.sequence;self.until(lambda:self.controller.read().status.sequence>=seq+count)
    @contextmanager
    def blocked_worker(self,c=None):
        c=c or self.controller;entered=Event();release=Event();original=c._execute_review_dismissals
        def blocked():
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original()
        with patch.object(c,'_execute_review_dismissals',side_effect=blocked):
            c._wake.set();self.assertTrue(entered.wait(2))
            try:yield
            finally:release.set()

    def test_current_display_dismisses_actual_source_and_returns_metadata_only(self):
        identity=self.fresh().card.identity;calls=self.fx.provider.calls;ticket=self.post(identity)
        result,=self.results();self.assertIs(result.ticket,ticket);self.assertEqual(result.status,'completed')
        self.assertEqual(result.code,'review_dismiss_applied');self.assertEqual(self.fx.flow.drafts(),())
        self.assertFalse(hasattr(result,'identity'));self.assertNotIn(identity.request_id,repr(result))
        self.assertEqual(self.fx.provider.calls,calls)
    def test_gui_admission_read_and_drain_do_not_call_workflow_or_session(self):
        caller=current_thread();original=self.fx.flow.dismiss_review;threads=[]
        def remove(*args,**kwargs):threads.append(current_thread());return original(*args,**kwargs)
        snapshot=self.fx.session.snapshot;drafts=self.fx.flow.drafts
        def snapshot_worker():
            if current_thread() is caller:raise AssertionError('GUI session query')
            return snapshot()
        def drafts_worker():
            if current_thread() is caller:raise AssertionError('GUI source query')
            return drafts()
        with (patch.object(self.fx.session,'snapshot',side_effect=snapshot_worker),
                patch.object(self.fx.flow,'drafts',side_effect=drafts_worker),
                patch.object(self.fx.flow,'dismiss_review',side_effect=remove)):
            self.post();self.controller.read();self.results()
        self.assertEqual(threads,[self.controller._thread])
    def test_explicit_confirmation_required_before_cache_invalidation(self):
        identity=self.fresh().card.identity
        for value in (False,None,1,'true'):
            with self.assertRaises(DesktopControllerDenied):self.controller.post_review_dismiss('presentation',identity,user_confirmed=value)
        self.assertTrue(self.fresh().fresh);self.assertEqual(self.controller._dismiss_sequence,0)
    def test_wrong_mode_type_identity_or_other_session_rejected(self):
        identity=self.fresh().card.identity
        for mode,value in [('interview',identity),('other',identity),(False,identity),('presentation',None),
                ('presentation',replace(identity,session_id='foreign')),('presentation',replace(identity,request_id='foreign'))]:
            with self.assertRaises(DesktopControllerDenied):self.controller.post_review_dismiss(mode,value,user_confirmed=True)
        self.assertEqual(self.controller._dismiss_sequence,0)
    def test_pending_request_hides_immediately_and_duplicate_cannot_queue(self):
        identity=self.fresh().card.identity
        with self.blocked_worker():
            self.post(identity);self.assertIsNone(self.controller.read().review_cards[0].card)
            with self.assertRaises(DesktopControllerDenied):self.post(identity)
            self.assertEqual(len(self.controller._dismiss_queue),1)
        self.assertEqual(self.results()[0].status,'completed')
    def test_pending_stop_discards_request_without_source_removal(self):
        identity=self.fresh().card.identity
        with self.blocked_worker():
            ticket=self.post(identity);self.controller.post(SessionControl.STOP,user_confirmed=True)
            result,=self.controller.drain_review_dismiss_results()
            self.assertIs(result.ticket,ticket);self.assertEqual((result.status,result.code),('discarded','superseded_by_control'))
            self.assertEqual(len(self.controller._dismiss_queue),0)
        self.assertTrue(self.executor.submit(self.controller.wait_stopped,3).result(4))
        self.assertTrue(any(d.identity==identity for d in self.fx.flow._drafts))
    def test_pending_pause_supersedes_without_automatic_retry(self):
        identity=self.fresh().card.identity
        with self.blocked_worker():
            self.post(identity);self.controller.post(SessionControl.PAUSE,user_confirmed=True)
        self.assertEqual(self.results()[0].status,'discarded');self.ticks()
        self.assertTrue(any(d.identity==identity for d in self.fx.flow._drafts))
    def test_new_latest_before_execution_rejects_old_request_and_preserves_both(self):
        old=self.fresh().card.identity
        with self.blocked_worker():self.post(old);new=self.generate('next')
        self.assertEqual(self.results()[0].status,'rejected')
        self.until(lambda:(v:=self.controller.read().review_cards[0]).fresh and v.card.identity==new.identity)
        self.assertEqual(len(self.fx.flow.drafts()),2)
    def test_latest_target_rechecked_under_workflow_lock(self):
        old=self.fresh().card.identity;original=self.fx.flow.with_current_review;changed=[False]
        def changed_before_consume(draft,token,consume):
            if not changed[0]:changed[0]=True;self.generate('raced')
            return original(draft,token,consume)
        with self.blocked_worker():
            self.post(old)
            self.fx.flow.with_current_review=changed_before_consume
        try:self.assertEqual(self.results()[0].status,'rejected')
        finally:self.fx.flow.with_current_review=original
        self.assertEqual(len(self.fx.flow.drafts()),2)
    def test_expired_queued_request_rejected_without_removal(self):
        identity=self.fresh().card.identity
        with self.blocked_worker():
            self.post(identity)
            with self.controller._lock:self.controller._dismiss_queue[0].cancellation._deadline=time.monotonic()-1
        self.assertEqual(self.results()[0].status,'rejected');self.ticks()
        self.assertEqual(self.fx.flow.drafts()[0].identity,identity);self.assertIsNone(self.controller.read().review_cards[0].card)
    def test_unexpected_failure_is_sanitized_attempted_once_and_stays_hidden(self):
        identity=self.fresh().card.identity
        with patch.object(self.fx.flow,'dismiss_review',side_effect=SystemExit('private marker')) as remove:
            self.post(identity);result,=self.results();self.ticks(4);self.assertEqual(remove.call_count,1)
        self.assertEqual((result.status,result.code),('error','review_dismiss_failed'))
        self.assertNotIn('private',repr(result));self.assertIsNone(self.controller.read().review_cards[0].card)
        self.assertEqual(self.fx.flow.drafts()[0].identity,identity)
    def test_error_after_actual_removal_does_not_claim_completion_or_retry(self):
        original=self.fx.flow.dismiss_review
        def uncertain(*args,**kwargs):original(*args,**kwargs);raise OSError('private detail')
        with patch.object(self.fx.flow,'dismiss_review',side_effect=uncertain) as remove:
            self.post();result,=self.results();self.ticks();self.assertEqual(remove.call_count,1)
        self.assertEqual(result.status,'error');self.assertEqual(self.fx.flow.drafts(),())
    def test_noop_backend_is_not_confirmed(self):
        with patch.object(self.fx.flow,'dismiss_review',return_value=None):self.post();result,=self.results()
        self.assertEqual(result.status,'error');self.assertIsNone(self.controller.read().review_cards[0].card)
    def test_claimed_success_without_actual_removal_is_not_confirmed(self):
        with patch.object(self.fx.flow,'dismiss_review',return_value=True):self.post();result,=self.results()
        self.assertEqual(result.status,'error');self.assertEqual(len(self.fx.flow.drafts()),1)
        self.assertIsNone(self.controller.read().review_cards[0].card)
    def test_active_stop_cancels_final_removal_without_blocking_gui(self):
        entered=Event();release=Event();original=self.fx.flow.dismiss_review;identity=self.fresh().card.identity
        def slow(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args,**kwargs)
        with patch.object(self.fx.flow,'dismiss_review',side_effect=slow):
            try:
                self.post(identity);self.assertTrue(entered.wait(2));self.controller.post(SessionControl.STOP,user_confirmed=True)
                self.assertIsNone(self.controller.read().review_cards[0].card);self.assertFalse(release.is_set())
            finally:release.set()
            self.assertTrue(self.executor.submit(self.controller.wait_stopped,3).result(4))
        self.assertEqual(self.results()[0].status,'rejected');self.assertTrue(any(d.identity==identity for d in self.fx.flow._drafts))
    def test_result_capacity_blocks_more_requests_but_stop_has_reserved_path(self):
        self.controller.MAX_REVIEW_DISMISS_RECORDS=1;self.post();self.until(lambda:len(self.controller._dismiss_results)==1)
        self.generate('next');self.fresh()
        with self.assertRaises(DesktopControllerDenied):self.post()
        self.assertEqual(len(self.controller._dismiss_results),1)
        self.controller.post(SessionControl.STOP,user_confirmed=True)
        self.assertTrue(self.executor.submit(self.controller.wait_stopped,3).result(4))
    def test_drain_releases_result_capacity_for_explicit_new_request(self):
        self.controller.MAX_REVIEW_DISMISS_RECORDS=1;first=self.post();self.assertIs(self.results()[0].ticket,first)
        self.generate('next');self.fresh();second=self.post();self.assertGreater(second.sequence,first.sequence)
        self.assertEqual(self.results()[0].status,'completed')
    def test_sequence_exhaustion_does_not_overflow_or_hide_current_card(self):
        self.controller.MAX_REVIEW_DISMISS_SEQUENCE=0
        with self.assertRaises(DesktopControllerDenied):self.post()
        self.assertTrue(self.fresh().fresh);self.assertEqual(self.controller._dismiss_sequence,0)
    def test_suppression_capacity_cannot_grow_without_bound(self):
        self.controller.MAX_REVIEW_SUPPRESSED_PER_SOURCE=1
        with patch.object(self.fx.flow,'dismiss_review',side_effect=RuntimeError('synthetic')):
            self.post();self.results()
        self.generate('next');self.fresh()
        with self.assertRaises(DesktopControllerDenied):self.post()
        self.assertEqual(len(self.controller._review_suppressed[0]),1)
    def test_non_gui_thread_cannot_submit_or_drain(self):
        identity=self.fresh().card.identity
        for call,args,kwargs in [(self.controller.post_review_dismiss,('presentation',identity),{'user_confirmed':True}),
                (self.controller.drain_review_dismiss_results,(),{})]:
            with self.assertRaises(DesktopControllerDenied):self.executor.submit(call,*args,**kwargs).result(4)
    def test_unsettled_control_cannot_authorize_request(self):
        identity=self.fresh().card.identity
        with self.blocked_worker():
            self.controller.post(SessionControl.PAUSE,user_confirmed=True)
            with self.assertRaises(DesktopControllerDenied):self.post(identity)
    def test_previous_successful_dismiss_does_not_restore_after_new_draft_removed(self):
        first=self.fresh().card.identity;self.post(first);self.results();self.generate('next');self.fresh();self.post();self.results()
        self.ticks();self.assertEqual(self.fx.flow.drafts(),());self.assertIsNone(self.controller.read().review_cards[0].card)
    def test_failed_old_target_stays_suppressed_after_newer_target_removed(self):
        with patch.object(self.fx.flow,'dismiss_review',side_effect=RuntimeError('synthetic')):self.post();self.results()
        self.generate('next');self.fresh();self.post();self.results();self.ticks()
        self.assertEqual(len(self.fx.flow.drafts()),1);self.assertIsNone(self.controller.read().review_cards[0].card)
    def test_worker_failure_discards_pending_record_and_closes_cache(self):
        identity=self.fresh().card.identity;entered=Event();release=Event()
        def fail():
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            raise OSError('private')
        with patch.object(self.controller,'_poll_audio',side_effect=fail):
            try:
                self.controller._wake.set();self.assertTrue(entered.wait(2));ticket=self.post(identity)
            finally:release.set()
            self.until(lambda:self.controller.read().worker_phase is WorkerPhase.FAILED)
        self.assertTrue(self.executor.submit(self.controller.wait_stopped,3).result(4))
        result,=self.results();self.assertIs(result.ticket,ticket)
        self.assertEqual((result.status,result.code),('discarded','worker_exited'))
        self.assertIsNone(self.controller.read().review_cards[0].card);self.assertEqual(len(self.fx.flow._drafts),1)
    def test_expired_cached_card_cannot_authorize_request(self):
        identity=self.fresh().card.identity
        with self.blocked_worker():
            channel=self.controller._reviews[0]
            with channel._lock:card,_=channel._entry;channel._entry=(card,time.monotonic()-4)
            with self.assertRaises(DesktopControllerDenied):self.post(identity)
        self.assertEqual(self.controller._dismiss_sequence,0)
    def test_admission_during_slow_publication_prevents_late_body_reappearance(self):
        identity=self.fresh().card.identity;entered=Event();release=Event();original=self.projector._project
        def slow(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        with patch.object(self.projector,'_project',side_effect=slow):
            try:
                self.controller._wake.set();self.assertTrue(entered.wait(2));self.post(identity)
                self.assertIsNone(self.controller.read().review_cards[0].card);self.assertFalse(release.is_set())
            finally:release.set()
            self.assertEqual(self.results()[0].status,'completed')
        self.ticks();self.assertIsNone(self.controller.read().review_cards[0].card)
    def test_two_modes_share_bounded_queue_and_stop_discards_both(self):
        helper=interview_fixtures.ExperienceInterviewTests();helper.setUp();self.addCleanup(helper.doCleanups)
        flow=ExperienceInterview(self.fx.session,encoder=interview_fixtures.encode,validator=interview_fixtures.validate)
        self.addCleanup(flow.close);helper.seed(f=flow,s=self.fx.session);self.generate('both-presentation')
        original=self.fx.provider.generate
        def routed(settings,identity,payload,cancellation):
            provider=helper.provider.generate if json.loads(payload)['mode']=='interview' else original
            return provider(settings,identity,payload,cancellation)
        with patch.object(self.fx.provider,'generate',side_effect=routed):
            ticket=helper.ticket('both-interview',f=flow);self.assertEqual(flow.run(ticket,helper.token()).status,'completed')
        c=DesktopController(self.fx.session,publish_interval=.05,review_projectors=(self.projector,InterviewCardProjector(flow)))
        self.controllers.append(c);c.start();self.until(lambda:all(v.fresh for v in c.read().review_cards))
        views=c.read().review_cards
        with self.blocked_worker(c):
            tickets=tuple(c.post_review_dismiss(v.mode,v.card.identity,user_confirmed=True) for v in views)
            self.assertEqual(len(c._dismiss_queue),2)
            with self.assertRaises(DesktopControllerDenied):c.post_review_dismiss(views[0].mode,views[0].card.identity,user_confirmed=True)
            c.post(SessionControl.STOP,user_confirmed=True);results=c.drain_review_dismiss_results()
            self.assertEqual(tuple(r.ticket for r in results),tickets);self.assertTrue(all(r.status=='discarded' for r in results))
            self.assertEqual(len(c._dismiss_queue),0)
        self.assertTrue(self.executor.submit(c.wait_stopped,3).result(4));helper.tearDown()
    def test_interview_mode_uses_actual_registered_source_and_same_handoff(self):
        other=interview_fixtures.ExperienceInterviewTests();other.setUp();self.addCleanup(other.doCleanups);other.seed()
        self.assertEqual(other.flow.run(other.ticket(),other.token()).status,'completed')
        c=DesktopController(other.session,publish_interval=.05,review_projectors=(InterviewCardProjector(other.flow),))
        self.controllers.append(c);c.start();self.fresh(c);ticket=self.post(c=c,mode='interview');result,=self.results(c)
        self.assertIs(result.ticket,ticket);self.assertEqual(result.status,'completed');self.assertEqual(other.flow.drafts(),())
        self.assertEqual(other.provider.calls,1);other.tearDown()


if __name__=='__main__':unittest.main()
