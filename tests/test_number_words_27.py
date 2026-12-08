"""Chapter 27 lexical readings; pure synthetic numeric guard tests."""
import unittest
from decimal import Decimal
from backend.livecue.domain.numbers import numeric_values,numbers_grounded


class NumberWordReadingsTests(unittest.TestCase):
    def test_common_questions_pass_without_evidence_numbers(self):
        for question in (
            '오늘 일정은요?', '일단 구성부터 말씀해 주세요.', '삼성 장비를 쓴 이유는?',
            '소켓을 열 때 어떤 검증을 하나요?', '사용자 오류는 어떻게 처리했나요?',
            '만약 서버가 끊기면요?', '천천히 설명해 주시겠어요?', '백업은 어떻게 하나요?',
            '십자 모양은 어떤가요?', '연결을 열고 검증하나요?', '연결을 열면 어떻게 되나요?',
            '개수를 세 보면 어떤가요?', '사전 검토는요?', '육성 계획은요?',
            '칠판 설명은요?', '팔레트 선택은요?', '구성 기준은요?',
            '이중화는 어떻게 했나요?', '오픈소스를 쓴 이유는?', '칠판에 쓴 내용은요?',
            '구현은 어떻게 했나요?', '육성 계획은?', '이유가 뭔가요?',
            '사이드 프로젝트였나요?', '팔로업은 했나요?',
        ):
            with self.subTest(question=question):
                self.assertEqual(numeric_values(question),(frozenset(),False))
                self.assertTrue(numbers_grounded(question,['수치 없음']))
                # Lexical evidence cannot approve a fabricated value either.
                self.assertFalse(numbers_grounded('지연이 9초인가요?',[question]))

    def test_nouns_and_unsupported_compounds_remain_ambiguous(self):
        for text in ('두 방식의 차이는?','세 팀','한 방법','두 방식','세 방식',
                     '열 팀','열 가지묶음','열고개','오십메가바이트','십프로',
                     '오십꾸러미','삼만꾸러미','이백꾸러미','십꾸러미','백꾸러미',
                     '천꾸러미','만꾸러미','삼꾸러미','사조원','오점오꾸러미'):
            with self.subTest(text=text):
                self.assertFalse(numbers_grounded(text,['수치 없음']))
                self.assertFalse(numbers_grounded('9초',[text]))

    def test_single_sino_unit_particle_and_other_numerals_still_need_evidence(self):
        for text,value in (('삼초',3),('구 퍼센트',9),('천 건',1000),('세 가지',3),
                           ('90%',90),('이 시간',2),('열 개',10),('세 개',3),('한 번',1),
                           ('오십메가바이트',50),('십프로',10),('이십 오 퍼센트',25)):
            with self.subTest(text=text):
                self.assertEqual(numeric_values(text),(frozenset([Decimal(value)]),False))
                self.assertFalse(numbers_grounded(text,['수치 없음']))
                self.assertTrue(numbers_grounded(text,[str(value)]))
        for text in ('사 건','삼을','오가','삼억','구조원','일이삼꾸러미','두세 배','서너 배'):
            with self.subTest(text=text):self.assertFalse(numbers_grounded(text,['수치 없음']))

    def test_count_unit_regressions_require_matching_evidence(self):
        for question,value in (('칠할 이상 줄었나요?',7),('사층 서버실인가요?',4),
                               ('오대 서버를 썼나요?',5),('삼중 백업인가요?',3),
                               ('이배 빨라졌나요?',2),('삼인 체제로 운영했나요?',3),
                               ('일인당 비용은?',1)):
            with self.subTest(question=question):
                self.assertEqual(numeric_values(question),(frozenset([Decimal(value)]),False))
                self.assertFalse(numbers_grounded(question,['수치 없음']))
                self.assertFalse(numbers_grounded(question,[str(value+1)]))
                self.assertTrue(numbers_grounded(question,[str(value)]))
        self.assertFalse(numbers_grounded('칠할',['70%']))
        for question,evidence in (('오대','5대'),('삼중','3중'),('이배','2배')):
            self.assertTrue(numbers_grounded(question,[evidence]))

    def test_every_new_unit_and_attached_two_is_checked(self):
        for unit in ('할','푼','층','대','중','인','차','위','등','호','장','권','쌍','겹','단계','기','회차','인분'):
            for numeral,value in (('삼',3),('이',2)):
                with self.subTest(unit=unit,numeral=numeral):
                    text=numeral+unit
                    self.assertEqual(numeric_values(text),(frozenset([Decimal(value)]),False))
                    self.assertFalse(numbers_grounded(text,['수치 없음']))
                    self.assertTrue(numbers_grounded(text,[str(value)+unit]))

    def test_unknown_syllables_and_lexical_numeric_suffixes_fail_closed(self):
        for text in ('삼미등록단위','오미등록단위','칠미등록단위','구미등록단위',
                     '일이삼건','오늘삼건','칠판삼건','이중화삼건','사이드삼건'):
            with self.subTest(text=text):self.assertFalse(numbers_grounded(text,['수치 없음']))
        for text in ('이 분','이 개선','이번','이건'):
            self.assertEqual(numeric_values(text),(frozenset(),False))
