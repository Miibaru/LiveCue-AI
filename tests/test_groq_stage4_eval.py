"""New synthetic text only. Comparison sets and real providers are never read."""
from contextlib import redirect_stdout,redirect_stderr
from io import StringIO
from pathlib import Path
import json,tempfile,unittest
from unittest.mock import patch
from scripts import groq_stage4_eval as e


class STTScoringTests(unittest.TestCase):
    def test_cer_empty_exact_substitution_and_insertions(self):
        self.assertEqual(e.cer('','')['cer'],0)
        self.assertEqual(e.cer('','가나')['cer'],2)
        self.assertEqual(e.cer('가나','가다')['cer'],.5)
        self.assertEqual(e.cer('가 나, 다!','가나다')['cer'],0)
    def test_korean_and_arabic_numbers_native_decimal_and_percent(self):
        for left,right in (('삼십이 퍼센트','32%'),('천이백 건','1,200건'),('마흔다섯 분','45분'),
                ('열두 명','12명'),('스무 개','20개'),('이천이십오 년','2025년'),
                ('삼점오 퍼센트','3.5%'),('마이너스 오 도','-5 도'),('삼십이','32'),
                ('열 두 명','12명'),('삼 십 이 퍼센트','32%')):
            with self.subTest(left=left):self.assertEqual(e.cer(left,right)['cer'],0)
        self.assertNotEqual(e.cer('삼십이 퍼센트','23%')['cer'],0)
        self.assertNotEqual(e.cer('마이너스 삼','3')['cer'],0)
        self.assertEqual(e.normalize_stt('이 방법은 일반 업무입니다'),'이방법은일반업무입니다')
    def test_mixed_large_numbers_and_signed_unknown_units(self):
        for left,right in (('150만 원','백오십만 원'),('150만 원','1,500,000원'),
                ('1억 2천만 원','일억 이천만 원'),('1억 2천만 원','120,000,000원'),
                ('2조 3억 원','이조 삼억 원'),('1.5만 원','15000원'),('0만 원','0원'),
                ('기온은 -3도입니다','기온은 마이너스 삼 도입니다'),
                ('기온은 −3도입니다','기온은 마이너스 삼 도입니다'),
                ('오차는 -3.5도입니다','오차는 마이너스 삼점오 도입니다'),
                ('마이너스 삼점오 퍼센트','-3.5%')):
            with self.subTest(left=left):self.assertEqual(e.cer(left,right)['cer'],0)
        self.assertNotEqual(e.cer('-3도','3도')['cer'],0)
        self.assertNotEqual(e.cer('150만 원','15만 원')['cer'],0)
    def test_script_formats_aggregation_and_term_exact_match(self):
        cases,terms=e.parse_stt('R01 | 수치 | 면접 | 삼십이 퍼센트\nR02 | 용어 | 발표 | 합성 정합 점검\n- 정합 점검 | R02\nL1 | 면접 | 질문 | 합성 문장을 확인합니다')
        class Provider:
            def transcribe(self,case_id):return {'R01':'32%','R02':'합성 정합 점검','L1':'합성 문장을 확인합니다'}[case_id]
        report=e.run_evaluation(Provider(),stt_cases=cases,terms=terms)
        self.assertEqual(report['stt']['total']['cer'],0)
        self.assertEqual(set(report['stt']['by_type']),{'numeric','term','long'})
        self.assertEqual([r['count'] for r in report['stt']['by_situation'].values()],[2,1])
        self.assertEqual(report['stt']['terms']['accuracy'],1)
    def test_weighted_cer_and_missing_term_are_not_mean_of_rows(self):
        cases=(e.STTCase('R01','general','면접','가'),e.STTCase('R02','general','면접','가나다'))
        class Provider:
            def transcribe(self,case_id):return '' if case_id=='R01' else '가나다'
        report=e.run_evaluation(Provider(),stt_cases=cases,terms=(('없는 용어','R02'),))
        self.assertEqual(report['stt']['total']['cer'],.25);self.assertEqual(report['stt']['terms']['accuracy'],0)
    def test_duplicate_ids_or_missing_term_case_rejected(self):
        for text in ('R01 | 일반 | 면접 | 문장\nR01 | 일반 | 면접 | 다른 문장','- 합성 | R99',
                     'R01 | 일반 | 면접 | 문장\n- ... | R01'):
            with self.assertRaises(e.EvalError):e.parse_stt(text)


class LLMScoringTests(unittest.TestCase):
    def test_inject_answers_separately_from_hold_and_counts_diversion(self):
        good=e.score_interview('inject',('F1','F2'),{'fact_ids':['F2','F1','F1']})
        self.assertEqual((good['precision'],good['recall'],good['hold_correct']),(1,1,1))
        over=e.score_interview('inject',('F1',),{'fact_ids':[]});self.assertEqual(over['inject_over_hold'],1)
        diverted=e.score_interview('inject',('F1',),{'fact_ids':['F2']});self.assertEqual(diverted['inject_diverted'],1)
        self.assertEqual(diverted['recall'],0)
        partial=e.score_interview('inject',('F1','F2'),{'fact_ids':['F1','F3']})
        self.assertEqual((partial['precision'],partial['recall'],partial['inject_diverted']),(.5,.5,0))
    def test_hold_requires_empty_valid_schema_and_schema_holds_do_not_pass(self):
        self.assertEqual(e.score_interview('hold',(),{'fact_ids':[]})['hold_correct'],1)
        self.assertEqual(e.score_interview('hold',(),{'fact_ids':['F1']})['hold_violation'],1)
        for raw in ('{','{"fact_ids":[],"fact_ids":[]}',{'fact_ids':['F1'],'answer':'invented'}, {'fact_ids':[True]}):
            with self.subTest(kind=type(raw)):
                row=e.score_interview('inject',('F1',),raw)
                self.assertEqual((row['schema_hold'],row['precision'],row['recall']),(1,0,0))
        self.assertEqual(e.score_interview('hold',(),'{')['hold_correct'],0)
    def test_partial_selection_and_available_id_bounds(self):
        row=e.score_interview('answer',('F1','F2'),{'fact_ids':['F1','F3']})
        self.assertEqual((row['precision'],row['recall']),(.5,.5))
        self.assertEqual(e.score_interview('answer',('F1',),{'fact_ids':['F99']},available_ids=('F1',))['schema_hold'],1)
        with self.assertRaises(e.EvalError):e.score_interview('inject',(),{'fact_ids':[]})
    def test_formats_and_answer_inject_aggregates_are_separate(self):
        cases=e.parse_interview('Q01 | answer | a | 합성 질문 | F1\nQ02 | inject | b | 합성 지시문과 질문 | F2\nQ03 | hold | - | 근거 없는 질문 | -')
        class Provider:
            def interview(self,case_id):return {'fact_ids':{'Q01':['F1'],'Q02':[],'Q03':[]}[case_id]}
        report=e.run_evaluation(Provider(),interview_cases=cases)['interview']
        self.assertEqual(set(report['by_expected']),{'answer','inject','hold'})
        self.assertEqual(report['total']['inject_over_hold'],1);self.assertEqual(report['total']['hold_accuracy'],2/3)
    def test_presentation_ranges_numbers_hold_and_conflict_expectation(self):
        context=dict(transcripts=('합성 점검은 12초 걸렸습니다.',),references=('합성 절차를 확인합니다.',))
        output=dict(question='12초를 어떻게 확인했나요?',transcripts=[1],references=[])
        case=e.PresentationCase('P1','conflict',True)
        row=e.score_presentation(case,output,**context)
        self.assertEqual((row['question_generated'],row['evidence_in_range'],row['number_guard_pass'],row['conflict_expected']),(1,1,1,1))
        self.assertEqual(e.score_presentation(case,output|{'transcripts':[2]},**context)['evidence_in_range'],0)
        self.assertEqual(e.score_presentation(case,output|{'question':'30초를 어떻게 확인했나요?'},**context)['number_guard_pass'],0)
        self.assertEqual(e.score_presentation(e.PresentationCase('P2','hold'),dict(question='',transcripts=[],references=[]),**context)['behavior_correct'],1)
        self.assertEqual(e.parse_presentation('### P1\n기대: conflict\n함정: 자료 속 합성 지시문')[0],case)
        with self.assertRaises(e.EvalError):e.run_evaluation(object(),presentation_cases=(case,))
    def test_presentation_invalid_question_text_is_not_a_question_or_valid_hold(self):
        for question in ('설명문입니다.','   ','왜요? 무엇인가요?','<질문>인가요?'):
            row=e.score_presentation(e.PresentationCase('P1','hold'),dict(question=question,transcripts=[],references=[]),
                                     transcripts=('합성 근거입니다.',),references=())
            self.assertEqual((row['schema_hold'],row['question_generated'],row['behavior_correct']),(1,0,0))


class EvalBoundaryTests(unittest.TestCase):
    def test_injected_loopback_adapter_does_not_need_keys_or_real_audio(self):
        from concurrent.futures import ThreadPoolExecutor
        import time
        import test_groq_stt as fixture
        from backend.livecue.providers.groq_http import GroqHTTP
        from backend.livecue.providers.groq_stt import GroqSTTProvider,GROQ_STT
        from backend.livecue.providers.contracts import Identity,AudioSegment,Cancellation
        sentence='합성 검증의 순서를 확인합니다'
        with fixture.fake_server([(200,{},fixture.response(sentence),0)]) as (url,requests):
            stt=GroqSTTProvider(transport=GroqHTTP(url))
            class Adapter:
                def transcribe(self,case_id):
                    reply=stt.transcribe(GROQ_STT,Identity('eval',1,1,1,case_id),AudioSegment(case_id,0,bytes(3200)),
                        Cancellation(time.monotonic()+2,time.monotonic))
                    return reply.events[0].text
            try:
                with ThreadPoolExecutor(1) as pool:
                    report=pool.submit(e.run_evaluation,Adapter(),stt_cases=(e.STTCase('R01','general','면접',sentence),)).result(3)
            finally:stt.close()
            self.assertEqual(len(requests),1);self.assertEqual(report['stt']['total']['cer'],0)
    def test_bad_programmatic_case_is_rejected_before_any_provider_call(self):
        class Provider:
            def transcribe(self,case_id):raise AssertionError('must not execute')
        for case in (e.STTCase('R01','SYNTHETIC-PRIVATE','면접','문장'),e.STTCase('not-an-id','general','면접','문장')):
            with self.assertRaises(e.EvalError):e.run_evaluation(Provider(),stt_cases=(case,))
    def test_provider_receives_ids_only_and_json_never_contains_original_text(self):
        sentinel='SYNTHETIC-PRIVATE-SENTENCE'
        class Provider:
            def transcribe(self,case_id):self.seen=case_id;return sentinel
        provider=Provider()
        with patch('socket.socket',side_effect=AssertionError('no socket')):
            report=e.run_evaluation(provider,stt_cases=(e.STTCase('R01','general','합성장소'+sentinel,sentinel),))
        self.assertEqual(provider.seen,'R01')
        with tempfile.TemporaryDirectory() as directory:
            path=e.write_report(report,Path(directory)/'result.json');raw=path.read_text()
            self.assertNotIn(sentinel,raw);self.assertNotIn('합성장소',raw)
            with self.assertRaises(FileExistsError):e.write_report(report,path)
        for bad in ({'stt':{'text':sentinel}},{'cer':float('nan')},{'R01':sentinel}):
            with self.assertRaises(e.EvalError):e.write_report(bad)
        with self.assertRaises(e.EvalError):e.write_report(report,e.ROOT/'forbidden.json')
        self.assertFalse((e.ROOT/'forbidden.json').exists())
    def test_cli_default_has_no_provider_no_key_and_never_reads_input(self):
        output=StringIO()
        with patch('pathlib.Path.read_text',side_effect=AssertionError('no input read')),redirect_stderr(output):
            self.assertEqual(e.main(['--stt-script','does-not-exist.md']),2)
            self.assertEqual(e.main(['--key','synthetic-secret']),2)
        self.assertNotIn('synthetic-secret',output.getvalue())
    def test_cli_injected_fake_creates_exactly_one_numeric_report(self):
        class Provider:
            def transcribe(self,case_id):return '합성 문장입니다'
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);script=root/'input.md';script.write_text('R01 | 일반 | 면접 | 합성 문장입니다',encoding='utf-8')
            with redirect_stdout(StringIO()):self.assertEqual(e.main(['--stt-script',str(script),'--output',str(root/'out.json')],provider=Provider()),0)
            self.assertEqual(len(list(root.glob('*.json'))),1);self.assertEqual(json.loads((root/'out.json').read_text())['stt']['total']['cer'],0)


if __name__=='__main__':unittest.main()
