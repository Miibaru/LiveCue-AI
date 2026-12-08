from dataclasses import FrozenInstanceError,replace
import json
from threading import Event,Thread
import unittest
from unittest.mock import patch

import test_material_presentation as fixtures
from backend.livecue.application.presentation_cards import PresentationCardProjector,PresentationCardDenied
from backend.livecue.domain.materials import TextFormat
from backend.livecue.providers.contracts import TranscriptEvent


class PresentationCardTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.projector=PresentationCardProjector(self.fx.flow);self.provider_count=None;self.doc=None
    def tearDown(self):
        self.fx.tearDown()
        if self.provider_count is not None:self.assertEqual(self.fx.provider.calls,self.provider_count)
    def draft(self,seed=True):
        if seed:self.doc=self.fx.seed()
        result=self.fx.flow.run(self.fx.ticket(),self.fx.token());self.assertEqual(result.status,'completed')
        draft=self.fx.flow.drafts()[-1];self.provider_count=self.fx.provider.calls;return draft
    def project(self,draft,token=None):return self.projector.project(draft,token or self.fx.token())
    def test_owned_current_card_separates_speech_and_exact_reference_positions(self):
        draft=self.draft();card=self.project(draft)
        self.assertEqual(card.difficulty,'hard');self.assertTrue(card.review_required);self.assertEqual(card.render_mode,'plain_text')
        self.assertEqual(card.identity,draft.identity);self.assertTrue(card.transcript_evidence);self.assertTrue(card.reference_evidence)
        evidence=card.reference_evidence[0];self.assertEqual(evidence.document_id,'doc-1')
        self.assertEqual(self.doc.text[evidence.start_char:evidence.end_char],evidence.quote)
        self.assertEqual(evidence.offset_unit,'unicode_codepoint');self.assertEqual(card.transcript_evidence[0].segment_id,'speech-1')
    def test_no_reference_preserves_explicit_missing_marker(self):
        self.fx.flow.put_transcript(TranscriptEvent('s',1,'합성 발표'))
        card=self.project(self.draft(False));self.assertEqual(card.reference_evidence,())
        self.assertEqual(card.limitations,('related_reference_missing',))
    def test_copied_review_is_not_owned(self):
        draft=self.draft()
        with self.assertRaises(PresentationCardDenied):self.project(replace(draft))
    def test_other_actual_workflow_with_same_session_id_cannot_project(self):
        draft=self.draft();other,_,_=self.fx.setup_flow();self.fx.seed(other)
        with self.assertRaises(PresentationCardDenied):PresentationCardProjector(other).project(draft,self.fx.token())
    def test_cleared_review_is_not_projectable(self):
        draft=self.draft();self.fx.flow.clear_drafts()
        with self.assertRaises(PresentationCardDenied):self.project(draft)
    def test_material_edit_invalidates_card_before_projection(self):
        draft=self.draft();self.fx.flow.put_material('doc-1',TextFormat.DIRECT,self.doc.text,expected_revision=self.doc.revision)
        with self.assertRaises(PresentationCardDenied):self.project(draft)
    def test_material_delete_invalidates_card_before_projection(self):
        draft=self.draft();self.fx.flow.delete_material('doc-1',expected_revision=self.doc.revision)
        with self.assertRaises(PresentationCardDenied):self.project(draft)
    def test_transcript_revision_change_invalidates_card(self):
        draft=self.draft();self.fx.flow.put_transcript(TranscriptEvent('speech-1',2,'수정된 합성 발언'),expected_revision=1)
        with self.assertRaises(PresentationCardDenied):self.project(draft)
    def test_pause_resume_does_not_restore_old_card(self):
        draft=self.draft();self.fx.session.pause()
        with self.assertRaises(PresentationCardDenied):self.project(draft)
        self.fx.session.resume()
        with self.assertRaises(PresentationCardDenied):self.project(draft)
    def test_terminal_stop_prevents_projection(self):
        draft=self.draft();self.fx.session.stop()
        with self.assertRaises(PresentationCardDenied):self.project(draft)
    def test_cancellation_before_projection(self):
        draft=self.draft();token=self.fx.token();token.cancel()
        with self.assertRaises(PresentationCardDenied):self.project(draft,token)
    def test_final_cancellation_after_card_build_returns_no_card(self):
        draft=self.draft();token=self.fx.token();original=self.fx.session.commit_if_current
        def cancel(*args):token.cancel();return original(*args)
        with patch.object(self.fx.session,'commit_if_current',side_effect=cancel):
            with self.assertRaises(PresentationCardDenied):self.project(draft,token)
    def test_final_context_change_after_card_build_returns_no_card(self):
        draft=self.draft();original=self.fx.session.commit_if_current
        def change(*args):
            self.fx.session.update_context(expected_revision=self.fx.session.snapshot().context_revision);return original(*args)
        with patch.object(self.fx.session,'commit_if_current',side_effect=change):
            with self.assertRaises(PresentationCardDenied):self.project(draft)
    def test_reentrant_edit_during_projection_does_not_return_stale_card(self):
        draft=self.draft();original=self.projector._project
        def change(*args):
            card=original(*args);self.fx.flow.put_material('doc-1',TextFormat.DIRECT,self.doc.text,expected_revision=self.doc.revision);return card
        with patch.object(self.projector,'_project',side_effect=change):
            with self.assertRaises(PresentationCardDenied):self.project(draft)
    def test_difficulty_is_preserved_without_quality_claim(self):
        self.doc=self.fx.seed()
        for difficulty in ('easy','medium','hard'):
            ticket=self.fx.flow.prepare('r-'+difficulty,'배터리 충전',difficulty=difficulty)
            self.assertEqual(self.fx.flow.run(ticket,self.fx.token()).status,'completed')
            card=self.project(self.fx.flow.drafts()[-1]);self.assertEqual(card.difficulty,difficulty);self.assertTrue(card.review_required)
        self.provider_count=self.fx.provider.calls
    def test_repeated_speech_quote_marks_ambiguity_without_inventing_position(self):
        self.doc=self.fx.seed();self.fx.flow.put_transcript(TranscriptEvent('speech-1',2,'합성 발표의 합성 조건입니다.'),expected_revision=1)
        self.fx.provider.mutate=lambda body:body['transcript_evidence'][0].update(quote='합성')
        card=self.project(self.draft(False));evidence=card.transcript_evidence[0]
        self.assertTrue(evidence.quote_position_ambiguous);self.assertIsNone(evidence.start_char);self.assertIsNone(evidence.end_char)
        self.assertEqual(card.warnings,('transcript_quote_position_ambiguous',))
    def test_unicode_offsets_are_codepoints_and_segment_times_are_not_quote_alignment(self):
        self.doc=self.fx.seed();speech='합성 🔋 발표에서 조건을 설명합니다.'
        self.fx.flow.put_transcript(TranscriptEvent('speech-1',2,speech,start_sample=1600,end_sample=32000),expected_revision=1)
        self.fx.provider.mutate=lambda body:body['transcript_evidence'][0].update(quote='🔋')
        card=self.project(self.draft(False));evidence=card.transcript_evidence[0]
        self.assertEqual((evidence.start_char,evidence.end_char),(3,4));self.assertEqual(speech[evidence.start_char:evidence.end_char],'🔋')
        self.assertEqual((evidence.segment_start_sample,evidence.segment_end_sample),(1600,32000))
    def test_html_like_question_is_plain_text_and_not_in_repr(self):
        marker='<img src="https://synthetic.invalid/private">'
        self.fx.provider.mutate=lambda body:body.update(text=marker)
        card=self.project(self.draft());self.assertEqual(card.text,marker);self.assertEqual(card.render_mode,'plain_text')
        self.assertNotIn('synthetic.invalid',repr(card));self.assertNotIn(card.reference_evidence[0].quote,repr(card.reference_evidence[0]))
        with self.assertRaises(FrozenInstanceError):card.text='changed'
    def test_corrupt_cached_card_schema_cannot_bypass_projection(self):
        draft=self.draft();original=draft.body;body=json.loads(original)
        changes=({'api_key':'synthetic-marker'},{'review_required':False},{'config_revision':True},
            {'mode':'interview'},{'difficulty':'invented'},{'transcript_evidence':[]},{'limitations':['invented']})
        try:
            for change in changes:
                object.__setattr__(draft,'body',json.dumps({**body,**change},ensure_ascii=False))
                with self.assertRaises(PresentationCardDenied):self.project(draft)
        finally:object.__setattr__(draft,'body',original)
    def test_bad_json_depth_duplicates_and_oversize_are_rejected(self):
        draft=self.draft();original=draft.body
        try:
            for body in ('['*7+'0'+']'*7,'x'*16385,'\ud800','{"mode":"presentation","mode":"presentation"}'):
                object.__setattr__(draft,'body',body)
                with self.assertRaises(PresentationCardDenied) as caught:self.project(draft)
                self.assertEqual(str(caught.exception),'presentation_card_unavailable')
        finally:object.__setattr__(draft,'body',original)
    def test_forged_quote_or_locator_is_rejected_even_in_owned_cache(self):
        draft=self.draft();original=draft.body
        try:
            for changes in ({'quote':'허구의 근거'},{'locator':'invented-position'},{'revision':999}):
                body=json.loads(original);body['transcript_evidence'][0].update(changes)
                object.__setattr__(draft,'body',json.dumps(body,ensure_ascii=False))
                with self.assertRaises(PresentationCardDenied):self.project(draft)
        finally:object.__setattr__(draft,'body',original)
    def test_corrupt_reference_span_is_revalidated_against_current_source(self):
        draft=self.draft();original=draft.reference_spans;source,citation=original[0]
        object.__setattr__(draft,'reference_spans',((source,replace(citation,line_start=999)),))
        try:
            with self.assertRaises(PresentationCardDenied):self.project(draft)
        finally:object.__setattr__(draft,'reference_spans',original)
    def test_wrong_workflow_or_cancellation_type_is_rejected(self):
        with self.assertRaises(PresentationCardDenied):PresentationCardProjector(object())
        draft=self.draft()
        with self.assertRaises(PresentationCardDenied):self.projector.project(draft,None)
    def test_concurrent_edit_waits_then_previous_returned_card_is_only_a_snapshot(self):
        draft=self.draft();entered=Event();release=Event();edited=Event();cards=[];errors=[];original=self.projector._project
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        def project():
            try:cards.append(self.project(draft))
            except Exception as exc:errors.append(type(exc).__name__)
        def edit():
            self.fx.flow.put_material('doc-1',TextFormat.DIRECT,self.doc.text,expected_revision=self.doc.revision);edited.set()
        with patch.object(self.projector,'_project',side_effect=blocked):
            worker=Thread(target=project);worker.start();editor=None
            try:
                self.assertTrue(entered.wait(2));editor=Thread(target=edit);editor.start();self.assertFalse(edited.wait(.03));release.set()
            finally:
                release.set();worker.join(4)
                if editor is not None:editor.join(4)
        self.assertFalse(worker.is_alive());self.assertFalse(editor.is_alive());self.assertEqual(errors,[])
        self.assertEqual(len(cards),1);self.assertTrue(edited.is_set())
        with self.assertRaises(PresentationCardDenied):self.project(draft)


if __name__=='__main__':unittest.main()
