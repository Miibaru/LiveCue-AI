"""Synthetic OOXML to actual current MaterialLibrary/search provenance."""
from dataclasses import replace
import hashlib
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'tests'))
from test_docx_ingestion import package,paragraph
from backend.livecue.domain.materials import MaterialLibrary,MaterialDenied,TextFormat
from backend.livecue.application.material_search import MaterialSearch
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.ingestion.docx import DocxDenied


class DocxMaterialTests(unittest.TestCase):
    def setUp(self):
        self.library=MaterialLibrary();self.addCleanup(self.library.close)
        self.raw=package(paragraph('합성😀 자료 근거')+'<w:tbl><w:tr><w:tc>'+paragraph('표의 자료 근거')+'</w:tc></w:tr></w:tbl>')
    def put(self,raw=None,**kw):return self.library.put_docx('docx-1',self.raw if raw is None else raw,Cancellation(100,lambda:0),**kw)
    def citation(self,s):return self.library.cite(s.document_id,s.revision,0,len(s.text))
    def test_actual_format_hash_and_original_locator(self):
        s=self.put();c=self.citation(s);loc=self.library.locate_docx(c)
        self.assertIs(s.format,TextFormat.DOCX);self.assertEqual(s.input_sha256,hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(s.parser_version,'docx-main-story-v1');self.assertEqual(len(loc),2)
        self.assertIn('/w:tbl[1]/w:tr[1]/w:tc[1]/w:p[1]',loc[1].element_path)
        for item in loc:
            self.assertEqual(item.input_sha256,s.input_sha256);self.assertEqual(item.revision,s.revision)
            self.assertEqual(item.paragraph_end-item.paragraph_start,item.end-item.start)
    def test_nonbmp_partial_span_is_codepoints(self):
        s=self.put();c=self.library.cite(s.document_id,s.revision,2,4);loc=self.library.locate_docx(c)
        self.assertEqual(c.quote,'😀 ');self.assertEqual((loc[0].paragraph_start,loc[0].paragraph_end),(2,4))
    def test_current_search_candidate_preserves_docx_origin(self):
        s=self.put();search=MaterialSearch(self.library);hits=search.search('자료 근거',((s.document_id,s.revision),))
        self.assertTrue(hits)
        for hit in hits:self.assertTrue(search.validate(hit));self.assertTrue(self.library.locate_docx(hit.citation))
    def test_same_text_new_original_hash_and_revision_invalidate(self):
        s=self.put();c=self.citation(s);raw=package(paragraph('합성😀 자료 근거')+'<w:tbl><w:tr><w:tc>'+paragraph('표의 자료 근거')+'</w:tc></w:tr></w:tbl>',extra=(('unused.txt','synthetic'),))
        new=self.put(raw,expected_revision=s.revision);self.assertEqual(new.content_sha256,s.content_sha256);self.assertNotEqual(new.input_sha256,s.input_sha256)
        with self.assertRaises(MaterialDenied):self.library.locate_docx(c)
    def test_delete_recreate_same_bytes_prevents_aba(self):
        s=self.put();c=self.citation(s);self.library.delete(s.document_id,expected_revision=s.revision);n=self.put()
        self.assertGreater(n.revision,s.revision)
        with self.assertRaises(MaterialDenied):self.library.locate_docx(c)
    def test_forged_citation_rejected(self):
        s=self.put();c=self.citation(s)
        for fake in [replace(c,quote='fake'),replace(c,content_sha256='0'*64),replace(c,line_start=9)]:
            with self.assertRaises(MaterialDenied):self.library.locate_docx(fake)
    def test_wrong_revision_or_failed_parse_preserves_prior_source(self):
        s=self.put();c=self.citation(s)
        with self.assertRaises(MaterialDenied):self.put(expected_revision=s.revision+1)
        with self.assertRaises(DocxDenied):self.put(b'broken',expected_revision=s.revision)
        self.assertIs(self.library.get(s.document_id),s);self.assertTrue(self.library.validate_citation(c))
    def test_cancellation_after_parse_before_commit_preserves_source(self):
        s=self.put();token=Cancellation(100,lambda:0)
        from backend.livecue.ingestion.docx import parse_docx
        def delayed(raw,cancellation):
            result=parse_docx(raw,cancellation);cancellation.cancel();return result
        with patch('backend.livecue.ingestion.docx.parse_docx',side_effect=delayed):
            with self.assertRaises(MaterialDenied):self.library.put_docx(s.document_id,self.raw,token,expected_revision=s.revision)
        self.assertIs(self.library.get(s.document_id),s)
    def test_empty_parsed_document_is_not_registered(self):
        with self.assertRaises(DocxDenied):self.put(package(paragraph(' ')))
        with self.assertRaises(MaterialDenied):self.library.get('docx-1')
    def test_plain_put_cannot_bypass_cancellation_or_forge_origin(self):
        with self.assertRaises(MaterialDenied):self.library.put('docx-1',TextFormat.DOCX,self.raw)
        s=self.library.put('txt-1',TextFormat.DIRECT,'plain')
        with self.assertRaises(MaterialDenied):self.library.locate_docx(self.library.cite('txt-1',s.revision,0,5))
    def test_fork_preserves_origin_but_changes_are_isolated(self):
        s=self.put();c=self.citation(s);fork=self.library.fork_in_memory();self.addCleanup(fork.close)
        self.assertEqual(fork.locate_docx(c),self.library.locate_docx(c));fork.delete(s.document_id,expected_revision=s.revision)
        self.assertTrue(self.library.validate_citation(c))
    def test_closed_library_rejects_late_import(self):
        self.library.close()
        with self.assertRaises(MaterialDenied):self.put()

if __name__=='__main__':unittest.main()
