from backend.livecue.application.audio_source import FakeAudioSource
"""Synthetic memory HTTP and offscreen UI; no key, socket, model or process IO."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from contextlib import contextmanager,ExitStack
import json,os,time,unittest
from unittest.mock import patch
os.environ['QT_QPA_PLATFORM']='offscreen'
from PySide6.QtCore import QCoreApplication,QEvent
from PySide6.QtWidgets import QApplication
from apps.windows.livecue_desktop.provider_composition import compose
from apps.windows.livecue_desktop.groq_window import GroqWindow
from backend.livecue.providers.groq_http import HTTPReply,GroqError
from backend.livecue.providers.groq_llm import GroqLLMProvider,GROQ_LLM
from backend.livecue.providers.contracts import GenerationCause as Cause,LLMReply,Cancellation,TranscriptEvent
from backend.livecue.application.synthetic_generation import GenerationCommand,GenerationMode,GenerationResult
from backend.livecue.application.synthetic_generation_worker import GenerationOutcome
from backend.livecue.application.groq_session import LOCAL_TPM_NOTICE,LIMIT_NOTICE
from backend.livecue.application.generation_notice import CAUSE_NOTICES,generation_message
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.domain.experiences import RegisteredFact,STARSection
from backend.livecue.domain.engines import GROQ_LLM_MODELS
from backend.livecue.security.credentials import WindowsCredentialStore
import test_groq_llm as fixture
from test_groq_session import FakeStore,SYNTHETIC_KEY

MARKER='PRIVATE_RESPONSE_MARKER_합성'


class MemoryHTTP:
    def __init__(self,reply):self.reply=reply;self.calls=[];self.plan=list(reply) if type(reply) is list else None
    def post(self,path,body,content_type,cancellation):
        self.calls.append(json.loads(body))
        reply=self.plan.pop(0) if self.plan is not None else self.reply
        if isinstance(reply,Exception):raise reply
        if type(reply.body) is bytes and len(reply.body)>65536:raise GroqError('response_too_large')
        return reply
    def close(self):pass


class GroqAppFailureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        for target in ('socket.socket','subprocess.run'):
            guard=patch(target,side_effect=AssertionError('offline only'));guard.start();self.addCleanup(guard.stop)
        guard=patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('fake store only'))
        guard.start();self.addCleanup(guard.stop)
    def make(self,mode,reply,model=GROQ_LLM.model):
        transport=MemoryHTTP(reply);provider=GroqLLMProvider(transport=transport,settings=replace(GROQ_LLM,model=model))
        controller,access=compose(store=FakeStore(),llm=provider)
        self.addCleanup(access.close)
        access.register_key(SYNTHETIC_KEY);access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True)
        service=controller._generation.service
        if mode is GenerationMode.PRESENTATION:
            flow=service._presentation;flow.put_transcript(TranscriptEvent('speech',1,'합성 점검의 처리 주기는 10초입니다.'))
            command=GenerationCommand(mode,'합성 점검','medium')
        else:
            flow=service._interview;text='합성 점검을 했습니다.\n누락을 확인했습니다.';end=text.index('\n')
            question=flow.set_question('점검에서 맡은 행동을 설명해 주세요.')
            experience=flow.put_experience('experience',text,(RegisteredFact('action',STARSection.ACTION,0,end),
                RegisteredFact('result',STARSection.RESULT,end+1,len(text))))
            flow.confirm_experience(experience.experience_id,experience.revision,user_confirmed=True)
            flow.select_experiences(((experience.experience_id,experience.revision),),user_confirmed=True)
            flow.confirm_question(question.revision,user_confirmed=True);command=GenerationCommand(mode)
        access.session.resume()
        return controller,access,service,flow,command,transport
    def run_service(self,access,service,command):
        with ThreadPoolExecutor(1) as worker:
            return worker.submit(service.run,command,access.session.snapshot(),
                Cancellation(time.monotonic()+3,time.monotonic),user_confirmed=True).result(4)
    def cases(self,mode):
        for code in ('json_validate_failed','invalid_request_error'):
            yield code,HTTPReply(400,{},json.dumps({'error':{'code':code,'message':MARKER,'failed_generation':MARKER}}).encode()),Cause.PROVIDER_REJECTED,'http_rejected'
        for status in (401,403,404,422):
            yield str(status),HTTPReply(status,{},MARKER.encode()),Cause.PROVIDER_REJECTED,'http_rejected'
        yield '413',HTTPReply(413,{},MARKER.encode()),Cause.REQUEST_TOO_LARGE,'request_too_large'
        yield 'transport',GroqError('connection_failed'),Cause.TRANSPORT,'transport_hold'
        yield 'oversize',HTTPReply(400,{},b' '*(65537-len(MARKER.encode()))+MARKER.encode()),Cause.RESPONSE_TOO_LARGE,'response_too_large'
        content={'fact_ids':[]} if mode is GenerationMode.INTERVIEW else dict(question='',transcripts=[],references=[])
        yield 'model_hold',HTTPReply(200,{},fixture.completion(content)),Cause.MODEL_HOLD,'model_hold'
        yield 'insufficient_grounding',HTTPReply(200,{},fixture.completion(content)),Cause.INPUT_MISSING,'insufficient_grounding'
        for label,headers,attempts in (('short',{'Retry-After':'.01'},2),('long',{'Retry-After':'6'},1),('missing',{},1)):
            yield '429_'+label,[HTTPReply(429,headers,MARKER.encode())]*attempts,Cause.RATE_LIMITED,'retry_exhausted'
        for status in (408,500,502,503,504):
            yield str(status),[HTTPReply(status,{},MARKER.encode())]*2,Cause.PROVIDER_UNAVAILABLE,'retry_exhausted'
        yield 'request_size',HTTPReply(200,{},fixture.completion(content)),Cause.REQUEST_TOO_LARGE,'request_too_large'
        yield 'remote_limit',HTTPReply(200,{},fixture.completion(content)),Cause.PROVIDER_LIMIT,'token_limit_hold'
        yield 'remote_requests',HTTPReply(200,{},fixture.completion(content)),Cause.PROVIDER_LIMIT,'token_limit_hold'
        yield 'retry_after',HTTPReply(200,{},fixture.completion(content)),Cause.RATE_LIMITED,'token_limit_hold'
        yield 'local_tpm',HTTPReply(200,{},fixture.completion(content)),Cause.LOCAL_LIMIT,'tpm'
        yield 'local_rpd',HTTPReply(200,{},fixture.completion(content)),Cause.LOCAL_LIMIT,'token_limit_hold'
        yield 'invalid_json',HTTPReply(200,{},fixture.completion('{')),Cause.INVALID_RESPONSE,'invalid_json_hold'
        number=dict(question='처리 주기가 20초인 이유는 무엇인가요?',transcripts=[1],references=[])
        yield 'number_guard_hold',HTTPReply(200,{},fixture.completion(number)),Cause.INVALID_RESPONSE,'number_guard_hold'
    @contextmanager
    def configured(self,name,mode,access):
        provider=access.llm;now=[100.];access.usage.clock=lambda:now[0];waits=[]
        def wait(seconds,cancellation):waits.append(seconds);now[0]+=seconds
        provider._wait=wait
        with ExitStack() as stack:
            if name=='insufficient_grounding':
                target=('backend.livecue.providers.interview_prompt.catalog' if mode is GenerationMode.INTERVIEW else
                        'backend.livecue.providers.question_prompt.trivial_utterance')
                stack.enter_context(patch(target,return_value=() if mode is GenerationMode.INTERVIEW else True))
            if name=='number_guard_hold' and mode is GenerationMode.INTERVIEW:
                # Interview outputs IDs, so number_guard's native branch is presentation-only.
                # Fault-inject its shared hold result to verify interview delivery/labels too.
                stack.enter_context(patch.object(provider,'_normalize',side_effect=lambda data,identity,*rest:
                    provider._hold(data,identity,'number_guard_hold')))
            if name=='request_size':access.usage.limits[provider.settings.model]=replace(access.usage.limits[provider.settings.model],tpm=1)
            if name=='remote_limit':access.usage.observe(provider.settings.model,{'x-ratelimit-remaining-tokens':'0','x-ratelimit-reset-tokens':'1h'},400)
            if name=='remote_requests':access.usage.observe(provider.settings.model,{'x-ratelimit-remaining-requests':'0','x-ratelimit-reset-requests':'1h'},400)
            if name=='retry_after':access.usage.observe(provider.settings.model,{'retry-after':'2'},429)
            if name=='local_tpm':
                ticket=access.usage.reserve_tokens(provider.settings.model,8000,0);access.usage.settle_tokens(ticket,8000)
            if name=='local_rpd':
                ticket=access.usage.reserve_tokens(provider.settings.model,1,0);access.usage.settle_tokens(ticket,1)
                access.usage.limits[provider.settings.model]=replace(access.usage.limits[provider.settings.model],rpd=1)
            yield access.view(),waits
    def assert_case(self,name,mode,access,transport,result,cause,last,model,before,waits):
        provider=access.llm;view=access.view()
        self.assertEqual((result.status,result.code,result.cause),
            ('held' if cause in (Cause.MODEL_HOLD,Cause.INPUT_MISSING) else 'rejected',cause.value,cause))
        self.assertEqual(provider.last_code,last)
        retries=1 if name in ('429_short','408','500','502','503','504') else 0
        calls=0 if name in ('insufficient_grounding','request_size','remote_limit','remote_requests','retry_after','local_tpm','local_rpd') else retries+1
        self.assertEqual(provider.diagnostics()['retries'],retries);self.assertEqual(len(transport.calls),calls)
        self.assertEqual(waits,[.01] if name=='429_short' else [.05] if name in ('408','500','502','503','504') else [])
        self.assertEqual(view.requests-before.requests,calls);self.assertEqual(provider.settings.model,model)
        self.assertTrue(all(request['model']==model for request in transport.calls))
        tokens=(120 if name in ('model_hold','invalid_json','number_guard_hold') else
            sum(len(json.dumps(request,ensure_ascii=False,separators=(',',':')))+64+256 for request in transport.calls))
        self.assertEqual(view.tokens-before.tokens,tokens)
        self.assertEqual(view.notice,'' if cause in (Cause.MODEL_HOLD,Cause.INPUT_MISSING) else CAUSE_NOTICES[cause])
        self.assertEqual(generation_message(result),CAUSE_NOTICES[cause])
        self.assertNotIn(MARKER,repr((result,view,provider.diagnostics(),access)))
    def test_both_app_flows_preserve_causes_usage_models_and_drop_error_text(self):
        for mode in GenerationMode:
            for model,name,reply,cause,last in ((model,*case) for model in GROQ_LLM_MODELS for case in self.cases(mode)):
                with self.subTest(mode=mode,model=model,case=name):
                    controller,access,service,flow,command,transport=self.make(mode,reply,model)
                    with self.configured(name,mode,access) as (before,waits):
                        result=self.run_service(access,service,command)
                        self.assert_case(name,mode,access,transport,result,cause,last,model,before,waits)
                        self.assertEqual(flow.drafts(),());self.assertFalse(service._owned_results)
                        self.assertNotIn(MARKER,repr((flow.drafts(),service._owned_results)))
    def test_local_estimated_tpm_and_remote_quota_have_distinct_notices_without_refunds(self):
        for mode in GenerationMode:
            with self.subTest(mode=mode):
                _,access,service,flow,command,transport=self.make(mode,HTTPReply(400,{},b'{}'))
                previous=0
                for _ in range(10):
                    result=self.run_service(access,service,command)
                    if access.llm.last_code=='tpm':break
                    self.assertIs(result.cause,Cause.PROVIDER_REJECTED)
                    self.assertGreater(access.view().tokens,previous);previous=access.view().tokens
                else:self.fail('local TPM did not stop bounded repeated manual requests')
                count=len(transport.calls)
                self.assertEqual(result.code,'local_limit');self.assertIs(result.cause,Cause.LOCAL_LIMIT)
                self.assertEqual(access.view().tokens,previous);self.assertEqual(access.view().requests,count)
                self.assertEqual(access.view().notice,LOCAL_TPM_NOTICE);self.assertNotEqual(LOCAL_TPM_NOTICE,LIMIT_NOTICE)
                self.assertGreater(access.view().remaining_percent,90);self.assertEqual(access.llm.diagnostics()['retries'],0)
                self.assertEqual({request['model'] for request in transport.calls},{GROQ_LLM.model})
                _,remote,service,flow,command,transport=self.make(mode,HTTPReply(400,{},b'{}'))
                remote.usage.observe(GROQ_LLM.model,{'x-ratelimit-remaining-tokens':'0','x-ratelimit-reset-tokens':'1h'},400)
                result=self.run_service(remote,service,command)
                self.assertIs(result.cause,Cause.PROVIDER_LIMIT);self.assertEqual(remote.llm.last_code,'token_limit_hold')
                self.assertEqual(remote.view().notice,LIMIT_NOTICE);self.assertEqual(transport.calls,[])
                self.assertEqual((remote.view().requests,remote.view().tokens),(0,0))
    def test_cause_metadata_is_closed_and_cannot_be_supplied_by_model_json(self):
        for cause in (MARKER,'provider_rejected',{},1):
            for build in (lambda:LLMReply(None,'{}',cause),
                          lambda:GenerationResult(GenerationMode.INTERVIEW,'held','model_hold','id',cause),
                          lambda:GenerationOutcome(None,'held','model_hold',None,cause)):
                with self.assertRaisesRegex(ValueError,'invalid_generation_cause'):build()
        _,access,service,flow,command,_=self.make(GenerationMode.INTERVIEW,
            HTTPReply(200,{},fixture.completion({'fact_ids':[],'cause':'provider_rejected'})))
        result=self.run_service(access,service,command)
        self.assertIs(result.cause,Cause.INVALID_RESPONSE);self.assertEqual(result.code,'invalid_response')
        self.assertEqual(access.llm.last_code,'invalid_json_hold')
    def test_error_body_is_not_decoded_by_app_provider(self):
        class UnreadableBody:
            def decode(self,*args):raise AssertionError('must not read error body')
        for mode in GenerationMode:
            for status in (400,408,413,500,502,503,504):
                with self.subTest(mode=mode,status=status):
                    _,access,service,_,command,_=self.make(mode,HTTPReply(status,{},UnreadableBody()))
                    with self.configured(str(status),mode,access):
                        result=self.run_service(access,service,command)
                    self.assertIs(result.cause,Cause.PROVIDER_REJECTED if status==400 else
                        Cause.REQUEST_TOO_LARGE if status==413 else Cause.PROVIDER_UNAVAILABLE)

    def test_hold_default_local_limit_mapping_for_both_internal_codes(self):
        # Keep the private fallback contract; normal calls still specify remote/rate causes.
        for mode in GenerationMode:
            request=fixture.request(mode.value);_,sources=fixture.prepare(request)
            data=json.loads(fixture.provider_payload(request,sources))
            identity=fixture.Identity(request.session_id,request.config_revision,request.context_revision,1,request.request_id)
            transport=MemoryHTTP([]);provider=GroqLLMProvider(transport=transport);self.addCleanup(provider.close)
            for code in ('tpm','token_limit_hold'):
                with self.subTest(mode=mode,code=code):
                    reply=provider._hold(data,identity,code)
                    self.assertIs(reply.cause,Cause.LOCAL_LIMIT)
                    self.assertEqual(provider.last_code,code)
                    self.assertEqual(json.loads(reply.raw_json)['decision'],'clarify' if mode is GenerationMode.INTERVIEW else 'hold')
            self.assertEqual(transport.calls,[])
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            self.app.processEvents()
            if predicate():return
            time.sleep(.005)
        self.fail('offscreen result timeout')
    def test_offscreen_worker_delivers_cause_specific_message_for_both_modes(self):
        for mode in GenerationMode:
            for name,reply,cause,last in self.cases(mode):
                with self.subTest(mode=mode,case=name):
                    controller,access,service,flow,command,transport=self.make(mode,reply)
                    with self.configured(name,mode,access) as (before,waits):
                        controller.start();window=GroqWindow(controller,access,dictation_source_factory=FakeAudioSource)
                        try:
                            def ready():
                                view=controller.read()
                                return view.generation.ready and view.status.controls_enabled and view.status.phase is SessionPhase.RUNNING
                            self.until(ready)
                            ticket=controller.post_generation(command,controller.read().status.expected,user_confirmed=True)
                            window._generation_ticket=ticket
                            def shown():
                                window.refresh()
                                return window.message_label.text()==CAUSE_NOTICES[cause]
                            self.until(shown)
                            result=next(r for r in controller.read().generation.latest if r.ticket is ticket)
                            self.assert_case(name,mode,access,transport,result,cause,last,GROQ_LLM.model,before,waits)
                            self.assertNotIn(MARKER,window.message_label.text()+window.usage_label.text())
                        finally:
                            access.close()
                            with ThreadPoolExecutor(1) as worker:self.assertTrue(worker.submit(controller.wait_stopped,3).result(4))
                            window._timer.stop();window._focus_reveal_timer.stop();window.deleteLater()
                            QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)

    def test_all_closed_causes_have_distinct_meaningful_messages_and_case_coverage(self):
        self.assertEqual(set(CAUSE_NOTICES),set(Cause));self.assertEqual(len(set(CAUSE_NOTICES.values())),len(Cause))
        for cause,piece in ((Cause.RATE_LIMITED,'잠시 뒤 다시 시도'),(Cause.PROVIDER_UNAVAILABLE,'잠시 뒤 다시 시도'),
                (Cause.PROVIDER_LIMIT,'공급자의 사용량 한도'),(Cause.LOCAL_LIMIT,'이 앱의 사용량 상한'),
                (Cause.REQUEST_TOO_LARGE,'입력을 줄여 주세요'),(Cause.PROVIDER_REJECTED,'설정을 확인')):
            self.assertIn(piece,CAUSE_NOTICES[cause])
        for mode in GenerationMode:self.assertEqual({case[2] for case in self.cases(mode)},set(Cause))
