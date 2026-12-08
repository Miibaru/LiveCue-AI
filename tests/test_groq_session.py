"""Synthetic keys/requests, loopback HTTP only; never real credentials or audio."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json,socket,time,traceback,unittest
from unittest.mock import patch,Mock
import test_groq_llm as fixture
from backend.livecue.application.groq_session import GroqSession
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.groq_usage import TokenLimits
from backend.livecue.application.session_state_v2 import encode,FIELDS,CloudTransferChanged
from backend.livecue.domain.engines import EngineSettings,LLMEngine,STTEngine
from backend.livecue.domain.generation_contract import prepare,provider_payload
from backend.livecue.providers.contracts import AudioSegment,Identity,Cancellation
from backend.livecue.providers.groq_http import GroqHTTP,HTTPReply
from backend.livecue.providers.groq_llm import GroqLLMProvider,GROQ_LLM
from backend.livecue.providers.groq_stt import GroqSTTProvider
from backend.livecue.security.credentials import Secret,CredentialError,WindowsCredentialStore
from backend.livecue.security.policy import *

SYNTHETIC_KEY='synthetic-key-for-offline-tests-Z9X8'


class FakeStore:
    def __init__(self):self.secret=None
    def save(self,secret):self.secret=secret
    def load(self):return self.secret
    def delete(self):self.secret=None
    def __repr__(self):return 'FakeStore(<redacted>)'


class GroqSessionTests(unittest.TestCase):
    def make(self,**kwargs):
        access=GroqSession(store=FakeStore(),**kwargs);self.addCleanup(access.close);return access
    def ready(self,access):
        access.register_key(SYNTHETIC_KEY)
        access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True)
        access.session.resume()

    def test_cloud_reader_uses_same_bool_as_view_and_invalidates_pending_on_consent_changes(self):
        with patch('socket.socket',side_effect=AssertionError('offline only')),\
                patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('fake key only')):
            now=[100.];access=self.make(clock=lambda:now[0])
            def read():
                expected=access.session.snapshot()
                with ThreadPoolExecutor(1) as pool:
                    return pool.submit(access.with_cloud_transfer,expected,Cancellation(time.monotonic()+3,time.monotonic),lambda row:row).result(3)
            self.assertFalse(read().value)
            self.ready(access);running=read();self.assertTrue(running.value);self.assertEqual(running.value,access.view().cloud_transfer)
            access.pause();self.assertTrue(running.lifetime.cancelled);self.assertFalse(read().value)
            access.session.resume();running=read();access.revoke()
            self.assertTrue(running.lifetime.cancelled);self.assertFalse(read().value)
            self.ready(access);running=read();now[0]+=1801
            self.assertTrue(running.lifetime.cancelled)
            with self.assertRaises(CloudTransferChanged):read()
            access.view();self.assertFalse(read().value)
            self.ready(access);running=read()
            stale=access.session.snapshot();access.session.update_context(expected_revision=stale.context_revision)
            with ThreadPoolExecutor(1) as pool:
                with self.assertRaises(CloudTransferChanged):
                    pool.submit(access.with_cloud_transfer,stale,Cancellation(time.monotonic()+3,time.monotonic),lambda row:row).result(3)
                token=Cancellation(time.monotonic()+3,time.monotonic);token.cancel()
                with self.assertRaises(CloudTransferChanged):
                    pool.submit(access.with_cloud_transfer,access.session.snapshot(),token,lambda row:row).result(3)
            access.close();self.assertTrue(running.lifetime.cancelled);self.assertFalse(read().value)
    def payload(self,access):
        state=access.session.snapshot();req=replace(fixture.request(),session_id=state.session_id,
            config_revision=state.config_revision,context_revision=state.context_revision)
        _,sources=prepare(req);return state,provider_payload(req,sources)
    def test_default_without_key_consent_has_no_socket_or_local_fallback(self):
        with patch('socket.socket',side_effect=AssertionError('no socket')),patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('no credentials')):
            access=self.make();self.assertFalse(access.view().ready)
            self.assertEqual((access.session.snapshot().settings.stt.provider,access.session.snapshot().settings.llm.provider),(STTEngine.GROQ,LLMEngine.GROQ))
            access.session.resume();state,payload=self.payload(access)
            result=access.session.generate('request-1',payload,snapshot=state)
            self.assertEqual((result.status,result.code),('denied','external_policy_required'))
            with self.assertRaises(PolicyDenied):access.authorization('llm')
            self.assertEqual(access.llm.diagnostics()['calls'],0)
    def test_explicit_free_and_zdr_and_consent_are_all_required(self):
        access=self.make();access.register_key(SYNTHETIC_KEY)
        for flags in ({},{'user_confirmed':True},{'user_confirmed':True,'free_confirmed':True}):
            with self.assertRaises(PolicyDenied):access.enable(**flags)
        self.assertFalse(access.view().ready)
    def test_transfer_state_start_pause_stop_revoke_expiry(self):
        now=[1000.];access=self.make(clock=lambda:now[0]);self.ready(access)
        self.assertTrue(access.view().cloud_transfer)
        access.pause();self.assertFalse(access.view().cloud_transfer)
        access.session.resume();access.revoke();self.assertFalse(access.view().cloud_transfer)
        access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True,ttl=5);access.session.resume()
        now[0]+=5;self.assertFalse(access.view().cloud_transfer)
        access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);access.session.resume()
        access.session.stop();self.assertFalse(access.view().cloud_transfer)
    def test_key_mask_no_repr_exception_or_traceback_leak_and_replacement_revokes(self):
        access=self.make();self.ready(access)
        self.assertEqual(access.view().masked_key,'••••Z9X8')
        self.assertNotIn(SYNTHETIC_KEY,repr(access)+repr(access._secret)+repr(access.store))
        access.store.save=Mock(side_effect=RuntimeError(SYNTHETIC_KEY))
        try:access.register_key(SYNTHETIC_KEY)
        except CredentialError as exc:
            self.assertNotIn(SYNTHETIC_KEY,str(exc)+repr(exc)+traceback.format_exc())
        else:self.fail('write must fail closed')
        self.assertFalse(access.view().ready);self.assertEqual(access.view().masked_key,'미등록')
    def test_key_load_delete_use_only_injected_store(self):
        access=self.make();access.register_key(SYNTHETIC_KEY)
        access._secret=None;access.load_key();self.assertEqual(access.view().masked_key,'••••Z9X8')
        access.delete_key();self.assertIsNone(access.store.secret);self.assertFalse(access.view().ready)
    def test_revocation_closes_loopback_request_clears_audio_and_drops_reply(self):
        with fixture.fixture.fake_server([(200,{},fixture.completion(fixture.QUESTION),.3)]) as (url,requests):
            access=self.make(llm=GroqLLMProvider(transport=GroqHTTP(url)))
            self.ready(access);state,payload=self.payload(access)
            identity=Identity(state.session_id,state.config_revision,state.context_revision,state.epoch,'audio-1')
            access.audio.start(identity);access.audio.put(AudioSegment('a',0,bytes(3200)),identity)
            auth=access.authorization('llm')
            with ThreadPoolExecutor(1) as pool:
                future=pool.submit(access.session.generate,'request-1',payload,snapshot=state,authorization=auth)
                deadline=time.monotonic()+2
                while not requests and time.monotonic()<deadline:time.sleep(.005)
                self.assertEqual(len(requests),1);access.revoke();result=future.result(3)
            self.assertEqual(result.status,'discarded');self.assertIsNone(result.output)
            self.assertEqual(access.audio.pending,0);self.assertFalse(access.view().cloud_transfer)
            self.assertIsNone(access.llm.transport._connection)
    def test_usage_view_matches_actual_tokens_and_free_quota(self):
        access=self.make();used=access.usage.reserve_tokens(GROQ_LLM.model,10,10);access.usage.settle_tokens(used,20)
        access.usage.reserve(access.stt.settings.model,1)
        view=access.view();self.assertEqual((view.requests,view.tokens,view.audio_seconds),(2,20,10))
        self.assertLess(view.remaining_percent,100);self.assertGreater(view.reset_at,view.updated_at)
    def test_real_limit_blocks_fake_http_and_reports_notice(self):
        with fixture.fixture.fake_server([]) as (url,requests):
            access=self.make(llm=GroqLLMProvider(transport=GroqHTTP(url)));self.ready(access)
            ticket=access.usage.reserve_tokens(GROQ_LLM.model,8000,0);access.usage.settle_tokens(ticket,8000)
            state,payload=self.payload(access)
            with ThreadPoolExecutor(1) as pool:
                result=pool.submit(access.session.generate,'request-1',payload,snapshot=state,authorization=access.authorization('llm')).result(3)
            self.assertEqual((result.status,result.code),('rejected','local_limit'));self.assertIsNone(result.output)
            self.assertEqual(len(requests),0);self.assertIn('이 앱의 사용량 상한',access.view().notice)
    def test_stt_http_errors_are_redacted_to_generic_session_failure_without_new_banner(self):
        class UnreadableBody:
            def decode(self,*args):raise AssertionError('must not decode STT error')
        for status in (408,413):
            with self.subTest(status=status),patch('socket.socket',side_effect=AssertionError('memory only')):
                class MemoryHTTP:
                    def post(self,*args):return HTTPReply(status,{},UnreadableBody())
                    def close(self):pass
                provider=GroqSTTProvider(transport=MemoryHTTP(),wait=lambda *args:None)
                access=self.make(stt=provider);self.ready(access);before=access.view()
                with ThreadPoolExecutor(1) as pool:
                    result=pool.submit(access.session.transcribe,'audio-error',AudioSegment('segment',0,bytes(3200)),
                        snapshot=access.session.snapshot(),authorization=access.authorization('stt')).result(3)
                self.assertEqual((result.status,result.code),('error','provider_failed'))
                self.assertIsNone(result.output);self.assertEqual(access.view().notice,before.notice)
                self.assertEqual(provider.calls,2 if status==408 else 1)

    def test_synthetic_audio_uses_same_policy_and_usage_gate(self):
        with fixture.fixture.fake_server([(200,{},fixture.fixture.response(),0)]) as (url,requests):
            access=self.make(stt=GroqSTTProvider(transport=GroqHTTP(url)));self.ready(access)
            with ThreadPoolExecutor(1) as pool:
                result=pool.submit(access.session.transcribe,'audio-1',AudioSegment('segment',0,bytes(3200)),
                    snapshot=access.session.snapshot(),authorization=access.authorization('stt')).result(3)
            self.assertEqual(result.status,'completed');self.assertEqual(len(requests),1)
            self.assertEqual(access.view().audio_seconds,10)
    def test_both_grounded_app_flows_use_groq_and_fact_order_receipt(self):
        from apps.windows.livecue_desktop.provider_composition import compose
        from backend.livecue.application.synthetic_generation import GenerationCommand,GenerationMode
        from backend.livecue.domain.experiences import RegisteredFact,STARSection
        from backend.livecue.providers.contracts import TranscriptEvent
        from backend.livecue.application.interview_cards import InterviewCardProjector
        for mode,content in ((GenerationMode.PRESENTATION,fixture.QUESTION),(GenerationMode.INTERVIEW,{'fact_ids':['F2','F1']})):
            with self.subTest(mode=mode),fixture.fixture.fake_server([(200,{},fixture.completion(content),0)]) as (url,requests):
                controller,access=compose(store=FakeStore(),llm=GroqLLMProvider(transport=GroqHTTP(url)))
                try:
                    service=controller._generation.service;self.ready(access)
                    if mode is GenerationMode.PRESENTATION:
                        service._presentation.put_transcript(TranscriptEvent('speech',1,'합성 점검의 처리 주기는 10초입니다.'))
                        command=GenerationCommand(mode,'합성 점검','medium');flow=service._presentation
                    else:
                        flow=service._interview;text='합성 점검을 했습니다.\n누락을 확인했습니다.';end=text.index('\n')
                        q=flow.set_question('점검에서 맡은 행동을 설명해 주세요.')
                        e=flow.put_experience('experience',text,(RegisteredFact('action',STARSection.ACTION,0,end),
                            RegisteredFact('result',STARSection.RESULT,end+1,len(text))))
                        flow.confirm_experience(e.experience_id,e.revision,user_confirmed=True)
                        flow.select_experiences(((e.experience_id,e.revision),),user_confirmed=True)
                        flow.confirm_question(q.revision,user_confirmed=True)
                        command=GenerationCommand(mode)
                    access.session.resume()
                    with ThreadPoolExecutor(1) as pool:
                        result=pool.submit(service.run,command,access.session.snapshot(),Cancellation(time.monotonic()+3,time.monotonic),user_confirmed=True).result(4)
                    self.assertEqual(result.status,'completed');self.assertEqual(len(requests),1);self.assertEqual(len(flow.drafts()),1)
                    if mode is GenerationMode.INTERVIEW:
                        card=InterviewCardProjector(flow).project(flow.drafts()[0],Cancellation(time.monotonic()+3,time.monotonic))
                        self.assertEqual([f.fact_id for f in card.experiences[0].facts],['result','action'])
                        self.assertEqual([f.text for f in card.experiences[0].facts],['누락을 확인했습니다.','합성 점검을 했습니다.'])
                finally:access.close()
    def test_policy_scope_and_billing_are_closed_for_groq(self):
        access=self.make();self.ready(access)
        auth=access.authorization('llm');state=access.session.snapshot()
        for billing,mode,code in ((BillingState.UNKNOWN,CostMode.FREE_ONLY,'billing_unknown'),
                                   (BillingState.VERIFIED_PAID,CostMode.PAID,'groq_free_only_required')):
            gate=PolicyGate(clock=lambda:1000)
            scope=Scope(Purpose.LLM,'groq','livecue',GROQ_LLM.model,GROQ_LLM.revision,state.session_id,state.config_revision)
            gate.install(Consent('consent',scope,ALL_TEXT,900,1100,True))
            gate.install(CostPermission('cost',scope,mode,'USD',0 if mode is CostMode.FREE_ONLY else 10,1,900,1100,True))
            gate.install(BillingEvidence('bill',scope,billing,900,1100,'synthetic'))
            intent=CallIntent(scope,Identity(state.session_id,state.config_revision,1,1,'id'),ALL_TEXT,
                              ExternalAuthorization('livecue','consent','cost','bill',0 if mode is CostMode.FREE_ONLY else 1,'USD'))
            with self.assertRaises(PolicyDenied) as error:gate.reserve(intent,Cancellation(time.monotonic()+1,time.monotonic))
            self.assertEqual(error.exception.code,code)
        with self.assertRaises(ValueError):Scope(Purpose.LLM,'groq','livecue','other/model','v1','session',1)


class SessionV2Tests(unittest.TestCase):
    def v1(self):
        return json.dumps(dict(protocol_version=1,type='session.state',connection_id='connection',session_id='session',request_id='request',
            request_sequence=1,publication_sequence=1,policy_revision=1,config_revision=1,context_revision=1,epoch=1,
            paused=False,closed=False,synthetic=True),sort_keys=True,separators=(',',':')).encode()
    def test_v2_only_adds_one_boolean_and_does_not_mutate_v1(self):
        original=self.v1();row=json.loads(encode(original,cloud_transfer=True))
        self.assertEqual(set(row),FIELDS|{'cloud_transfer'});self.assertEqual(row['protocol_version'],2)
        self.assertIs(row.pop('cloud_transfer'),True);row['protocol_version']=1
        self.assertEqual(json.dumps(row,sort_keys=True,separators=(',',':')).encode(),original)
        self.assertLessEqual(len(encode(original,cloud_transfer=False)),1024)
        for secret in (SYNTHETIC_KEY,'Z9X8','tokens','model','remaining','usage'):
            self.assertNotIn(secret,encode(original,cloud_transfer=True).decode())
    def test_v2_rejects_extra_fields_or_non_boolean(self):
        row=json.loads(self.v1());row['key']=SYNTHETIC_KEY
        with self.assertRaises(ValueError):encode(json.dumps(row).encode(),cloud_transfer=True)
        with self.assertRaises(ValueError):encode(self.v1(),cloud_transfer=1)
    def test_current_publisher_remains_exact_v1_and_never_calls_v2(self):
        from test_synthetic_session_publication import SessionPublicationTests
        fx=SessionPublicationTests();fx.setUp()
        try:
            with patch('backend.livecue.application.session_state_v2.encode',side_effect=AssertionError('v2 must stay off')):
                handle,token=fx.active();state=handle.expected;wire=fx.release(handle,token)
            expected=dict(protocol_version=1,type='session.state',connection_id=handle.connection_id,session_id=state.session_id,
                request_id=handle.request_id,request_sequence=handle.request_sequence,publication_sequence=handle.publication_sequence,
                policy_revision=handle.policy_revision,config_revision=state.config_revision,context_revision=state.context_revision,
                epoch=state.epoch,paused=state.paused,closed=state.closed,synthetic=True)
            self.assertEqual(wire,json.dumps(expected,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode())
        finally:fx.doCleanups();fx.tearDown()


if __name__=='__main__':unittest.main()
