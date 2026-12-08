from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import memory_asgi as memory
import json
from threading import Event,Thread
import unittest
from unittest.mock import patch
import test_synthetic_generation as generation
import test_device_messages as devices
from backend.livecue.application.synthetic_review_publication import SyntheticReviewPublisher,ReviewPublicationDenied as Denied
from backend.livecue.application.synthetic_session_publication import SyntheticSessionStatePublisher
from backend.livecue.application.synthetic_result_subscriptions import SyntheticResultSubscriptions
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.review_card_wire import decode_review_card,encode_review_card
from backend.livecue.application.synthetic_generation import GenerationCommand as C,GenerationMode as M
from backend.livecue.domain.materials import TextFormat
from backend.livecue.domain.engines import LLMSettings,LLMEngine
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.security.device_json import ResultTopic as T
from backend.livecue.security.pairing import DeviceScope


class ReviewPublicationTests(unittest.TestCase):
    def setUp(self):
        self.fx=generation.SyntheticGenerationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.dev=devices.DeviceMessageTests();self.dev.setUp();self.addCleanup(self.dev.doCleanups)
        self.dev.gate.close();self.connection=self.dev.open_connection()
        self.gate=OfflineMessageGate(self.dev.registry,self.connection,self.fx.session.snapshot().session_id)
        self.addCleanup(self.gate.close);self.clock=[100.0]
        self.pub=SyntheticReviewPublisher(self.fx.p,self.fx.i,self.dev.registry,synthetic_mode=True,clock=lambda:self.clock[0])
        self.pool=ThreadPoolExecutor(1,thread_name_prefix='ReviewPublicationOwner');self.addCleanup(self.cleanup)
        doc=self.fx.p.put_material('ref',TextFormat.DIRECT,'합성 배터리😀 충전 조건은 30분이다.')
        self.fx.p.select_materials(((doc.document_id,doc.revision),),user_confirmed=True)
        self.fx.speech('합성 배터리😀 충전 조건을 설명합니다.')
        self.assertEqual(self.fx.run_command(C(M.PRESENTATION,'배터리','hard')).status,'completed')
        self.draft=self.fx.p.drafts()[0];self.expected_calls=1
    def cleanup(self):
        self.pub.close();self.pool.shutdown(wait=True);self.fx.session.stop()
        self.assertEqual(self.fx.provider.calls,self.expected_calls);self.dev.tearDown()
    def call(self,fn,*args,**kwargs):return self.pool.submit(fn,*args,**kwargs).result(4)
    def wire(self,sequence=1,request_id=None,topics=None):
        return json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=self.connection.connection_id,
            session_id=self.fx.session.snapshot().session_id,request_id=request_id or 'body-'+str(sequence),sequence=sequence,
            payload=dict(events=topics or ['question.result']))).encode()
    def allow(self,topics=frozenset({T.QUESTION}),**kwargs):self.pub.allow_bodies(topics,user_confirmed=True,**kwargs)
    def prepare(self,sequence=1,draft=None,wire=None,token=None):
        token=token or self.fx.token()
        return self.call(self.pub.prepare,self.gate,wire or self.wire(sequence),self.draft if draft is None else draft,token),token
    def active(self):self.allow();return self.prepare()
    def release(self,h,t):return self.call(self.pub.release,h,t)
    def interview(self):
        self.fx.seed_interview();self.assertEqual(self.fx.run_command(C(M.INTERVIEW)).status,'completed')
        self.expected_calls+=1;return self.fx.i.drafts()[0]
    def test_cold_default_and_explicit_body_topics_only(self):
        with self.assertRaises(Denied):SyntheticReviewPublisher(self.fx.p,self.fx.i,self.dev.registry)
        with self.assertRaises(Denied):self.prepare()
        self.assertEqual(self.gate.metadata()['recorded_count'],0)
        for topics in (frozenset(),frozenset({T.SESSION}),frozenset({'question.result'}),{T.QUESTION}):
            with self.assertRaises(Denied):self.pub.allow_bodies(topics,user_confirmed=True)
        with self.assertRaises(Denied):self.pub.allow_bodies(frozenset({T.QUESTION}))
        for ttl in (True,0,301,float('nan')):
            with self.assertRaises(Denied):self.allow(ttl=ttl)
    def test_correlated_delivery_preserves_original_identity_and_exact_evidence(self):
        h,t=self.active();self.assertFalse(hasattr(h,'wire'));self.assertNotIn('body-1',repr(h))
        wire=self.release(h,t);row=json.loads(wire);payload=row['payload']
        self.assertEqual(set(row),{'protocol_version','type','connection_id','session_id','request_id','request_sequence',
            'publication_sequence','policy_revision','topic','synthetic','payload'})
        self.assertEqual(row['type'],'review.delivery');self.assertEqual(row['topic'],'question.result')
        self.assertEqual(row['request_id'],'body-1');self.assertNotEqual(row['request_id'],payload['identity']['request_id'])
        self.assertEqual(row['request_sequence'],1);self.assertEqual(row['connection_id'],self.connection.connection_id)
        self.assertEqual(payload,decode_review_card(encode_review_card(PresentationCardProjector(self.fx.p).project(self.draft,self.fx.token()))))
        self.assertIn('😀',payload['card']['reference_evidence'][0]['quote']);self.assertLessEqual(len(wire),65536)
        self.assertFalse(self.pub.metadata()['pending']);self.assertIsNone(self.pub._draft)
        with self.assertRaises(Denied):self.release(h,t)
    def test_interview_opt_in_separate_and_registered_facts_only(self):
        d=self.interview();self.allow()
        with self.assertRaises(Denied):self.prepare(draft=d,wire=self.wire(topics=['interview.suggestion']))
        self.assertEqual(self.gate.metadata()['recorded_count'],0)
        self.allow(frozenset({T.INTERVIEW}));h,t=self.prepare(draft=d,wire=self.wire(topics=['interview.suggestion']))
        wire=self.release(h,t);row=json.loads(wire)
        self.assertEqual(row['payload']['mode'],'interview');self.assertEqual(row['topic'],'interview.suggestion')
        self.assertEqual(row['payload']['card']['experiences'][0]['facts'][0]['section'],'action')
        self.assertNotIn('미등록 메모',wire.decode('utf-8'))
    def test_metadata_permission_and_observation_never_enable_body_export(self):
        book=SyntheticResultSubscriptions(self.fx.session,self.dev.registry,clock=lambda:100.)
        self.addCleanup(book.close);book.allow_synthetic_topics(frozenset({T.QUESTION}),user_confirmed=True)
        sub=book.subscribe_synthetic(self.gate,self.wire(),self.fx.token());obs=book.observe_synthetic(sub,T.QUESTION,self.fx.token())
        with self.assertRaises(Denied):self.prepare(2)
        with self.assertRaises(Denied):self.release(obs,self.fx.token())
        self.assertEqual(self.pub.metadata()['issued_requests'],0)
    def test_session_state_permission_never_enables_body_export(self):
        state=SyntheticSessionStatePublisher(self.fx.session,self.dev.registry,synthetic_mode=True)
        self.addCleanup(state.close);state.allow(user_confirmed=True)
        h=self.call(state.prepare,self.gate,self.wire(topics=['session.state']),self.fx.token())
        self.assertTrue(h)
        with self.assertRaises(Denied):self.prepare(2)
    def test_projected_decoded_or_copied_draft_is_not_owned(self):
        card=PresentationCardProjector(self.fx.p).project(self.draft,self.fx.token());self.allow()
        for seq,d in enumerate((card,decode_review_card(encode_review_card(card)),replace(self.draft)),1):
            with self.assertRaises(Denied):self.prepare(seq,draft=d)
        self.assertFalse(self.pub.metadata()['pending']);self.assertEqual(self.pub.metadata()['issued_requests'],3)
    def test_bad_subscription_schema_topics_or_wire_boolean_do_not_consume_gate(self):
        self.allow(frozenset({T.QUESTION,T.INTERVIEW}))
        rows=[json.loads(self.wire(topics=['session.state'])),json.loads(self.wire(topics=['question.result','interview.suggestion']))]
        bad=json.loads(self.wire());bad['payload']['user_confirmed']=True;rows.append(bad)
        bad=json.loads(self.wire());bad['session_id']='other';rows.append(bad)
        for row in rows:
            with self.assertRaises(Denied):self.prepare(wire=json.dumps(row).encode())
        self.assertEqual(self.gate.metadata()['recorded_count'],0)
    def test_foreign_registry_and_session_gate_rejected(self):
        self.allow()
        with self.assertRaises(Denied):self.call(self.pub.prepare,self.dev.gate,self.wire(),self.draft,self.fx.token())
        self.assertEqual(self.pub.metadata()['issued_requests'],0)
    def test_only_results_scope_can_prepare(self):
        self.gate.close();self.dev.registry.revoke_device(self.dev.credential.device_id,user_confirmed=True)
        scopes=frozenset({DeviceScope.CONTROL})
        offer=self.dev.registry.open_window(self.dev.fingerprint,scopes,user_confirmed=True)
        pending=self.dev.registry.request_pairing(offer.offer_id,offer.challenge,'control-only',scopes,self.dev.fingerprint)
        cred=self.dev.registry.approve(pending,user_confirmed=True)
        self.connection=self.dev.registry.open_connection(cred.token_id,cred.token,cred.device_id,self.dev.fingerprint)
        self.gate=OfflineMessageGate(self.dev.registry,self.connection,self.fx.session.snapshot().session_id);self.addCleanup(self.gate.close)
        self.allow()
        with self.assertRaises(Denied):self.prepare()
        self.assertEqual(self.pub.metadata()['issued_requests'],0)
    def test_single_pending_then_nonce_cannot_be_reissued_even_after_discard(self):
        h,t=self.active()
        with self.assertRaises(Denied):self.prepare(2)
        self.call(self.pub.discard,h)
        with self.assertRaises(Denied):self.prepare(2,wire=self.wire(2,request_id='body-1'))
        h2,t2=self.prepare(2);self.assertEqual(json.loads(self.release(h2,t2))['publication_sequence'],2)
    def test_forged_handle_token_and_other_thread_cannot_release_original(self):
        h,t=self.active()
        for handle,token in ((replace(h),t),(h,self.fx.token())):
            with self.assertRaises(Denied):self.release(handle,token)
        with ThreadPoolExecutor(1) as other:
            with self.assertRaises(Denied):other.submit(self.pub.release,h,t).result(2)
        self.assertTrue(self.release(h,t))
    def test_main_thread_and_async_loop_never_project_bodies(self):
        self.allow()
        with self.assertRaises(Denied):self.pub.prepare(self.gate,self.wire(),self.draft,self.fx.token())
        async def check():
            with self.assertRaises(Denied):self.pub.prepare(self.gate,self.wire(),self.draft,self.fx.token())
        self.call(memory.run,check());h,t=self.prepare()
        with self.assertRaises(Denied):self.pub.release(h,t)
        self.assertTrue(self.release(h,t))
    def test_cancel_after_prepare_discards_pending_reference(self):
        h,t=self.active();t.cancel()
        with self.assertRaises(Denied):self.release(h,t)
        self.assertFalse(self.pub.metadata()['pending']);self.assertIsNone(self.pub._draft)
    def test_cancellation_deadline_expiry_discards(self):
        self.allow();t=Cancellation(101,lambda:self.clock[0]);h,t=self.prepare(token=t);self.clock[0]=101
        with self.assertRaises(Denied):self.release(h,t)
    def test_three_second_request_deadline_cannot_be_extended_by_policy(self):
        h,t=self.active();self.clock[0]=103
        with self.assertRaises(Denied):self.release(h,t)
        self.assertFalse(self.pub.metadata()['pending'])
    def test_local_body_policy_expiry_and_reallow_invalidate_handles(self):
        self.allow(ttl=1);h,t=self.prepare();self.clock[0]+=1
        with self.assertRaises(Denied):self.release(h,t)
        self.allow();h2,t2=self.prepare(2);self.pub.disable();self.allow()
        with self.assertRaises(Denied):self.release(h2,t2)
        with self.assertRaises(Denied):self.prepare(3,wire=self.wire(3,request_id='body-2'))
    def test_current_results_credential_expiry_rejects(self):
        h,t=self.active();self.dev.clock[0]+=11
        with self.assertRaises(Denied):self.release(h,t)
    def test_results_revocation_rejects(self):
        h,t=self.active();self.dev.registry.revoke_device(self.dev.credential.device_id,user_confirmed=True)
        with self.assertRaises(Denied):self.release(h,t)
    def test_connection_close_rejects(self):
        h,t=self.active();self.gate.close()
        with self.assertRaises(Denied):self.release(h,t)
    def test_session_context_change_rejects_original_card(self):
        h,t=self.active();self.fx.session.update_context(expected_revision=self.fx.session.snapshot().context_revision)
        with self.assertRaises(Denied):self.release(h,t)
    def test_settings_change_rejects_original_card(self):
        h,t=self.active();self.fx.session.update_llm(LLMSettings(LLMEngine.LLAMA_CPP_GEMMA,'changed','revision','CPU'),expected_revision=1)
        with self.assertRaises(Denied):self.release(h,t)
    def test_pause_and_stop_do_not_export_previous_running_card(self):
        h,t=self.active();self.fx.session.pause()
        with self.assertRaises(Denied):self.release(h,t)
        self.fx.session.stop()
        with self.assertRaises(Denied):self.prepare(2)
    def test_material_edit_invalidates_prepared_body(self):
        h,t=self.active();self.fx.p.put_material('ref',TextFormat.DIRECT,'바뀐 합성 배터리 조건',expected_revision=1)
        with self.assertRaises(Denied):self.release(h,t)
    def test_dismissed_draft_cannot_be_exported(self):
        h,t=self.active();self.fx.p.dismiss_review(self.draft,self.fx.token(),user_confirmed=True)
        with self.assertRaises(Denied):self.release(h,t)
    def test_interview_question_edit_invalidates_direction(self):
        d=self.interview();self.allow(frozenset({T.INTERVIEW}));h,t=self.prepare(draft=d,wire=self.wire(topics=['interview.suggestion']))
        self.fx.i.set_question('수정된 합성 질문',expected_revision=1)
        with self.assertRaises(Denied):self.release(h,t)
    def test_experience_confirmation_revocation_invalidates_direction(self):
        d=self.interview();self.allow(frozenset({T.INTERVIEW}));h,t=self.prepare(draft=d,wire=self.wire(topics=['interview.suggestion']))
        self.fx.i.revoke_experience('experience',1)
        with self.assertRaises(Denied):self.release(h,t)
    def test_bad_backwards_clock_closes_and_drops(self):
        h,t=self.active();self.clock[0]=99
        with self.assertRaises(Denied):self.release(h,t)
        self.assertTrue(self.pub.metadata()['closed']);self.assertFalse(self.pub.metadata()['pending'])
    def test_bounded_request_history_and_sequence_overflow(self):
        self.allow()
        with patch.object(self.pub,'MAX_REQUESTS',2):
            for seq in (1,2):
                h,t=self.prepare(seq);self.call(self.pub.discard,h)
            with self.assertRaises(Denied):self.prepare(3)
        self.pub._sequence=2**63-1
        with self.assertRaises(Denied):self.prepare(3)
        self.assertEqual(self.gate.metadata()['last_sequence'],2)
    def test_oversized_final_envelope_is_not_handed_off(self):
        h,t=self.active()
        with patch.object(self.pub,'MAX_BYTES',100):
            with self.assertRaises(Denied):self.release(h,t)
        self.assertFalse(self.pub.metadata()['pending'])
    def test_cancellation_during_encoding_wins_final_fence(self):
        h,t=self.active();entered=Event();go=Event()
        from backend.livecue.application import synthetic_review_publication as module
        encoder=module.encode_review_card
        def blocked(card):entered.set();go.wait(2);return encoder(card)
        with patch.object(module,'encode_review_card',side_effect=blocked):
            future=self.pool.submit(self.pub.release,h,t)
            try:self.assertTrue(entered.wait(1));t.cancel()
            finally:go.set()
            with self.assertRaises(Denied):future.result(3)
        self.assertFalse(self.pub.metadata()['pending'])
    def test_context_change_before_final_session_fence_wins_thread_race(self):
        h,t=self.active();entered=Event();go=Event();commit=self.fx.session.commit_local_if_current
        def blocked(*a,**k):entered.set();go.wait(2);return commit(*a,**k)
        with patch.object(self.fx.session,'commit_local_if_current',side_effect=blocked):
            future=self.pool.submit(self.pub.release,h,t)
            try:
                self.assertTrue(entered.wait(1));self.fx.session.update_context(expected_revision=self.fx.session.snapshot().context_revision)
            finally:go.set()
            with self.assertRaises(Denied):future.result(3)
    def test_material_edit_serializes_after_workflow_handoff_lock(self):
        h,t=self.active();entered=Event();go=Event();attempt=Event();done=Event();errors=[]
        from backend.livecue.application import synthetic_review_publication as module
        encoder=module.encode_review_card
        def blocked(card):entered.set();go.wait(2);return encoder(card)
        def edit():
            attempt.set()
            try:self.fx.p.put_material('ref',TextFormat.DIRECT,'다음 합성 조건',expected_revision=1)
            except Exception as e:errors.append(type(e).__name__)
            finally:done.set()
        with patch.object(module,'encode_review_card',side_effect=blocked):
            future=self.pool.submit(self.pub.release,h,t);thread=Thread(target=edit)
            try:
                self.assertTrue(entered.wait(1));thread.start();self.assertTrue(attempt.wait(1));self.assertFalse(done.wait(.02))
            finally:go.set()
            row=json.loads(future.result(3));thread.join(2)
        self.assertFalse(thread.is_alive());self.assertTrue(done.is_set());self.assertEqual(errors,[])
        self.assertEqual(row['payload']['card']['reference_evidence'][0]['revision'],1)
        self.assertFalse(self.fx.p.drafts())
    def test_close_is_terminal_and_releases_pending_source(self):
        h,t=self.active();self.pub.close()
        with self.assertRaises(Denied):self.release(h,t)
        with self.assertRaises(Denied):self.allow()
        self.assertIsNone(self.pub._draft);self.assertFalse(self.pub.metadata()['pending'])
