"""Actual owned PDF quotes through v5 card/wire/storage and current preview."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import copy
import json
import unittest
import test_material_presentation as fixtures
import test_material_archive as archive_fixtures
import review_api_fixture as api_fixtures
from test_pptx_reference_cards import use_all_references
from pdf_synthetic import pdf,text
from backend.livecue.application.material_editor import MaterialEditor,MaterialEditCommand,MaterialEditAction,PptxMaterialCommand,PptxMaterialAction
from backend.livecue.application.presentation_cards import PresentationCardProjector,PresentationCardDenied
from backend.livecue.application.pdf_reference import validate_pdf_origin,pdf_origin_from_wire
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card,ReviewWireDenied
from backend.livecue.application.material_reference import MaterialReferenceQuery
from backend.livecue.domain.materials import TextFormat
from apps.windows.livecue_desktop.view_text import _presentation


def pdf_bytes():return pdf([text('synthetic first'),None,text('synthetic third')],compress=True)
def unicode_pdf():return pdf([b'BT /F1 12 Tf 10 100 Td <000100020003> Tj ET'],unicode_font=True)


def install_pdf(flow,session,token,raw=None,*,revision=None):
    editor=MaterialEditor(flow)
    command=MaterialEditCommand(MaterialEditAction.PUT,'pdf-source',revision,TextFormat.PDF,raw or pdf_bytes(),'합성 PDF 제목')
    with ThreadPoolExecutor(1) as pool:view=pool.submit(editor.apply,command,session.snapshot(),token,user_confirmed=True).result(10)
    source=next(i.source for i in view.items if i.source.document_id=='pdf-source')
    flow.select_materials(((source.document_id,source.revision),),user_confirmed=True);session.resume()
    return source


def generate_pdf(flow,session,provider,token,*,request='pdf-generation',query='synthetic'):
    use_all_references(provider);session.resume()
    ticket=flow.prepare(request,query,difficulty='hard')
    if flow.run(ticket,token).status!='completed':raise AssertionError('Synthetic PDF draft missing')
    return flow.drafts()[-1]


class PdfReferenceCardTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups);self.addCleanup(self.fx.tearDown)
        self.fx.seed();self.source=install_pdf(self.fx.flow,self.fx.session,self.fx.token());self.editor=MaterialEditor(self.fx.flow);self.seq=0
    def card(self,query='synthetic'):
        self.seq+=1;self.draft=generate_pdf(self.fx.flow,self.fx.session,self.fx.provider,self.fx.token(),request='pdf-'+str(self.seq),query=query)
        return PresentationCardProjector(self.fx.flow).project(self.draft,self.fx.token())
    def row(self):return decode_review_card(encode_review_card(self.card()))
    def test_real_card_v5_preserves_physical_pages_hash_title_and_warnings(self):
        card=self.card();ref,=card.reference_evidence;origin=ref.pdf_origin
        self.assertEqual(origin.input_sha256,self.source.input_sha256);self.assertEqual(origin.total_pages,3)
        self.assertEqual([l.page_number for l in origin.locations],[1,3]);self.assertEqual(ref.title,'합성 PDF 제목')
        self.assertIsNone(ref.docx_origin);self.assertIsNone(ref.pptx_origin)
        row=decode_review_card(encode_review_card(card));self.assertEqual(row['protocol_version'],5)
        self.assertEqual(row['card']['reference_evidence'][0]['pdf_origin']['source_format'],'pdf')
        self.assertIs(validate_pdf_origin(origin,ref.start_char,ref.end_char,ref.quote),origin)
        _,body=_presentation(card);self.assertIn('페이지 1',body);self.assertIn('페이지 3',body);self.assertIn('이미지 OCR',body)
    def test_downgrade_future_versions_and_missing_or_conflicting_origin_denied(self):
        baseline=self.row()
        for version in (1,2,3,4,6,True):
            row=copy.deepcopy(baseline);row['protocol_version']=version
            with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
        for field in ('remove','conflict'):
            row=copy.deepcopy(baseline);ref=row['card']['reference_evidence'][0]
            if field=='remove':del ref['pdf_origin']
            else:ref['docx_origin']={}
            with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_origin_schema_hash_parser_page_limits_and_warning_set_strict(self):
        baseline=self.row()
        for key,value in [('input_sha256','A'*64),('parser_version','unknown'),('source_format','docx'),('total_pages',0),
                          ('total_pages',129),('total_pages',True),('locations',[]),('warnings',[]),('warnings',['invented'])]:
            row=copy.deepcopy(baseline);row['card']['reference_evidence'][0]['pdf_origin'][key]=value
            with self.subTest(key=key),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_forged_ranges_gaps_duplicate_and_reversed_pages_denied(self):
        baseline=self.row()
        for key,value in [('page_number',True),('page_number',0),('page_number',4),('start_char',-1),('end_char',999),
                          ('page_start',True),('page_start',2),('page_end',999)]:
            row=copy.deepcopy(baseline);row['card']['reference_evidence'][0]['pdf_origin']['locations'][0][key]=value
            with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
        for kind in ('duplicate','reverse','gap'):
            row=copy.deepcopy(baseline);locations=row['card']['reference_evidence'][0]['pdf_origin']['locations']
            if kind=='duplicate':locations.append(copy.deepcopy(locations[-1]))
            elif kind=='reverse':locations.reverse()
            else:locations[1]['page_number']=2
            with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_actual_nonbmp_subquote_is_one_codepoint_at_real_page_offset(self):
        self.source=install_pdf(self.fx.flow,self.fx.session,self.fx.token(),unicode_pdf(),revision=self.source.revision)
        use_all_references(self.fx.provider)
        self.fx.provider.mutate=lambda body:body['reference_evidence'][0].update(quote='😀')
        # Preserve this explicit quote mutation rather than resetting it in helper.
        self.fx.session.resume();ticket=self.fx.flow.prepare('emoji-pdf','한글',difficulty='hard')
        self.assertEqual(self.fx.flow.run(ticket,self.fx.token()).status,'completed')
        card=PresentationCardProjector(self.fx.flow).project(self.fx.flow.drafts()[-1],self.fx.token())
        ref,=card.reference_evidence;loc,=ref.pdf_origin.locations
        self.assertEqual((ref.quote,loc.page_end-loc.page_start,loc.end_char-loc.start_char),('😀',1,1))
        self.assertEqual(decode_review_card(encode_review_card(card))['protocol_version'],5)
    def test_current_lookup_keeps_origin_and_bounded_exact_quote(self):
        card=self.card();ref,=card.reference_evidence
        query=MaterialReferenceQuery(card.identity,0)
        p=self.editor.lookup_reference(query,self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
        self.assertEqual(p.pdf_origin,ref.pdf_origin);self.assertIsNone(p.docx_origin);self.assertIsNone(p.pptx_origin)
        self.assertLessEqual(len(p.text),1200);self.assertEqual(p.text[p.quote_start-p.context_start:p.quote_end-p.context_start],ref.quote)
        self.editor.apply(MaterialEditCommand(MaterialEditAction.DELETE,self.source.document_id,self.source.revision),
            self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
        with self.assertRaises(PresentationCardDenied):PresentationCardProjector(self.fx.flow).project(self.draft,self.fx.token())
        with self.assertRaises(ValueError):self.editor.lookup_reference(query,self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
    def test_forged_local_origin_rejected_by_display_and_wire_and_redacted_repr(self):
        card=self.card();ref,=card.reference_evidence
        bad=replace(ref.pdf_origin,total_pages=True);forged=replace(card,reference_evidence=(replace(ref,pdf_origin=bad),))
        with self.assertRaises(ValueError):_presentation(forged)
        with self.assertRaises(ReviewWireDenied):encode_review_card(forged)
        for obj in (ref,ref.pdf_origin,*ref.pdf_origin.locations):self.assertNotIn(ref.quote,repr(obj))
    def test_mixed_v5_retains_plain_docx_pptx_and_pdf_origins_independently(self):
        from test_docx_ingestion import package as docx,paragraph
        from test_pptx_ingestion import package as pptx,shape
        seed=self.fx.flow._library.get('doc-1')
        self.fx.flow.put_material('doc-1',TextFormat.DIRECT,'synthetic guide',expected_revision=seed.revision)
        self.editor.apply(MaterialEditCommand(MaterialEditAction.PUT,'docx-source',format=TextFormat.DOCX,
            value=docx(paragraph('synthetic docx')),title='DOCX'),self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
        view=self.editor.apply(PptxMaterialCommand(PptxMaterialAction.IMPORT,'deck',pptx([shape(2,'synthetic pptx')]),('slide',),title='PPTX'),
            self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
        self.fx.flow.select_materials(tuple((i.source.document_id,i.source.revision) for i in view.items),user_confirmed=True)
        row=self.row();refs=row['card']['reference_evidence'];self.assertEqual(row['protocol_version'],5);self.assertEqual(len(refs),4)
        for field in ('docx_origin','pptx_origin','pdf_origin'):self.assertEqual(sum(field in r for r in refs),1)


class PdfReferenceArchiveTests(unittest.TestCase):
    def setUp(self):
        self.fx=archive_fixtures.MaterialArchiveTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups);self.addCleanup(self.fx.tearDown)
        self.source=install_pdf(self.fx.flow,self.fx.session,self.fx.token())
    def draft(self):return generate_pdf(self.fx.flow,self.fx.session,self.fx.provider,self.fx.token())
    def test_opt_in_protected_v5_retains_page_origin_without_duplicate_quote(self):
        self.fx.enable();draft=self.draft();self.fx.sink.save(draft,self.fx.token(),user_confirmed=True)
        entry,=self.fx.sink.read_saved(user_confirmed=True);body=json.loads(entry.body)
        self.assertEqual(body['format'],'livecue.review-draft.v5');ref,=body['reference_spans']
        self.assertNotIn('quote',ref);self.assertEqual(ref['pdf_origin']['input_sha256'],self.source.input_sha256)
        self.assertEqual([p['page_number'] for p in ref['pdf_origin']['locations']],[1,3])
        self.assertNotIn(self.source.text,self.fx.path.read_bytes().decode('latin1'))
    def test_default_off_and_source_deletion_deny_save(self):
        draft=self.draft()
        with self.assertRaises(archive_fixtures.MaterialArchiveDenied):self.fx.sink.save(draft,self.fx.token(),user_confirmed=True)
        self.fx.enable();editor=MaterialEditor(self.fx.flow)
        editor.apply(MaterialEditCommand(MaterialEditAction.DELETE,self.source.document_id,self.source.revision),
            self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
        with self.assertRaises(archive_fixtures.MaterialArchiveDenied):self.fx.sink.save(draft,self.fx.token(),user_confirmed=True)


class PdfReviewPublicationTests(api_fixtures.ReviewAPIFixture,unittest.TestCase):
    def setUp(self):
        api_fixtures.ReviewAPIFixture.setUp(self)
        self.source=install_pdf(self.fx.p,self.fx.session,self.fx.token())
        self.draft=generate_pdf(self.fx.p,self.fx.session,self.fx.provider,self.fx.token())
    def test_actual_owned_worker_v5_delivery_preserves_pdf_pages(self):
        self.prepared();delivery=self.deliver();row=json.loads(delivery.wire)
        self.assertEqual(row['protocol_version'],1);self.assertEqual(row['payload']['protocol_version'],5)
        ref,=row['payload']['card']['reference_evidence'];self.assertEqual(ref['pdf_origin']['input_sha256'],self.source.input_sha256)
        self.assertIsNone(self.worker.take_review_delivery())
    def test_no_body_opt_in_means_no_pdf_body_delivery(self):
        self.start(allow=False);self.assertEqual(self.outcome(self.worker.submit(self.wire())).status,'denied')
        self.until(lambda:self.worker.metadata()['exited']);self.assertIsNone(self.worker.take_review_delivery())
