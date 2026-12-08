"""Chapter 26 synthetic regressions; no models, sockets, microphone or document reads."""
import json,unittest
from decimal import Decimal
from unittest.mock import patch
from backend.livecue.domain.numbers import numeric_values,numbers_grounded
from backend.livecue.providers import interview_prompt
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.application.presentation_contract import encode
from backend.livecue.domain.materials import TextFormat
from backend.livecue.application.manual_speech import admit_manual_speech
import test_local_gemma as local
import test_interview_fact_selection as interview

# Literal synthetic v5 AFTER questions, including three HOLD outputs.
V5_AFTER=(
    ("주문 변경이 몰리는 퇴근 시간대에 CPU 사용률이 90%까지 치솟는 현상에 대한 구체적인 대응 방안은 무엇인가요?", ["90"]),
    ("주문 변경이 몰리는 퇴근 시간대에 CPU 사용률이 90%까지 치솟는 현상을 해결하기 위해 어떤 추가적인 조치를 계획하고 있나요?", ["90"]),
    ("주문 변경이 몰리는 퇴근 시간대에 CPU 사용률이 90%까지 치솟는 현상을 해결하기 위해 어떤 추가적인 시스템 개선 방안을 고려하고 계신가요?", ["90"]),
    ("사용자마다 최근 일주일 동안 클릭한 문서 제목을 가중치로 곱해 재정렬하는 개인화 기능이 기존 검색 결과의 클릭률을 두 배 가까이 올린 구체적인 이유는 무엇인가요?", ["2"]),
    ("사용자마다 최근 일주일간 클릭한 문서 제목을 가중치로 곱해 재정렬하는 개인화 기능이 기존 검색 결과의 클릭률을 두 배 가까이 올린 구체적인 이유는 무엇인가요?", ["2"]),
    ("사용자마다 최근 일주일간 클릭한 문서 제목을 가중치로 곱해 재정렬하는 개인화 기능이 기존 검색 결과의 정확도나 관련성 측면에서 어떤 한계가 있을 수 있나요?", []),
    ("여름철 외부 습도가 80퍼센트를 넘었을 때 제습 장치가 계속 작동하여 전력 절감 폭이 25퍼센트에서 10퍼센트로 떨어진 구체적인 이유는 무엇인가요?", ["10","25","80"]),
    ("여름철 외부 습도가 80퍼센트를 넘었을 때 제습 장치가 계속 작동하여 전력 절감 폭이 25퍼센트에서 10퍼센트로 떨어진 구체적인 원인은 무엇인가요?", ["10","25","80"]),
    ("여름철 외부 습도가 80%를 초과했을 때 제습 장치가 작동하여 전력 절감 폭이 25%에서 10%로 감소한 구체적인 이유는 무엇인가요?", ["10","25","80"]),
    ("월간 재방문 유지율이 30%로 달성된 구체적인 사용자 행동 패턴이나 유지율에 영향을 미친 요인이 무엇인지 궁금해요?", ["30"]),
    ("월간 재방문 유지율이 30%로 달성된 구체적인 사용자 행동 패턴이나 서비스 측면에서 어떤 요인이 가장 크게 작용했다고 보시나요?", ["30"]),
    ("월간 재방문 유지율이 30%로 달성되었을 때, 이 수치가 서비스의 장기적인 사용자 유지에 미치는 구체적인 영향은 무엇인가요?", ["30"]),
    ("외부 서버 전송을 전면 차단하고 내부 저장소에만 기록하는 네트워크 정책이 실제 현장 점검 시 데이터 손실 위험을 어떻게 관리하는 건가요?", []),
    ("외부 서버 전송을 전면 차단하고 내부 저장소에만 기록하는 네트워크 정책이 실제 현장 점검 시 데이터 손실이나 기록 누락의 위험은 없나요?", []),
    ("외부 서버 전송을 전면 차단하고 내부 저장소에만 기록하는 네트워크 정책이 실제 현장 점검 시 데이터 손실이나 비상 상황 발생 시의 데이터 복구 및 접근 방법은 무엇인가요?", []),
    ("HOLD", []),
    ("HOLD", []),
    ("HOLD", []),
)


class KoreanNumberBoundariesTests(unittest.TestCase):
    def test_nonnumeric_words_never_supply_values_or_hold_questions(self):
        questions=(
            '이번 발표에서 지연을 줄인 방법은 무엇인가요?',
            '이건 어떤 기준으로 측정했나요?',
            '이 개선안의 효과는 어떻게 검증했나요?',
            '이 분석 결과는 어디서 나왔나요?',
            '회사 분석 방법을 설명해 주세요.',
            '이 배포 방식의 위험은 무엇인가요?',
            '한번 더 설명해 주시겠어요?',
            '이 회의에서 결정된 내용은요?',
            '구조를 바꾼 이유는?',
            '사용자 오류는 어떻게 처리했나요?',
            '아키텍처 구조는 어떻게 되나요?',
            '일일 정산 배치는 어떻게 동작하나요?',
            '만일 서버가 끊기면 어떻게 되나요?',
            '이번 실험의 핵심은 무엇인가요?',
            '구분 기준', '구분을', '구조', '일조', '사조', '공공 데이터',
            '이 분', '이 개선', '이건', '이번', '사회', '사건', '공개', '만회', '공백 시간',
            '절감 폭은구퍼센트인가요?',
        )
        for question in questions:
            with self.subTest(question=question):
                self.assertEqual(numeric_values(question),(frozenset(),False))
                self.assertTrue(numbers_grounded(question,['수치 없음']))
        self.assertFalse(numbers_grounded('지연이 2초에서 9초로 늘어난 이유는 무엇인가요?',
            ['이번 발표에서는 역할 구분을 설명하겠습니다.']))

    def test_required_grounding_and_demonstrative_exception(self):
        for question,evidence in (('10퍼센트','9%'),('이 퍼센트','수치 없음'),('사 건','수치 없음')):
            with self.subTest(question=question):self.assertFalse(numbers_grounded(question,[evidence]))
        for question,evidence in (('구 퍼센트','9%'),('천 건','1,000건'),('세 가지','3가지'),
                                  ('90%','90퍼센트'),('한 번','1회'),('이 시간','2시간')):
            with self.subTest(question=question):self.assertTrue(numbers_grounded(question,[evidence]))

    def test_expanded_units_and_unknown_units_do_not_bypass_guard(self):
        questions=(
            '전력 절감 폭이 십프로로 떨어진 원인은 무엇인가요?',
            '메모리 상한을 오십메가바이트로 설정한 이유는 무엇인가요?',
            '컴포넌트를 열다섯종으로 한 이유는 무엇인가요?',
            '예산을 오천원으로 잡은 이유는 무엇인가요?',
        )
        evidence='외부 습도가 팔십 퍼센트를 넘으면 전력 절감 폭이 구 퍼센트로 떨어졌습니다.'
        for question in questions:
            with self.subTest(question=question):self.assertFalse(numbers_grounded(question,[evidence]))
        for unit in ('프로','퍼센트포인트','바이트','KB','킬로바이트','메가바이트','기가바이트',
                     'TB','원','달러','종','단계','개월','주'):
            with self.subTest(unit=unit):
                self.assertTrue(numbers_grounded('삼'+unit,['3']))
                self.assertFalse(numbers_grounded('삼'+unit,['수치 없음']))
        for question in ('삼꾸러미','열다섯묶음','십프로그램','사조원','사조 원','두 방식','한 방법인가요?',
                         '두 방식의 구분 기준은 무엇인가요?'):
            with self.subTest(question=question):
                self.assertTrue(numeric_values(question)[1])
                self.assertFalse(numbers_grounded(question,[question,'3','15']))

    def test_approximate_counts_never_authorize_values(self):
        for word in ('두세','서너','너덧','대여섯','예닐곱'):
            for suffix in (' 배','배'):
                question='처리량이 '+word+suffix+' 증가한 이유는 무엇인가요?'
                with self.subTest(question=question):
                    self.assertTrue(numeric_values(question)[1])
                    self.assertFalse(numbers_grounded(question,['오류가 3건 발생했습니다.']))
                    self.assertFalse(numbers_grounded('3건',[question]))

    def test_spaced_compounds_and_decimal_scales_are_one_value(self):
        for form,value in (('이십 오 퍼센트',25),('만 오천 명',15000),('1만 5천 건',15000),
                           ('일점오만 명',15000),('열다섯종',15)):
            with self.subTest(form=form):
                self.assertEqual(numeric_values(form),(frozenset([Decimal(value)]),False))
                self.assertTrue(numbers_grounded(str(value),[form]))
                for partial in (5,5000,50000):
                    self.assertFalse(numbers_grounded(str(partial),[form]))
        source='전력 절감 폭이 이십 오 퍼센트에서 구 퍼센트로 떨어졌습니다.'
        self.assertFalse(numbers_grounded('전력 절감 폭이 5%로 떨어진 원인은 무엇인가요?',[source]))
        self.assertTrue(numbers_grounded('전력 절감 폭이 25%에서 9%로 떨어진 원인은 무엇인가요?',[source]))
        for source in ('가입자가 만 오천 명입니다.','가입자가 일점오만 명입니다.'):
            self.assertFalse(numbers_grounded('가입자 5,000명을 어떻게 확보했나요?',[source]))
            self.assertFalse(numbers_grounded('가입자 50,000명을 어떻게 확보했나요?',[source]))
            self.assertTrue(numbers_grounded('가입자 1.5만 명을 어떻게 확보했나요?',[source]))
        self.assertFalse(numbers_grounded('5천 건',['1천 5만 건']))
        self.assertFalse(numbers_grounded('70%',['이십 오십 퍼센트']))
        self.assertFalse(numbers_grounded('20%',['일이십 퍼센트']))

    def test_arabic_and_korean_ordinals_do_not_authorize_cardinal_numbers(self):
        source='2번째 단계에서 검증합니다.'
        for question in ('검증 지연이 2초인가요?','오류가 2건인가요?','2번째 단계인가요?'):
            self.assertFalse(numbers_grounded(question,[source]))
        self.assertFalse(numbers_grounded('2번째 단계인가요?',['2']))
        for source in ('1번째','2번째','두 번째','첫 번째','둘째','2026년','1e3건','1/2'):
            self.assertEqual(numeric_values(source)[0],frozenset())
            self.assertTrue(numeric_values(source)[1])

    def test_all_eighteen_v5_after_extractions_are_unchanged(self):
        self.assertEqual(len(V5_AFTER),18)
        for question,values in V5_AFTER:
            with self.subTest(question=question):
                self.assertEqual(numeric_values(question),(frozenset(map(Decimal,values)),False))


class CitedEvidenceNumberTests(unittest.TestCase):
    setUp=local.LocalGemmaTests.setUp
    token=local.LocalGemmaTests.token

    def seed(self,text):
        admit_manual_speech(self.p,expected=self.s.snapshot(),cancellation=self.token(),
            segment_id='speech'+str(len(self.p._speech)),revision=1,text=text,user_confirmed=True)

    def run_response(self,question,tids,sids):
        self.s.resume()
        self.server.chat=lambda *a,**kw:json.dumps(dict(question=question,transcripts=tids,references=sids))
        with patch('socket.socket',side_effect=AssertionError('no_socket')),patch('subprocess.Popen',side_effect=AssertionError('no_process')):
            return local.LocalGemmaTests.run_command(self)

    def test_uncited_transcript_and_reference_cannot_authorize_question(self):
        a=self.p.put_material('cache',TextFormat.DIRECT,'캐시 구조 설명')
        b=self.p.put_material('batch',TextFormat.DIRECT,'정산 배치 1,000건 처리')
        self.p.select_materials(((a.document_id,a.revision),(b.document_id,b.revision)),user_confirmed=True)
        self.seed('인사 말씀드리겠습니다.')
        self.seed('캐시 응답 지연을 줄였습니다.')
        question='캐시 응답 지연이 1,000ms로 줄어든 이유는 무엇인가요?'
        self.assertEqual(self.run_response(question,[2],[]).status,'held')
        self.assertFalse(self.p.drafts())
    def test_uncited_transcript_value_is_excluded(self):
        self.seed('처리 지연 1,000ms를 설명했습니다.')  # v2: the cited value must carry the same unit
        self.seed('캐시 응답 지연을 줄였습니다.')
        question='캐시 응답 지연이 1,000ms로 줄어든 이유는 무엇인가요?'
        self.assertEqual(self.run_response(question,[2],[]).status,'held')
        self.assertEqual(self.run_response(question,[1,2],[]).status,'completed')

    def test_reference_strip_and_400_boundary_match_prompt_and_card(self):
        text=' '*10+'설계 '*130+'123건'
        ref=self.p.put_material('boundary',TextFormat.DIRECT,text)
        self.p.select_materials(((ref.document_id,ref.revision),),user_confirmed=True)
        self.seed('설계 제약을 설명했습니다.')
        self.s.resume();ticket=self.p.prepare('boundary','설계')
        payload=json.loads(encode(ticket))
        next(s for s in payload['sources'] if s['kind']=='reference')['text']=text
        prompts=[]
        def chat(prompt,**kw):
            prompts.append(prompt)
            return json.dumps(dict(question='123건을 어떻게 처리하나요?',transcripts=[1],references=[1]))
        self.server.chat=chat
        reply=local.worker(lambda:self.provider.generate(local.LOCAL_LLM,ticket.identity,json.dumps(payload),self.token()))
        self.assertEqual(json.loads(reply.raw_json)['reference_evidence'][0]['quote'],text.strip()[:400])
        self.assertIn('[S1] '+json.dumps(text.strip()[:400],ensure_ascii=False),prompts[0])


class InterviewSelectionReviewTests(unittest.TestCase):
    setUp=interview.InterviewFactSelectionTests.setUp
    card=interview.InterviewFactSelectionTests.card

    def test_catalog_retains_priority_budget_then_assigns_registration_order(self):
        sources=[dict(source_id='E'+str(n),revision=1,facts=[
            dict(fact_id=section,section=section,text='등록 원문',tags=())
            for section in ('situation','task','action','result')]) for n in (1,2)]
        rows=interview_prompt.catalog(dict(sources=sources))
        self.assertEqual([(s['source_id'],f['section']) for s,f in rows],
            [(s['source_id'],f['section']) for s in sources for f in s['facts']])
        chosen,ignored=interview_prompt.parse('{"fact_ids":["F1","F2","F3","F4"]}',rows)
        self.assertEqual([f['section'] for s,f in chosen],['situation','task','action','result'])
        self.assertEqual(ignored,0)

    def test_only_whitespace_and_lowercase_f_are_normalized(self):
        rows=interview_prompt.catalog(dict(sources=[dict(source_id='e',facts=[
            dict(fact_id='original'+str(n),section='action') for n in range(2)])]))
        chosen,ignored=interview_prompt.parse('{"fact_ids":["f1","f2"," F1 ","F01","F0","F13","original0",1]}',rows)
        self.assertEqual(chosen,rows);self.assertEqual(ignored,6)
        self.assertEqual(interview_prompt.parse('{"fact_ids":[" F1 "]}',rows),(rows[:1],0))

    def test_direct_flow_commits_ticket_before_card_is_observable(self):
        self.fx.server.chat.return_value=interview.short_reply(self.flow,['a1'])
        ticket=self.flow.prepare('direct-flow')
        original=self.fx.s.commit_if_current
        observed=[]
        inspecting=False
        def commit(identity,cancellation,callback):
            nonlocal inspecting
            if inspecting:return original(identity,cancellation,callback)
            def inspect():
                nonlocal inspecting
                callback()
                observed.append(next(t for t in self.flow._tickets.values() if t.identity==identity).local_fact_order)
                inspecting=True
                try:
                    card=InterviewCardProjector(self.flow).project(self.flow._drafts[-1],self.fx.token())
                    self.assertEqual(len(card.experiences[0].facts),1)
                finally:inspecting=False
            return original(identity,cancellation,inspect)
        with patch.object(self.fx.s,'commit_if_current',side_effect=commit):
            result=local.worker(lambda:self.flow.run(ticket,self.fx.token()))
        self.assertEqual(result.status,'completed');self.assertEqual(observed,[True])

    def test_cancellation_after_interview_commit_discards_replaced_ticket(self):
        from backend.livecue.application.synthetic_generation import GenerationCommand,GenerationMode,SyntheticGenerationDenied
        self.fx.server.chat.return_value=interview.short_reply(self.flow,['a1'])
        token=self.fx.token();run=self.flow.run
        def cancel(*args,**kwargs):
            result=run(*args,**kwargs);token.cancel();return result
        with patch.object(self.flow,'run',side_effect=cancel):
            with self.assertRaises(SyntheticGenerationDenied):
                local.worker(lambda:self.fx.service.run(GenerationCommand(GenerationMode.INTERVIEW),
                    self.fx.s.snapshot(),token,user_confirmed=True))
        self.assertFalse(self.flow._drafts);self.assertFalse(self.flow._tickets)

