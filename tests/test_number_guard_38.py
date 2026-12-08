"""Chapter 38 Qoder Q7 probes; synthetic only, no held-out corpora."""
import unittest
from decimal import Decimal
from backend.livecue.domain.number_guard import measurements,grounded,QUANTITY_MODIFIERS
from backend.livecue.domain.interview_metrics import unregistered_metric_units as notice

class WordTailTests(unittest.TestCase):
    def test_ordinary_word_tails_never_authorize_counts(self):
        for word,value in (('교육',6),('연구',9),('인사',4),('검사',4),('운영',0),
                           ('양육',6),('보육',6),('체육',6),('수영',0),('조사',4)):
            for unit in ('단계','건'):
                for separator in (' ',''):
                    source=word+separator+unit+'는 길었습니다.'
                    with self.subTest(source=source):
                        self.assertEqual(measurements(source,'source'),(frozenset(),False))
                        self.assertFalse(grounded(str(value)+unit+'인가요?',[source]))
                        self.assertTrue(grounded(word+' '+unit+'는 어떻게 진행했나요?',['등록한 사실입니다.']))
        self.assertTrue(grounded('교육 단계는 어떻게 진행했나요?',['교육은 3개월간 진행했습니다.']))
        self.assertTrue(grounded('연구 단계에서 어려움은 무엇이었나요?',['연구는 3개월 걸렸습니다.']))
        self.assertTrue(grounded('운영 단계는 어땠나요?',['운영은 안정적이었습니다.']))

    def test_closed_quantity_modifiers_are_the_only_count_tail_exceptions(self):
        self.assertEqual(QUANTITY_MODIFIERS,('최대','최소','평균','누적','합계','총'))
        for prefix in QUANTITY_MODIFIERS:
            for suffix,number in (('오 건',5),('백 건',100)):
                with self.subTest(prefix=prefix,suffix=suffix):
                    phrase=prefix+suffix
                    self.assertEqual({v for v,u in measurements(phrase)[0]},{Decimal(number)})
                    self.assertFalse(grounded(phrase+'인가요?',['등록한 사실입니다.']))
                    self.assertTrue(grounded(phrase+'인가요?',[str(number)+'건']))
        for phrase in ('최대오 건','평균오 명','최소오 개','누적오 장','합계오 회','총백 건'):
            self.assertTrue(measurements(phrase)[0])
        for phrase in ('비최대오 건','총합오 건','가합계오 건'):
            self.assertFalse(measurements(phrase)[0])
        self.assertEqual({v for v,u in measurements('폭은구 퍼센트')[0]},{Decimal(9)})

class UnitNoticeTests(unittest.TestCase):
    def test_qoder_alias_probes_bidirectionally(self):
        for name,symbol,code in (('센티미터','cm','cm'),('밀리미터','mm','mm'),('기가헤르츠','GHz','ghz'),
            ('메가헤르츠','MHz','mhz'),('헤르츠','Hz','hz'),('데시벨','dB','db'),
            ('미터','m','m'),('그램','g','g'),('리터','l','l')):
            for question,fact in ((name,symbol),(symbol,name)):
                with self.subTest(question=question,fact=fact):
                    self.assertEqual(notice('몇 '+question+'인가요?',()),(code,))
                    self.assertEqual(notice('몇 '+question+'인가요?',('3'+fact+'입니다.',)),())
                    self.assertTrue(grounded('3'+question+'인가요?',['3'+fact+'입니다.']))

    def test_single_letter_units_require_immediately_preceding_digits(self):
        for symbol,word in (('m','map'),('g','group'),('l','list')):
            self.assertEqual({u for v,u in measurements('3'+symbol)[0]},{symbol})
            for text in (word,'3'+word,'magnitude group list','3 '+symbol,'삼'+symbol):
                for role in ('question','source'):
                    with self.subTest(text=text,role=role):
                        self.assertNotIn(symbol,{u for v,u in measurements(text,role)[0]})
            self.assertEqual(notice('몇 '+symbol+'인가요?',(word,)),(symbol,))
        self.assertEqual(notice('몇 m인가요?',('3map',)),('m',))
        self.assertEqual(notice('몇 dB인가요?',('3dBase',)),('db',))

    def test_ambiguous_dates_ordinals_and_approximations_do_not_erase_fact_units(self):
        facts=('2024년에 3테라바이트를 처리했습니다.','3년간 3테라바이트를 처리했습니다.',
               '첫 번째로 3테라바이트를 처리했습니다.','두세 번 3테라바이트를 처리했습니다.')
        for fact in facts:
            with self.subTest(fact=fact):
                self.assertEqual(notice('몇 테라바이트인가요?',(fact,)),())
                self.assertFalse(grounded('3테라바이트인가요?',[fact]))
        for unit,fact in (('킬로그램','3년간 3킬로그램을 들었습니다.'),
                          ('비트','2024년에 3비트를 처리했습니다.'),
                          ('킬로미터','첫 번째로 3킬로미터를 걸었습니다.'),
                          ('바이트','첫 번째로 3바이트를 처리했습니다.')):
            self.assertEqual(notice('몇 '+unit+'인가요?',(fact,)),())
        self.assertEqual(notice('몇 테라바이트인가요?',('테라바이트 단위를 썼습니다.',)),())
        self.assertEqual(notice('숫자로 알려 주세요',('테라바이트 단위를 썼습니다.',)),('number',))

    def test_bare_quantity_demands_and_explicit_non_demands(self):
        for question in ('몇이었나요?','정확히 몇이었나요?','몇이었습니까?','몇입니까?',
                         '숫자만큼이라도 알려 주세요','숫자만큼 알려 주세요'):
            with self.subTest(question=question):
                self.assertEqual(notice(question,()),('number',))
                self.assertEqual(notice(question,('3건 처리',)),())
        for question in ('숫자처럼 구체적으로 알려 주세요','숫자보다 중요한 것은 무엇인가요?',
                         '숫자열','숫자키','몇몇 동료와 일했나요?'):
            self.assertEqual(notice(question,()),())
