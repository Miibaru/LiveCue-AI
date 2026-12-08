from dataclasses import replace
import json,time
from threading import Event,current_thread
import unittest
from unittest.mock import patch
import review_api_fixture as fixture
from backend.livecue.application.api_control_worker import APIControlWorker,APIControlDenied
from backend.livecue.security.device_json import ResultTopic as T
from backend.livecue.domain.materials import TextFormat

class APIReviewPublicationTests(fixture.ReviewAPIFixture,unittest.TestCase):
    def test_default_no_body_publisher_and_no_implicit_body_policy(self):
        cold=APIControlWorker(self.dispatcher,self.gate)
        with self.assertRaises(APIControlDenied):cold.submit(self.wire())
        self.start(allow=False);t=self.worker.submit(self.wire());self.assertEqual(self.outcome(t).status,'denied')
        self.until(lambda:self.worker.metadata()['exited']);self.assertEqual(self.gate.metadata()['last_sequence'],0)
        self.assertTrue(self.worker.metadata()['review_failed']);self.assertIsNone(self.worker.take_review_delivery())
    def test_constructor_requires_same_original_session_and_registry(self):
        with self.assertRaises(APIControlDenied):APIControlWorker(self.dispatcher,self.gate,review_publication=object())
        with patch.object(self.pub,'_registry',object()):
            with self.assertRaises(APIControlDenied):APIControlWorker(self.dispatcher,self.gate,review_publication=self.pub)
    def test_original_latest_prepare_release_are_worker_only(self):
        self.start();seen=[]
        def guarded(name,fn):
            def call(*a,**k):
                self.assertIs(current_thread(),self.worker._thread);seen.append(name);return fn(*a,**k)
            return call
        with patch.object(self.pub,'prepare_latest',side_effect=guarded('prepare',self.pub.prepare_latest)),                patch.object(self.pub,'release',side_effect=guarded('release',self.pub.release)),                patch.object(self.fx.session,'snapshot',side_effect=guarded('snapshot',self.fx.session.snapshot)),                patch.object(self.fx.p,'drafts',side_effect=guarded('drafts',self.fx.p.drafts)):
            t=self.worker.submit(self.wire());self.assertEqual(self.outcome(t).status,'completed');delivery=self.deliver()
        row=json.loads(delivery.wire);self.assertEqual(row['type'],'review.delivery');self.assertIs(delivery.ticket,t)
        self.assertNotEqual(t.sequence,row['request_sequence']);self.assertEqual(row['payload']['identity']['request_id'],self.draft.identity.request_id)
        self.assertEqual(seen.count('prepare'),1);self.assertEqual(seen.count('release'),1);self.assertEqual(seen.count('drafts'),1)
        self.assertNotIn('배터리',repr(delivery));self.assertIsNone(self.worker.take_review_delivery())
    def test_no_card_or_stale_card_closes_with_no_body(self):
        self.fx.p.clear_drafts();self.start();t=self.worker.submit(self.wire())
        self.assertEqual(self.outcome(t).status,'denied');self.until(lambda:self.worker.metadata()['exited'])
        self.assertFalse(self.worker.metadata()['review_ready']);self.assertIsNone(self.worker.take_review_delivery())
    def test_wire_cannot_choose_draft_or_enable_body(self):
        self.start();row=json.loads(self.wire());row['payload']['draft']={'text':'untrusted'}
        with self.assertRaises(APIControlDenied):self.worker.submit(json.dumps(row).encode())
        row=json.loads(self.wire());row['payload']['user_confirmed']=True
        with self.assertRaises(APIControlDenied):self.worker.submit(json.dumps(row).encode())
        self.assertEqual(self.worker.metadata()['records'],0)
    def test_single_reservation_and_body_not_released_without_transport_request(self):
        self.prepared();self.assertFalse(self.worker.metadata()['review_ready']);self.assertTrue(self.pub.metadata()['pending'])
        self.assertIsNone(self.worker.take_review_delivery())
        with self.assertRaises(APIControlDenied):self.worker.submit(self.wire(2))
        self.assertTrue(self.deliver().wire);self.assertFalse(self.worker.metadata()['review_pending']);self.assertIsNone(self.worker._review_wire)
    def test_new_generation_is_selected_by_worker_not_wire(self):
        old=self.draft;self.generate('easy');t=self.prepared();row=json.loads(self.deliver().wire)
        self.assertNotEqual(row['payload']['identity']['request_id'],old.identity.request_id)
        self.assertEqual(row['payload']['card']['difficulty'],'easy')
    def test_generation_replaces_pending_original_before_release(self):
        self.prepared();self.generate('easy');self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['exited'])
        self.assertTrue(self.worker.metadata()['review_failed']);self.assertIsNone(self.worker.take_review_delivery())
    def test_registered_interview_direction_only_and_topic_match(self):
        self.interview();self.prepared('interview.suggestion');wire=self.deliver().wire;row=json.loads(wire)
        self.assertEqual(row['topic'],'interview.suggestion');self.assertEqual(row['payload']['mode'],'interview')
        self.assertNotIn('미등록 메모',wire.decode());self.assertEqual(row['payload']['card']['experiences'][0]['facts'][0]['section'],'action')
    def test_interview_experience_revoked_before_handoff(self):
        self.interview();self.prepared('interview.suggestion');self.fx.i.revoke_experience('experience',1)
        self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['exited'])
        self.assertIsNone(self.worker.take_review_delivery());self.assertTrue(self.worker.metadata()['review_failed'])
    def test_material_edit_before_final_handoff_discards(self):
        self.prepared();self.fx.p.put_material('ref',TextFormat.DIRECT,'바뀐 합성 배터리 조건',expected_revision=1)
        self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['exited'])
        self.assertIsNone(self.worker.take_review_delivery());self.assertFalse(self.pub.metadata()['pending'])
    def test_context_change_before_final_handoff_discards(self):
        self.prepared();self.fx.session.update_context(expected_revision=self.fx.session.snapshot().context_revision)
        self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['exited'])
        self.assertIsNone(self.worker.take_review_delivery());self.assertTrue(self.worker.metadata()['review_failed'])
    def test_body_policy_withdrawal_after_handoff_clears_transport_slot(self):
        self.prepared();self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['review_ready']);self.pub.disable()
        self.assertIsNone(self.worker.take_review_delivery());self.until(lambda:self.worker.metadata()['exited'])
    def test_body_policy_expiry_after_consumption_closes_idle_connection(self):
        self.prepared();self.deliver();self.clock[0]=160
        self.until(lambda:self.worker.metadata()['exited']);self.assertTrue(self.worker.metadata()['review_failed'])
        self.assertFalse(self.fx.session.snapshot().closed);self.assertTrue(self.worker.metadata()['cleanup_confirmed'])
    def test_actual_results_credential_revocation_before_handoff(self):
        self.prepared();self.dev.registry.revoke_device(self.dev.credential.device_id,user_confirmed=True)
        self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['exited'])
        self.assertIsNone(self.worker.take_review_delivery());self.assertTrue(self.worker.metadata()['permission_lost'])
    def test_close_clears_unconsumed_body_and_actual_worker(self):
        self.prepared();self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['review_ready'])
        self.worker.close();self.assertTrue(self.worker.wait_stopped(3));self.assertIsNone(self.worker.take_review_delivery())
        self.assertTrue(self.worker.metadata()['cleanup_confirmed']);self.assertFalse(self.fx.session.snapshot().closed)
    def test_stop_clears_ready_body_and_still_executes(self):
        self.prepared();self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['review_ready'])
        t=self.worker.submit(self.control_wire());self.assertIsNone(self.worker.take_review_delivery());self.assertTrue(self.outcome(t).terminal)
        self.assertTrue(self.fx.session.snapshot().closed);self.assertFalse(self.worker.metadata()['review_failed'])
    def test_stop_during_prepare_preserves_authenticated_fifo(self):
        self.start();entered=Event();go=Event();prepare=self.pub.prepare_latest
        def held(*a,**k):entered.set();go.wait(2);return prepare(*a,**k)
        stopwire=self.control_wire()
        with patch.object(self.pub,'prepare_latest',side_effect=held):
            card=self.worker.submit(self.wire())
            try:self.assertTrue(entered.wait(1));stop=self.worker.submit(stopwire)
            finally:go.set()
            self.assertEqual(self.outcome(card).status,'discarded');self.assertTrue(self.outcome(stop).terminal)
        self.assertTrue(self.fx.session.snapshot().closed);self.assertFalse(self.worker.metadata()['review_failed'])
    def test_stop_during_release_cancels_only_body_and_executes(self):
        self.prepared();entered=Event();go=Event();release=self.pub.release;stopwire=self.control_wire()
        def held(*a,**k):entered.set();go.wait(2);return release(*a,**k)
        with patch.object(self.pub,'release',side_effect=held):
            self.worker.request_review_delivery()
            try:self.assertTrue(entered.wait(1));stop=self.worker.submit(stopwire)
            finally:go.set()
            self.assertTrue(self.outcome(stop).terminal)
        self.assertIsNone(self.worker.take_review_delivery());self.assertFalse(self.worker.metadata()['review_failed'])
    def test_same_nonce_cannot_publish_twice(self):
        self.prepared();self.deliver();t=self.worker.submit(self.wire(2,nonce='review-1'))
        self.assertEqual(self.outcome(t).status,'denied');self.until(lambda:self.worker.metadata()['exited'])
        self.assertIsNone(self.worker.take_review_delivery())
    def test_state_and_body_permissions_independent_on_same_fifo(self):
        self.state_pub.allow(user_confirmed=True);self.start()
        state=self.worker.submit(self.wire(1,topic='session.state'));self.assertEqual(self.outcome(state).status,'completed')
        self.assertTrue(self.worker.request_state_delivery());self.until(lambda:self.worker.metadata()['state_ready'])
        self.assertEqual(json.loads(self.worker.take_state_delivery().wire)['type'],'session.state')
        body=self.worker.submit(self.wire(2));self.assertEqual(self.outcome(body).status,'completed')
        row=json.loads(self.deliver().wire);self.assertEqual(row['request_sequence'],2);self.assertEqual(row['type'],'review.delivery')
    def test_request_queue_expiry_never_leaves_reservation_or_replay_gap_open(self):
        self.start();entered=Event();go=Event();access=self.gate.with_current_access
        def held(*a,**k):entered.set();go.wait(2);return access(*a,**k)
        with patch.object(self.gate,'with_current_access',side_effect=held):
            self.worker._wake.set()
            try:
                self.assertTrue(entered.wait(1));t=self.worker.submit(self.wire())
                with self.worker._lock:self.worker._pending[-1].cancellation.cancel()
            finally:go.set()
            self.until(lambda:self.worker.metadata()['exited'])
        self.assertEqual(self.outcome(t).status,'discarded');self.assertIsNone(self.worker.take_review_delivery())
        self.assertTrue(self.worker.metadata()['review_failed']);self.assertFalse(self.worker.metadata()['review_pending'])

    def append_owned(self,request_id,difficulty):
        ticket=self.fx.p.prepare(request_id,'배터리',difficulty=difficulty)
        self.assertEqual(self.fx.p.run(ticket,self.fx.token()).status,'completed')
        return self.fx.p.drafts()[-1]
    def test_latest_lookup_selects_last_of_multiple_valid_owned_drafts(self):
        latest=self.append_owned('synthetic-history-2','medium');self.assertEqual(len(self.fx.p.drafts()),2)
        self.prepared();row=json.loads(self.deliver().wire)
        self.assertEqual(row['payload']['identity']['request_id'],latest.identity.request_id)
        self.assertEqual(row['payload']['card']['difficulty'],'medium')
    def test_newer_owned_draft_displaces_pending_even_if_old_is_still_valid(self):
        self.prepared();old=self.draft;self.append_owned('synthetic-history-2','medium')
        self.assertIs(self.fx.p.drafts()[0],old);self.assertEqual(len(self.fx.p.drafts()),2)
        self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['exited'])
        self.assertIsNone(self.worker.take_review_delivery());self.assertTrue(self.worker.metadata()['review_failed'])
    def test_stop_clears_both_state_and_body_reservations(self):
        self.state_pub.allow(user_confirmed=True);self.start()
        state=self.worker.submit(self.wire(1,topic='session.state'));self.assertEqual(self.outcome(state).status,'completed')
        body=self.worker.submit(self.wire(2));self.assertEqual(self.outcome(body).status,'completed')
        stop=self.worker.submit(self.control_wire(sequence=3));self.assertTrue(self.outcome(stop).terminal)
        self.assertIsNone(self.worker.take_state_delivery());self.assertIsNone(self.worker.take_review_delivery())
        self.assertTrue(self.worker.wait_stopped(3));self.assertTrue(self.fx.session.snapshot().closed)
