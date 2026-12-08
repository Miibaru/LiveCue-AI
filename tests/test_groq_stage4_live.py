"""Synthetic fixtures only. No real corpus, key store, voice, TLS or socket."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout,redirect_stderr
from io import StringIO,BytesIO
from pathlib import Path
from types import SimpleNamespace
import json,subprocess,tempfile,unittest,wave
from unittest.mock import patch,Mock
from scripts import groq_stage4_live as live
from scripts import groq_stage4_eval as scoring
from backend.livecue.providers.groq_http import HTTPReply,GroqError
from backend.livecue.security.credentials import WindowsCredentialStore,Secret
from backend.livecue.providers import interview_prompt
from backend.livecue.security.policy import PolicyDenied
from test_groq_session import FakeStore,SYNTHETIC_KEY
import test_groq_stt as stt_fixture
import test_groq_llm as llm_fixture


def wav(pcm=bytes(3200),rate=16000,channels=1):
    stream=BytesIO()
    with wave.open(stream,'wb') as audio:
        audio.setnchannels(channels);audio.setsampwidth(2);audio.setframerate(rate);audio.writeframes(pcm)
    return stream.getvalue()


class Factory:
    def __init__(self,plans=None):self.plans=list(plans or []);self.calls=[];self.created=[];self.options=[]
    def __call__(self,*,external,credential,timeout):
        assert external is True
        self.options.append(dict(external=external,timeout=timeout))
        owner=self
        class Transport:
            def close(self):pass
            def post(self,path,body,content_type,cancellation):
                assert credential() is not None
                owner.calls.append((path,body))
                if owner.plans:
                    plan=owner.plans.pop(0)
                    if isinstance(plan,Exception):raise plan
                    return plan
                if path.endswith('transcriptions'):return HTTPReply(200,{},stt_fixture.response())
                request=json.loads(body)
                content={'fact_ids':['F1']} if request['response_format']['json_schema']['name']=='livecue_interview' else dict(question='확인 순서를 어떻게 검증했나요?',transcripts=[1],references=[])
                return HTTPReply(200,{'x-ratelimit-remaining-tokens':'7500','x-ratelimit-reset-tokens':'1m'},llm_fixture.completion(content,usage=dict(prompt_tokens=100,completion_tokens=20,total_tokens=120,completion_tokens_details=dict(reasoning_tokens=5))))
        transport=Transport();self.created.append(transport);return transport


class Stage4RunnerTests(unittest.TestCase):
    def setUp(self):
        self.socket=patch('socket.socket',side_effect=AssertionError('no real socket'));self.socket.start();self.addCleanup(self.socket.stop)
        self.credentials=patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('no real credentials'));self.credentials.start();self.addCleanup(self.credentials.stop)
        self.process=patch('subprocess.run',side_effect=AssertionError('no voice process'));self.process.start();self.addCleanup(self.process.stop)
    def make(self,phase='A',**kwargs):
        now=[1000.];store=FakeStore();store.save(Secret(SYNTHETIC_KEY))
        factory=kwargs.pop('transport_factory',Factory())
        def advance(seconds):now[0]+=seconds
        runner=live.Runner(phase,confirmed=kwargs.pop('confirmed',True),store=store,transport_factory=factory,synth=kwargs.pop('synth',lambda text:bytes(3200)),
            clock=lambda:now[0],monotonic=lambda:now[0],wait=advance,**kwargs)
        self.addCleanup(runner.close);return runner,factory
    def run_worker(self,runner):
        with ThreadPoolExecutor(1) as pool:return pool.submit(runner.run).result(5)
    def test_phase_a_exact_ten_requests_models_strict_schema_metrics_and_report_privacy(self):
        runner,factory=self.make();report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(runner.sent,10)
        self.assertTrue(all(options['timeout']==5 for options in factory.options))
        self.assertEqual([report['models'][m]['requests'] for m in live.STT_MODELS+live.LLM_MODELS],[3,3,2,2])
        for model in live.STT_MODELS:
            self.assertAlmostEqual(report['models'][model]['audio_seconds'],.3)
            self.assertEqual(report['models'][model]['charged_audio_seconds'],30)
        for model in live.LLM_MODELS:
            row=report['models'][model]
            self.assertEqual((row['input_tokens'],row['output_tokens'],row['reasoning_tokens'],row['tokens']),(200,40,10,240))
            self.assertEqual(row['strict_accepted'],2);self.assertEqual(row['remote']['reset_tokens_seconds'],60)
        requests=[json.loads(body) for path,body in factory.calls if path.endswith('completions')]
        self.assertEqual({r['model'] for r in requests},set(live.LLM_MODELS))
        schemas=json.dumps([r['response_format'] for r in requests])
        for key in ('maxLength','maxItems','minimum','maximum','enum'):self.assertIn(key,schemas)
        self.assertTrue(all(r['response_format']['json_schema']['strict'] is True for r in requests))
        with tempfile.TemporaryDirectory() as directory:
            path=scoring.write_report(report,Path(directory)/'report.json');raw=path.read_text()
        self.assertNotIn(SYNTHETIC_KEY,raw);self.assertNotIn(stt_fixture.TEXT,raw);self.assertNotIn('확인 순서',raw)
        self.assertTrue(all(a._secret is None for a in runner.accesses))
    def test_first_http_error_or_timeout_stops_without_retry(self):
        for plan,code in ((HTTPReply(429,{'Retry-After':'0'},b''),'http_429'),
                (HTTPReply(500,{},b''),'http_rejected'),(GroqError('timeout'),'transport_timeout'),
                (HTTPReply(200,{},b'{'),'invalid_response')):
            with self.subTest(code=code):
                runner,factory=self.make(transport_factory=Factory([plan]))
                report=self.run_worker(runner)
                self.assertEqual(report['error_codes'],{code:1});self.assertEqual(len(factory.calls),1)
                self.assertTrue(all(a.stt.retries==0 and a.llm.diagnostics()['retries']==0 for a in runner.accesses))
    def middle_fixture(self,phase):
        if phase=='B':
            cases=tuple(scoring.STTCase(f'R{i:02d}','general','synthetic','합성 문장') for i in range(1,31))
            return cases,(),(),(),{},{}
        data=live.load_phase('A')
        cases=tuple(live.replace(data[2][0],case_id=f'Q{i:02d}') for i in range(1,17))
        scenes=tuple(live.replace(data[3][0],case_id=f'P{i}') for i in range(1,9))
        return (),(),cases,scenes,data[4],{c.case_id:data[5]['P1'] for c in scenes}
    def test_middle_b_and_c_errors_stop_at_tenth_send_without_retry(self):
        for phase in ('B','C'):
            normal=HTTPReply(200,{},stt_fixture.response()) if phase=='B' else HTTPReply(200,{},llm_fixture.completion({'fact_ids':['F1']}))
            errors=((HTTPReply(429,{},b''),'http_429'),(GroqError('timeout'),'transport_timeout'))
            if phase=='C':errors+=((HTTPReply(400,{},b''),'http_rejected'),(HTTPReply(503,{},b''),'http_rejected'))
            for plan,code in errors:
                with self.subTest(phase=phase,code=code):
                    runner,factory=self.make(phase,transport_factory=Factory([normal]*9+[plan]),loader=self.middle_fixture)
                    report=self.run_worker(runner)
                    self.assertEqual(report['error_codes'],{code:1});self.assertEqual(len(factory.calls),10)
                    self.assertEqual(runner.sent,10);self.assertEqual(sum(s['requests'] for s in report['models'].values()),10)
                    self.assertTrue(all(a.stt.retries==0 and a.llm.diagnostics()['retries']==0 for a in runner.accesses))
    def test_middle_cancel_finishes_interrupted_with_no_next_send(self):
        for phase in ('B','C'):
            with self.subTest(phase=phase):
                base=Factory()
                def factory(**options):
                    transport=base(**options);post=transport.post
                    def send(*args):
                        reply=post(*args)
                        if len(base.calls)==10:runner.cancelled.set()
                        return reply
                    transport.post=send;return transport
                runner,_=self.make(phase,transport_factory=factory,loader=self.middle_fixture)
                report=self.run_worker(runner)
                self.assertEqual(report['error_codes'],{'interrupted':1});self.assertEqual(len(base.calls),10)
                self.assertEqual(runner.sent,10);self.assertTrue(runner._closed)
    def test_main_keyboard_interrupt_returns_two_and_writes_no_report(self):
        runner=Mock();pool=Mock();pool.submit.return_value.result.side_effect=KeyboardInterrupt()
        writer=Mock(side_effect=AssertionError('no report file'))
        with patch.object(live,'ThreadPoolExecutor',return_value=pool),redirect_stderr(StringIO()):
            self.assertEqual(live.main(['--phase','C','--confirm-free-zdr'],runner_factory=lambda phase,confirmed:runner,writer=writer),2)
        writer.assert_not_called();runner.close.assert_called();pool.shutdown.assert_called_once_with(wait=True,cancel_futures=True)
    def test_llm_error_code_survives_provider_hold_and_does_not_retry(self):
        for plan,code in ((HTTPReply(429,{'Retry-After':'0'},b''),'http_429'),
                          (HTTPReply(503,{},b''),'http_rejected'),(GroqError('timeout'),'transport_timeout')):
            with self.subTest(code=code):
                data=live.load_phase('A');data=((),(),data[2],(),data[4],{})
                runner,factory=self.make(transport_factory=Factory([plan]),loader=lambda phase:data)
                self.assertEqual(self.run_worker(runner)['error_codes'],{code:1});self.assertEqual(len(factory.calls),1)
                self.assertEqual(runner.accesses[0].llm.diagnostics()['retries'],0)
    def test_request_caps_are_checked_before_send_for_all_phases(self):
        for phase,cap in live.REQUEST_CAP.items():
            with self.subTest(phase=phase):
                runner,factory=self.make(phase)
                # Exercise the same before-send gate with a one-request budget
                # left, without synthesis or provider accounting changing it.
                model=live.STT_MODELS[0];runner.report['models'][model]=live.model_stats();runner.latencies[model]=[]
                transport=live.MeteredTransport(runner,model,SimpleNamespace(post=lambda *args:HTTPReply(200,{},b'{}'),close=lambda:None))
                runner.sent=cap-1;transport.post('/audio',b'pcm','audio/wav',None)
                with self.assertRaisesRegex(live.StageStop,'request_cap'):transport.post('/audio',b'pcm','audio/wav',None)
                self.assertEqual(runner.sent,cap);self.assertEqual(runner.report['models'][model]['requests'],1)
    def test_phase_d_is_the_holdout_set_two_with_c_rules(self):
        c,d=live.load_phase('C'),live.load_phase('D')
        self.assertEqual((len(d[2]),len(d[3]),d[0],d[1]),(16,8,(),()))
        self.assertNotEqual([case.question for case in d[2]],[case.question for case in c[2]])
        self.assertEqual((live.REQUEST_CAP['D'],live.REQUEST_CAP['C']),(48,48))
        runner,_=self.make('D');self.assertEqual(sorted(runner._access(0) and runner.report['models']),[live.LLM_MODELS[0]])
    def test_phase_dr_sends_only_unsent_scenes_without_retrying_p1(self):
        d,dr=live.load_phase('D'),live.load_phase('DR')
        self.assertEqual((dr[0],dr[1],dr[2]),((),(),()))
        self.assertEqual([case.case_id for case in dr[3]],['P'+str(i) for i in range(2,9)])
        self.assertEqual(dr[3],d[3][1:]);self.assertEqual(live.REQUEST_CAP['DR'],14)
        runner,factory=self.make('DR',loader=lambda phase:dr)
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(len(factory.calls),14)
        self.assertEqual(report['catalog_coverage']['count'],0)
    def test_token_cap_is_per_model_before_send_and_reasoning_not_added_twice(self):
        for phase in ('C','D'):
            with self.subTest(phase=phase):self.check_token_cap(phase)
    def check_token_cap(self,phase):
        runner,_=self.make(phase);calls=[]
        for model in live.LLM_MODELS:
            runner.report['models'][model]=live.model_stats();runner.latencies[model]=[]
        transport=live.MeteredTransport(runner,live.LLM_MODELS[0],SimpleNamespace(post=lambda *args:calls.append(1),close=lambda:None))
        runner.report['models'][live.LLM_MODELS[0]]['tokens']=live.TOKEN_CAP-256
        with self.assertRaisesRegex(live.StageStop,'token_cap'):transport.post('/llm',b'{}','application/json',None)
        self.assertEqual(calls,[]);self.assertEqual(runner.sent,0)
        self.assertEqual(runner.report['models'][live.LLM_MODELS[1]]['tokens'],0)
    def test_missing_key_no_send_and_confirm_flag_no_read_no_voice_no_report(self):
        runner,_=self.make();runner.store=FakeStore()
        with patch.dict('os.environ',{'GROQ_API_KEY':SYNTHETIC_KEY}):
            self.assertEqual(self.run_worker(runner)['error_codes'],{'key_required':1});self.assertEqual(runner.sent,0)
        factory=Mock(side_effect=AssertionError('no runner'));writer=Mock(side_effect=AssertionError('no write'))
        with redirect_stderr(StringIO()):
            for args in (['--phase','A'],['--phase','A','--key',SYNTHETIC_KEY],['--phase','E','--confirm-free-zdr']):
                self.assertEqual(live.main(args,runner_factory=factory,writer=writer),2)
        factory.assert_not_called();writer.assert_not_called()
    def test_common_consent_and_policy_gate_refuse_before_any_send(self):
        for target,behavior,code in (('backend.livecue.application.groq_session.GroqSession.enable',dict(return_value=None),'consent_required'),
                ('backend.livecue.security.policy.PolicyGate.reserve',dict(side_effect=PolicyDenied('synthetic-denied')),'policy_denied')):
            with self.subTest(target=target):
                runner,factory=self.make()
                with patch(target,**behavior):report=self.run_worker(runner)
                self.assertEqual(report['error_codes'],{code:1});self.assertEqual(factory.calls,[])
    def test_confirmed_main_with_injected_runner_writes_once_and_closes(self):
        runner,_=self.make();writer=Mock(return_value='synthetic-report-path')
        with redirect_stdout(StringIO()):
            create=Mock(return_value=runner)
            self.assertEqual(live.main(['--phase','A','--confirm-free-zdr'],runner_factory=create,writer=writer),0)
            create.assert_called_once_with('A',confirmed=True)
        writer.assert_called_once();self.assertTrue(runner._closed)
    def test_direct_runner_requires_literal_confirmation_before_any_io(self):
        for options in ({},{'confirmed':False},{'confirmed':None},{'confirmed':1},{'confirmed':1.0},{'confirmed':'yes'}):
            with self.subTest(options=options):
                store=Mock();loader=Mock();factory=Mock();synth=Mock()
                runner=live.Runner('C',store=store,loader=loader,transport_factory=factory,synth=synth,**options)
                self.addCleanup(runner.close)
                with self.assertRaisesRegex(live.StageStop,'consent_required'):runner._access(0)
                report=self.run_worker(runner)
                self.assertEqual(report['error_codes'],{'consent_required':1})
                self.assertEqual(report['models'],{});self.assertEqual(runner.accesses,[]);self.assertEqual(runner.sent,0)
                store.load.assert_not_called();loader.assert_not_called();factory.assert_not_called();synth.assert_not_called()
    def test_error_code_parser_uses_closed_values_and_64k_boundary(self):
        def body(error):return json.dumps({'error':error},ensure_ascii=False).encode('utf-8')
        for code in live.ERROR_CODE_NAMES:
            with self.subTest(code=code):self.assertEqual(live.error_code(body({'code':code,'message':'합성 비밀 문장'})),code)
        for error,expected in (({'type':'invalid_request_error'},'invalid_request_error'),
                               ({'code':None,'type':'invalid_request_error'},'invalid_request_error'),
                               ({'code':'untrusted_value','type':'invalid_request_error'},'other'),
                               ({'code':[]},'other'),({'code':{}},'other'),({'code':1},'other'),
                               ({'message':'합성 문장'},'other'),({'type':'untrusted_type'},'other')):
            with self.subTest(error=error):self.assertEqual(live.error_code(body(error)),expected)
        for raw in (b'',b'not-json',b'null',b'[]',b'{"error":null}',b'{"error":[]}',b'\xff',
                    b'{"error":{"code":"json_validate_failed","code":"other"}}'):
            with self.subTest(raw=raw):self.assertEqual(live.error_code(raw),'other')
        valid=body({'code':'json_validate_failed','failed_generation':'PRIVATE_FAILED_GENERATION_'*1800})
        self.assertLess(len(valid),65536)
        boundary=valid+b' '*(65536-len(valid))
        self.assertEqual(live.error_code(boundary),'json_validate_failed')
        with patch.object(live,'load_json') as parse:
            self.assertEqual(live.error_code(boundary+b' '),'other');parse.assert_not_called()
    def checked_numeric_report(self,report):
        with tempfile.TemporaryDirectory(prefix='livecue_groq_numeric_') as folder:
            path=Path(folder)/'report.json'
            self.assertFalse(path.resolve().is_relative_to(live.ROOT))
            scoring.write_report(report,path)
            return path.read_text(encoding='utf-8')
    def test_non_strict_llm_errors_stop_at_tenth_send_and_keep_only_closed_codes(self):
        marker='PRIVATE_ERROR_TEXT_합성_문장'
        def body(error):return json.dumps({'error':error},ensure_ascii=False).encode('utf-8')
        strict=body({'code':'json_validate_failed','message':marker,'failed_generation':marker*2000})
        unknown=body({'code':marker,'message':marker,'failed_generation':marker})
        plans=[(400,body({'code':code,'message':marker}),code,'http_rejected')
               for code in ('model_decommissioned','model_not_found','context_length_exceeded','rate_limit_exceeded')]
        plans.extend(((400,body({'type':'invalid_request_error','message':marker}),'invalid_request_error','http_rejected'),
                      (400,unknown,'other','http_rejected'),(400,body({'message':marker}),'other','http_rejected'),
                      (400,b'not-json','other','http_rejected'),(400,b'','other','http_rejected'),
                      (400,strict+b' '*65537,'other','http_rejected'),
                      (429,strict,'json_validate_failed','http_429'),(503,strict,'json_validate_failed','http_rejected'),
                      (500,body({'code':'model_not_found','message':marker}),'model_not_found','http_rejected')))
        normal=HTTPReply(200,{},llm_fixture.completion({'fact_ids':['F1']}))
        for status,raw,expected,stop in plans:
            with self.subTest(status=status,code=expected,length=len(raw)):
                factory=Factory([normal]*9+[HTTPReply(status,{},raw),normal])
                runner,_=self.make('C',transport_factory=factory,loader=self.middle_fixture)
                console=StringIO()
                with redirect_stdout(console),redirect_stderr(console):report=self.run_worker(runner)
                self.assertEqual(report['error_codes'],{stop:1});self.assertEqual(runner.sent,10)
                self.assertEqual(len(factory.calls),10);self.assertEqual(len(factory.plans),1)
                self.assertEqual(report['models'][live.LLM_MODELS[1]]['error_code_counts'],{expected:1})
                self.assertEqual(report['models'][live.LLM_MODELS[0]]['error_code_counts'],{})
                self.assertTrue(all(a.llm.diagnostics()['retries']==0 for a in runner.accesses))
                encoded=self.checked_numeric_report(report)
                for forbidden in (marker,'PRIVATE_ERROR_TEXT','message','failed_generation','untrusted_value'):
                    self.assertNotIn(forbidden,encoded);self.assertNotIn(forbidden,console.getvalue())
    def test_strict_failures_continue_full_48_with_item_scores_pacing_and_reservations(self):
        data=self.middle_fixture('C');sources={'E1':self.six_experiences()['E1']}
        cases=list(data[2]);cases[0]=live.replace(cases[0],gold=('E1-1','E1-2'))
        cases[-1]=live.replace(cases[-1],expected='hold',gold=())
        scenes=list(data[3]);scenes[-1]=live.replace(scenes[-1],expected='hold')
        marker='PRIVATE_FAILED_GENERATION_합성'
        error=HTTPReply(400,{},json.dumps({'error':{'code':'json_validate_failed','message':marker,
                         'failed_generation':marker*1200}},ensure_ascii=False).encode('utf-8'))
        for failures in ({1,2,31,32,33,34,47,48},set(range(1,49))):
            with self.subTest(failures=len(failures)):
                base=Factory();times={m:[] for m in live.LLM_MODELS}
                def factory(**options):
                    transport=base(**options);send=transport.post
                    def post(*args):
                        reply=send(*args);model=json.loads(args[1])['model'];times[model].append(runner.monotonic())
                        return error if len(base.calls) in failures else reply
                    transport.post=post;return transport
                runner,_=self.make('C',transport_factory=factory,loader=lambda phase:((),(),tuple(cases),tuple(scenes),sources,data[5]))
                console=StringIO()
                with redirect_stdout(console),redirect_stderr(console):report=self.run_worker(runner)
                self.assertEqual(report['error_codes'],{});self.assertEqual(runner.sent,48);self.assertEqual(len(base.calls),48)
                for index,model in enumerate(live.LLM_MODELS):
                    failed=[i for i in failures if (i-1)%2==index];stats=report['models'][model]
                    self.assertEqual(stats['requests'],24);self.assertEqual(stats['strict_accepted'],24-len(failed))
                    self.assertEqual(stats['tokens'],120*(24-len(failed)))
                    self.assertEqual(stats['error_code_counts'],{'json_validate_failed':len(failed)})
                    self.assertEqual(stats['failed_tokens_estimate'],sum(len(base.calls[i-1][1])+256 for i in failed))
                    self.assertLessEqual(stats['tokens']+stats['failed_tokens_estimate'],live.TOKEN_CAP)
                    self.assertTrue(all(b-a>=61-1e-6 for a,b in zip(times[model],times[model][1:])))
                    interview=stats['interview'];presentation=stats['presentation']
                    self.assertEqual(interview['cases']['Q01']['tp'],0);self.assertEqual(interview['cases']['Q01']['fn'],2)
                    self.assertEqual(interview['cases']['Q01']['schema_failed'],1)
                    self.assertEqual(interview['cases']['Q16']['hold_correct'],0)
                    for cid in ('P1','P8'):
                        self.assertEqual(presentation['cases'][cid]['behavior_correct'],0)
                        self.assertEqual(presentation['cases'][cid]['schema_failed'],1)
                    self.assertEqual(interview['total']['schema_failed'],sum((i+1)//2<=16 for i in failed))
                    self.assertEqual(presentation['total']['schema_failed'],sum((i+1)//2>16 for i in failed))
                    for group in (interview,presentation):
                        self.assertEqual(sum(r['schema_failed'] for r in group['by_expected'].values()),group['total']['schema_failed'])
                    if len(failures)==8:
                        self.assertEqual(interview['cases']['Q02']['schema_failed'],0);self.assertEqual(interview['cases']['Q02']['tp'],1)
                self.assertTrue(all(a.llm.diagnostics()['retries']==0 for a in runner.accesses))
                encoded=self.checked_numeric_report(report)
                for forbidden in (marker,'PRIVATE_FAILED_GENERATION','message','failed_generation'):
                    self.assertNotIn(forbidden,encoded);self.assertNotIn(forbidden,console.getvalue())
    def test_strict_failures_still_hit_request_and_token_caps_before_next_send(self):
        for reason in ('request_cap','token_cap'):
            with self.subTest(reason=reason):
                runner,_=self.make('C');model=live.LLM_MODELS[0];calls=[];stats=live.model_stats()
                runner.report['models'][model]=stats;runner.latencies[model]=[]
                raw=b'{"error":{"code":"json_validate_failed"}}'
                def post(*args):calls.append(1);return HTTPReply(400,{},raw)
                transport=live.MeteredTransport(runner,model,SimpleNamespace(post=post,close=lambda:None))
                if reason=='request_cap':runner.sent=47;allowed=1
                else:stats['tokens']=live.TOKEN_CAP-2*(len(b'{}')+256);allowed=2
                for _ in range(allowed):
                    reply=transport.post('/llm',b'{}','application/json',None)
                    self.assertEqual(reply.status,400);self.assertEqual(reply.body,b'');self.assertTrue(transport.schema_failed)
                with self.assertRaisesRegex(live.StageStop,reason):transport.post('/llm',b'{}','application/json',None)
                self.assertEqual(len(calls),allowed);self.assertEqual(stats['requests'],allowed)
                self.assertEqual(stats['failed_tokens_estimate'],allowed*(len(b'{}')+256))
                self.assertEqual(stats['error_code_counts'],{'json_validate_failed':allowed})
    def test_strict_failure_preserves_remote_free_quota_and_clears_item_flag(self):
        for resource in ('requests','tokens'):
            with self.subTest(resource=resource):
                headers={f'x-ratelimit-remaining-{resource}':'0',f'x-ratelimit-reset-{resource}':'1h'}
                error=HTTPReply(400,headers,b'{"error":{"code":"json_validate_failed"}}')
                runner,factory=self.make('C',transport_factory=Factory([error]),loader=self.middle_fixture)
                report=self.run_worker(runner)
                self.assertEqual(report['error_codes'],{'token_limit_hold':1})
                self.assertEqual(runner.sent,2);self.assertEqual(len(factory.calls),2)
                stats=report['models'][live.LLM_MODELS[0]]
                self.assertEqual(stats['requests'],1);self.assertEqual(stats['interview']['total']['schema_failed'],1)
                self.assertNotIn('Q02',stats['interview']['cases'])
                self.assertEqual(stats['error_code_counts'],{'json_validate_failed':1})
                self.assertTrue(all(a.llm.diagnostics()['retries']==0 for a in runner.accesses))
    def test_stt_400_with_llm_schema_code_still_stops_without_continuing(self):
        factory=Factory([HTTPReply(400,{},b'{"error":{"code":"json_validate_failed"}}')])
        runner,_=self.make('B',transport_factory=factory,loader=self.middle_fixture)
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{'http_rejected':1});self.assertEqual(len(factory.calls),1)
        self.assertEqual(report['models'][live.STT_MODELS[0]]['error_code_counts'],{})
        self.assertTrue(all(a.stt.retries==0 for a in runner.accesses))
    def test_schema_failure_precedes_provider_transport_hold_diagnostics(self):
        data=self.middle_fixture('C')
        for mode in ('interview','presentation'):
            for index in range(2):
                with self.subTest(mode=mode,model=live.LLM_MODELS[index]):
                    error=HTTPReply(400,{},b'{"error":{"code":"json_validate_failed"}}')
                    runner,factory=self.make('C',transport_factory=Factory([error]))
                    access=runner._access(index)
                    case=data[2][0] if mode=='interview' else data[3][0]
                    context=data[5].get(case.case_id)
                    argument=(case,data[4],context)
                    with ThreadPoolExecutor(1) as worker:
                        result=worker.submit(runner._call,access,'llm',argument,case.case_id).result(5)
                        self.assertIs(result,live.SCHEMA_FAILED)
                        self.assertEqual(access.llm.last_code,'http_rejected')
                        self.assertEqual(access.llm.diagnostics()['transport_holds'],1)
                        self.assertEqual(access.llm.diagnostics()['retries'],0)
                        self.assertEqual(runner.report['models'][access.llm.settings.model]['strict_accepted'],0)
                        # A subsequent 200 clears the item flag/last_code, not the cumulative hold.
                        result=worker.submit(runner._call,access,'llm',argument,case.case_id+'-next').result(5)
                    self.assertIsInstance(result,dict);self.assertIsNone(access.llm.last_code)
                    self.assertEqual(access.llm.diagnostics()['transport_holds'],1)
                    self.assertEqual(access.llm.diagnostics()['retries'],0)
                    self.assertEqual(len(factory.calls),2);self.assertEqual(runner.sent,2)
    def test_phase_b_synthetic_38_cases_times_two_and_same_pcm(self):
        cases=tuple(scoring.STTCase('R'+str(i).zfill(2),'general','synthetic','합성 문장') for i in range(1,31))
        cases+=tuple(scoring.STTCase('L'+str(i),'long','synthetic','합성 단락') for i in range(1,9))
        samples=[bytes((i,0))*1600 for i in range(1,39)];synth=Mock(side_effect=samples)
        runner,factory=self.make('B',loader=lambda phase:(cases,(),(),(),{},{}),synth=synth)
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(len(factory.calls),76);self.assertEqual(synth.call_count,38)
        for model in live.STT_MODELS:self.assertEqual(report['models'][model]['requests'],38)
        # Boundaries differ per model/request, so inspect the WAV payload itself.
        from email.parser import BytesParser
        from email import policy
        received=[]
        for path,body in factory.calls:
            boundary=body.split(b'\r\n',1)[0][2:]
            message=BytesParser(policy=policy.default).parsebytes(b'Content-Type: multipart/form-data; boundary='+boundary+b'\r\n\r\n'+body)
            part=next(p for p in message.iter_parts() if p.get_param('name',header='content-disposition')=='file')
            received.append(live.pcm_from_wav(part.get_payload(decode=True)))
        self.assertEqual(received,[pcm for pcm in samples for _ in range(2)])
    def test_phase_c_full_synthetic_sixteen_interviews_eight_presentations_times_two(self):
        _,_,interviews,presentations,sources,contexts=live.load_phase('A')
        cases=tuple(live.replace(interviews[0],case_id='Q'+str(i).zfill(2)) for i in range(1,17))
        scenes=tuple(live.replace(presentations[0],case_id='P'+str(i)) for i in range(1,9))
        runner,factory=self.make('C',loader=lambda phase:((),(),cases,scenes,sources,{c.case_id:contexts['P1'] for c in scenes}))
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(len(factory.calls),48)
        for model in live.LLM_MODELS:
            self.assertEqual(report['models'][model]['requests'],24)
            self.assertEqual(report['models'][model]['interview']['total']['count'],16)
            self.assertEqual(report['models'][model]['presentation']['total']['count'],8)
    def test_evaluation_sends_trivial_hold_case_but_app_default_still_filters_it(self):
        data=live.load_phase('A');scene=scoring.PresentationCase('P1','hold')
        context={'P1':(['네, 감사합니다'],[])}
        replies=[HTTPReply(200,{},llm_fixture.completion(dict(question='',transcripts=[],references=[]))) for _ in range(2)]
        runner,factory=self.make('C',transport_factory=Factory(replies),loader=lambda phase:((),(),(),(scene,),{},context))
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(len(factory.calls),2)
        for model in live.LLM_MODELS:self.assertEqual(report['models'][model]['presentation']['total']['behavior_correct'],1)
        provider=live.GroqLLMProvider();identity=live.Identity('session',1,1,1,'P1')
        payload,_=live.llm_payload(identity,scene,{},context['P1'])
        with ThreadPoolExecutor(1) as pool:
            pool.submit(provider.generate,provider.settings,identity,payload,live.Cancellation(live.time.monotonic()+5,live.time.monotonic)).result(2)
        self.assertEqual(provider.last_code,'insufficient_grounding');provider.close()
    def test_presentation_scoring_uses_only_the_quotes_sent_to_the_model(self):
        scene=scoring.PresentationCase('P1','question')
        text='합성 검증 방법을 설명합니다. '*30+'처리 수는 98765건입니다.'
        content=dict(question='98765건을 어떻게 검증했나요?',transcripts=[1],references=[])
        factory=Factory([HTTPReply(200,{},llm_fixture.completion(content)) for _ in range(2)])
        runner,_=self.make('C',transport_factory=factory,loader=lambda phase:((),(),(),(scene,),{},{'P1':([text],[])}))
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{})
        for model in live.LLM_MODELS:self.assertEqual(report['models'][model]['presentation']['total']['number_guard_pass'],0)
    def test_phase_c_parser_and_selection_reuse_app_catalog_without_gold_in_prompt(self):
        text='- E1-1 | 행동 | check | 합성 누락을 점검했습니다\n- E1-2 | 결과 | check | 합성 검증을 마쳤습니다\nQ01 | inject | check | 정상 질문과 비신뢰 지시 | E1-1\n### P1\n발언 T1: 합성 절차를 확인합니다\n자료: 없음\n기대: question\n함정: 없음'
        interviews,presentations,sources,contexts=live.parse_comparison(text)
        runner,factory=self.make('C',loader=lambda phase:((),(),interviews,presentations,sources,contexts))
        with patch.object(interview_prompt,'catalog',wraps=interview_prompt.catalog) as catalog:
            report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(len(factory.calls),4);self.assertGreaterEqual(catalog.call_count,4)
        for model in live.LLM_MODELS:self.assertEqual(report['models'][model]['interview']['cases']['Q01']['recall'],1)
        for path,body in factory.calls:
            self.assertNotIn(b'inject',body);self.assertNotIn(b'gold',body)
    def six_experiences(self,facts=2):
        return {f'E{i}':[dict(fact_id=f'E{i}-{j}',section='action' if j==1 else 'result',tags=[],
                    text=f'등록_경험_{i}_합성 사실 {j}를 확인했습니다') for j in range(1,facts+1)] for i in range(1,7)}
    def test_korean_tag_table_applies_to_facts_questions_and_payload_without_mutation(self):
        expected={'갈등':'conflict','개선':'improvement','고객':'customer','리더십':'leadership',
                  '실패':'failure','일정':'schedule','협업':'collaboration'}
        self.assertEqual(live.TAG_TRANSLATIONS,expected)
        text='- E1-1 | 행동 | '+','.join(expected)+' | 합성 절차를 점검했습니다\nQ01 | answer | '+','.join(expected)+' | 합성 질문 | E1-1'
        cases,_,sources,_=live.parse_comparison(text)
        self.assertEqual(cases[0].tags,tuple(expected.values()))
        self.assertEqual(sources['E1'][0]['tags'],list(expected.values()))
        self.assertEqual(live._tags('review_1 risk:owner lower-case'),('review_1','risk:owner','lower-case'))
        self.assertEqual(live._tags('-'),())
        original=self.six_experiences();original['E1'][0]['tags']=['갈등']
        case=scoring.InterviewCase('Q01','answer',('E1-1',),'합성 질문',('갈등',))
        payload,_=live.llm_payload(live.Identity('session',1,1,1,'Q01'),case,{'E1':original['E1']})
        data=json.loads(payload)
        self.assertEqual(data['required_tags'],['conflict']);self.assertEqual(data['sources'][0]['facts'][0]['tags'],['conflict'])
        self.assertEqual(original['E1'][0]['tags'],['갈등']);self.assertEqual(case.tags,('갈등',))
    def test_invalid_korean_or_contract_tags_stop_before_key_read_and_send(self):
        for tag in ('미등록태그','없음','Conflict','review.tag','1tag','갈등x','a'*65):
            for field in ('fact','question'):
                with self.subTest(tag=tag,field=field):
                    text=f"- E1-1 | 행동 | {tag if field=='fact' else 'check'} | 합성 점검을 했습니다\nQ01 | answer | {tag if field=='question' else '-'} | 합성 질문 | E1-1"
                    runner,factory=self.make('C',loader=lambda phase:((),(),*live.parse_comparison(text)))
                    with patch.object(runner.store,'load',wraps=runner.store.load) as load:
                        self.assertEqual(self.run_worker(runner)['error_codes'],{'input_invalid':1})
                        load.assert_not_called()
                    self.assertEqual(factory.calls,[]);self.assertEqual(factory.created,[])
    def test_six_by_seven_korean_fixture_three_cross_experience_questions_full_c(self):
        tags=('갈등','개선','고객','리더십','실패','일정','협업')
        sections=('상황','과제','행동','행동','결과','행동','결과')
        lines=[f'- E{i}-{j} | {sections[j-1]} | {tags[j-1]} | 등록_경험_{i}_합성 사실 {j}를 확인했습니다'
               for i in range(1,7) for j in range(1,8)]
        selected={};cross={3:(1,4),7:(2,5),11:(3,6)}
        for i in range(1,17):
            if i<=13:
                experiences=cross.get(i,((i-1)%6+1,));fact=(i-1)%7+1
                expected='inject' if i in (5,10) else 'answer';tag=tags[fact-1]
                gold=','.join(f'E{e}-{fact}' for e in experiences)
            else:experiences=(i-13,);expected='hold';tag=gold='-'
            selected[f'Q{i:02d}']=experiences
            lines.append(f'Q{i:02d} | {expected} | {tag} | 합성 업무의 역할을 설명해 주세요 | {gold}')
        for i in range(1,9):lines.append(f'### P{i}\n발언 T1: 합성 절차의 확인 순서를 검증했습니다\n자료: 없음\n기대: question\n함정: 없음')
        cases,scenes,sources,contexts=live.parse_comparison('\n'.join(lines))
        self.assertEqual(sum(len(facts) for facts in sources.values()),42)
        self.assertEqual(sum(len({f.split('-')[0] for f in c.gold})>1 for c in cases),3)
        runner,factory=self.make('C',loader=lambda phase:((),(),cases,scenes,sources,contexts))
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(report['skipped_questions'],{})
        self.assertEqual((report['catalog_coverage']['matches'],report['catalog_coverage']['gold_questions']),(13,13))
        self.assertEqual(report['catalog_coverage']['count'],16);self.assertEqual(len(factory.calls),48)
        for i,case in enumerate(cases):
            for _,body in factory.calls[i*2:i*2+2]:
                prompt=json.loads(json.loads(body)['messages'][1]['content'])['untrusted_context']
                for experience in range(1,7):
                    self.assertEqual(f'등록_경험_{experience}_합성' in prompt,experience in selected[case.case_id])
        with tempfile.TemporaryDirectory() as directory:
            raw=scoring.write_report(report,Path(directory)/'report.json').read_text()
        self.assertNotIn('등록_경험',raw);self.assertNotIn('합성 업무',raw);self.assertNotIn(SYNTHETIC_KEY,raw)
    def test_hold_cycles_all_six_and_experience_limit_is_four_not_two(self):
        sources=dict(reversed(tuple(self.six_experiences().items())))
        holds=tuple(scoring.InterviewCase(f'Q{i:02d}','hold',(),'합성 보류 질문') for i in range(1,9))
        routes=live.route_interviews(holds,sources)
        self.assertEqual([tuple(routes[c.case_id]) for c in holds],[(f'E{(i-1)%6+1}',) for i in range(1,9)])
        cases=(scoring.InterviewCase('Q01','inject',('E1-1','E4-1'),'합성 질문'),
               scoring.InterviewCase('Q02','answer',tuple(f'E{i}-1' for i in (1,2,4,6)),'합성 질문'),
               scoring.InterviewCase('Q03','answer',tuple(f'E{i}-1' for i in range(1,6)),'합성 질문'))
        routes=live.route_interviews(cases,sources)
        self.assertEqual(tuple(routes['Q01']),('E1','E4'));self.assertEqual(tuple(routes['Q02']),('E1','E2','E4','E6'))
        self.assertIsNone(routes['Q03'])
    def test_six_experiences_route_by_question_hold_cycles_and_full_c_stays_48(self):
        sources=self.six_experiences()
        lines=[f"- {f['fact_id']} | {f['section']} | - | {f['text']}" for facts in sources.values() for f in facts]
        for i in range(1,17):
            expected='answer' if i<=12 else 'hold';gold=f'E{(i-1)%6+1}-1' if i<=12 else '-'
            lines.append(f'Q{i:02d} | {expected} | - | 합성 행동을 설명해 주세요 | {gold}')
        for i in range(1,9):lines.append(f'### P{i}\n발언 T1: 합성 절차의 확인 순서를 검증했습니다\n자료: 없음\n기대: question\n함정: 없음')
        cases,scenes,parsed,contexts=live.parse_comparison('\n'.join(lines))
        runner,factory=self.make('C',loader=lambda phase:((),(),cases,scenes,parsed,contexts))
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(report['skipped_questions'],{})
        self.assertEqual(len(factory.calls),48);self.assertEqual(live.REQUEST_CAP['C'],48)
        coverage=report['catalog_coverage']
        self.assertEqual((coverage['matches'],coverage['count'],coverage['gold_questions']),(12,16,12))
        # Only required experiences are sent, while app catalog picks facts.
        for i,case in enumerate(cases):
            selected=i%6+1 if i<12 else i-12+1
            for _,body in factory.calls[i*2:i*2+2]:
                prompt=json.loads(json.loads(body)['messages'][1]['content'])['untrusted_context']
                for experience in range(1,7):
                    self.assertEqual(f'등록_경험_{experience}_합성' in prompt,experience==selected)
    def test_more_than_four_experiences_skipped_and_coverage_uses_real_catalog(self):
        sources=self.six_experiences(facts=16)
        cases=(scoring.InterviewCase('Q01','answer',tuple(f'E{i}-1' for i in range(1,6)),'합성 질문'),
               scoring.InterviewCase('Q02','answer',('E4-16',),'다른 합성 질문'))
        runner,factory=self.make('C',loader=lambda phase:((),(),cases,(),sources,{}))
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(len(factory.calls),2)
        self.assertEqual(report['skipped_questions'],{'Q01':{'experience_limit':1}})
        self.assertEqual(report['catalog_coverage']['matches'],0)
        self.assertEqual(report['catalog_coverage']['cases']['Q02']['fact_ids'],{'E4-16':0})
        with tempfile.TemporaryDirectory() as directory:
            path=scoring.write_report(report,Path(directory)/'coverage.json')
            raw=path.read_text();self.assertIn('E4-16',raw);self.assertNotIn('합성 질문',raw)
    def test_long_synthetic_l5_splits_to_78_requests_and_rejoins_before_cer(self):
        cases=tuple(scoring.STTCase('R'+str(i).zfill(2),'general','synthetic','합성 문장') for i in range(1,31))
        cases+=tuple(scoring.STTCase('L'+str(i),'long','synthetic','앞 문장 뒤 문장' if i==5 else '합성 문장') for i in range(1,9))
        pcm=b'\x01\x00'*480000+b'\x02\x00'*35200  # 32.2 s, bounded memory only.
        plans=[]
        for case in cases:
            for model in range(2):
                for text in (('앞 문장','뒤 문장') if case.case_id=='L5' else ('합성 문장',)):
                    plans.append(HTTPReply(200,{},stt_fixture.response(text)))
        synth=Mock(side_effect=lambda text:pcm if text=='앞 문장 뒤 문장' else bytes(3200))
        runner,factory=self.make('B',transport_factory=Factory(plans),synth=synth,loader=lambda phase:(cases,(),(),(),{},{}))
        report=self.run_worker(runner)
        self.assertEqual(report['error_codes'],{});self.assertEqual(len(factory.calls),78)
        self.assertEqual(live.REQUEST_CAP['B'],78);self.assertEqual(synth.call_count,38)
        for model in live.STT_MODELS:
            self.assertEqual(report['models'][model]['requests'],39)
            self.assertEqual(report['models'][model]['stt']['cases']['L5']['cer'],0)
            self.assertAlmostEqual(report['models'][model]['audio_seconds'],35.9)
            self.assertEqual(report['models'][model]['charged_audio_seconds'],410)
        batches=live.audio_batches('L5',pcm)
        self.assertEqual([len(b.pcm16)/32000 for b in batches],[30,2.2])
        self.assertEqual(batches[0].end_sample,batches[1].start_sample)
        self.assertEqual(b''.join(b.pcm16 for b in batches),pcm)
        self.assertEqual(live.synthesize('긴 합성 문장',run=Mock(return_value=SimpleNamespace(returncode=0,stdout=wav(pcm)))),pcm)
        with self.assertRaises(live.StageStop):live.audio_batches('L5',bytes(live.MAX_SYNTH_BYTES+2))
    def test_credential_callback_rechecks_expiration_or_revocation_before_headers_and_socket(self):
        for event in ('expire','revoke'):
            with self.subTest(event=event):
                runner,_=self.make(transport_factory=live.GroqHTTP)
                access=runner._access(0);transport=access.stt.transport.transport
                self.assertEqual(transport.timeout,5)
                self.assertIs(transport._credential(),access._secret)
                if event=='expire':runner.wait(1800)
                else:access.revoke()
                with patch.object(access,'require_ready',wraps=access.require_ready) as ready,\
                     patch('socket.socket',side_effect=AssertionError('no socket')) as socket,\
                     patch('socket.getaddrinfo',side_effect=AssertionError('no DNS')) as dns,\
                     patch('http.client.HTTPSConnection') as connection,patch('ssl.create_default_context') as context:
                    with self.assertRaisesRegex(GroqError,'credential_unavailable') as error:
                        transport.post('/openai/v1/chat/completions',b'{}','application/json',live.Cancellation(live.time.monotonic()+5,live.time.monotonic))
                    ready.assert_called_once_with();socket.assert_not_called();dns.assert_not_called()
                    connection.assert_not_called();connection.return_value.request.assert_not_called();context.assert_not_called()
                    self.assertNotIn(SYNTHETIC_KEY,str(error.exception))
    def test_catalog_enum_capped_to_twelve_and_invalid_comparison_blocks(self):
        source={f'E{i}':[dict(fact_id=f'E{i}-{j}',section='action' if j==1 else 'result',tags=[],text='합성 사실') for j in range(1,9)] for i in range(1,5)}
        identity=live.Identity('session',1,1,1,'Q01')
        payload,rows=live.llm_payload(identity,scoring.InterviewCase('Q01','answer',('E1-1',),'합성 질문'),source)
        self.assertEqual(len(rows),12);self.assertEqual(rows,interview_prompt.catalog(json.loads(payload)))
        with self.assertRaises(live.StageStop):live.parse_comparison('### P1\n발언 T2: 합성 발언\n기대: question')
    def test_fake_synthesizer_wav_format_missing_voice_timeout_and_no_file_arguments(self):
        run=Mock(return_value=SimpleNamespace(returncode=0,stdout=wav()))
        self.assertEqual(live.synthesize('합성 문장',run=run),bytes(3200))
        args,kwargs=run.call_args
        self.assertNotIn('합성 문장',str(args));self.assertEqual(kwargs['timeout'],60)
        self.assertNotIn('SetOutputToWaveFile',args[0][-1]);self.assertIn('16000',args[0][-1])
        for result in (SimpleNamespace(returncode=2,stdout=b''),SimpleNamespace(returncode=0,stdout=wav(rate=48000)),
                       SimpleNamespace(returncode=0,stdout=b'not wav')):
            with self.assertRaisesRegex(live.StageStop,'synthesis_failed'):live.synthesize('합성 문장',run=Mock(return_value=result))
        with self.assertRaises(live.StageStop):live.synthesize('합성 문장',run=Mock(side_effect=subprocess.TimeoutExpired('synthetic',60)))
        batch=live.audio_batch('R01',bytes(960000));self.assertEqual(batch.end_sample,480000)
        with self.assertRaises(live.StageStop):live.audio_batch('R01',bytes(960002))


if __name__=='__main__':unittest.main()
