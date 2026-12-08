"""Synthetic PPTX stream registration, atomic ownership and exact provenance."""
from dataclasses import replace
import hashlib
import unittest
from unittest.mock import patch

from test_pptx_ingestion import package,shape,table
from backend.livecue.ingestion.pptx import parse_pptx,PptxDenied
from backend.livecue.domain.materials import MaterialLibrary,MaterialDenied,TextFormat
from backend.livecue.providers.contracts import Cancellation


def raw_deck():return package([shape(2,'합성 본문 😀')+table(4,[['표 셀']])],
    notes={0:shape(3,'별도 노트 배터리 충전',placeholder='body')},hidden=(0,))


class PptxMaterialTests(unittest.TestCase):
    def setUp(self):self.lib=MaterialLibrary();self.addCleanup(self.lib.close)
    def token(self):return Cancellation(100,lambda:0)
    def put(self,**kw):return self.lib.put_pptx('deck',kw.pop('raw',raw_deck()),kw.pop('token',self.token()),
        streams=kw.pop('streams',('slide','notes')),title='Synthetic deck',**kw)
    def sources(self,receipt):return tuple(self.lib.get(d) for s,d,r in receipt.documents)
    def state(self):return (self.lib._documents.copy(),self.lib._pptx_assets.copy(),self.lib._revision,self.lib._characters)
    def test_both_streams_are_distinct_revisions_and_origins_from_one_parse(self):
        raw=raw_deck()
        with patch('backend.livecue.ingestion.pptx.parse_pptx',wraps=parse_pptx) as parser:r=self.put(raw=raw)
        self.assertEqual(parser.call_count,1);slide,notes=self.sources(r)
        self.assertEqual((slide.document_id,notes.document_id),('deck.slide','deck.notes'))
        self.assertNotEqual(slide.revision,notes.revision);self.assertGreater(r.import_revision,notes.revision)
        self.assertEqual(slide.input_sha256,notes.input_sha256)
        self.assertEqual(r.input_sha256,hashlib.sha256(raw).hexdigest())
        self.assertEqual(r.available_streams,r.included_streams);self.assertEqual(r.omitted_streams,())
        for s,stream in ((slide,'slide'),(notes,'notes')):
            self.assertIs(s.format,TextFormat.PPTX);self.assertEqual(s.pptx_origin.stream,stream)
            self.assertTrue(all(b.stream==stream for b in s.pptx_origin.blocks))
            self.assertEqual(s.content_sha256,hashlib.sha256(s.text.encode()).hexdigest())
            self.assertNotIn(s.text,repr(s));self.assertNotIn(s.text,repr(s.pptx_origin))
    def test_explicit_slide_only_drops_note_text_and_reserves_note_id(self):
        r=self.put(streams=('slide',));source,=self.sources(r)
        self.assertEqual(r.omitted_streams,('notes',));self.assertNotIn('deck.notes',self.lib._documents)
        self.assertFalse(hasattr(source.pptx_origin,'notes'))
        self.assertNotIn('별도 노트',source.text+str(source.pptx_origin.blocks))
        with self.assertRaises(MaterialDenied):self.lib.put('deck.notes',TextFormat.DIRECT,'collision')
    def test_explicit_notes_only_uses_independent_zero_based_offsets(self):
        r=self.put(streams=('notes',));source,=self.sources(r)
        c=self.lib.cite(source.document_id,source.revision,0,5);loc,=self.lib.locate_pptx(c)
        self.assertEqual((loc.stream,loc.start,loc.paragraph_start),('notes',0,0))
        self.assertEqual(loc.part,'ppt/notesSlides/notesSlide1.xml');self.assertEqual(r.omitted_streams,('slide',))
    def test_stream_choice_is_mandatory_canonical_and_strict(self):
        before=self.state()
        for streams in ((),('notes','slide'),('slide','slide'),['slide'],('invalid',),(True,)):
            with self.subTest(streams=streams),self.assertRaises(MaterialDenied):self.put(streams=streams)
        self.assertEqual(self.state(),before)
    def test_empty_chosen_stream_denied_and_empty_unselected_stream_reported(self):
        raw=package([shape(2,'본문만')])
        with self.assertRaises(MaterialDenied):self.put(raw=raw,streams=('notes',))
        r=self.put(raw=raw);self.assertEqual(r.available_streams,('slide',));self.assertEqual(r.included_streams,('slide',))
    def test_notes_only_document_without_body_is_usable(self):
        r=self.put(raw=package([''],notes={0:shape(3,'노트만',placeholder='body')}))
        self.assertEqual(r.included_streams,('notes',));self.assertEqual(self.sources(r)[0].text,'노트만')
    def test_replace_both_identical_text_invalidates_all_old_citations(self):
        old=self.put();sources=self.sources(old)
        citations=[self.lib.cite(s.document_id,s.revision,0,2) for s in sources]
        new=self.put(expected_import_revision=old.import_revision)
        self.assertTrue(all(s.revision>old.import_revision for s in self.sources(new)))
        for c in citations:
            with self.assertRaises(MaterialDenied):self.lib.locate_pptx(c)
    def test_replace_with_explicit_subset_removes_old_note_and_releases_quota(self):
        old=self.put();new=self.put(streams=('slide',),expected_import_revision=old.import_revision)
        self.assertNotIn('deck.notes',self.lib._documents)
        self.assertEqual(self.lib._characters,len(self.sources(new)[0].text))
    def test_stale_import_cas_preserves_whole_asset(self):
        r=self.put();before=self.state()
        for rev in (None,r.import_revision+1,True):
            with self.assertRaises(MaterialDenied):self.put(expected_import_revision=rev)
        self.assertEqual(self.state(),before)
    def test_cancel_after_parse_changes_nothing(self):
        r=self.put();before=self.state();token=self.token()
        def cancelled(*a,**kw):result=parse_pptx(*a,**kw);token.cancel();return result
        with patch('backend.livecue.ingestion.pptx.parse_pptx',side_effect=cancelled):
            with self.assertRaises(MaterialDenied):self.put(token=token,expected_import_revision=r.import_revision)
        self.assertEqual(self.state(),before)
    def test_invalid_and_precancelled_inputs_preserve_asset(self):
        self.put();before=self.state();token=self.token();token.cancel()
        for raw,t in ((b'not a zip',self.token()),(raw_deck(),token)):
            with self.assertRaises((MaterialDenied,PptxDenied)):self.put(raw=raw,token=t)
        self.assertEqual(self.state(),before)
    def test_second_stream_count_limit_is_atomic(self):
        self.lib.MAX_DOCUMENTS=1;before=self.state()
        with self.assertRaises(MaterialDenied):self.put()
        self.assertEqual(self.state(),before)
    def test_combined_character_quota_is_atomic(self):
        self.lib.MAX_TOTAL_CHARACTERS=20;before=self.state()
        with self.assertRaises(MaterialDenied):self.put()
        self.assertEqual(self.state(),before)
    def test_existing_plain_canonical_id_blocks_import_without_mutation(self):
        self.lib.put('deck.notes',TextFormat.DIRECT,'existing');before=self.state()
        with self.assertRaises(MaterialDenied):self.put(streams=('slide',))
        self.assertEqual(self.state(),before)
    def test_generic_edit_or_delete_cannot_orphan_asset(self):
        r=self.put();source=self.sources(r)[0];before=self.state()
        for action in (lambda:self.lib.put(source.document_id,TextFormat.DIRECT,'replacement',expected_revision=source.revision),
                lambda:self.lib.delete(source.document_id,expected_revision=source.revision),
                lambda:self.lib.put('raw',TextFormat.PPTX,raw_deck())):
            with self.assertRaises(MaterialDenied):action()
        self.assertEqual(self.state(),before)
    def test_asset_delete_cas_and_recreate_avoid_aba(self):
        r=self.put();before=self.state()
        with self.assertRaises(MaterialDenied):self.lib.delete_pptx('deck',expected_import_revision=r.import_revision+1)
        self.assertEqual(self.state(),before)
        self.lib.delete_pptx('deck',expected_import_revision=r.import_revision)
        self.assertFalse(self.lib._documents);self.assertEqual(self.lib._characters,0)
        self.assertGreater(self.put().import_revision,r.import_revision)
    def test_fork_asset_changes_do_not_change_original(self):
        r=self.put();fork=self.lib.fork_in_memory();self.addCleanup(fork.close)
        fork.delete_pptx('deck',expected_import_revision=r.import_revision)
        self.assertEqual(self.lib.get_pptx_asset('deck'),r);self.assertEqual(len(self.lib._documents),2)
        fork.close();self.assertFalse(fork._pptx_assets)
    def test_exact_shape_table_and_hidden_location(self):
        slide,notes=self.sources(self.put())
        c=self.lib.cite(slide.document_id,slide.revision,0,len(slide.text));locations=self.lib.locate_pptx(c)
        self.assertEqual(len(locations),2);first,cell=locations
        self.assertEqual((first.slide_number,first.slide_id,first.shape_id,first.hidden_slide),(1,'256',2,True))
        self.assertEqual((cell.kind,cell.row,cell.column),('table_cell',1,1))
        self.assertTrue(cell.element_path.endswith('/a:tc[1]/a:txBody[1]/a:p[1]'))
        self.assertEqual(slide.text[cell.start:cell.end],'표 셀')
    def test_same_text_in_both_streams_does_not_alias_citations(self):
        raw=package([shape(2,'같은 구절')],notes={0:shape(3,'같은 구절',placeholder='body')})
        slide,notes=self.sources(self.put(raw=raw));c=self.lib.cite(slide.document_id,slide.revision,0,2)
        with self.assertRaises(MaterialDenied):self.lib.locate_pptx(replace(c,document_id=notes.document_id))
        self.assertEqual(self.lib.locate_pptx(c)[0].stream,'slide')
    def test_logical_slide_order_survives_independent_stream_offsets(self):
        raw=package([shape(2,'뒤'),shape(4,'앞')],notes={0:shape(3,'뒤 노트'),1:shape(5,'앞 노트')},order=[1,0])
        slide,notes=self.sources(self.put(raw=raw));self.assertEqual(notes.text,'앞 노트\n뒤 노트')
        c=self.lib.cite(notes.document_id,notes.revision,0,1);loc,=self.lib.locate_pptx(c)
        self.assertEqual((loc.slide_number,loc.slide_id,loc.slide_part),(1,'257','ppt/slides/slide2.xml'))
    def test_largest_asset_id_keeps_document_and_grounding_locator_bounded(self):
        from backend.livecue.application.material_presentation import BoundReference,reference_locator
        r=self.lib.put_pptx('a'*58,raw_deck(),self.token(),streams=('notes',))
        source,=self.sources(r);c=self.lib.cite(source.document_id,source.revision,0,len(source.text))
        self.assertEqual(len(source.document_id),64)
        self.assertLessEqual(len(reference_locator(BoundReference('r',c,'notes'))),200)
        with self.assertRaises(MaterialDenied):self.lib.put_pptx('a'*59,raw_deck(),self.token(),streams=('notes',))

