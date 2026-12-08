"""Owned reference previews and versioned titles with synthetic sources only."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch
import test_material_presentation as fixtures
from test_docx_reference_cards import install_docx,docx_bytes
from backend.livecue.application.material_editor import MaterialEditor,MaterialEditDenied
from backend.livecue.application.material_reference import MaterialReferenceQuery,validate_reference_query
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card,ReviewWireDenied
from backend.livecue.domain.materials import MaterialLibrary,MaterialDenied,TextFormat


class MaterialReferenceTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups);self.addCleanup(self.fx.tearDown)
        self.fx.seed();self.source=install_docx(self.fx.flow,self.fx.session,self.fx.token(),docx_bytes());self.editor=MaterialEditor(self.fx.flow)
    def draft(self,*,emoji=False):
        if emoji:self.fx.provider.mutate=lambda body:body['reference_evidence'][0].update(quote='😀')
        self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed')
        self.owned=self.fx.flow.drafts()[-1];return MaterialReferenceQuery(self.owned.identity,0)
    def lookup(self,query=None,*,token=None):return self.editor.lookup_reference(query or self.draft(),self.fx.session.snapshot(),token or self.fx.token(),user_confirmed=True)
    def test_current_preview_has_exact_title_context_quote_and_origin(self):
        query=self.draft(emoji=True);before=self.fx.session.snapshot();preview=self.lookup(query)
        self.assertEqual(preview.title,'Synthetic DOCX');self.assertEqual(preview.quote,'😀');self.assertIs(preview.format,TextFormat.DOCX)
        a=preview.quote_start-preview.context_start;b=preview.quote_end-preview.context_start
        self.assertEqual(preview.text[a:b],preview.quote);self.assertLessEqual(len(preview.text),1200)
        self.assertEqual(preview.input_sha256,self.source.input_sha256);self.assertTrue(preview.docx_origin.locations)
        self.assertEqual(self.fx.session.snapshot(),before)
    def test_lookup_does_not_open_or_parse_original_again(self):
        query=self.draft()
        with patch('builtins.open',side_effect=AssertionError('No files')),patch('backend.livecue.ingestion.docx.parse_docx',side_effect=AssertionError('No parse')):
            self.assertTrue(self.lookup(query).quote)
    def test_missing_confirmation_and_invalid_query_rejected(self):
        query=self.draft()
        with self.assertRaises(MaterialEditDenied):self.editor.lookup_reference(query,self.fx.session.snapshot(),self.fx.token())
        for q in [replace(query,reference_index=True),replace(query,reference_index=-1),replace(query,reference_index=4),replace(query,identity=None)]:
            with self.assertRaises(ValueError):validate_reference_query(q)
    def test_wrong_reference_index_and_copied_identity_with_wrong_request_rejected(self):
        query=self.draft()
        for q in [replace(query,reference_index=1),replace(query,identity=replace(query.identity,request_id='not-owned'))]:
            with self.assertRaises(MaterialEditDenied):self.lookup(q)
    def test_previous_generation_same_context_is_not_latest(self):
        query=self.draft();ticket=self.fx.flow.prepare('new-request','배터리')
        self.assertEqual(self.fx.flow.run(ticket,self.fx.token()).status,'completed')
        with self.assertRaises(MaterialEditDenied):self.lookup(query)
    def test_deletion_deselection_and_stop_revoke_preview(self):
        query=self.draft();self.fx.flow.select_materials((),user_confirmed=True)
        with self.assertRaises(MaterialEditDenied):self.lookup(query)
        self.fx.session.stop()
        with self.assertRaises(MaterialEditDenied):self.lookup(query)
    def test_cancellation_before_and_after_reprojection_returns_no_preview(self):
        query=self.draft();token=self.fx.token();token.cancel()
        with self.assertRaises(MaterialEditDenied):self.lookup(query,token=token)
        token=self.fx.token();project=PresentationCardProjector._project
        def cancel_after(projector,*args):result=project(projector,*args);token.cancel();return result
        with patch.object(PresentationCardProjector,'_project',cancel_after):
            with self.assertRaises(MaterialEditDenied):self.lookup(query,token=token)
    def test_control_during_reprojection_returns_no_preview(self):
        query=self.draft();project=PresentationCardProjector._project
        def changed(projector,*args):result=project(projector,*args);self.fx.session.pause();return result
        with patch.object(PresentationCardProjector,'_project',changed):
            with self.assertRaises(MaterialEditDenied):self.lookup(query)
    def test_preview_repr_omits_title_quote_paths_and_identity(self):
        query=self.draft();p=self.lookup(query)
        for value in [query,p]:
            for marker in [p.title,p.quote,'word/document.xml',query.identity.request_id]:self.assertNotIn(marker,repr(value))
    def test_named_card_uses_v3_and_title_survives_roundtrip(self):
        self.draft();card=PresentationCardProjector(self.fx.flow).project(self.owned,self.fx.token());row=decode_review_card(encode_review_card(card))
        self.assertEqual(row['protocol_version'],3);self.assertEqual(row['card']['reference_evidence'][0]['title'],'Synthetic DOCX')
        self.assertEqual(card.reference_evidence[0].title,self.source.title)
    def test_title_is_bounded_inert_metadata_with_unchanged_text_hash(self):
        library=MaterialLibrary();self.addCleanup(library.close)
        first=library.put('source',TextFormat.DIRECT,'synthetic text',title='<b>합성😀 자료</b>')
        second=library.put('source',TextFormat.DIRECT,first.text,title='renamed',expected_revision=first.revision)
        self.assertEqual(first.content_sha256,second.content_sha256);self.assertGreater(second.revision,first.revision)
        self.assertEqual(first.title,'<b>합성😀 자료</b>');self.assertNotIn(first.title,repr(first))
        for title in ['',7,'x'*121,'bad\ntitle','bad\x7ftitle','\ud800']:
            with self.assertRaises(MaterialDenied):library.put('source',TextFormat.DIRECT,'new',title=title,expected_revision=second.revision)
        self.assertIs(library.get('source'),second)
    def test_named_plain_text_can_use_v3_without_docx_origin(self):
        self.fx.flow.put_material('doc-1',TextFormat.DIRECT,'합성 배터리 자료',title='합성 TXT 제목',expected_revision=self.source.revision)
        source=self.fx.flow._library.get('doc-1');self.fx.flow.select_materials((('doc-1',source.revision),),user_confirmed=True)
        query=self.draft();card=PresentationCardProjector(self.fx.flow).project(self.owned,self.fx.token())
        row=decode_review_card(encode_review_card(card));ref=row['card']['reference_evidence'][0]
        self.assertEqual(row['protocol_version'],3);self.assertEqual(ref['title'],'합성 TXT 제목');self.assertNotIn('docx_origin',ref)
        self.assertIsNone(self.lookup(query).docx_origin)
    def test_v3_missing_title_or_v2_with_title_denied(self):
        self.draft();card=PresentationCardProjector(self.fx.flow).project(self.owned,self.fx.token());row=decode_review_card(encode_review_card(card))
        row['protocol_version']=2
        with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
        row['protocol_version']=3;del row['card']['reference_evidence'][0]['title']
        with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())

    def test_reference_index_selects_actual_second_owned_source(self):
        other=self.fx.flow.put_material('doc-two',TextFormat.DIRECT,'합성 배터리 두번째 조건은 독립 자료다.',title='다른 합성 자료')
        self.fx.flow.select_materials(((self.source.document_id,self.source.revision),(other.document_id,other.revision)),user_confirmed=True)
        def both(body):
            refs=[s for s in self.fx.provider.payloads[-1]['sources'] if s['kind']=='reference']
            body['reference_evidence']=[{k:s[k] for k in ('source_id','revision','locator')}|{'quote':s['text']} for s in refs]
        self.fx.provider.mutate=both;query=self.draft();self.assertEqual(len(self.owned.reference_spans),2)
        p=self.lookup(replace(query,reference_index=1));citation=self.owned.reference_spans[1][1]
        self.assertEqual(p.document_id,citation.document_id);self.assertEqual(p.quote,citation.quote)
        self.assertEqual(p.title,self.fx.flow._library.get(citation.document_id).title)

if __name__=='__main__':unittest.main()
