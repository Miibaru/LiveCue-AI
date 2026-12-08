from dataclasses import replace
import json
from pathlib import Path
import sys
import time
from threading import Event,Thread
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'scripts'))
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.material_presentation import MaterialPresentation,PresentationDenied
from backend.livecue.domain.engines import LLMEngine,LLMSettings,STTSettings
from backend.livecue.domain.materials import MaterialDenied,TextFormat
from backend.livecue.providers.contracts import Cancellation,TranscriptEvent
from material_contract_v2 import encode,validate
from synthetic_presentation import SyntheticPresentationProvider


class MaterialPresentationTests(unittest.TestCase):
    def setup_flow(self,session_id='synthetic-session',*,encoder=encode,validator=validate,engine=LLMEngine.LLAMA_CPP_GEMMA):
        provider=SyntheticPresentationProvider(engine)
        session=EngineSession(session_id,SimulationRegistry(llm=(provider,)))
        flow=MaterialPresentation(session,encoder=encoder,validator=validator);session.resume();self.addCleanup(flow.close)
        return flow,session,provider
    def setUp(self):
        self.flow,self.session,self.provider=self.setup_flow()
        self.network=[]
        def deny(*a,**k):self.network.append(True);raise AssertionError('Network forbidden')
        for target in ['socket.create_connection','socket.socket.connect','socket.socket.connect_ex','socket.getaddrinfo']:
            p=patch(target,side_effect=deny);p.start();self.addCleanup(p.stop)
    def tearDown(self):self.assertEqual(self.network,[])
    def seed(self,flow=None,*,text='합성 배터리 충전 시간은 30분이다.'):
        f=flow or self.flow;doc=f.put_material('doc-1',TextFormat.DIRECT,text)
        f.select_materials(((doc.document_id,doc.revision),),user_confirmed=True)
        f.put_transcript(TranscriptEvent('speech-1',1,'합성 발표에서 배터리 충전 조건을 설명합니다.'))
        # Explicit synthetic caller resume; production never resumes after edits.
        f._session.resume()
        return doc
    def token(self):return Cancellation(time.monotonic()+20,time.monotonic)
    def ticket(self,id='request-1'):
        self.session.resume() # Simulate explicit user start after fixture edits.
        return self.flow.prepare(id,'배터리 충전',difficulty='hard')
    def test_valid_draft_separates_speech_reference_and_global_positions(self):
        doc=self.seed();ticket=self.ticket();result=self.flow.run(ticket,self.token())
        self.assertEqual((result.status,result.code),('completed','review_draft_in_memory'))
        draft,=self.flow.drafts();card=json.loads(draft.body)
        self.assertTrue(card['transcript_evidence']);self.assertTrue(card['reference_evidence']);self.assertTrue(draft.review_required)
        source_id,span=draft.reference_spans[0]
        self.assertEqual(source_id,card['reference_evidence'][0]['source_id'])
        self.assertEqual(doc.text[span.start:span.end],span.quote);self.assertEqual(span.document_id,'doc-1')
        self.assertNotIn(doc.text,repr(draft));self.assertNotIn(doc.text,repr(ticket))
    def test_reference_only_partial_or_invalid_speech_never_calls_provider(self):
        doc=self.flow.put_material('doc-1',TextFormat.DIRECT,'합성 배터리 자료')
        self.flow.select_materials(((doc.document_id,doc.revision),),user_confirmed=True)
        with self.assertRaises(PresentationDenied):self.ticket()
        for event in [TranscriptEvent('s',1,'합성',False),TranscriptEvent('s',True,'합성'),TranscriptEvent('s',1,'\ud800'),TranscriptEvent('s',1,'합성',start_sample=0,end_sample=True)]:
            with self.assertRaises(PresentationDenied):self.flow.put_transcript(event)
        self.assertEqual(self.provider.calls,0)
    def test_no_reference_draft_keeps_explicit_missing_marker(self):
        self.flow.put_transcript(TranscriptEvent('s',1,'합성 발표'))
        result=self.flow.run(self.ticket(),self.token());self.assertEqual(result.status,'completed')
        draft,=self.flow.drafts();self.assertEqual(json.loads(draft.body)['limitations'],['related_reference_missing'])
        self.assertEqual(draft.reference_spans,())
    def test_unselected_and_unmatched_material_never_enters_payload(self):
        self.seed();self.flow.put_material('unselected',TextFormat.DIRECT,'합성 비선택 표식 배터리 충전')
        result=self.flow.run(self.ticket(),self.token());self.assertEqual(result.status,'completed')
        payload=json.dumps(self.provider.payloads[0],ensure_ascii=False)
        self.assertNotIn('합성 비선택 표식',payload)
        self.assertEqual([s['kind'] for s in self.provider.payloads[0]['sources']],['transcript','reference'])
    def test_fabricated_or_cross_instance_ticket_rejected_even_same_ids_and_text(self):
        self.seed();ticket=self.ticket();other,_,provider=self.setup_flow();self.seed(other)
        for flow,value in [(self.flow,replace(ticket)),(other,ticket)]:
            with self.assertRaises(PresentationDenied):flow.run(value,self.token())
        self.assertEqual(self.provider.calls,0);self.assertEqual(provider.calls,0)
    def test_ticket_single_use_and_duplicate_request_blocked(self):
        self.seed();ticket=self.ticket();self.flow.run(ticket,self.token())
        with self.assertRaises(PresentationDenied):self.flow.run(ticket,self.token())
        with self.assertRaises(PresentationDenied):self.ticket()
        self.assertEqual(self.provider.calls,1)
    def test_edit_delete_and_reselection_invalidate_issued_ticket_before_admission(self):
        for action in ['edit','delete','deselect']:
            with self.subTest(action=action):
                flow,_,provider=self.setup_flow('synthetic-'+action);doc=self.seed(flow)
                ticket=flow.prepare('r','배터리')
                if action=='edit':flow.put_material('doc-1',TextFormat.DIRECT,doc.text,expected_revision=doc.revision)
                elif action=='delete':flow.delete_material('doc-1',expected_revision=doc.revision)
                else:flow.select_materials((),user_confirmed=True)
                with self.assertRaises(PresentationDenied):flow.run(ticket,self.token())
                self.assertEqual(provider.calls,0)
    def test_edit_requires_explicit_reselection_and_old_choice_is_not_silently_updated(self):
        doc=self.seed();new=self.flow.put_material('doc-1',TextFormat.DIRECT,doc.text,expected_revision=doc.revision)
        with self.assertRaises(MaterialDenied):self.ticket()
        self.flow.select_materials((('doc-1',new.revision),),user_confirmed=True)
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'completed')
    def test_provider_inflight_edit_cancels_and_discards_no_draft(self):
        doc=self.seed();self.provider.before_return=lambda token:self.flow.put_material('doc-1',TextFormat.DIRECT,doc.text,expected_revision=doc.revision)
        result=self.flow.run(self.ticket(),self.token())
        self.assertEqual(result.status,'discarded');self.assertEqual(self.provider.calls,1);self.assertEqual(self.flow.drafts(),())
    def test_edit_during_validation_discards_after_valid_v2_output(self):
        doc=self.seed();original=self.flow._validate
        def delayed(ticket,raw):
            result=original(ticket,raw)
            self.flow.put_material('doc-1',TextFormat.DIRECT,doc.text,expected_revision=doc.revision)
            return result
        self.flow._validate=delayed
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'discarded');self.assertEqual(self.flow.drafts(),())
    def test_config_context_pause_and_stop_after_output_do_not_commit(self):
        for action in ['stt','llm','context','pause','stop']:
            with self.subTest(action=action):
                flow,session,_=self.setup_flow('synthetic-'+action);self.seed(flow);original=flow._validate
                def delayed(ticket,raw):
                    result=original(ticket,raw);state=session.snapshot()
                    if action=='stt':session.update_stt(STTSettings(device='CPU'),expected_revision=state.config_revision)
                    elif action=='llm':session.update_llm(LLMSettings(device='CPU'),expected_revision=state.config_revision)
                    elif action=='context':session.update_context(expected_revision=state.context_revision)
                    else:getattr(session,action)()
                    return result
                flow._validate=delayed
                result=flow.run(flow.prepare('r','배터리'),self.token());self.assertEqual(result.status,'discarded');self.assertEqual(flow._drafts,[])
    def test_final_session_fence_rechecks_after_validation(self):
        self.seed();original=self.session.commit_if_current
        def stop_then_commit(*args):self.session.stop();return original(*args)
        with patch.object(self.session,'commit_if_current',side_effect=stop_then_commit):
            self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'discarded')
        self.assertEqual(self.flow._drafts,[])
    def test_cancel_before_and_after_fake_response_blocks_delivery(self):
        self.seed();ticket=self.ticket();token=self.token();token.cancel()
        with self.assertRaises(PresentationDenied):self.flow.run(ticket,token)
        self.assertEqual(self.provider.calls,0)
        token=self.token();self.provider.before_return=lambda _:token.cancel()
        self.assertEqual(self.flow.run(ticket,token).status,'discarded');self.assertEqual(self.flow.drafts(),())
    def test_model_wrong_quote_kind_revision_and_missing_speech_rejected(self):
        for name,mutation in [
            ('quote',lambda v:v['reference_evidence'][0].update(quote='없는 합성 인용')),
            ('revision',lambda v:v['reference_evidence'][0].update(revision=999)),
            ('speech',lambda v:v.update(transcript_evidence=[])),
            ('kind',lambda v:v.update(transcript_evidence=v['reference_evidence'])),
            ('session',lambda v:v.update(session_id='wrong'))]:
            with self.subTest(name=name):
                flow,_,provider=self.setup_flow('synthetic-'+name);self.seed(flow);provider.mutate=mutation
                result=flow.run(flow.prepare('r','배터리'),self.token());self.assertEqual(result.status,'rejected');self.assertEqual(flow.drafts(),())
    def test_repeated_model_subquote_is_ambiguous_not_assigned_first_location(self):
        self.seed(text='합성 배터리 충전. 합성 배터리 충전.')
        self.provider.mutate=lambda v:v['reference_evidence'][0].update(quote='배터리')
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'rejected');self.assertEqual(self.flow.drafts(),())
    def test_issued_context_and_outbox_bounds_before_provider_call(self):
        self.seed()
        with patch.object(MaterialPresentation,'MAX_TICKETS',1):
            self.ticket()
            with self.assertRaises(PresentationDenied):self.ticket('r2')
        self.flow.run(next(iter(self.flow._tickets.values())),self.token())
        with patch.object(MaterialPresentation,'MAX_DRAFTS',1):
            ticket=self.ticket('r3')
            with self.assertRaises(PresentationDenied):self.flow.run(ticket,self.token())
        self.assertEqual(self.provider.calls,1)
    def test_existing_outbox_invalidated_by_material_change_and_engine_change(self):
        doc=self.seed();self.flow.run(self.ticket(),self.token());self.assertEqual(len(self.flow.drafts()),1)
        self.flow.put_material('doc-1',TextFormat.DIRECT,doc.text,expected_revision=doc.revision)
        self.assertEqual(self.flow.drafts(),())
        self.flow.select_materials((),user_confirmed=True)
        self.flow.run(self.ticket('r2'),self.token());self.assertEqual(len(self.flow.drafts()),1)
        self.session.pause();self.assertEqual(self.flow.drafts(),())
    def test_encoding_failure_is_sanitized_and_never_calls_provider(self):
        self.seed()
        def fail(_):raise ValueError('합성 비공개 표식')
        self.flow._encode=fail;result=self.flow.run(self.ticket(),self.token())
        self.assertEqual(result.code,'presentation_encoding_failed');self.assertNotIn('비공개',repr(result));self.assertEqual(self.provider.calls,0)
    def test_failed_material_update_preserves_context_and_ticket(self):
        self.seed();ticket=self.ticket();revision=self.session.snapshot().context_revision
        with self.assertRaises(MaterialDenied):self.flow.put_material('doc-1',TextFormat.TXT,b'\xff',expected_revision=999)
        self.assertEqual(self.session.snapshot().context_revision,revision)
        self.assertEqual(self.flow.run(ticket,self.token()).status,'completed')
    def test_transcript_cas_limit_and_removal_revoke_ticket(self):
        self.seed();ticket=self.ticket()
        with self.assertRaises(PresentationDenied):self.flow.put_transcript(TranscriptEvent('speech-1',2,'새 합성'),expected_revision=True)
        self.flow.put_transcript(TranscriptEvent('speech-2',1,'다른 합성'))
        with self.assertRaises(PresentationDenied):self.flow.put_transcript(TranscriptEvent('speech-3',1,'초과 합성'))
        self.flow.remove_transcript('speech-1',expected_revision=1)
        with self.assertRaises(PresentationDenied):self.flow.run(ticket,self.token())
        self.assertEqual(self.provider.calls,0)
    def test_cloud_selection_without_gate_never_admits_fake(self):
        flow,session,provider=self.setup_flow('synthetic-cloud',engine=LLMEngine.GEMINI);self.seed(flow)
        session.update_llm(LLMSettings(LLMEngine.GEMINI,'synthetic-model','synthetic-revision','cloud'),expected_revision=session.snapshot().config_revision)
        session.resume()
        result=flow.run(flow.prepare('r','배터리'),self.token())
        self.assertEqual(result.status,'denied');self.assertEqual(provider.calls,0);self.assertEqual(flow.drafts(),())
    def test_material_context_change_pauses_and_requires_explicit_resume(self):
        self.seed();self.flow.put_material('new-doc',TextFormat.DIRECT,'새 합성 자료')
        self.assertTrue(self.session.snapshot().paused)
        with self.assertRaises(PresentationDenied):self.flow.prepare('r','배터리')
        self.assertEqual(self.provider.calls,0)
        self.session.resume()
        self.assertEqual(self.flow.run(self.flow.prepare('r','배터리'),self.token()).status,'completed')
    def test_concurrent_edit_while_encoding_blocks_before_fake_admission(self):
        doc=self.seed();ticket=self.ticket();entered=Event();release=Event();results=[];original=self.flow._encode
        def blocked(value):
            entered.set()
            if not release.wait(3):raise RuntimeError('Synthetic timeout')
            return original(value)
        self.flow._encode=blocked
        thread=Thread(target=lambda:results.append(self.flow.run(ticket,self.token())))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.flow.put_material('doc-1',TextFormat.DIRECT,doc.text,expected_revision=doc.revision)
        finally:release.set();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertEqual(results[0].status,'discarded');self.assertEqual(self.provider.calls,0)
    def test_concurrent_edit_during_validator_does_not_deadlock_or_commit(self):
        doc=self.seed();ticket=self.ticket();entered=Event();release=Event();results=[];original=self.flow._validate
        def blocked(value,raw):
            result=original(value,raw);entered.set()
            if not release.wait(3):raise RuntimeError('Synthetic timeout')
            return result
        self.flow._validate=blocked
        thread=Thread(target=lambda:results.append(self.flow.run(ticket,self.token())))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.flow.put_material('doc-1',TextFormat.DIRECT,doc.text,expected_revision=doc.revision)
        finally:release.set();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertEqual(results[0].status,'discarded');self.assertEqual(self.flow.drafts(),())
    def test_final_memory_commit_and_edit_serialize_then_remove_old_draft(self):
        doc=self.seed();ticket=self.ticket();entered=Event();release=Event();edit_attempt=Event();edit_done=Event();results=[];errors=[]
        class BlockingOutbox(list):
            def append(self,value):
                entered.set()
                if not release.wait(3):raise RuntimeError('Synthetic timeout')
                super().append(value)
        self.flow._drafts=BlockingOutbox()
        run=Thread(target=lambda:results.append(self.flow.run(ticket,self.token())))
        def edit():
            edit_attempt.set()
            try:self.flow.put_material('doc-1',TextFormat.DIRECT,doc.text,expected_revision=doc.revision)
            except Exception as exc:errors.append(type(exc).__name__)
            finally:edit_done.set()
        mutation=Thread(target=edit);run.start()
        try:
            self.assertTrue(entered.wait(2));mutation.start();self.assertTrue(edit_attempt.wait(2))
            self.assertFalse(edit_done.wait(.03))
        finally:
            release.set();run.join(3)
            if mutation.ident is not None:mutation.join(3)
        self.assertFalse(run.is_alive());self.assertFalse(mutation.is_alive());self.assertEqual(errors,[])
        self.assertEqual(results[0].status,'completed');self.assertTrue(edit_done.is_set());self.assertEqual(self.flow.drafts(),())
    def test_unique_subquote_in_tail_chunk_uses_original_global_line_positions(self):
        text='기타 '*240+'\r\n합성 배터리 충전 시간은 30분😀이다.';self.seed(text=text)
        self.provider.mutate=lambda v:v['reference_evidence'][0].update(quote='충전 시간')
        self.assertEqual(self.flow.run(self.ticket(),self.token()).status,'completed')
        span=self.flow.drafts()[0].reference_spans[0][1]
        self.assertEqual(span.start,text.index('충전 시간'));self.assertEqual(span.end,span.start+len('충전 시간'))
        self.assertEqual((span.line_start,span.line_end),(2,2))


if __name__=='__main__':unittest.main()
