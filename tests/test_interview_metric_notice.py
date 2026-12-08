"""Chapter 29 fixed synthetic vectors; fake providers and inert wire only."""
import copy,json,unittest
from dataclasses import replace
from backend.livecue.domain.interview_metrics import unregistered_metric_units,NOTICE,UNIT_NAMES
from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card,ReviewWireDenied
from backend.livecue.application.interview_cards import InterviewCardProjector
from apps.windows.livecue_desktop.view_text import _interview
from scripts.probe_kotlin_review_codec import metric_v9_vectors
import test_interview_cards as cards
import test_interview_fact_selection as local


VECTORS=(
    ('파일 파서에 메모리 상한과 워커 격리를 적용하셨다고 했는데, 그때 워커 프로세스의 평균 메모리 사용량이 몇 메가바이트에서 몇 메가바이트로 줄었는지와 시피유 오버헤드가 몇 퍼센트였는지 정확한 수치로 답해 주세요.',('20메가바이트','100메가바이트','0건'),('percent',)),
    ('대용량 데이터를 처리하면서 병목 지점을 찾아 실행 시간을 크게 줄여 본 경험이 있다면 구체적인 개선 방법과 결과를 말씀해 주세요.',('20만 건','1,000건','140분에서 35분'),()),
    ('배치 시간이 몇 분에서 몇 분으로 줄었나요?',('140분','35분'),()),
    ('배치 시간이 몇 분 줄었고 비용은 몇 퍼센트 줄었나요?',('140분','35분'),('percent',)),
    ('처리 건수는 하루 몇 건이었고 몇 배 빨라졌나요?',('20만 건',),('times',)),
    ('성능이 얼마나 좋아졌는지 수치로 말씀해 주세요.',('성능을 개선했습니다.',),('number',)),
    ('성능이 얼마나 좋아졌는지 수치로 말씀해 주세요.',('35분',),()),
    ('응답 지연은 몇 밀리초였고 메모리는 몇 기가바이트였나요?',('1.8초',),('gb','ms')),
    ('팀원은 몇 명이었나요?',('동료와 협업했습니다.',),('person',)),
    ('이번 프로젝트에서 무엇을 배웠나요?',('등록 사실',),()),
    ('몇몇 동료와 협업한 경험을 말씀해 주세요.',('동료와 협업했습니다.',),()),
    ('트래픽이 몇 % 늘었고 장애는 몇 번 났나요?',('장애 0건',),('percent',)),
)


class MetricRulesTests(unittest.TestCase):
    def test_temporal_notice_units_do_not_change_question_numeric_guard(self):
        from backend.livecue.domain.numbers import numeric_values,numeric_measurements
        for unit in ('년','달','개월','일','일간'):
            with self.subTest(unit=unit):
                self.assertEqual(unregistered_metric_units('몇 '+unit,('3'+unit,)),())
        self.assertEqual(numeric_values('3년'),(frozenset(),True))
        self.assertEqual(numeric_values('삼일'),(frozenset(),True))
        self.assertFalse(numeric_measurements('2026-10-22',temporal_units=True)[0])

    def test_twelve_unchanged_claude_vectors(self):
        for n,(question,facts,expected) in enumerate(VECTORS,1):
            with self.subTest(vector=n):self.assertEqual(unregistered_metric_units(question,facts),expected)

    def test_sorted_deduplicated_bounded_and_unit_boundaries(self):
        question='몇 명 몇 건 몇 원 몇 배 몇 초 몇 분 몇 시간 몇 일 몇 개월 몇 년 몇 KB 몇 MB 몇 GB 몇 ms 몇 %'
        units=unregistered_metric_units(question,())
        self.assertEqual(units,tuple(sorted(set(units))))
        self.assertEqual(len(units),8)
        self.assertEqual(unregistered_metric_units('몇몇 명과 몇몇 건',()),())
        self.assertEqual(unregistered_metric_units('몇 분석 결과인가요?',()),())
        for question,facts,expected in (('몇 초',('9밀리초',),('second',)),
            ('몇 MB',('9메가바이트',),()),('몇 KB',('9킬로바이트',),()),
            ('얼마',('구분을 설명했습니다.',),('number',)),('정확한 숫자',('2번째',),('number',))):
            with self.subTest(question=question):self.assertEqual(unregistered_metric_units(question,facts),expected)


class MetricCardWireTests(unittest.TestCase):
    def setUp(self):
        self.fx=cards.InterviewCardTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.card=self.fx.project(self.fx.draft())

    def raw(self,row):return json.dumps(row,ensure_ascii=False).encode('utf-8')

    def test_v1_omits_key_and_v9_round_trips(self):
        old=decode_review_card(encode_review_card(self.card))
        self.assertEqual(old['protocol_version'],1)
        self.assertNotIn('unregistered_metric_units',old['card'])
        card=replace(self.card,unregistered_metric_units=('gb','ms'))
        row=decode_review_card(encode_review_card(card))
        self.assertEqual(row['protocol_version'],9)
        self.assertEqual(row['card']['unregistered_metric_units'],['gb','ms'])
        self.assertEqual(row['card']['review_notice'],old['card']['review_notice'])

    def test_v1_extra_key_and_v9_invalid_lists_are_rejected(self):
        old=decode_review_card(encode_review_card(self.card))
        wrong=copy.deepcopy(old);wrong['card']['unregistered_metric_units']=['percent']
        with self.assertRaises(ReviewWireDenied):decode_review_card(self.raw(wrong))
        for name,envelope,accepted in metric_v9_vectors(dict(payload=old)):
            with self.subTest(vector=name):
                if accepted:self.assertEqual(decode_review_card(self.raw(envelope['payload']))['protocol_version'],9)
                else:
                    with self.assertRaises(ReviewWireDenied):decode_review_card(self.raw(envelope['payload']))
        for units in (['ms'],('ms','ms'),('unknown',),('ms','gb')):
            with self.assertRaises(ReviewWireDenied):encode_review_card(replace(self.card,unregistered_metric_units=units))

    def test_presentation_v9_is_rejected(self):
        import test_local_gemma as p
        fx=p.LocalGemmaTests();fx.setUp();self.addCleanup(fx.doCleanups)
        fx.speech();self.assertEqual(fx.run_command().status,'completed')
        from backend.livecue.application.presentation_cards import PresentationCardProjector
        row=decode_review_card(encode_review_card(PresentationCardProjector(fx.p).project(fx.p.drafts()[0],fx.token())))
        row['protocol_version']=9
        with self.assertRaises(ReviewWireDenied):decode_review_card(self.raw(row))

    def test_fixed_screen_notice_and_names_only_when_nonempty(self):
        self.assertNotIn(NOTICE,_interview(self.card)[1])
        card=replace(self.card,unregistered_metric_units=('gb','ms'))
        text=_interview(card)[1]
        self.assertEqual(text.count(NOTICE),1)
        self.assertEqual(text.count(card.question_text),1)
        self.assertIn(UNIT_NAMES['gb'],text);self.assertIn(UNIT_NAMES['ms'],text)


class VisibleFactsTests(unittest.TestCase):
    setUp=local.InterviewFactSelectionTests.setUp
    run_command=local.InterviewFactSelectionTests.run_command

    def test_only_selected_visible_facts_count_not_other_registered_facts(self):
        from backend.livecue.domain.experiences import RegisteredFact,STARSection
        text='행동을 설명했습니다.\n메모리 20메가바이트를 확인했습니다.'
        end=text.index('\n')
        facts=(RegisteredFact('a',STARSection.ACTION,0,end),RegisteredFact('r',STARSection.RESULT,end+1,len(text)))
        experience=self.flow.put_experience('metric',text,facts)
        self.flow.confirm_experience(experience.experience_id,experience.revision,user_confirmed=True)
        question=self.flow.set_question('메모리가 몇 메가바이트였나요?',expected_revision=self.flow._question.revision)
        self.flow.select_experiences(((experience.experience_id,experience.revision),),user_confirmed=True)
        self.flow.confirm_question(question.revision,user_confirmed=True);self.fx.s.resume()
        self.fx.server.chat.return_value=local.short_reply(self.flow,['a'])
        self.assertEqual(self.run_command().status,'completed')
        card=InterviewCardProjector(self.flow).project(self.flow.drafts()[0],self.fx.token())
        self.assertEqual(card.unregistered_metric_units,('mb',))
        self.assertEqual(card.experiences[0].missing_sections,(STARSection.SITUATION,STARSection.TASK))
        self.fx.server.chat.return_value=local.short_reply(self.flow,['a','r'])
        self.assertEqual(self.run_command().status,'completed')
        card=InterviewCardProjector(self.flow).project(self.flow.drafts()[0],self.fx.token())
        self.assertEqual(card.unregistered_metric_units,())
