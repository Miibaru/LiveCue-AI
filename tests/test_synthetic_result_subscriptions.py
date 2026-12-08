from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from threading import Event,Thread
import unittest
from unittest.mock import patch

import test_device_messages as fixtures
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.synthetic_result_subscriptions import SyntheticResultSubscriptions,SyntheticSubscriptionDenied
from backend.livecue.security.device_json import ResultTopic
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.security.pairing import PairingRegistry,DeviceScope


class SyntheticResultSubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.DeviceMessageTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.session=EngineSession('synthetic-session',SimulationRegistry());self.addCleanup(self.session.stop)
        self.clock=[100.0];self.book=SyntheticResultSubscriptions(self.session,self.fx.registry,clock=lambda:self.clock[0]);self.addCleanup(self.book.close)
    def tearDown(self):self.fx.tearDown()
    def allow(self,topics=None,ttl=60):
        self.book.allow_synthetic_topics(frozenset(topics or {ResultTopic.SESSION}),user_confirmed=True,ttl=ttl)
    def wire(self,sequence=1,events=None,request_id=None):
        return json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=self.fx.connection.connection_id,
            session_id='synthetic-session',request_id=request_id or f'sub-{sequence}',sequence=sequence,
            payload=dict(events=events or ['session.state']))).encode()
    def subscribe(self,wire=None,token=None):return self.book.subscribe_synthetic(self.fx.gate,wire or self.wire(),token or self.fx.token())
    def observe(self,handle,topic=ResultTopic.SESSION,token=None):return self.book.observe_synthetic(handle,topic,token or self.fx.token())
    def active(self):self.allow();return self.subscribe()

    def test_default_off_and_no_metadata_before_local_allowance(self):
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe()
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],0);self.assertFalse(self.book.status().active)

    def test_owned_subscription_returns_inert_metadata_only(self):
        handle=self.active();observation=self.observe(handle)
        self.assertEqual(observation.disposition,'metadata_only_no_delivery')
        self.assertFalse(hasattr(observation,'payload'));self.assertFalse(hasattr(observation,'permit'))
        self.assertEqual(handle.topics,(ResultTopic.SESSION,));self.assertEqual(self.book.status().issued_requests,1)

    def test_local_allowance_requires_typed_topics_explicit_choice_and_bounded_ttl(self):
        for topics in (['session.state'],frozenset({'session.state'}),frozenset()):
            with self.assertRaises(SyntheticSubscriptionDenied):self.book.allow_synthetic_topics(topics,user_confirmed=True)
        with self.assertRaises(SyntheticSubscriptionDenied):self.book.allow_synthetic_topics(frozenset({ResultTopic.SESSION}))
        for ttl in (True,0,301,float('nan')):
            with self.assertRaises(SyntheticSubscriptionDenied):self.allow(ttl=ttl)

    def test_client_cannot_add_topics_or_confirmation_to_server_policy(self):
        self.allow()
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe(self.wire(events=['question.result']))
        body=json.loads(self.wire());body['payload']['user_confirmed']=True
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe(json.dumps(body).encode())
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],0)

    def test_control_and_malformed_packets_are_not_subscriptions(self):
        self.allow();body=json.loads(self.wire());body.update(type='control.command',payload=dict(action='session.stop',expected=dict(config_revision=1,context_revision=1,epoch=1)))
        for wire in (b'bad',json.dumps(body).encode()):
            with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe(wire)
        self.assertFalse(self.session.snapshot().closed);self.assertEqual(self.fx.gate.metadata()['recorded_count'],0)

    def test_foreign_actual_registry_and_session_claims_are_denied(self):
        self.allow();other=PairingRegistry(clock=lambda:100.0);self.addCleanup(other.close)
        book=SyntheticResultSubscriptions(self.session,other);self.addCleanup(book.close)
        with self.assertRaises(SyntheticSubscriptionDenied):book.subscribe_synthetic(self.fx.gate,self.wire(),self.fx.token())
        body=json.loads(self.wire());body['session_id']='other-session'
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe(json.dumps(body).encode())

    def test_results_scope_is_required_even_when_server_policy_allows(self):
        other=fixtures.DeviceMessageTests();other.setUp();self.addCleanup(other.doCleanups)
        # This fixture's token has CONTROL/RESULTS; AUDIO is a distinct server
        # kind. Remove RESULTS using a separately confirmed pairing grant.
        other.gate.close();other.registry.revoke_device(other.credential.device_id,user_confirmed=True)
        scopes=frozenset({DeviceScope.CONTROL});offer=other.registry.open_window(other.fingerprint,scopes,user_confirmed=True)
        pending=other.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic-control-only',scopes,other.fingerprint)
        c=other.registry.approve(pending,user_confirmed=True)
        connection=other.registry.open_connection(c.token_id,c.token,c.device_id,other.fingerprint)
        gate=OfflineMessageGate(other.registry,connection,'synthetic-session');self.addCleanup(gate.close)
        book=SyntheticResultSubscriptions(self.session,other.registry,clock=lambda:100.0);self.addCleanup(book.close)
        book.allow_synthetic_topics(frozenset({ResultTopic.SESSION}),user_confirmed=True)
        body=json.loads(self.wire());body['connection_id']=connection.connection_id
        with self.assertRaises(SyntheticSubscriptionDenied):book.subscribe_synthetic(gate,json.dumps(body).encode(),self.fx.token())

    def test_cancel_before_admission_does_not_reserve_request(self):
        self.allow();token=self.fx.token();token.cancel()
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe(token=token)
        self.assertEqual(self.book.status().issued_requests,0);self.assertEqual(self.fx.gate.metadata()['recorded_count'],0)

    def test_exact_active_retry_returns_same_handle_once(self):
        self.allow();wire=self.wire();handle=self.subscribe(wire)
        self.assertIs(self.subscribe(wire),handle);self.assertEqual(self.book.status().issued_requests,1)
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],1)

    def test_replacement_invalidates_old_handle_and_old_ack_cannot_resurrect(self):
        self.allow({ResultTopic.SESSION,ResultTopic.QUESTION});wire=self.wire();old=self.subscribe(wire)
        new=self.subscribe(self.wire(2,events=['session.state','question.result']))
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(old)
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe(wire)
        self.assertEqual(self.observe(new).topic,ResultTopic.SESSION)

    def test_copied_and_foreign_handles_do_not_disrupt_owned_handle(self):
        handle=self.active()
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(replace(handle))
        other=SyntheticResultSubscriptions(self.session,self.fx.registry);self.addCleanup(other.close)
        with self.assertRaises(SyntheticSubscriptionDenied):other.observe_synthetic(handle,ResultTopic.SESSION,self.fx.token())
        self.assertEqual(self.observe(handle).disposition,'metadata_only_no_delivery')

    def test_wrong_or_unselected_topic_is_not_an_observation(self):
        handle=self.active()
        for topic in ('session.state',ResultTopic.QUESTION):
            with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle,topic)
        self.assertTrue(self.book.status().active)

    def test_policy_change_invalidates_old_handle_and_request_cannot_be_reused(self):
        handle=self.active();self.allow()
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle)
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe()
        self.assertEqual(self.observe(self.subscribe(self.wire(2))).topic,ResultTopic.SESSION)

    def test_disable_and_close_never_restore_allowance(self):
        handle=self.active();self.book.disable_synthetic_topics()
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle)
        self.assertEqual(self.book.status().allowed_topics,());self.book.close()
        with self.assertRaises(SyntheticSubscriptionDenied):self.allow()

    def test_exact_local_policy_expiry_invalidates_subscription(self):
        self.allow(ttl=10);handle=self.subscribe();self.clock[0]=110
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle)
        self.assertFalse(self.book.status().active);self.assertEqual(self.book.status().allowed_topics,())

    def test_registry_expiry_invalidates_on_observation(self):
        handle=self.active();self.fx.clock[0]=110
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle)
        self.assertFalse(self.book.status().active)

    def test_revocation_is_detected_by_poll(self):
        self.active();self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True)
        self.assertFalse(self.book.poll_synthetic(self.fx.token()).active)

    def test_closed_gate_is_detected(self):
        handle=self.active();self.fx.gate.close()
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle)
        self.assertFalse(self.book.status().active)

    def test_lan_off_is_detected_by_poll(self):
        self.active();self.fx.registry.set_lan_permission(False,user_confirmed=True)
        self.assertFalse(self.book.poll_synthetic(self.fx.token()).active)

    def test_session_resume_invalidates_retry_and_requires_new_request(self):
        handle=self.active();wire=self.wire();self.session.resume()
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe(wire)
        self.assertFalse(self.book.status().active)
        new=self.subscribe(self.wire(2));self.assertNotEqual(self.observe(new).epoch,1)
        self.session.pause()
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(new)

    def test_final_policy_revision_change_cannot_reuse_initial_allowance(self):
        self.allow();original=self.session.commit_local_if_current
        def change(*args):self.allow();return original(*args)
        with patch.object(self.session,'commit_local_if_current',side_effect=change):
            with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe()
        self.assertFalse(self.book.status().active);self.assertEqual(self.book.status().issued_requests,1)

    def test_current_session_change_requires_fresh_subscription(self):
        handle=self.active();self.session.update_context(expected_revision=1)
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle)
        new=self.subscribe(self.wire(2));self.assertEqual(self.observe(new).context_revision,2)

    def test_terminal_stop_prevents_observation_and_new_admission(self):
        handle=self.active();self.session.stop()
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle)
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe(self.wire(2))

    def test_final_revocation_after_metadata_reserves_failed_attempt_but_no_handle(self):
        self.allow();original=self.session.commit_local_if_current
        def revoke(*args):
            self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True);return original(*args)
        with patch.object(self.session,'commit_local_if_current',side_effect=revoke):
            with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe()
        self.assertFalse(self.book.status().active);self.assertEqual(self.book.status().issued_requests,1)
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],1)

    def test_policy_disable_between_metadata_and_current_fence_prevents_admission(self):
        self.allow();original=self.fx.gate.record
        def disable(*args):
            ack=original(*args);self.book.disable_synthetic_topics();return ack
        with patch.object(self.fx.gate,'record',side_effect=disable):
            with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe()
        self.assertEqual(self.book.status().issued_requests,0);self.assertFalse(self.book.status().active)

    def test_final_cancellation_prevents_observation_and_invalidates_handle(self):
        handle=self.active();token=self.fx.token();original=self.session.commit_local_if_current
        def cancel(*args):token.cancel();return original(*args)
        with patch.object(self.session,'commit_local_if_current',side_effect=cancel):
            with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle,token=token)
        self.assertFalse(self.book.status().active)

    def test_request_budget_is_bounded_without_invalidating_current_handle(self):
        self.book.MAX_REQUESTS=2;self.allow();self.subscribe();current=self.subscribe(self.wire(2))
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe(self.wire(3))
        self.assertEqual(self.book.status().issued_requests,2);self.assertEqual(self.observe(current).topic,ResultTopic.SESSION)
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],3)

    def test_parallel_exact_retry_issues_one_owned_handle(self):
        self.allow();wire=self.wire()
        with ThreadPoolExecutor(max_workers=8) as executor:handles=list(executor.map(lambda _:self.subscribe(wire),range(8)))
        self.assertTrue(all(handle is handles[0] for handle in handles));self.assertEqual(self.book.status().issued_requests,1)

    def test_reconnect_does_not_revive_previous_request_or_handle(self):
        handle=self.active();self.fx.gate.close()
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle)
        self.fx.connection=self.fx.open_connection();self.fx.gate=OfflineMessageGate(self.fx.registry,self.fx.connection,'synthetic-session')
        self.addCleanup(self.fx.gate.close)
        with self.assertRaises(SyntheticSubscriptionDenied):self.subscribe()
        self.assertEqual(self.observe(self.subscribe(self.wire(2))).topic,ResultTopic.SESSION)

    def test_broken_clock_is_terminal_and_sensitive_identifiers_are_not_in_repr(self):
        handle=self.active();self.assertNotIn('synthetic-session',repr(handle));self.assertNotIn('sub-1',repr(handle))
        self.clock[0]=float('nan')
        with self.assertRaises(SyntheticSubscriptionDenied) as caught:self.observe(handle)
        self.assertEqual(str(caught.exception),'synthetic_subscription_unavailable');self.assertTrue(self.book.status().closed)
        self.clock[0]=100
        with self.assertRaises(SyntheticSubscriptionDenied):self.allow()

    def test_revoke_waits_for_observation_inside_registry_fence(self):
        handle=self.active();entered=Event();release=Event();revoked=Event();results=[];errors=[]
        original=self.session.commit_local_if_current
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        def observe():
            try:results.append(self.observe(handle))
            except Exception as exc:errors.append(type(exc).__name__)
        def revoke():self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True);revoked.set()
        with patch.object(self.session,'commit_local_if_current',side_effect=blocked):
            worker=Thread(target=observe);worker.start();revoker=None
            try:
                self.assertTrue(entered.wait(2));revoker=Thread(target=revoke);revoker.start()
                self.assertFalse(revoked.wait(.03));release.set()
            finally:
                release.set();worker.join(4)
                if revoker is not None:revoker.join(4)
        self.assertFalse(worker.is_alive());self.assertFalse(revoker.is_alive());self.assertEqual(errors,[])
        self.assertEqual(results[0].disposition,'metadata_only_no_delivery');self.assertTrue(revoked.is_set())
        with self.assertRaises(SyntheticSubscriptionDenied):self.observe(handle)


if __name__=='__main__':unittest.main()
