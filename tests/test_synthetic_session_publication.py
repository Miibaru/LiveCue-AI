from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from threading import Event,Thread,current_thread
import unittest
from unittest.mock import patch
import test_device_messages as fixtures
import memory_asgi as memory
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.synthetic_session_publication import SyntheticSessionStatePublisher,SessionPublicationDenied
from backend.livecue.application.synthetic_result_subscriptions import SyntheticResultSubscriptions
from backend.livecue.security.pairing import DeviceScope
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.domain.engines import LLMEngine
from backend.livecue.providers.fakes import FakeLLMProvider


class SessionPublicationTests(unittest.TestCase):
    def cancelled_inside_with_change(self,change):
        self.pub.allow(user_confirmed=True);record=self.fx.gate.record
        def cancel(message,token):
            ack=record(message,token);token.cancel()
            if change=='policy':self.pub.allow(user_confirmed=True)
            else:self.session.stop()
            return ack
        with patch.object(self.fx.gate,'record',side_effect=cancel):
            with self.assertRaises(SessionPublicationDenied) as raised:self.prepare()
        from backend.livecue.application.synthetic_session_publication import SessionPublicationDiscarded
        self.assertNotIsInstance(raised.exception,SessionPublicationDiscarded)
        self.assertFalse(self.pub.metadata()['pending']);self.assertEqual(self.pub.metadata()['publication_sequence'],0)
    def test_cancel_inside_gate_with_policy_revision_change_is_fatal(self):self.cancelled_inside_with_change('policy')
    def test_cancel_inside_gate_with_session_close_is_fatal(self):self.cancelled_inside_with_change('closed')
    def test_cancelled_metadata_api_has_no_permit_and_keeps_identity_checks(self):
        from backend.livecue.application.synthetic_session_publication import decode_device_json
        from backend.livecue.security.device_messages import DeviceMessageDenied
        message=decode_device_json(self.wire()).message;token=self.fx.token()
        with self.assertRaises(DeviceMessageDenied):self.fx.gate.consume_cancelled(message,token)
        token.cancel()
        with self.assertRaises(DeviceMessageDenied):self.fx.gate.consume_cancelled(replace(message,session_id='other-session'),token)
        self.assertEqual(self.fx.gate.metadata()['last_sequence'],0)
        self.assertIsNone(self.fx.gate.consume_cancelled(message,token))
        self.assertEqual(self.fx.gate.metadata()['last_sequence'],1)
        self.fx.gate.close()
        with self.assertRaises(DeviceMessageDenied):self.fx.gate.consume_cancelled(message,token)

    def test_cancel_inside_gate_is_discarded_but_expired_policy_is_fatal(self):
        from backend.livecue.application.synthetic_session_publication import SessionPublicationDiscarded
        self.pub.allow(user_confirmed=True);record=self.fx.gate.record
        def cancel(message,token):
            ack=record(message,token);token.cancel();return ack
        with patch.object(self.fx.gate,'record',side_effect=cancel):
            with self.assertRaises(SessionPublicationDiscarded):self.prepare()
        self.assertEqual(self.fx.gate.metadata()['last_sequence'],1)
        handle,token=self.prepare(self.wire(2));self.release(handle,token)
        def expire(message,token):
            ack=record(message,token);token.cancel();self.clock[0]=1000.;return ack
        with patch.object(self.fx.gate,'record',side_effect=expire):
            with self.assertRaises(SessionPublicationDenied):self.prepare(self.wire(3))

    def test_continuous_receipt_window_bounds_changed_id_replay(self):
        from backend.livecue.application.synthetic_session_publication import SessionPublicationDiscarded
        self.fx.gate._continuous=True;self.pub.allow(user_confirmed=True)
        handle,token=self.prepare();self.release(handle,token)
        with self.assertRaises(SessionPublicationDenied):self.prepare(self.wire(2,'state-1'))
        for sequence in range(2,11):
            handle,token=self.prepare(self.wire(sequence));self.release(handle,token)
        before=self.pub.metadata()['publication_sequence']
        with self.assertRaises(SessionPublicationDiscarded):self.prepare(self.wire(11,'state-1'))
        self.assertEqual(self.pub.metadata()['publication_sequence'],before)
        self.assertEqual(self.fx.gate.metadata()['last_sequence'],11)

    def setUp(self):
        self.fx=fixtures.DeviceMessageTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.provider=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.session=EngineSession('synthetic-session',SimulationRegistry(llm=(self.provider,)))
        self.clock=[100.0];self.pool=ThreadPoolExecutor(1,thread_name_prefix='StatePublicationOwner')
        self.pub=SyntheticSessionStatePublisher(self.session,self.fx.registry,synthetic_mode=True,clock=lambda:self.clock[0])
        self.addCleanup(self.cleanup)
    def cleanup(self):
        self.pub.close();self.pool.shutdown(wait=True);self.session.stop();self.assertEqual(self.provider.calls,0)
    def tearDown(self):self.fx.tearDown()
    def wire(self,sequence=1,request_id=None,events=None):
        return json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=self.fx.connection.connection_id,
            session_id='synthetic-session',request_id=request_id or 'state-'+str(sequence),sequence=sequence,
            payload=dict(events=events or ['session.state']))).encode()
    def call(self,fn,*args,**kwargs):return self.pool.submit(fn,*args,**kwargs).result(4)
    def prepare(self,wire=None,token=None):
        token=token or self.fx.token();return self.call(self.pub.prepare,self.fx.gate,wire or self.wire(),token),token
    def active(self):self.pub.allow(user_confirmed=True);return self.prepare()
    def release(self,handle,token):return self.call(self.pub.release,handle,token)
    def test_cold_construction_and_explicit_local_policy(self):
        with self.assertRaises(SessionPublicationDenied):SyntheticSessionStatePublisher(self.session,self.fx.registry)
        with self.assertRaises(SessionPublicationDenied):self.prepare()
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],0);self.assertFalse(self.pub.metadata()['enabled'])
        with self.assertRaises(SessionPublicationDenied):self.pub.allow()
        for ttl in (True,0,301,float('nan')):
            with self.assertRaises(SessionPublicationDenied):self.pub.allow(user_confirmed=True,ttl=ttl)
    def test_prepare_is_inert_release_has_exact_bounded_correlated_schema(self):
        handle,token=self.active();self.assertFalse(hasattr(handle,'wire'));self.assertNotIn('synthetic',repr(handle))
        row=json.loads(self.release(handle,token));self.assertEqual(set(row),{'protocol_version','type','connection_id','session_id','request_id',
            'request_sequence','publication_sequence','policy_revision','config_revision','context_revision','epoch','paused','closed','synthetic'})
        self.assertEqual(row['request_id'],'state-1');self.assertEqual(row['connection_id'],self.fx.connection.connection_id)
        self.assertEqual(row['request_sequence'],1);self.assertEqual(row['publication_sequence'],1)
        self.assertTrue(row['paused']);self.assertFalse(row['closed']);self.assertIs(row['synthetic'],True)
        self.assertLessEqual(len(json.dumps(row).encode()),1024);self.assertFalse(self.pub.metadata()['pending'])
    def test_main_thread_and_async_loop_cannot_prepare_or_release(self):
        self.pub.allow(user_confirmed=True)
        with self.assertRaises(SessionPublicationDenied):self.pub.prepare(self.fx.gate,self.wire(),self.fx.token())
        async def check():
            with self.assertRaises(SessionPublicationDenied):self.pub.prepare(self.fx.gate,self.wire(),self.fx.token())
        self.call(memory.run,check())
        handle,token=self.prepare()
        with self.assertRaises(SessionPublicationDenied):self.pub.release(handle,token)
        self.assertTrue(self.release(handle,token))
    def test_one_exact_owner_thread_and_single_pending_handle(self):
        handle,token=self.active()
        with ThreadPoolExecutor(1) as other:
            with self.assertRaises(SessionPublicationDenied):other.submit(self.pub.release,handle,token).result(2)
        with self.assertRaises(SessionPublicationDenied):self.prepare(self.wire(2))
        self.assertEqual(self.fx.gate.metadata()['last_sequence'],1);self.assertTrue(self.release(handle,token))
    def test_single_use_original_object_and_original_cancellation_required(self):
        handle,token=self.active()
        with self.assertRaises(SessionPublicationDenied):self.release(replace(handle),token)
        with self.assertRaises(SessionPublicationDenied):self.release(handle,self.fx.token())
        self.assertTrue(self.release(handle,token))
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
    def test_cancel_before_admission_and_after_prepare(self):
        self.pub.allow(user_confirmed=True);token=self.fx.token();token.cancel()
        with self.assertRaises(SessionPublicationDenied):self.prepare(token=token)
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],1)
        handle,token=self.prepare(self.wire(2));token.cancel()
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
        self.assertFalse(self.pub.metadata()['pending'])
    def test_context_pause_resume_settings_stop_before_release_discard_old_state(self):
        # Every change alters the actual session snapshot; no legacy callback is an export permit.
        for change in ('context','resume','stop'):
            with self.subTest(change=change):
                if change!='context':
                    self.pub.close();self.session.stop();self.session=EngineSession('synthetic-session',SimulationRegistry())
                    self.pub=SyntheticSessionStatePublisher(self.session,self.fx.registry,synthetic_mode=True,clock=lambda:self.clock[0])
                self.pub.allow(user_confirmed=True);sequence=self.fx.gate.metadata()['last_sequence']+1
                handle,token=self.prepare(self.wire(sequence))
                if change=='context':self.session.update_context(expected_revision=self.session.snapshot().context_revision)
                elif change=='resume':self.session.resume()
                else:self.session.stop()
                with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
                self.assertFalse(self.pub.metadata()['pending'])
    def test_disable_reallow_changes_policy_invalidates_pending_without_reusing_nonce(self):
        handle,token=self.active();self.pub.disable();self.pub.allow(user_confirmed=True)
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
        with self.assertRaises(SessionPublicationDenied):self.prepare(self.wire(2,request_id='state-1'))
        handle2,token2=self.prepare(self.wire(2));row=json.loads(self.release(handle2,token2))
        self.assertGreater(row['policy_revision'],handle.policy_revision);self.assertEqual(row['publication_sequence'],2)
    def test_policy_expiry_at_release(self):
        self.pub.allow(user_confirmed=True,ttl=1);handle,token=self.prepare();self.clock[0]+=1
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
    def test_credential_expiry_at_release(self):
        handle,token=self.active();self.fx.clock[0]+=11
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
    def test_results_permission_revocation_at_release(self):
        handle,token=self.active();self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True)
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
    def test_bad_or_backwards_clock_disables_publication(self):
        handle,token=self.active();self.clock[0]=99
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
        self.assertTrue(self.pub.metadata()['closed']);self.assertFalse(self.pub.metadata()['pending'])
    def test_results_scope_required_even_when_control_and_local_policy_exist(self):
        self.fx.gate.close();self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True)
        scopes=frozenset({DeviceScope.CONTROL});offer=self.fx.registry.open_window(self.fx.fingerprint,scopes,user_confirmed=True)
        pending=self.fx.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic-only-control',scopes,self.fx.fingerprint)
        c=self.fx.registry.approve(pending,user_confirmed=True)
        self.fx.connection=self.fx.registry.open_connection(c.token_id,c.token,c.device_id,self.fx.fingerprint)
        self.fx.gate=OfflineMessageGate(self.fx.registry,self.fx.connection,'synthetic-session');self.addCleanup(self.fx.gate.close)
        self.pub.allow(user_confirmed=True)
        with self.assertRaises(SessionPublicationDenied):self.prepare()
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],0)
    def test_wrong_topic_untrusted_confirmation_and_wrong_session_are_data_not_policy(self):
        self.pub.allow(user_confirmed=True)
        rows=[json.loads(self.wire(events=['question.result'])),json.loads(self.wire())]
        rows[1]['payload']['user_confirmed']=True
        wrong=json.loads(self.wire());wrong['session_id']='other';rows.append(wrong)
        for row in rows:
            with self.assertRaises(SessionPublicationDenied):self.prepare(json.dumps(row).encode())
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],0)
    def test_existing_subscription_observation_or_forged_handle_is_not_export_permission(self):
        book=SyntheticResultSubscriptions(self.session,self.fx.registry,clock=lambda:100.0);self.addCleanup(book.close)
        from backend.livecue.security.device_json import ResultTopic
        book.allow_synthetic_topics(frozenset({ResultTopic.SESSION}),user_confirmed=True)
        handle=book.subscribe_synthetic(self.fx.gate,self.wire(),self.fx.token())
        observation=book.observe_synthetic(handle,ResultTopic.SESSION,self.fx.token())
        self.pub.allow(user_confirmed=True)
        with self.assertRaises(SessionPublicationDenied):self.release(observation,self.fx.token())
        self.assertEqual(self.pub.metadata()['issued_requests'],0)
    def test_requests_bounded_and_discard_cannot_reissue_previous_nonce(self):
        self.pub.allow(user_confirmed=True)
        with patch.object(self.pub,'MAX_REQUESTS',2):
            for sequence in (1,2):
                handle,token=self.prepare(self.wire(sequence));self.call(self.pub.discard,handle)
            with self.assertRaises(SessionPublicationDenied):self.prepare(self.wire(3))
        self.assertEqual(self.pub.metadata()['issued_requests'],2);self.assertEqual(self.fx.gate.metadata()['last_sequence'],2)
    def test_cancel_during_encoding_wins_before_final_handoff(self):
        handle,token=self.active();entered=Event();release=Event();dumps=json.dumps
        def blocked(*a,**k):entered.set();release.wait(2);return dumps(*a,**k)
        with patch('backend.livecue.application.synthetic_session_publication.json.dumps',side_effect=blocked):
            future=self.pool.submit(self.pub.release,handle,token)
            try:self.assertTrue(entered.wait(1));token.cancel()
            finally:release.set()
            with self.assertRaises(SessionPublicationDenied):future.result(3)
        self.assertFalse(self.pub.metadata()['pending'])
    def test_context_change_before_final_session_commit_wins_real_thread_race(self):
        handle,token=self.active();entered=Event();release=Event();commit=self.session.commit_local_if_current
        def blocked(*a,**k):entered.set();release.wait(2);return commit(*a,**k)
        with patch.object(self.session,'commit_local_if_current',side_effect=blocked):
            future=self.pool.submit(self.pub.release,handle,token)
            try:self.assertTrue(entered.wait(1));self.session.update_context(expected_revision=1)
            finally:release.set()
            with self.assertRaises(SessionPublicationDenied):future.result(3)
    def test_handoff_held_session_lock_serializes_later_context_change(self):
        handle,token=self.active();entered=Event();release=Event();done=Event();attempt=Event();dumps=json.dumps
        def blocked(*a,**k):entered.set();release.wait(2);return dumps(*a,**k)
        def mutate():attempt.set();self.session.update_context(expected_revision=1);done.set()
        with patch('backend.livecue.application.synthetic_session_publication.json.dumps',side_effect=blocked):
            future=self.pool.submit(self.pub.release,handle,token);thread=Thread(target=mutate)
            try:
                self.assertTrue(entered.wait(1));thread.start();self.assertTrue(attempt.wait(1));self.assertFalse(done.wait(.02))
            finally:release.set()
            row=json.loads(future.result(3));thread.join(2)
        self.assertTrue(done.is_set());self.assertEqual(row['context_revision'],1);self.assertEqual(self.session.snapshot().context_revision,2)
    def test_close_invalidates_policy_and_issued_metadata(self):
        handle,token=self.active();self.pub.close()
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
        with self.assertRaises(SessionPublicationDenied):self.pub.allow(user_confirmed=True)
        self.assertFalse(self.pub.metadata()['enabled']);self.assertFalse(self.pub.metadata()['pending'])

    def test_engine_settings_change_invalidates_prepared_snapshot(self):
        from backend.livecue.domain.engines import LLMSettings
        handle,token=self.active()
        self.session.update_llm(LLMSettings(LLMEngine.LLAMA_CPP_GEMMA,'synthetic-new-model','revision','CPU'),expected_revision=1)
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
        handle2,token2=self.prepare(self.wire(2));row=json.loads(self.release(handle2,token2))
        self.assertEqual(row['config_revision'],2);self.assertNotIn('synthetic-new-model',str(row))
    def test_original_cancellation_deadline_expiry_before_handoff(self):
        from backend.livecue.providers.contracts import Cancellation
        self.pub.allow(user_confirmed=True);token=Cancellation(101,lambda:self.clock[0]);handle,token=self.prepare(token=token)
        self.clock[0]=101
        with self.assertRaises(SessionPublicationDenied):self.release(handle,token)
        self.assertFalse(self.pub.metadata()['pending'])
    def test_foreign_registry_gate_does_not_consume_issued_request(self):
        other=fixtures.DeviceMessageTests();other.setUp();self.addCleanup(other.doCleanups)
        self.pub.allow(user_confirmed=True)
        with self.assertRaises(SessionPublicationDenied):self.call(self.pub.prepare,other.gate,self.wire(),self.fx.token())
        self.assertEqual(self.pub.metadata()['issued_requests'],0);self.assertEqual(other.gate.metadata()['recorded_count'],0)
