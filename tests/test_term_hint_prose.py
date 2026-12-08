"""Generic morphology/structure, no domain lexicon or holdout fixtures."""
import unittest
from backend.livecue.application.term_hint import extract_terms

PROSE=('합성 설명 자료를 읽고 서로 다른 연결 상태를 차분히 살펴보았습니다.\n'*3)

class ProseTermTests(unittest.TestCase):
    def test_compound_particles_preserve_the_complete_noun(self):
        hint=extract_terms(['합성격자만으로 합성회로에서도 합성좌표에서는 합성접점으로부터'])
        self.assertEqual(set(hint.split(', ')),{'합성격자','합성회로','합성좌표','합성접점'})

    def test_predicates_are_rejected_instead_of_becoming_hint_fragments(self):
        verbs='살펴보았습니다 달라집니다 읽거나 길어질수록 갱신되도록 문서화하지 확인하는지'
        hint=extract_terms([verbs+' 합성격자'])
        self.assertEqual(hint,'합성격자')

    def test_later_heading_pair_has_structural_evidence_only_in_prose(self):
        hint=extract_terms([PROSE+'# 검토 분류 합성 격자'])
        self.assertIn('합성 격자',hint.split(', '))
        self.assertNotIn('합성 격자',extract_terms(['합성 격자']).split(', '))

    def test_mixed_acronym_phrase_and_standalone_latin_word(self):
        hint=extract_terms([PROSE+'# ZXQ 격자\n- ZXQ 격자\n# mockling\nmockling'])
        self.assertIn('ZXQ 격자',hint.split(', '));self.assertIn('mockling',hint.split(', '))
        self.assertLessEqual(len(hint),120)
