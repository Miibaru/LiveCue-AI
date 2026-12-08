"""Chapter 28 explicit word list additions, no runtime/model/network IO."""
import unittest
from decimal import Decimal
from backend.livecue.domain.numbers import numeric_values,numbers_grounded


WORDS=('사업 사례 사항 사전 사고 사내 사양 사이트 오해 오프라인 오전 오후 오차 '
       '구매 구간 구체 구독 구글 일반 일관 일괄 일치 일상 이전 이후 이용 이슈 이벤트 '
       '이동 이력 이상 이하 이미지 삼각 육아 칠레 팔로워 팔로우').split()


class WordListExpansionTests(unittest.TestCase):
    def test_each_requested_word_passes_and_does_not_supply_evidence(self):
        for word in WORDS:
            question=word+'의 핵심은 무엇인가요?'
            with self.subTest(word=word):
                self.assertEqual(numeric_values(question),(frozenset(),False))
                self.assertTrue(numbers_grounded(question,['수치 없음']))
                for value in range(1,10):
                    self.assertFalse(numbers_grounded(str(value)+'건인가요?',[question]))

    def test_numeric_suffix_after_every_list_addition_stays_checked(self):
        for word in WORDS:
            for suffix in ('삼건','층'):
                with self.subTest(word=word,suffix=suffix):
                    self.assertFalse(numbers_grounded(word+suffix,['수치 없음']))

    def test_review_counterexamples_remain_held_without_evidence(self):
        for text in ('오늘삼건','삼장','일차','이차','사인','오등급','오등','삼호기','구월','삼권'):
            with self.subTest(text=text):self.assertFalse(numbers_grounded(text,['수치 없음']))

    def test_ambiguous_words_and_counters_are_decided_individually(self):
        # 이상/이하 are lexical comparisons; 오차 is the registered word for error.
        for word in ('이상','이하','오차'):
            self.assertEqual(numeric_values(word),(frozenset(),False))
        for text,value in (('사인',4),('일차',1),('이차',2),('삼장',3),('삼권',3),('오등',5)):
            with self.subTest(text=text):
                self.assertEqual(numeric_values(text),(frozenset([Decimal(value)]),False))
                self.assertTrue(numbers_grounded(text,[str(value)]))
        for text in ('오등급','삼호기','구월'):
            self.assertTrue(numeric_values(text)[1])
            self.assertFalse(numbers_grounded(text,[text,'3','5','9']))

    def test_unknown_words_do_not_become_implicit_exemptions(self):
        for text in ('삼미등록단위','오미등록단위','사미등록단위','칠미등록단위'):
            self.assertTrue(numeric_values(text)[1])
            self.assertFalse(numbers_grounded(text,['수치 없음']))
