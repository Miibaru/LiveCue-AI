"""Actual owned synthetic DOCX drafts through cards, wire and protected archive."""
import copy
from dataclasses import replace
import hashlib
import json
import unittest
from unittest.mock import patch
import test_material_presentation as fixtures
import test_material_archive as archive_fixtures
from test_docx_ingestion import package,paragraph
from backend.livecue.application.material_editor import MaterialEditor,MaterialEditCommand,MaterialEditAction
from backend.livecue.application.presentation_cards import PresentationCardProjector,PresentationCardDenied
from backend.livecue.application.docx_reference import validate_docx_origin,origin_from_wire
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card,ReviewWireDenied
from backend.livecue.domain.materials import TextFormat
from apps.windows.livecue_desktop.view_text import _presentation


def docx_bytes():
    return package(paragraph('합성 배터리😀')+'<w:tbl><w:tr><w:tc>'+paragraph('충전 조건 30분')+
        '</w:tc></w:tr></w:tbl>',extra=(('word/header1.xml','synthetic omitted header'),))


def install_docx(flow,session,token,raw,document_id='doc-1'):
    old=flow._library.get(document_id);editor=MaterialEditor(flow)
    command=MaterialEditCommand(MaterialEditAction.PUT,document_id,old.revision,TextFormat.DOCX,raw,'Synthetic DOCX')
    source=editor.apply(command,session.snapshot(),token,user_confirmed=True).items[0].source
    flow.select_materials(((source.document_id,source.revision),),user_confirmed=True);session.resume();return source


class DocxReferenceCardTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.addCleanup(self.fx.tearDown);self.fx.seed();self.source=None;self.raw=docx_bytes()
    def card(self,*,docx=True):
        if docx:self.source=install_docx(self.fx.flow,self.fx.session,self.fx.token(),self.raw)
        ticket=self.fx.ticket();self.assertEqual(self.fx.flow.run(ticket,self.fx.token()).status,'completed')
        self.draft=self.fx.flow.drafts()[-1]
        return PresentationCardProjector(self.fx.flow).project(self.draft,self.fx.token())
    def row(self,card):return decode_review_card(encode_review_card(card))
    def test_owned_card_retains_input_hash_and_table_quote_intersections(self):
        card=self.card();ref=card.reference_evidence[0];origin=ref.docx_origin
        self.assertEqual(origin.input_sha256,hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(origin.input_sha256,self.source.input_sha256);self.assertEqual(origin.source_format,'docx')
        self.assertEqual(len(origin.locations),2);self.assertIn('/w:tbl[1]/w:tr[1]/w:tc[1]/w:p[1]',origin.locations[1].element_path)
        for loc in origin.locations:
            self.assertEqual(loc.end_char-loc.start_char,loc.paragraph_end-loc.paragraph_start)
            self.assertEqual(ref.quote[loc.start_char-ref.start_char:loc.end_char-ref.start_char],self.source.text[loc.start_char:loc.end_char])
        self.assertIn('ancillary_stories_omitted',origin.warnings)
    def test_wire_v2_exact_roundtrip_with_docx_metadata_and_cp_spans(self):
        current=self.card();card=replace(current,reference_evidence=tuple(replace(r,title=None) for r in current.reference_evidence))
        row=self.row(card);self.assertEqual(row['protocol_version'],2)
        ref=card.reference_evidence[0];raw=row['card']['reference_evidence'][0]
        origin=origin_from_wire(raw['docx_origin'],ref.start_char,ref.end_char,ref.quote)
        self.assertEqual(origin,ref.docx_origin);self.assertIn('😀',raw['quote'])
    def test_legacy_plain_card_keeps_v1_and_no_new_field(self):
        row=self.row(self.card(docx=False));self.assertEqual(row['protocol_version'],1)
        self.assertNotIn('docx_origin',row['card']['reference_evidence'][0])
    def test_version_mismatch_does_not_silently_strip_provenance(self):
        row=self.row(self.card());row['protocol_version']=1
        with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
        row['protocol_version']=2;del row['card']['reference_evidence'][0]['docx_origin']
        with self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_invalid_origin_schema_digest_kind_namespace_and_path_denied(self):
        baseline=self.row(self.card())
        changes=[('input_sha256','A'*64),('source_format','direct'),('parser_version','invented'),
            ('word_namespace','unknown'),('main_part','../outside.xml'),('main_part','C:/private'),
            ('locations',[]),('warnings',['invented']),('warnings',['ancillary_stories_omitted']*2)]
        for key,value in changes:
            row=copy.deepcopy(baseline);row['card']['reference_evidence'][0]['docx_origin'][key]=value
            with self.subTest(key=key,value=value),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_invalid_location_coverage_order_and_cp_lengths_denied(self):
        baseline=self.row(self.card())
        for changes in [{'start_char':True},{'start_char':1},{'end_char':999999},{'paragraph_end':1},
                {'element_path':'/w:document/w:body/w:p[0]'},{'part':'other.xml'}]:
            row=copy.deepcopy(baseline);row['card']['reference_evidence'][0]['docx_origin']['locations'][0].update(changes)
            with self.subTest(changes=changes),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
        for action in ['reverse','drop','duplicate']:
            row=copy.deepcopy(baseline);locs=row['card']['reference_evidence'][0]['docx_origin']['locations']
            if action=='reverse':locs.reverse()
            elif action=='drop':locs.pop(0)
            else:locs.append(locs[0])
            with self.subTest(action=action),self.assertRaises(ReviewWireDenied):decode_review_card(json.dumps(row).encode())
    def test_display_uses_original_paragraphs_and_not_extracted_line_numbers(self):
        card=self.card();_,body=_presentation(card)
        self.assertIn('DOCX 원문 문단/표',body);self.assertIn('본문 › 문단 1',body)
        self.assertIn('본문 › 표 1 › 행 1 › 셀 1 › 문단 1',body)
        self.assertNotIn('1~2행',body);self.assertIn('생략',body)
    def test_tampered_local_metadata_is_rejected_by_display_and_wire(self):
        card=self.card();ref=card.reference_evidence[0];origin=replace(ref.docx_origin,input_sha256='bad')
        forged=replace(card,reference_evidence=(replace(ref,docx_origin=origin),))
        with self.assertRaises(ValueError):_presentation(forged)
        with self.assertRaises(ReviewWireDenied):encode_review_card(forged)
    def test_current_source_edit_revokes_original_review_provenance(self):
        self.card();old=self.source
        self.fx.flow.put_material(old.document_id,TextFormat.DIRECT,'replacement',expected_revision=old.revision)
        with self.assertRaises(PresentationCardDenied):PresentationCardProjector(self.fx.flow).project(self.draft,self.fx.token())
    def test_metadata_never_echoes_original_paths_or_text_in_repr(self):
        ref=self.card().reference_evidence[0]
        for obj in [ref,ref.docx_origin,*ref.docx_origin.locations]:
            self.assertNotIn('word/document.xml',repr(obj));self.assertNotIn(ref.quote,repr(obj))
    def test_nonbmp_subquote_maps_to_exact_paragraph_codepoints(self):
        self.fx.provider.mutate=lambda body:body['reference_evidence'][0].update(quote='😀')
        ref=self.card().reference_evidence[0];loc=ref.docx_origin.locations[0]
        self.assertEqual(loc.end_char-loc.start_char,1);self.assertEqual(loc.paragraph_end-loc.paragraph_start,1)
        self.assertEqual(self.source.text[loc.start_char:loc.end_char],'😀')
    def test_large_short_paragraph_quote_preserves_every_location(self):
        raw=package(''.join(paragraph('충전') for _ in range(70)))
        self.source=install_docx(self.fx.flow,self.fx.session,self.fx.token(),raw)
        ticket=self.fx.flow.prepare('many-paragraphs','충전');self.fx.provider.mutate=None
        self.assertEqual(self.fx.flow.run(ticket,self.fx.token()).status,'completed')
        card=PresentationCardProjector(self.fx.flow).project(self.fx.flow.drafts()[-1],self.fx.token())
        row=self.row(card);self.assertEqual(len(row['card']['reference_evidence'][0]['docx_origin']['locations']),70)
        self.assertEqual(len(card.reference_evidence[0].docx_origin.locations),70)


class DocxReferenceArchiveTests(unittest.TestCase):
    def setUp(self):
        self.fx=archive_fixtures.MaterialArchiveTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups);self.addCleanup(self.fx.tearDown)
        self.source=install_docx(self.fx.flow,self.fx.session,self.fx.token(),docx_bytes())
    def test_explicit_protected_save_retains_v2_origin_and_does_not_duplicate_quote(self):
        self.fx.enable();draft=self.fx.draft();self.fx.sink.save(draft,self.fx.token(),user_confirmed=True)
        entry,=self.fx.sink.read_saved(user_confirmed=True);data=json.loads(entry.body)
        self.assertEqual(data['format'],'livecue.review-draft.v3');ref=data['reference_spans'][0]
        self.assertEqual(ref['docx_origin']['input_sha256'],self.source.input_sha256)
        self.assertEqual(len(ref['docx_origin']['locations']),2);self.assertNotIn('quote',ref)
        self.assertNotIn(self.source.text,self.fx.path.read_bytes().decode('latin1'))
    def test_default_off_and_source_replacement_deny_save(self):
        draft=self.fx.draft()
        with self.assertRaises(archive_fixtures.MaterialArchiveDenied):self.fx.sink.save(draft,self.fx.token(),user_confirmed=True)
        self.fx.enable();self.fx.flow.delete_material('doc-1',expected_revision=self.source.revision)
        with self.assertRaises(archive_fixtures.MaterialArchiveDenied):self.fx.sink.save(draft,self.fx.token(),user_confirmed=True)
        self.assertFalse(self.fx.path.exists())


import review_api_fixture as api_fixtures


class DocxReviewPublicationTests(api_fixtures.ReviewAPIFixture,unittest.TestCase):
    def setUp(self):
        api_fixtures.ReviewAPIFixture.setUp(self)
        self.doc=install_docx(self.fx.p,self.fx.session,self.fx.token(),docx_bytes(),document_id='ref')
        self.generate()
    def test_actual_owned_worker_delivery_carries_v2_docx_metadata(self):
        self.prepared();delivery=self.deliver();row=json.loads(delivery.wire)
        self.assertEqual(row['protocol_version'],1);self.assertEqual(row['payload']['protocol_version'],3)
        evidence=row['payload']['card']['reference_evidence'][0]
        self.assertEqual(evidence['docx_origin']['input_sha256'],self.doc.input_sha256)
        self.assertEqual(len(evidence['docx_origin']['locations']),2)
        self.assertIsNone(self.worker.take_review_delivery())
    def test_opt_in_is_still_required_for_docx_body_delivery(self):
        self.start(allow=False);self.assertEqual(self.outcome(self.worker.submit(self.wire())).status,'denied')
        self.until(lambda:self.worker.metadata()['exited']);self.assertIsNone(self.worker.take_review_delivery())
    def test_docx_replacement_before_handoff_drops_entire_body(self):
        self.prepared();self.fx.p.delete_material('ref',expected_revision=self.doc.revision)
        self.worker.request_review_delivery();self.until(lambda:self.worker.metadata()['exited'])
        self.assertIsNone(self.worker.take_review_delivery());self.assertFalse(self.pub.metadata()['pending'])
