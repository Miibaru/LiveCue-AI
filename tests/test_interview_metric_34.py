"""Chapter 34: advisory coverage and pending wire vectors, no model or JVM."""
import json
import unittest
from dataclasses import replace

from backend.livecue.domain.interview_metrics import UNIT_CODES,UNIT_NAMES,unregistered_metric_units
from backend.livecue.domain.number_guard import UNIT_CLASS,MEASUREMENT_CLASSES
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card,ReviewWireDenied
from apps.windows.livecue_desktop.view_text import _interview
from scripts.probe_kotlin_review_codec import metric_v9_expansion_vectors
import test_interview_cards as cards


NEW_UNITS=(('테라바이트','tb'),('바이트','byte'),('비트','bit'),('주','week'),
    ('킬로미터','km'),('미터','m'),('cm','cm'),('mm','mm'),('킬로그램','kg'),
    ('그램','g'),('리터','l'),('와트','watt'),('데시벨','db'),('GHz','ghz'),('MHz','mhz'),('Hz','hz'))


class MetricExpansionTests(unittest.TestCase):
    def test_all_measurement_surfaces_have_named_notice_codes(self):
        surfaces={unit for unit,kind in UNIT_CLASS.items() if kind in MEASUREMENT_CLASSES}
        self.assertEqual(surfaces-UNIT_CODES.keys(),set())
        self.assertEqual({UNIT_CODES[unit] for unit in surfaces}-UNIT_NAMES.keys(),set())
        # Pin the new classes independently of the production-generated table.
        for surface,code in NEW_UNITS:
            with self.subTest(surface=surface):
                self.assertEqual(UNIT_CODES[surface],code)
                self.assertEqual(unregistered_metric_units('몇 '+surface+'인가요?',()),(code,))
                self.assertEqual(unregistered_metric_units('몇 '+surface+'인가요?',('3'+surface,)),())
                self.assertEqual(unregistered_metric_units('몇 '+surface+'인가요?',('삼 '+surface,)),())

    def test_count_aliases_and_visible_name(self):
        self.assertEqual(UNIT_NAMES['count'],'개수')
        for unit in '단계 가지 회차 대 장 곳 권 층'.split():
            with self.subTest(unit=unit):
                self.assertEqual(UNIT_CODES[unit],'count')
                self.assertEqual(unregistered_metric_units('몇 '+unit,()),('count',))
                self.assertEqual(unregistered_metric_units('몇 '+unit,('3'+unit,)),())
                self.assertEqual(unregistered_metric_units('몇 '+unit,('삼 '+unit,)),())

    def test_standalone_number_with_particles_excludes_compound_words(self):
        for question in ('숫자','숫자는요?','숫자를 알려 주세요','숫자로 답해 주세요',
                         '숫자만 알려 주세요','숫자도 알려 주세요','숫자로는 어떤가요?',
                         '정확한 숫자','숫자가 있나요?','숫자에서 무엇을 배웠나요?'):
            with self.subTest(question=question):
                self.assertEqual(unregistered_metric_units(question,()),('number',))
        for question in ('숫자열','숫자키','숫자열을 설명해 주세요','정확한 숫자키가 뭔가요?'):
            with self.subTest(question=question):self.assertEqual(unregistered_metric_units(question,()),())

    def test_any_numeric_fact_satisfies_number_without_unit_conversion(self):
        for fact in ('35분','0건','3테라바이트','삼 비트','1.8초'):
            with self.subTest(fact=fact):
                self.assertEqual(unregistered_metric_units('숫자로 답해 주세요',(fact,)),())
        self.assertEqual(unregistered_metric_units('몇 초인가요?',('3밀리초',)),('second',))
        self.assertEqual(unregistered_metric_units('몇 TB인가요?',('3GB',)),('tb',))

    def test_inputs_are_capped_and_unreadable_facts_do_not_raise(self):
        self.assertEqual(unregistered_metric_units('몇 주 '+'.'*5000,('3주'+'.'*5000,)),())
        self.assertEqual(unregistered_metric_units('.'*4096+' 몇 주',()),())
        self.assertEqual(unregistered_metric_units('몇 주',('.'*4096+'3주',None,123)),('week',))
        self.assertEqual(unregistered_metric_units('몇 주',None),('week',))
        self.assertEqual(unregistered_metric_units(None,()),())


class MetricExpansionWireTests(unittest.TestCase):
    def setUp(self):
        self.fx=cards.InterviewCardTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.card=self.fx.project(self.fx.draft())

    def test_new_codes_round_trip_v9_and_screen_uses_korean_names(self):
        for surface,code in NEW_UNITS:
            with self.subTest(code=code):
                card=replace(self.card,unregistered_metric_units=(code,))
                row=decode_review_card(encode_review_card(card))
                self.assertEqual(row['protocol_version'],9)
                self.assertEqual(row['card']['unregistered_metric_units'],[code])
                self.assertIn(UNIT_NAMES[code],_interview(card)[1])
        count=replace(self.card,unregistered_metric_units=('count',))
        self.assertIn('개수',_interview(count)[1]);self.assertNotIn('건수',_interview(count)[1])

    def test_pending_vectors_match_python_without_running_native_batch(self):
        payload=decode_review_card(encode_review_card(self.card))
        vectors=metric_v9_expansion_vectors(dict(payload=payload))
        self.assertEqual(len(vectors),22)
        self.assertEqual(payload['protocol_version'],1)
        for name,envelope,accepted in vectors:
            with self.subTest(vector=name):
                raw=json.dumps(envelope['payload'],ensure_ascii=False).encode('utf-8')
                if accepted:self.assertEqual(decode_review_card(raw)['protocol_version'],9)
                else:
                    with self.assertRaises(ReviewWireDenied):decode_review_card(raw)
