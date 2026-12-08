"""Synthetic numeric hallucination guard; no model, microphone or socket."""
import json,unittest
from decimal import Decimal
from types import SimpleNamespace
import test_local_gemma as fixtures
from backend.livecue.domain.numbers import numeric_values,numbers_grounded,normalize_number
from backend.livecue.application.reference_conflicts import conflict_notices
from backend.livecue.application.manual_speech import admit_manual_speech


class NumberNormalizationTests(unittest.TestCase):
    def test_arabic_korean_mixed_and_thousands_are_decimal_equivalent(self):
        for forms,value in ((('구','9'),9),(('백만','100만','1,000,000'),1000000),(('만오천','1.5만','15,000'),15000),
                            (('일점오','1.5'),Decimal('1.5')),(('한','하나'),1),(('일이삼','123'),123)):
            for form in forms:
                with self.subTest(form=form):self.assertEqual(normalize_number(form),value)
        for text in ('구 퍼센트','9%','9퍼센트','절감 폭은 구퍼센트인가요?'):
            self.assertEqual(numeric_values(text),(frozenset((Decimal(9),)),False))
        self.assertEqual(numeric_values('요청 1,000건'),(frozenset((Decimal(1000),)),False))

    def test_all_question_values_must_occur_somewhere_in_prompt(self):
        self.assertTrue(numbers_grounded('지연 9%와 처리량 1,000건은 어떤 관계인가요?',['발언 구 퍼센트','자료 처리량 천 건']))
        self.assertFalse(numbers_grounded('지연 10%는 어떤 이유인가요?',['발언 구 퍼센트']))
        self.assertTrue(numbers_grounded('자료의 1.5만 명은 어떤 기준인가요?',['발언 수치 없음','자료 인원 만오천 명']))
        self.assertTrue(numbers_grounded('두 건은 어떻게 확인했나요?',['처리량 2건']))
        self.assertFalse(numbers_grounded('-9%는 어떤 기준인가요?',['9%']))

    def test_numeric_free_question_is_allowed_and_ambiguous_forms_fail_closed(self):
        self.assertTrue(numbers_grounded('원인을 어떻게 구분하나요?',['수치 없음']))
        for question in ('첫 번째 방법인가요?','2026년에는 어떤가요?','2026-10-22 결과인가요?',
                         '한 방법인가요?','1,00건인가요?','1억 명인가요?','마이너스 구 퍼센트인가요?'):
            with self.subTest(question=question):self.assertFalse(numbers_grounded(question,[question]))
        self.assertTrue(numbers_grounded('한 번 실행했나요?',['실행 1회']))

    def test_comma_measurement_conflict_uses_the_same_normalizer(self):
        speech=(SimpleNamespace(quote='처리 요청 2,000건'),);refs=(SimpleNamespace(quote='처리 요청 천 건'),)
        self.assertIn('자료 1000건 / 발언 2000건',conflict_notices(speech,refs)[0])
        self.assertFalse(conflict_notices((SimpleNamespace(quote='처리 요청 1,000건'),),refs))

    def test_compound_native_counts_are_not_partially_parsed(self):
        for text,value in (('열세 명',13),('스물한 건',21),('서른두 개',32),('아흔아홉 회',99)):
            self.assertEqual(numeric_values(text),(frozenset((Decimal(value),)),False))
            self.assertTrue(numbers_grounded(text,[str(value)]))
            self.assertFalse(numbers_grounded(text,['1','2','3','9']))
        for text in ('두 번째 방법인가요?','1e3건인가요?','1/2인가요?','수십 건인가요?'):
            self.assertFalse(numbers_grounded(text,[text,'1','2','3','10']))
        self.assertFalse(numbers_grounded('1건인가요?',['1e3건','1/2']))


class QuestionNumberGuardTests(unittest.TestCase):
    setUp=fixtures.LocalGemmaTests.setUp
    token=fixtures.LocalGemmaTests.token
    run_command=fixtures.LocalGemmaTests.run_command

    def seed(self,text):
        admit_manual_speech(self.p,expected=self.s.snapshot(),cancellation=self.token(),segment_id='speech',revision=1,
            text=text,user_confirmed=True);self.s.resume()

    def test_p03_nine_to_ten_is_held_without_rewriting_or_template(self):
        self.seed('외부 습도가 팔십 퍼센트를 넘으면 전력 절감 폭이 구 퍼센트로 떨어졌습니다.')
        self.server.text='전력 절감 폭이 10퍼센트로 떨어진 원인은 무엇인가요?'
        self.assertEqual(self.run_command().status,'held');self.assertFalse(self.p.drafts())
        self.assertEqual(self.provider.presentation_diagnostics()['number_guard_hold'],1)
        self.server.text='전력 절감 폭이 9%로 떨어진 원인은 무엇인가요?'
        self.assertEqual(self.run_command().status,'completed')

    def test_numeric_free_and_reference_only_number_pass(self):
        from backend.livecue.domain.materials import TextFormat
        doc=self.p.put_material('reference',TextFormat.DIRECT,'설계 처리량 1,000건을 확인했습니다.')
        self.p.select_materials(((doc.document_id,doc.revision),),user_confirmed=True)
        self.seed('설계 처리량의 제약 조건을 설명했습니다.')
        self.server.text='1,000건을 어떤 방법으로 확인했나요?'
        self.server.chat=lambda *a,**kw:json.dumps(dict(question=self.server.text,transcripts=[1],references=[1]))
        self.assertEqual(self.run_command().status,'completed')
        self.server.text='어떤 제약 조건이 있나요?'
        self.assertEqual(self.run_command().status,'completed')
        self.assertEqual(self.provider.presentation_diagnostics()['number_guard_hold'],0)

    def test_numbers_outside_the_prompt_truncation_cannot_authorize_question(self):
        self.seed('설계 조건을 설명했습니다. '+'가'*310+' 추가 처리량 123건')
        self.server.text='123건을 어떻게 처리하나요?'
        self.assertEqual(self.run_command().status,'held')
        self.assertEqual(self.provider.presentation_diagnostics()['number_guard_hold'],1)
