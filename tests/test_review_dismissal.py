from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import time
import unittest
from unittest.mock import patch

import test_material_presentation as presentation_fixtures
import test_experience_interview as interview_fixtures
from backend.livecue.application.presentation_cards import PresentationCardProjector,PresentationCardDenied
from backend.livecue.application.interview_cards import InterviewCardProjector,InterviewCardDenied
from backend.livecue.application.material_presentation import PresentationDenied
from backend.livecue.application.experience_interview import InterviewDenied
from backend.livecue.application.desktop_controller import DesktopController
from backend.livecue.providers.contracts import Cancellation


class ReviewDismissalCases:
    fixture_type=None
    projector_type=None
    denied=None
    card_denied=None
    def setUp(self):
        self.fx=self.fixture_type();self.fx.setUp();self.addCleanup(self.fx.doCleanups);self.fx.seed()
        self.ticket=self.fx.ticket();self.assertEqual(self.fx.flow.run(self.ticket,self.fx.token()).status,'completed')
        self.draft=self.fx.flow.drafts()[-1];self.projector=self.projector_type(self.fx.flow)
    def tearDown(self):self.fx.tearDown()
    def dismiss(self,draft=None,token=None,**kwargs):
        return self.fx.flow.dismiss_review(self.draft if draft is None else draft,token or self.fx.token(),user_confirmed=True,**kwargs)
    def generate(self):
        ticket=self.fx.ticket('next');self.assertEqual(self.fx.flow.run(ticket,self.fx.token()).status,'completed')
        return self.fx.flow.drafts()[-1]
    def assert_retained(self):self.assertTrue(any(d is self.draft for d in self.fx.flow._drafts))
    def test_confirmation_is_explicit_and_rejected_before_backend(self):
        with patch.object(self.fx.flow,'_ready',side_effect=AssertionError('Backend not admitted')):
            for value in (False,None,1,'true'):
                with self.assertRaises(self.denied):self.fx.flow.dismiss_review(self.draft,self.fx.token(),user_confirmed=value)
        self.assert_retained()
    def test_exact_cancellation_required(self):
        for value in (None,object(),False):
            with self.assertRaises(self.denied):self.fx.flow.dismiss_review(self.draft,value,user_confirmed=True)
        self.assert_retained()
    def test_removes_only_actual_target_preserves_other_draft_and_session(self):
        other=self.generate();state=self.fx.session.snapshot();calls=self.fx.provider.calls
        self.assertTrue(self.dismiss());drafts=self.fx.flow.drafts()
        self.assertEqual(len(drafts),1);self.assertIs(drafts[0],other)
        self.assertEqual(self.fx.session.snapshot(),state);self.assertEqual(self.fx.provider.calls,calls)
    def test_copied_equal_draft_is_not_owned(self):
        self.assertEqual(replace(self.draft),self.draft)
        with self.assertRaises(self.denied):self.dismiss(replace(self.draft))
        self.assert_retained()
    def test_foreign_instance_even_same_identifiers_is_not_owned(self):
        other=self.fixture_type();other.setUp();self.addCleanup(other.doCleanups);other.seed()
        self.assertEqual(other.flow.run(other.ticket(),other.token()).status,'completed');foreign=other.flow.drafts()[0]
        self.assertEqual(foreign.identity,self.draft.identity)
        with self.assertRaises(self.denied):self.dismiss(foreign)
        self.assert_retained();other.tearDown()
    def test_arbitrary_body_identity_or_none_is_not_dismiss_authority(self):
        for value in (None,self.draft.identity,self.draft.body,object()):
            with self.assertRaises(self.denied):self.fx.flow.dismiss_review(value,self.fx.token(),user_confirmed=True)
        self.assert_retained()
    def test_repeated_dismiss_does_not_claim_a_second_removal(self):
        self.assertTrue(self.dismiss())
        with self.assertRaises(self.denied):self.dismiss()
        self.assertEqual(self.fx.flow.drafts(),())
    def test_cancel_before_removal_preserves_outbox(self):
        token=self.fx.token();token.cancel()
        with self.assertRaises(self.denied):self.dismiss(token=token)
        self.assert_retained()
    def test_expired_deadline_preserves_outbox(self):
        token=Cancellation(time.monotonic()-1,time.monotonic)
        with self.assertRaises(self.denied):self.dismiss(token=token)
        self.assert_retained()
    def test_final_cancellation_is_rechecked(self):
        token=self.fx.token();original=self.fx.session.commit_if_current
        def cancelled(*args):token.cancel();return original(*args)
        with patch.object(self.fx.session,'commit_if_current',side_effect=cancelled):
            with self.assertRaises(self.denied):self.dismiss(token=token)
        self.assert_retained()
    def test_paused_identity_cannot_authorize_removal(self):
        self.fx.session.pause()
        with self.assertRaises(self.denied):self.dismiss()
        self.assert_retained()
    def test_final_context_change_rejects_without_false_removal(self):
        original=self.fx.session.commit_if_current
        def changed(*args):
            self.fx.session.update_context(expected_revision=self.fx.session.snapshot().context_revision)
            return original(*args)
        with patch.object(self.fx.session,'commit_if_current',side_effect=changed):
            with self.assertRaises(self.denied):self.dismiss()
        self.assert_retained()
    def test_final_stop_rejects_without_false_removal(self):
        original=self.fx.session.commit_if_current
        def stopped(*args):self.fx.session.stop();return original(*args)
        with patch.object(self.fx.session,'commit_if_current',side_effect=stopped):
            with self.assertRaises(self.denied):self.dismiss()
        self.assert_retained()
    def test_removed_review_cannot_be_projected_or_consumed_again(self):
        self.assertTrue(self.dismiss())
        with self.assertRaises(self.card_denied):self.projector.project(self.draft,self.fx.token())
        with self.assertRaises(self.denied):self.fx.flow.with_current_review(self.draft,self.fx.token(),lambda *_:True)
    def test_dismiss_does_not_restore_consumed_ticket_or_request_id(self):
        self.assertTrue(self.dismiss());calls=self.fx.provider.calls
        with self.assertRaises(self.denied):self.fx.flow.run(self.ticket,self.fx.token())
        with self.assertRaises(self.denied):self.fx.ticket()
        self.assertEqual(self.fx.provider.calls,calls)
    def test_unrenderable_owned_body_can_be_dismissed_without_parsing(self):
        object.__setattr__(self.draft,'body','synthetic invalid JSON')
        with self.assertRaises(self.card_denied):self.projector.project(self.draft,self.fx.token())
        self.assertTrue(self.dismiss());self.assertEqual(self.fx.flow.drafts(),())
    def test_final_ownership_is_rechecked_in_commit(self):
        original=self.fx.session.commit_if_current
        def removed(*args):self.fx.flow._drafts.clear();return original(*args)
        with patch.object(self.fx.session,'commit_if_current',side_effect=removed):
            with self.assertRaises(self.denied):self.dismiss()
    def test_projection_and_dismiss_serialize_on_workflow_lock(self):
        entered=Event();release=Event();attempted=Event();original=self.projector._project
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        def remove():attempted.set();return self.dismiss()
        with ThreadPoolExecutor(max_workers=2) as executor,patch.object(self.projector,'_project',side_effect=blocked):
            publication=executor.submit(self.projector.project,self.draft,self.fx.token())
            try:
                self.assertTrue(entered.wait(2));removal=executor.submit(remove);self.assertTrue(attempted.wait(2))
                self.assertFalse(removal.done())
            finally:release.set()
            card=publication.result(4);self.assertTrue(removal.result(4));self.assertEqual(card.identity,self.draft.identity)
        with self.assertRaises(self.card_denied):self.projector.project(self.draft,self.fx.token())
    def test_controller_observes_removal_and_does_not_resurrect_draft(self):
        c=DesktopController(self.fx.session,publish_interval=.05,review_projectors=(self.projector,))
        def until(predicate):
            end=time.monotonic()+3
            while time.monotonic()<end:
                if predicate():return
                time.sleep(.002)
            self.fail('Synthetic dismiss observation timeout')
        try:
            c.start();until(lambda:c.read().review_cards[0].fresh)
            with ThreadPoolExecutor(max_workers=1) as executor:self.assertTrue(executor.submit(self.dismiss).result(4))
            until(lambda:c.read().review_cards[0].card is None)
            seq=c.read().status.sequence;until(lambda:c.read().status.sequence>=seq+3)
            self.assertIsNone(c.read().review_cards[0].card);self.assertIsNone(c._reviews[0]._entry)
        finally:
            self.fx.session.stop()
            if c._thread is not None and c._thread.is_alive():c._thread.join(3)
            self.assertFalse(c._thread.is_alive())
        self.assertTrue(c.read().review_cleanup_confirmed)


class PresentationDismissalTests(ReviewDismissalCases,unittest.TestCase):
    fixture_type=presentation_fixtures.MaterialPresentationTests
    projector_type=PresentationCardProjector
    denied=PresentationDenied
    card_denied=PresentationCardDenied


class InterviewDismissalTests(ReviewDismissalCases,unittest.TestCase):
    fixture_type=interview_fixtures.ExperienceInterviewTests
    projector_type=InterviewCardProjector
    denied=InterviewDenied
    card_denied=InterviewCardDenied


if __name__=='__main__':unittest.main()
