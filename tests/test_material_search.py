from dataclasses import replace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.domain.materials import MaterialDenied,MaterialLibrary,TextFormat
from backend.livecue.application.material_search import MaterialSearch


class MaterialSearchTests(unittest.TestCase):
    def setUp(self):
        self.lib=MaterialLibrary();self.addCleanup(self.lib.close);self.search=MaterialSearch(self.lib)
    def add(self,id,text):return self.lib.put(id,TextFormat.DIRECT,text)
    def selection(self,*sources):return tuple((s.document_id,s.revision) for s in sources)
    def test_korean_particles_and_spacing_return_exact_original_quote(self):
        a=self.add('a','배터리를 충전하는 시간은 합성 조건에서 30분이다.')
        b=self.add('b','색상은 합성 조건에서 파란색이다.')
        hits=self.search.search('배터리 충전 시간',self.selection(a,b))
        self.assertEqual(hits[0].citation.document_id,'a');self.assertEqual(hits[0].citation.quote,a.text)
        self.assertTrue(self.search.validate(hits[0]));self.assertTrue(hits[0].review_required)
    def test_casefold_nfc_scoring_does_not_change_raw_codepoint_positions(self):
        a=self.add('a','Cafe\u0301 관련 SYNTHETIC 자료😀')
        hit=self.search.search('CAFÉ synthetic',self.selection(a))[0]
        self.assertEqual(hit.citation.quote,a.text);self.assertEqual(hit.citation.end,len(a.text))
    def test_only_explicitly_selected_sources_are_searched(self):
        a=self.add('a','배터리 충전');b=self.add('b','바다 산호')
        self.assertEqual(self.search.search('배터리',self.selection(b)),())
    def test_invalid_selection_duplicate_unknown_and_stale_fail_closed(self):
        a=self.add('a','합성 자료')
        for selection in [(),[],(('a',True),),(('a',a.revision),('a',a.revision)),(('missing',1),),(('a',a.revision+1),),(('a',),),tuple((f'x{i}',1) for i in range(65))]:
            with self.subTest(selection=selection),self.assertRaises(MaterialDenied):self.search.search('합성',selection)
    def test_query_and_top_k_bounds_and_no_usable_terms(self):
        a=self.add('a','합성 자료');sel=self.selection(a)
        for query in ['', 'x'*257,'😀','가','\ud800','a\x00b',b'query']:
            with self.assertRaises(MaterialDenied):self.search.search(query,sel)
        for k in [0,6,True,'3']:
            with self.assertRaises(MaterialDenied):self.search.search('합성',sel,top_k=k)
    def test_stale_candidate_after_update_delete_and_recreate_rejected(self):
        a=self.add('a','합성 자료');hit=self.search.search('합성',self.selection(a))[0]
        n=self.lib.put('a',TextFormat.DIRECT,a.text,expected_revision=a.revision)
        with self.assertRaises(MaterialDenied):self.search.validate(hit)
        self.lib.delete('a',expected_revision=n.revision);self.add('a',a.text)
        with self.assertRaises(MaterialDenied):self.search.validate(hit)
    def test_edit_during_search_of_non_hit_selected_source_is_detected(self):
        a=self.add('a','배터리 충전');b=self.add('b','색상 파란색');original=self.lib.cite
        def edit_then_cite(*args):
            self.lib.put('b',TextFormat.DIRECT,'새 색상',expected_revision=b.revision)
            return original(*args)
        with patch.object(self.lib,'cite',side_effect=edit_then_cite):
            with self.assertRaises(MaterialDenied):self.search.search('배터리',self.selection(a,b))
    def test_edit_during_search_of_hit_source_is_detected(self):
        a=self.add('a','배터리 충전');original=self.lib.cite
        def edit_then_cite(*args):
            self.lib.put('a',TextFormat.DIRECT,'새 자료',expected_revision=a.revision)
            return original(*args)
        with patch.object(self.lib,'cite',side_effect=edit_then_cite):
            with self.assertRaises(MaterialDenied):self.search.search('배터리',self.selection(a))
    def test_long_document_returns_tail_match_with_correct_global_offset(self):
        a=self.add('a','x'*900+'\n배터리 충전 자료😀')
        hit=self.search.search('배터리',self.selection(a))[0]
        self.assertGreater(hit.citation.start,0);self.assertIn('배터리',hit.citation.quote)
        self.assertEqual(a.text[hit.citation.start:hit.citation.end],hit.citation.quote)
        self.assertEqual(hit.citation.line_end,2)
    def test_ties_are_deterministic_independent_of_selection_order(self):
        a=self.add('a','배터리 충전');b=self.add('b','배터리 충전')
        x=self.search.search('배터리',self.selection(b,a));y=self.search.search('배터리',self.selection(a,b))
        self.assertEqual(x,y);self.assertEqual([h.citation.document_id for h in x],['a','b'])
    def test_overlapping_windows_do_not_consume_all_results(self):
        a=self.add('a','배터리 '*180);b=self.add('b','배터리 충전')
        hits=self.search.search('배터리',self.selection(a,b),top_k=5)
        for index,hit in enumerate(hits):
            for other in hits[index+1:]:
                x,y=hit.citation,other.citation
                if x.document_id==y.document_id:
                    self.assertLess(max(0,min(x.end,y.end)-max(x.start,y.start)),min(x.end-x.start,y.end-y.start)/2)
        self.assertIn('b',[h.citation.document_id for h in hits])
    def test_work_budget_failure_has_no_partial_results(self):
        a=self.add('a','배터리 '*200)
        with patch.object(MaterialSearch,'MAX_CHUNKS',1):
            with self.assertRaises(MaterialDenied):self.search.search('배터리',self.selection(a))
        self.assertEqual(self.lib.get('a'),a)
    def test_validate_rejects_tampered_locator_and_removed_review_requirement(self):
        a=self.add('a','합성 자료');hit=self.search.search('합성',self.selection(a))[0]
        for other in [replace(hit,citation=replace(hit.citation,quote='다른 자료')),replace(hit,review_required=False),replace(hit,lexical_score=float('nan')),replace(hit,matched_terms=True),{}]:
            with self.assertRaises(MaterialDenied):self.search.validate(other)
    def test_unrelated_query_does_not_fall_back_to_any_document(self):
        a=self.add('a','합성 배터리 충전')
        self.assertEqual(self.search.search('천문학 성운',self.selection(a)),())


if __name__=='__main__':unittest.main()
