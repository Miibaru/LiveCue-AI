"""Synthetic final STT ingestion: one-shot authority, context separation and native reuse."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import threading
import time
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.material_presentation import MaterialPresentation,PresentationDenied
from backend.livecue.application.presentation_contract import encode,validate
from backend.livecue.application.presentation_cards import PresentationCardProjector,PresentationCardDenied
from backend.livecue.application.stt_workflow import SyntheticSTTWorkflow,STTHandoffDenied
from backend.livecue.domain.materials import TextFormat
from backend.livecue.providers.persistent_session_stt import PersistentSessionSTTProvider
from backend.livecue.providers.synthetic_grounded import SyntheticGroundedProvider
from backend.livecue.providers.contracts import (AudioSegment,Cancellation,STTReply,STTNoSpeech,ProviderInfo,TranscriptEvent)


def worker(fn):
    with ThreadPoolExecutor(max_workers=1) as pool:return pool.submit(fn).result(timeout=15)


class HandoffFixture(unittest.TestCase):
    native=False
    mode='transcribe'
    def setUp(self):
        self.provider=PersistentSessionSTTProvider(synthetic_confirmed=True,mode=self.mode)
        self.llm=SyntheticGroundedProvider();self.session=EngineSession('handoff-session',SimulationRegistry((self.provider,),(self.llm,)))
        self.provider.bind_session(self.session);self.flow=MaterialPresentation(self.session,encoder=encode,validator=validate)
        self.bridge=SyntheticSTTWorkflow(self.flow,self.provider,synthetic_confirmed=True);self.session.resume()
        if not self.native:
            self.mock=patch.object(self.provider,'transcribe',side_effect=self.fake);self.call=self.mock.start()
    def tearDown(self):
        self.bridge.close();self.flow.close();self.assertTrue(worker(self.provider.wait_closed))
        self.assertTrue(self.provider.status()['native']['cleanup_verified'],self.provider.status())
        if not self.native:self.mock.stop()
    def fake(self,settings,identity,segment,cancellation):
        info=ProviderInfo(settings.provider,settings.model,settings.revision,settings.device)
        return STTReply(info,(TranscriptEvent(segment.segment_id,1,'합성 확정 발언 '+identity.request_id),))
    def token(self):return Cancellation(time.monotonic()+10,time.monotonic)
    def begin(self,n=1):
        return worker(lambda:self.bridge.begin('request'+str(n),AudioSegment('segment'+str(n),0,b'\x00\x00'*100),
            self.session.snapshot(),user_confirmed=True))
    def consume(self,ticket,token=None):return worker(lambda:self.bridge.consume(ticket,token or self.token()))
    def ingest(self,n=1):return self.consume(self.begin(n))
    def draft(self,n=1):
        ticket=self.flow.prepare('generation'+str(n),'합성',difficulty='easy')
        result=worker(lambda:self.flow.run(ticket,self.token()));self.assertEqual(result.status,'completed')
        return ticket,self.flow.drafts()[0]


class STTHandoffTests(HandoffFixture):
    def test_explicit_confirmation_and_worker_required_before_any_provider_call(self):
        with self.assertRaises(STTHandoffDenied):SyntheticSTTWorkflow(self.flow,self.provider)
        with self.assertRaises(STTHandoffDenied):self.bridge.begin('r',AudioSegment('s',0,b'xx'),self.session.snapshot(),user_confirmed=True)
        with self.assertRaises(STTHandoffDenied):worker(lambda:self.bridge.begin('r',AudioSegment('s',0,b'xx'),self.session.snapshot()))
        self.assertEqual(self.call.call_count,0)

    def test_confirmed_ingest_advances_wire_revision_preserving_runtime_and_no_auto_generation(self):
        before=self.session.snapshot();runtime=self.session._stt_runtime_key(self.begin_identity(before));receipt=self.ingest();after=self.session.snapshot()
        self.assertEqual((after.context_revision,after.epoch,after.paused),(before.context_revision+1,before.epoch+1,False))
        self.assertEqual(receipt.snapshot,after);self.assertEqual(receipt.origin,'simulated_stt')
        self.assertFalse(self.session.is_current(self.begin_identity(before)))
        self.assertTrue(self.session.is_stt_runtime_current(runtime))
        self.assertEqual(self.llm.calls,0);self.assertEqual(tuple(self.flow._speech),('segment1',))
        self.assertNotIn('합성 확정',repr(receipt))
    def begin_identity(self,state):
        from backend.livecue.providers.contracts import Identity
        return Identity(state.session_id,state.config_revision,state.context_revision,state.epoch,'old')

    def test_only_exact_issued_ticket_consumes_once_copied_ticket_does_not_steal_it(self):
        ticket=self.begin()
        with self.assertRaises(STTHandoffDenied):self.consume(replace(ticket))
        self.consume(ticket)
        with self.assertRaises(STTHandoffDenied):self.consume(ticket)
        self.assertEqual(len(self.flow._speech),1)

    def test_foreign_bridge_cannot_consume_ticket_and_original_remains_usable(self):
        ticket=self.begin();other=SyntheticSTTWorkflow(self.flow,self.provider,synthetic_confirmed=True)
        with self.assertRaises(STTHandoffDenied):worker(lambda:other.consume(ticket,self.token()))
        self.consume(ticket)

    def test_mutating_issued_ticket_cannot_rebase_old_event_onto_new_context(self):
        ticket=self.begin();self.session.update_context(expected_revision=self.session.snapshot().context_revision);self.session.resume()
        new=self.session.snapshot()
        object.__setattr__(ticket,'identity',self.begin_identity(new))
        with self.assertRaises(STTHandoffDenied):self.consume(ticket)
        self.assertFalse(self.flow._speech);self.assertIsNone(self.bridge._pending)

    def test_tampered_nonce_or_disposition_is_not_authority(self):
        for n,field in enumerate(('nonce','disposition'),1):
            ticket=self.begin(n);object.__setattr__(ticket,field,'forged')
            with self.assertRaises(STTHandoffDenied):self.consume(ticket)
            self.assertFalse(self.flow._speech)

    def test_fresh_cancellation_cannot_extend_original_handoff_deadline(self):
        now=[0.0]
        self.bridge=SyntheticSTTWorkflow(self.flow,self.provider,synthetic_confirmed=True,clock=lambda:now[0])
        ticket=self.begin();now[0]=6
        with self.assertRaises(STTHandoffDenied):self.consume(ticket,self.token())
        self.assertFalse(self.flow._speech)

    def test_manual_edit_removes_stt_origin_and_keeps_original_pause_contract(self):
        self.ingest();before=self.session.snapshot()
        self.flow.put_transcript(TranscriptEvent('segment1',2,'합성 수동 수정'),expected_revision=1)
        self.assertNotIn('segment1',self.flow._stt_speech)
        self.assertTrue(self.session.snapshot().paused);self.assertGreater(self.session.snapshot().epoch,before.epoch)

    def test_pending_slot_denies_second_dispatch_without_hidden_queue(self):
        ticket=self.begin()
        with self.assertRaises(STTHandoffDenied):self.begin(2)
        self.assertEqual(self.call.call_count,1);self.consume(ticket)

    def test_stop_before_consume_drops_ticket_without_workflow_write(self):
        ticket=self.begin();self.session.stop()
        with self.assertRaises(STTHandoffDenied):self.consume(ticket)
        self.assertFalse(self.flow._speech);self.assertIsNone(self.bridge._pending)

    def test_cancelled_handoff_drops_ticket_and_cannot_be_replayed(self):
        ticket=self.begin();token=self.token();token.cancel()
        with self.assertRaises(STTHandoffDenied):self.consume(ticket,token)
        with self.assertRaises(STTHandoffDenied):self.consume(ticket)
        self.assertFalse(self.flow._speech)

    def test_manual_material_edit_invalidates_staged_transcript(self):
        ticket=self.begin();self.flow.put_material('doc',TextFormat.DIRECT,'합성 참고자료')
        with self.assertRaises(STTHandoffDenied):self.consume(ticket)
        self.assertFalse(self.flow._speech);self.assertTrue(self.session.snapshot().paused)

    def test_partial_or_bad_provider_reply_never_issues_handoff(self):
        def partial(settings,identity,segment,cancel):
            info=ProviderInfo(settings.provider,settings.model,settings.revision,settings.device)
            return STTReply(info,(TranscriptEvent(segment.segment_id,1,'합성 부분',False),))
        self.call.side_effect=partial
        with self.assertRaises(STTHandoffDenied):self.begin()
        self.assertIsNone(self.bridge._pending);self.assertFalse(self.flow._speech)

    def test_no_speech_consumption_does_not_change_context_or_existing_draft(self):
        self.ingest();_,draft=self.draft();before=self.session.snapshot()
        def silence(settings,identity,segment,cancel):return STTNoSpeech(ProviderInfo(settings.provider,settings.model,settings.revision,settings.device),segment.segment_id)
        self.call.side_effect=silence;receipt=self.consume(self.begin(2))
        self.assertEqual(receipt.disposition,'no_speech');self.assertEqual(self.session.snapshot(),before)
        self.assertEqual(self.flow.drafts(),(draft,));self.assertEqual(len(self.flow._speech),1)

    def test_auto_transcripts_roll_at_two_without_unbounded_history(self):
        receipts=[self.ingest(n) for n in (1,2,3,4)]
        self.assertEqual(tuple(self.flow._speech),('segment3','segment4'));self.assertEqual(tuple(self.flow._stt_speech),('segment3','segment4'))
        self.assertEqual(receipts[2].evicted_segment_ids,('segment1',));self.assertEqual(receipts[3].evicted_segment_ids,('segment2',))
        self.assertEqual(self.llm.calls,0)

    def test_full_manual_context_is_not_silently_evicted(self):
        for n in (1,2):self.flow.put_transcript(TranscriptEvent('manual'+str(n),1,'합성 보존 발언'))
        self.session.resume();ticket=self.begin()
        with self.assertRaises(STTHandoffDenied):self.consume(ticket)
        self.assertEqual(tuple(self.flow._speech),('manual1','manual2'))

    def test_new_transcript_invalidates_old_generation_and_projection_retains_origin_gate(self):
        self.ingest();ticket,draft=self.draft()
        card=PresentationCardProjector(self.flow).project(draft,self.token())
        self.assertEqual(card.transcript_evidence[0].origin,'simulated_stt')
        self.ingest(2);self.assertFalse(self.flow.drafts());self.assertFalse(self.session.is_current(draft.identity))
        with self.assertRaises(PresentationDenied):self.flow.run(ticket,self.token())
        self.assertEqual(self.llm.calls,1)

    def test_inflight_llm_is_cancelled_by_append_without_pausing_stt(self):
        self.ingest();ticket=self.flow.prepare('pending-generation','합성');entered=threading.Event();resume=threading.Event();original=self.llm.generate
        def held(*args):entered.set();self.assertTrue(resume.wait(3));return original(*args)
        with patch.object(self.llm,'generate',side_effect=held),ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(self.flow.run,ticket,self.token());self.assertTrue(entered.wait(3))
            try:self.ingest(2)
            finally:resume.set()
            result=future.result(timeout=5)
        self.assertEqual(result.status,'discarded');self.assertFalse(self.session.snapshot().paused);self.assertFalse(self.flow.drafts())

    def test_parallel_stt_reservation_cannot_race_transcript_commit(self):
        ticket=self.begin();entered=threading.Event();resume=threading.Event();original=self.fake
        def held(*args):entered.set();self.assertTrue(resume.wait(3));return original(*args)
        self.call.side_effect=held
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(self.session.transcribe,'parallel',AudioSegment('parallel',0,b'xx'),snapshot=self.session.snapshot());self.assertTrue(entered.wait(3))
            try:
                with self.assertRaises(STTHandoffDenied):self.consume(ticket)
                self.assertFalse(self.flow._speech)
            finally:resume.set()
            self.assertEqual(future.result(timeout=5).status,'completed')

    def test_close_at_final_lock_is_nonblocking_and_cannot_write_transcript(self):
        ticket=self.begin();entered=threading.Event();resume=threading.Event();original=self.session._commit_confirmed_stt_context
        def held(*args):entered.set();self.assertTrue(resume.wait(3));return original(*args)
        with patch.object(self.session,'_commit_confirmed_stt_context',held),ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(self.bridge.consume,ticket,self.token());self.assertTrue(entered.wait(3))
            started=time.monotonic();self.bridge.close();self.assertLess(time.monotonic()-started,.1);resume.set()
            with self.assertRaises(STTHandoffDenied):future.result(timeout=5)
        self.assertFalse(self.flow._speech)

    def test_expiry_while_waiting_for_final_lock_cannot_write_transcript(self):
        now=[0.0];self.bridge=SyntheticSTTWorkflow(self.flow,self.provider,synthetic_confirmed=True,clock=lambda:now[0]);ticket=self.begin()
        entered=threading.Event();resume=threading.Event();original=self.session._commit_confirmed_stt_context
        def held(*args):entered.set();self.assertTrue(resume.wait(3));return original(*args)
        with patch.object(self.session,'_commit_confirmed_stt_context',held),ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(self.bridge.consume,ticket,self.token());self.assertTrue(entered.wait(3));now[0]=6;resume.set()
            with self.assertRaises(STTHandoffDenied):future.result(timeout=5)
        self.assertFalse(self.flow._speech)

    def test_bridge_close_discards_pending_private_event(self):
        ticket=self.begin();self.bridge.close()
        with self.assertRaises(STTHandoffDenied):self.consume(ticket)
        self.assertIsNone(self.bridge._pending);self.assertFalse(self.flow._speech)


class STTHandoffNativeTests(HandoffFixture):
    native=True
    def test_four_ingests_reuse_same_pid_while_context_advances_and_window_rolls(self):
        identity=None;epoch=self.session.snapshot().epoch
        for n in (1,2,3,4):
            receipt=self.ingest(n);current=self.provider.status()['native']['identity']
            if identity is not None:self.assertEqual(identity,current)
            identity=current;self.assertEqual(receipt.snapshot.epoch,epoch+n);self.assertFalse(receipt.snapshot.paused)
        self.assertEqual(self.provider.status()['native']['accepted'],4);self.assertEqual(tuple(self.flow._speech),('segment3','segment4'))
        self.assertFalse(self.provider.status()['stopped']);self.assertEqual(self.llm.calls,0)

    def test_manual_context_update_still_terminates_native_pipeline(self):
        self.ingest();self.flow.put_material('doc',TextFormat.DIRECT,'합성 수동 변경')
        self.assertTrue(worker(self.provider.wait_closed));self.assertTrue(self.provider.status()['native']['cleanup_verified'])
        self.assertTrue(self.session.snapshot().paused)

    def test_stop_at_final_session_fence_prevents_native_result_becoming_fact(self):
        ticket=self.begin();entered=threading.Event();resume=threading.Event();original=self.session._commit_confirmed_stt_context
        def held(*args):entered.set();self.assertTrue(resume.wait(3));return original(*args)
        with patch.object(self.session,'_commit_confirmed_stt_context',held),ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(self.bridge.consume,ticket,self.token());self.assertTrue(entered.wait(3));self.session.stop();resume.set()
            with self.assertRaises(STTHandoffDenied):future.result(timeout=5)
        self.assertFalse(self.flow._speech);self.assertTrue(worker(self.provider.wait_closed))

    def test_grounded_draft_is_invalidated_and_next_stt_still_reuses_native_pipeline(self):
        self.ingest();identity=self.provider.status()['native']['identity'];_,draft=self.draft()
        self.ingest(2);self.assertFalse(self.session.is_current(draft.identity));self.assertFalse(self.flow.drafts())
        self.assertEqual(self.provider.status()['native']['identity'],identity)

if __name__=='__main__':unittest.main()
