"""Owned synthetic PPTX quote positions through cards, v4 wire and storage."""
import copy
from dataclasses import replace
import json
import unittest
import test_material_presentation as fixtures
import test_material_archive as archive_fixtures
import review_api_fixture as api_fixtures
from test_pptx_ingestion import package,shape,table,STRICT_P,STRICT_A
from backend.livecue.application.material_editor import MaterialEditor,PptxMaterialAction,PptxMaterialCommand
from backend.livecue.application.presentation_cards import PresentationCardProjector,PresentationCardDenied
from backend.livecue.application.pptx_reference import validate_pptx_origin,pptx_origin_from_wire
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card,ReviewWireDenied
from backend.livecue.application.material_reference import MaterialReferenceQuery
from apps.windows.livecue_desktop.view_text import _presentation


def pptx_bytes():return package([shape(2,'합성 배터리😀')+table(4,[['충전 조건 30분']])],
    notes={0:shape(3,'합성 발표자 노트 배터리 충전 조건',placeholder='body')},hidden=(0,))


def use_all_references(provider):
    if not hasattr(provider,'payloads'):
        original=provider._render
        def render(data):
            body=json.loads(original(data))
            body['reference_evidence']=[{k:s[k] for k in ('source_id','revision','locator')}|{'quote':s['text']}
                for s in data['sources'] if s['kind']=='reference']
            return json.dumps(body,ensure_ascii=False)
        provider._render=render
        return
    def mutate(body):
        body['reference_evidence']=[{k:s[k] for k in ('source_id','revision','locator')}|{'quote':s['text']}
            for s in provider.payloads[-1]['sources'] if s['kind']=='reference']
    provider.mutate=mutate


def install_pptx(flow,session,token,raw=None,*,streams=('slide','notes')):
    editor=MaterialEditor(flow);raw=pptx_bytes() if raw is None else raw
    view=editor.apply(PptxMaterialCommand(PptxMaterialAction.IMPORT,'deck',raw,streams,title='합성 PPTX 제목'),
        session.snapshot(),token,user_confirmed=True)
    sources=tuple(i.source for i in view.items if i.source.pptx_origin is not None)
    flow.select_materials(tuple((s.document_id,s.revision) for s in sources),user_confirmed=True)
    session.resume();return sources


class PptxReferenceCardTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups);self.addCleanup(self.fx.tearDown)
        self.fx.seed();self.sources=install_pptx(self.fx.flow,self.fx.session,self.fx.token());self.editor=MaterialEditor(self.fx.flow)
        use_all_references(self.fx.provider)
    def card(self):
        self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed')
        self.draft=self.fx.flow.drafts()[-1];return PresentationCardProjector(self.fx.flow).project(self.draft,self.fx.token())
    def row(self,card):return decode_review_card(encode_review_card(card))
    def baseline(self):
        row=self.row(self.card());index=next(i for i,r in enumerate(row['card']['reference_evidence']) if r['pptx_origin']['stream']=='slide')
        return row,index
    def test_actual_card_v4_preserves_both_streams_and_table_positions(self):
        card=self.card();row=self.row(card);self.assertEqual(row['protocol_version'],4)
        self.assertEqual({r.pptx_origin.stream for r in card.reference_evidence},{'slide','notes'})
        for ref in card.reference_evidence:
            origin=ref.pptx_origin;self.assertIsNone(ref.docx_origin)
            self.assertEqual(origin.input_sha256,self.sources[0].input_sha256)
            self.assertIs(validate_pptx_origin(origin,ref.start_char,ref.end_char,ref.quote,ref.document_id),origin)
            self.assertTrue(all(l.hidden_slide for l in origin.locations))
        body=next(r for r in card.reference_evidence if r.pptx_origin.stream=='slide')
        self.assertEqual(len(body.pptx_origin.locations),2);self.assertEqual(body.pptx_origin.locations[1].row,1)
    def test_v4_mixed_plain_docx_and_pptx_preserves_each_format(self):
        from test_docx_ingestion import package as docx_package,paragraph as docx_paragraph
        from backend.livecue.application.material_editor import MaterialEditAction,MaterialEditCommand
        from backend.livecue.domain.materials import TextFormat
        view=self.editor.apply(MaterialEditCommand(MaterialEditAction.PUT,'other-docx',format=TextFormat.DOCX,
            value=docx_package(docx_paragraph('합성 배터리 충전 DOCX')),title='Synthetic DOCX'),
            self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
        self.fx.flow.select_materials(tuple((i.source.document_id,i.source.revision) for i in view.items),user_confirmed=True)
        row=self.row(self.card());refs=row['card']['reference_evidence']
        self.assertEqual(row['protocol_version'],4);self.assertEqual(len(refs),4)
        self.assertEqual(sum('pptx_origin' in r for r in refs),2);self.assertEqual(sum('docx_origin' in r for r in refs),1)
    def test_wrong_version_and_missing_origin_v4_denied(self):
        base,index=self.baseline()
        for version in (1,2,3,5,True):
            row=copy.deepcopy(base);row['protocol_version']=version
            with self.subTest(version=version),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
        row=copy.deepcopy(base)
        for ref in row['card']['reference_evidence']:del ref['pptx_origin']
        with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_origin_fields_and_stream_document_binding_strict(self):
        base,index=self.baseline()
        for key,value in [('asset_id','other'),('stream','notes'),('source_format','docx'),('input_sha256','A'*64),
                ('parser_version','unknown'),('presentation_namespace','unknown'),('drawing_namespace',STRICT_A),
                ('main_part','../outside.xml'),('locations',[]),('warnings',['invented']),
                ('warnings',['hidden_slides_included']*2)]:
            row=copy.deepcopy(base);row['card']['reference_evidence'][index]['pptx_origin'][key]=value
            with self.subTest(key=key),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_slide_shape_path_flags_and_intersection_ranges_strict(self):
        base,index=self.baseline()
        for change in ({'slide_number':True},{'slide_number':0},{'slide_number':501},{'slide_id':'0256'},
                {'slide_id':'4294967296'},{'shape_id':-1},{'shape_id':True},{'hidden_slide':1},
                {'part':'other.xml'},{'kind':'chart'},{'row':1},{'start_char':1},{'end_char':999999},
                {'paragraph_end':1},{'element_path':'/p:sld/p:cSld/p:spTree/p:sp[0]/p:txBody[1]/a:p[1]'}):
            row=copy.deepcopy(base);row['card']['reference_evidence'][index]['pptx_origin']['locations'][0].update(change)
            with self.subTest(change=change),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_table_coordinates_and_shape_identity_cannot_disagree(self):
        base,index=self.baseline()
        for change in ({'row':2},{'column':2},{'kind':'shape'},{'shape_id':2},{'hidden_shape':1}):
            row=copy.deepcopy(base);row['card']['reference_evidence'][index]['pptx_origin']['locations'][1].update(change)
            with self.subTest(change=change),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_locations_require_complete_ordered_nonduplicate_quote_coverage(self):
        base,index=self.baseline()
        for action in ('reverse','drop','duplicate','unexpected_key'):
            row=copy.deepcopy(base);origin=row['card']['reference_evidence'][index]['pptx_origin'];locs=origin['locations']
            if action=='reverse':locs.reverse()
            elif action=='drop':locs.pop(0)
            elif action=='duplicate':locs.append(locs[0])
            else:origin['unexpected']='synthetic'
            with self.subTest(action=action),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_notes_path_cannot_masquerade_as_slide_root(self):
        row=self.row(self.card());ref=next(r for r in row['card']['reference_evidence'] if r['pptx_origin']['stream']=='notes')
        ref['pptx_origin']['locations'][0]['element_path']=ref['pptx_origin']['locations'][0]['element_path'].replace('/p:notes/','/p:sld/')
        with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_source_rename_same_text_replacement_revokes_card_and_lookup(self):
        card=self.card();query=MaterialReferenceQuery(card.identity,0);receipt=self.fx.flow._library.get_pptx_asset('deck')
        self.editor.apply(PptxMaterialCommand(PptxMaterialAction.IMPORT,'deck',pptx_bytes(),('slide','notes'),
            receipt.import_revision,'new title'),self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
        with self.assertRaises(PresentationCardDenied):PresentationCardProjector(self.fx.flow).project(self.draft,self.fx.token())
        with self.assertRaises(ValueError):self.editor.lookup_reference(query,self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
    def test_actual_reference_lookup_keeps_current_stream_and_original_quote(self):
        card=self.card()
        for index,ref in enumerate(card.reference_evidence):
            preview=self.editor.lookup_reference(MaterialReferenceQuery(card.identity,index),self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
            self.assertEqual(preview.pptx_origin,ref.pptx_origin);self.assertIsNone(preview.docx_origin)
            self.assertLessEqual(len(preview.text),1200);self.assertEqual(preview.text[preview.quote_start-preview.context_start:preview.quote_end-preview.context_start],ref.quote)
    def test_nonbmp_subquote_has_one_codepoint_and_real_paragraph_offset(self):
        self.fx.flow.select_materials(((self.sources[0].document_id,self.sources[0].revision),),user_confirmed=True)
        self.fx.provider.mutate=lambda body:body['reference_evidence'][0].update(quote='😀')
        card=self.card();ref=card.reference_evidence[0];loc,=ref.pptx_origin.locations
        self.assertEqual(loc.end_char-loc.start_char,1);self.assertEqual(loc.paragraph_end-loc.paragraph_start,1)
        self.assertEqual(self.row(card)['card']['reference_evidence'][0]['quote'],'😀')
    def test_display_distinguishes_notes_table_and_hidden_content(self):
        _,text=_presentation(self.card());self.assertIn('PPTX 원문 위치',text);self.assertIn('발표자 노트',text)
        self.assertIn('표 1행 1셀',text);self.assertIn('숨김 포함',text);self.assertIn('생략',text)
    def test_tampered_local_origin_fails_display_and_wire_without_echo(self):
        card=self.card();ref=card.reference_evidence[0];origin=replace(ref.pptx_origin,stream='invalid')
        forged=replace(card,reference_evidence=(replace(ref,pptx_origin=origin),))
        with self.assertRaises(ValueError):_presentation(forged)
        with self.assertRaises(ReviewWireDenied):encode_review_card(forged)
        for obj in (ref,ref.pptx_origin,*ref.pptx_origin.locations):
            self.assertNotIn(ref.quote,repr(obj));self.assertNotIn('ppt/slides/',repr(obj))
    def test_strict_nonstandard_parts_and_reordered_slide_ids_are_supported(self):
        receipt=self.fx.flow._library.get_pptx_asset('deck')
        raw=package([shape(2,'충전 둘째'),shape(9,'배터리 첫째')],notes={1:shape(3,'충전 노트')},
            order=[1,0],main='content/main.xml',strict=True)
        view=self.editor.apply(PptxMaterialCommand(PptxMaterialAction.IMPORT,'deck',raw,('slide','notes'),receipt.import_revision,'Strict'),
            self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
        self.fx.flow.select_materials(tuple((s.document_id,s.revision) for s in (i.source for i in view.items) if s.pptx_origin),user_confirmed=True)
        card=self.card();row=self.row(card);self.assertEqual(row['protocol_version'],4)
        for ref in card.reference_evidence:
            self.assertEqual(ref.pptx_origin.presentation_namespace,STRICT_P)
            self.assertEqual(ref.pptx_origin.main_part,'content/main.xml')
            self.assertEqual(ref.pptx_origin.locations[0].slide_id,'257')


class PptxReferenceArchiveTests(unittest.TestCase):
    def setUp(self):
        self.fx=archive_fixtures.MaterialArchiveTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups);self.addCleanup(self.fx.tearDown)
        self.sources=install_pptx(self.fx.flow,self.fx.session,self.fx.token())
        use_all_references(self.fx.provider)
    def test_opt_in_protected_v4_retains_all_origin_metadata(self):
        self.fx.enable();draft=self.fx.draft();self.fx.sink.save(draft,self.fx.token(),user_confirmed=True)
        entry,=self.fx.sink.read_saved(user_confirmed=True);data=json.loads(entry.body)
        self.assertEqual(data['format'],'livecue.review-draft.v4')
        self.assertEqual({p['pptx_origin']['stream'] for p in data['reference_spans']},{'slide','notes'})
        for p in data['reference_spans']:
            self.assertNotIn('quote',p);self.assertEqual(p['pptx_origin']['input_sha256'],self.sources[0].input_sha256)
        self.assertNotIn(self.sources[0].text,self.fx.path.read_bytes().decode('latin1'))
    def test_default_off_and_source_deletion_deny_save(self):
        draft=self.fx.draft()
        with self.assertRaises(archive_fixtures.MaterialArchiveDenied):self.fx.sink.save(draft,self.fx.token(),user_confirmed=True)
        self.fx.enable();editor=MaterialEditor(self.fx.flow);r=self.fx.flow._library.get_pptx_asset('deck')
        editor.apply(PptxMaterialCommand(PptxMaterialAction.DELETE,'deck',expected_import_revision=r.import_revision),
            self.fx.session.snapshot(),self.fx.token(),user_confirmed=True)
        with self.assertRaises(archive_fixtures.MaterialArchiveDenied):self.fx.sink.save(draft,self.fx.token(),user_confirmed=True)
        self.assertFalse(self.fx.path.exists())


class PptxReviewPublicationTests(api_fixtures.ReviewAPIFixture,unittest.TestCase):
    def setUp(self):
        api_fixtures.ReviewAPIFixture.setUp(self)
        self.sources=install_pptx(self.fx.p,self.fx.session,self.fx.token());use_all_references(self.fx.provider);self.generate()
    def test_owned_worker_delivery_carries_v4_pptx_source_metadata(self):
        self.prepared();delivery=self.deliver();row=json.loads(delivery.wire)
        self.assertEqual(row['protocol_version'],1);self.assertEqual(row['payload']['protocol_version'],4)
        self.assertEqual({r['pptx_origin']['stream'] for r in row['payload']['card']['reference_evidence']},{'slide','notes'})
        self.assertIsNone(self.worker.take_review_delivery())
    def test_body_delivery_still_requires_opt_in(self):
        self.start(allow=False);self.assertEqual(self.outcome(self.worker.submit(self.wire())).status,'denied')
        self.until(lambda:self.worker.metadata()['exited']);self.assertIsNone(self.worker.take_review_delivery())
