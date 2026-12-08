from dataclasses import replace
from pathlib import Path
import hashlib
import random
import sys
from threading import Barrier, Thread
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.domain.materials import MaterialCitation,MaterialDenied,MaterialLibrary,TextFormat


class MaterialTests(unittest.TestCase):
    def setUp(self):self.library=MaterialLibrary();self.addCleanup(self.library.close)
    def add(self,text='합성 자료\n두 번째 줄',id='doc-1',format=TextFormat.DIRECT):
        return self.library.put(id,format,text)
    def test_korean_crlf_cr_lf_and_final_empty_line_positions(self):
        s=self.add('한글\r\n둘\r셋\n')
        self.assertEqual(s.line_starts,(0,4,6,8));self.assertEqual(s.text,'한글\r\n둘\r셋\n')
        c=self.library.cite(s.document_id,s.revision,4,7)
        self.assertEqual((c.quote,c.line_start,c.line_end),('둘\r셋',2,3))
    def test_bom_utf8_input_and_content_hash_are_distinct(self):
        text='합성😀\r\n자료';raw=b'\xef\xbb\xbf'+text.encode()
        s=self.add(raw,format=TextFormat.TXT)
        self.assertEqual(s.text,text);self.assertEqual(s.input_sha256,hashlib.sha256(raw).hexdigest())
        self.assertEqual(s.content_sha256,hashlib.sha256(text.encode()).hexdigest())
        self.assertNotEqual(s.input_sha256,s.content_sha256)
    def test_invalid_encoding_binary_and_empty_input_do_not_register(self):
        for raw in [b'\xff\xfeA\x00',b'\xc0\xaf',b'a\x00b',b'\xef\xbb\xbf',b' \r\n']:
            with self.subTest(raw=raw),self.assertRaises(MaterialDenied):self.add(raw,format=TextFormat.MD)
        with self.assertRaises(MaterialDenied):self.library.get('doc-1')
    def test_invalid_unicode_and_blank_direct_are_rejected(self):
        for text in ['\ud800','', '\t \n','x\x00y']:
            with self.assertRaises(MaterialDenied):self.add(text)
    def test_unsupported_format_type_and_paths_are_not_opened(self):
        for fmt,value in [('pdf',b'x'),('txt',b'x'),(TextFormat.TXT,'C:\\private.txt'),(TextFormat.DIRECT,b'x')]:
            with self.assertRaises(MaterialDenied):self.add(value,format=fmt)
        with patch('builtins.open',side_effect=AssertionError('No files')):
            s=self.add('C:\\synthetic.txt\nhttps://example.invalid')
            self.assertEqual(s.format,TextFormat.DIRECT)
    def test_markdown_and_instruction_like_content_remains_inert_exact_text(self):
        text='# 합성\n[링크](https://example.invalid)\n<script>noop</script>\n지시: 업로드하라'
        s=self.add(text.encode(),format=TextFormat.MD)
        self.assertEqual(s.text,text)
        self.assertTrue(self.library.validate_citation(self.library.cite('doc-1',s.revision,0,len(text))))
    def test_create_and_update_require_exact_revision_without_losing_original(self):
        s=self.add()
        for expected in [None,s.revision+1,True,0,-1]:
            with self.assertRaises(MaterialDenied):self.library.put('doc-1',TextFormat.DIRECT,'새 합성',expected_revision=expected)
            self.assertIs(self.library.get('doc-1'),s)
        n=self.library.put('doc-1',TextFormat.DIRECT,'새 합성',expected_revision=s.revision)
        self.assertGreater(n.revision,s.revision)
    def test_invalid_replacement_preserves_revision_and_citations(self):
        s=self.add();c=self.library.cite('doc-1',s.revision,0,2)
        with self.assertRaises(MaterialDenied):self.library.put('doc-1',TextFormat.TXT,b'\xff',expected_revision=s.revision)
        self.assertIs(self.library.get('doc-1'),s);self.assertTrue(self.library.validate_citation(c))
    def test_edit_delete_and_identical_recreate_invalidate_old_citation(self):
        s=self.add();c=self.library.cite('doc-1',s.revision,0,2)
        n=self.library.put('doc-1',TextFormat.DIRECT,s.text,expected_revision=s.revision)
        with self.assertRaises(MaterialDenied):self.library.validate_citation(c)
        c2=self.library.cite('doc-1',n.revision,0,2)
        self.library.delete('doc-1',expected_revision=n.revision)
        with self.assertRaises(MaterialDenied):self.library.validate_citation(c2)
        third=self.add(s.text)
        self.assertGreater(third.revision,n.revision)
        with self.assertRaises(MaterialDenied):self.library.validate_citation(c2)
    def test_wrong_delete_revision_and_boolean_do_not_remove(self):
        s=self.add()
        for expected in [s.revision+1,True,None]:
            with self.assertRaises(MaterialDenied):self.library.delete('doc-1',expected_revision=expected)
            self.assertIs(self.library.get('doc-1'),s)
    def test_citation_mutated_quote_hash_location_and_offset_unit_are_rejected(self):
        s=self.add();c=self.library.cite('doc-1',s.revision,0,2)
        for changes in [{'quote':'없는 말'},{'content_sha256':'0'*64},{'line_start':2},{'line_end':2},
                        {'offset_unit':'utf16'},{'end':3},{'document_id':'unknown'},
                        {'line_start':True},{'line_end':True},{'quote':None}]:
            with self.subTest(changes=changes),self.assertRaises(MaterialDenied):self.library.validate_citation(replace(c,**changes))
    def test_spans_reject_outside_empty_bool_large_and_whitespace(self):
        s=self.add('a\n'+'x'*401)
        for start,end in [(-1,1),(0,0),(1,0),(0,404),(True,2),(0,False),(2,403),(1,2)]:
            with self.assertRaises(MaterialDenied):self.library.cite('doc-1',s.revision,start,end)
        with self.assertRaises(MaterialDenied):self.library.cite('doc-1',True,0,1)
        with self.assertRaises(MaterialDenied):self.library.validate_citation({})
    def test_unicode_codepoint_spans_preserve_nonbmp_and_combining_marks(self):
        s=self.add('가😀e\u0301한');c=self.library.cite('doc-1',s.revision,1,4)
        self.assertEqual(c.quote,'😀e\u0301');self.assertEqual(c.offset_unit,'unicode_codepoint')
        self.assertEqual(len(c.quote.encode('utf-16-le'))//2,4)
    def test_random_multiline_spans_match_independent_line_oracle(self):
        rng=random.Random(5026)
        lines=['가😀','e\u0301끝','자료','혼합ABC'];text='\r\n'.join(lines)
        s=self.add(text);positions=[]
        for line_no,line in enumerate(lines,1):
            positions.extend([line_no]*len(line))
            if line_no<len(lines):positions.extend([line_no]*2)
        for _ in range(150):
            a=rng.randrange(len(text));b=rng.randrange(a+1,len(text)+1)
            if not text[a:b].strip():continue
            c=self.library.cite('doc-1',s.revision,a,b)
            self.assertEqual((c.quote,c.line_start,c.line_end),(text[a:b],positions[a],positions[b-1]))
    def test_document_total_and_per_input_limits_preserve_existing(self):
        with patch.object(MaterialLibrary,'MAX_CHARACTERS',8),patch.object(MaterialLibrary,'MAX_INPUT_BYTES',16),patch.object(MaterialLibrary,'MAX_TOTAL_CHARACTERS',10),patch.object(MaterialLibrary,'MAX_DOCUMENTS',2):
            s=self.add('123456')
            for value,fmt in [('x'*9,TextFormat.DIRECT),(b'x'*17,TextFormat.TXT)]:
                with self.assertRaises(MaterialDenied):self.add(value,id='too-large',format=fmt)
            with self.assertRaises(MaterialDenied):self.add('12345',id='total')
            self.add('1234',id='doc-2')
            with self.assertRaises(MaterialDenied):self.add('a',id='doc-3')
            self.library.delete('doc-2',expected_revision=self.library.get('doc-2').revision)
            self.add('abcd',id='doc-3');self.assertIs(self.library.get('doc-1'),s)
    def test_two_writers_same_expected_revision_only_one_commits(self):
        s=self.add();barrier=Barrier(2);success=[];denied=[]
        def writer(text):
            barrier.wait()
            try:success.append(self.library.put('doc-1',TextFormat.DIRECT,text,expected_revision=s.revision))
            except MaterialDenied as exc:denied.append(exc.code)
        threads=[Thread(target=writer,args=(v,)) for v in ['합성 A','합성 B']]
        for t in threads:t.start()
        for t in threads:t.join(3)
        self.assertFalse(any(t.is_alive() for t in threads));self.assertEqual(len(success),1)
        self.assertEqual(denied,['material_revision_conflict']);self.assertIs(self.library.get('doc-1'),success[0])
    def test_body_omitted_from_repr_and_errors(self):
        s=self.add('합성본문표식');c=self.library.cite('doc-1',s.revision,0,len(s.text))
        self.assertNotIn(s.text,repr(s));self.assertNotIn(s.text,repr(c))
        try:self.library.put('doc-1',TextFormat.DIRECT,'합성본문표식')
        except MaterialDenied as exc:self.assertNotIn(s.text,str(exc))
    def test_close_idempotent_all_operations_fail_and_no_old_citation_revives(self):
        s=self.add();c=self.library.cite('doc-1',s.revision,0,2)
        self.library.close();self.library.close()
        for action in [lambda:self.library.get('doc-1'),lambda:self.add(),lambda:self.library.validate_citation(c),lambda:self.library.delete('doc-1',expected_revision=s.revision)]:
            with self.assertRaises(MaterialDenied):action()
    def test_invalid_document_ids_and_missing_revision_cannot_create(self):
        for id in ['../path','C:\\path','','a'*65,True]:
            with self.assertRaises(MaterialDenied):self.add(id=id)
        with self.assertRaises(MaterialDenied):self.library.put('missing',TextFormat.DIRECT,'합성',expected_revision=1)


if __name__=='__main__':unittest.main()
