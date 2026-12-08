"""Actual grounded child IPC and original workflow ticket integration."""
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import io
import json
import struct
import threading
import time
import unittest
from unittest.mock import patch
from backend.livecue.workers import grounded_protocol as gp
from backend.livecue.workers import process_protocol as hp
from backend.livecue.workers.grounded_operation import encode_request,execute
from backend.livecue.domain.generation_contract import Request,Source,Fact,provider_payload,prepare
from backend.livecue.domain.engines import LLMEngine,LLMSettings,STTEngine,STTSettings
from backend.livecue.domain.materials import TextFormat
from backend.livecue.domain.experiences import RegisteredFact,STARSection
from backend.livecue.providers.contracts import Cancellation,TranscriptEvent,Identity
from backend.livecue.providers.process_grounded import ProcessGroundedProvider,ProcessGroundedDenied
from backend.livecue.workers.synthetic_process import SyntheticFault,SyntheticOperation,SyntheticProcessWorker,ProcessWorkerDenied
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.presentation_contract import encode as pe,validate as pv
from backend.livecue.application.interview_contract import encode as ie,validate as iv
from backend.livecue.application.synthetic_generation import SyntheticGeneration,SyntheticGenerationDenied,GenerationCommand as C,GenerationMode as M
from backend.livecue.application.manual_speech import admit_manual_speech
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector


def token(seconds=5):return Cancellation(time.monotonic()+seconds,time.monotonic)

def wire_request():
    return Request('synthetic.req','synthetic.session',2,3,'presentation','synthetic question',(
        Source('speech',1,'transcript','segment:synthetic','Synthetic confirmed speech.',final=True),),difficulty='easy')


def wire_job(request=None):
    request=request or wire_request()
    return dict(v=2,type='job',instance='1'*32,sequence=1,
        request_id=hashlib.sha256(request.request_id.encode()).hexdigest(),
        session_id=hashlib.sha256(request.session_id.encode()).hexdigest(),
        config_revision=request.config_revision,context_revision=request.context_revision,epoch=2,
        payload=base64.b64encode(encode_request(request)).decode(),deadline_ns=time.monotonic_ns()+10**9,delay_ms=0)


class GroundedProtocolTests(unittest.TestCase):
    def test_grounded_profile_roundtrip_and_hash_profile_rejects(self):
        msg=wire_job();self.assertEqual(gp.decode(gp.encode(msg)),msg)
        with self.assertRaises(hp.ProcessProtocolError):hp.decode(gp.encode(msg))
        with self.assertRaises(hp.ProcessProtocolError):gp.decode(hp.encode(dict(v=1,type='stop',instance='1'*32)))

    def test_request_identity_bound_to_envelope(self):
        for key,value in [('request_id','another'),('session_id','another'),('config_revision',99),('context_revision',99)]:
            msg=wire_job();msg[key]=value
            with self.assertRaises(hp.ProcessProtocolError):gp.encode(msg)

    def test_unknown_duplicate_and_wrong_types_rejected(self):
        msg=wire_job()
        for altered in (dict(msg,extra=True),dict(msg,v=True),dict(msg,sequence=True),dict(msg,payload='AB==')):
            with self.assertRaises(hp.ProcessProtocolError):gp.encode(altered)
        raw=gp.encode(msg)
        with self.assertRaises(hp.ProcessProtocolError):gp.decode(raw[:-1]+b',"v":2}')

    def test_response_integrity_and_bounds(self):
        msg=wire_job();response=execute(encode_request(wire_request()))
        result={k:v for k,v in msg.items() if k not in ('payload','deadline_ns','delay_ms')}
        result.update(type='result',status='completed',digest=hashlib.sha256(response).hexdigest(),
            size=len(encode_request(wire_request())),response=base64.b64encode(response).decode())
        self.assertEqual(gp.decode(gp.encode(result)),result)
        for bad in (dict(result,digest='0'*64),dict(result,response=base64.b64encode(b'x'*16385).decode()),
                    dict(result,status='cancelled'),dict(result,size=True)):
            with self.assertRaises(hp.ProcessProtocolError):gp.encode(bad)

    def test_large_actual_request_exceeds_old_hash_limit(self):
        request=wire_request();request=replace(request,sources=(replace(request.sources[0],text='합성 '+('발언조건 '*400)[:1997]),))
        packet=encode_request(request);self.assertGreater(len(packet),2048)
        raw=gp.encode(wire_job(request));self.assertGreater(len(raw),4096);self.assertLessEqual(len(raw),65536)
        self.assertEqual(gp.decode(raw)['v'],2)

    def test_large_response_binary_frame_and_prefix_limit(self):
        msg=wire_job();result={k:v for k,v in msg.items() if k not in ('payload','deadline_ns','delay_ms')}
        raw=b'x'*16384;result.update(type='result',status='completed',digest=hashlib.sha256(raw).hexdigest(),size=32768,
                                   response=base64.b64encode(raw).decode())
        target=io.BytesIO();gp.write_frame(target.write,result)
        self.assertGreater(len(target.getvalue()),4096)
        self.assertEqual(gp.read_frame(io.BytesIO(target.getvalue()).read),result)
        calls=[]
        def read(n):calls.append(n);return struct.pack('!I',65537)
        with self.assertRaises(hp.ProcessProtocolError):gp.read_frame(read)
        self.assertEqual(calls,[4])

    def test_overlapping_registered_fact_offsets_are_preserved(self):
        source=Source('e',1,'experience','experience:e','x'*400+' NOTE',user_confirmed=True,
            facts=tuple(Fact('f'+str(i),'action',0,400) for i in range(10)))
        req=Request('r','s',1,1,'interview','synthetic?',(source,),question_confirmed=True,
                    selection_confirmed=True,selected_experience_ids=('e',))
        from backend.livecue.workers.grounded_operation import decode_request,validate_response
        decoded=decode_request(encode_request(req))
        self.assertEqual(decoded.sources[0].facts,source.facts)
        self.assertEqual(len(decoded.sources[0].text),len(source.text))
        self.assertEqual(validate_response(req,execute(encode_request(req))).status,'draft')


class GroundedResponseLifecycleTests(unittest.TestCase):
    def setUp(self):
        req=wire_request();job=wire_job(req)
        self.context=hp.ProcessContext(job['session_id'],req.config_revision,req.context_revision,2)
        self.worker=SyntheticProcessWorker(self.context,synthetic_mode=True,operation=SyntheticOperation.GROUNDED)
        self.worker.start(user_confirmed=True)
        self.until(lambda:self.worker.read().ready or self.worker.read().cleanup_confirmed)
        self.assertTrue(self.worker.read().ready)

    def tearDown(self):
        self.worker.close()
        with ThreadPoolExecutor(1) as joiner:self.assertTrue(joiner.submit(self.worker.wait_stopped,3).result(timeout=4))
        view=self.worker.read();self.assertTrue(view.cleanup_confirmed);self.assertFalse(view.io_threads_alive)

    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if predicate():return
            time.sleep(.005)
        self.fail('grounded response lifecycle observation timeout')

    def submit(self,index=0,**options):
        request=replace(wire_request(),request_id='req'+str(index))
        return self.worker.submit(hashlib.sha256(request.request_id.encode()).hexdigest(),encode_request(request),
                                  expected=self.context,user_confirmed=True,**options)

    def test_completed_body_cancel_before_drain_is_erased(self):
        ticket=self.submit();self.until(lambda:not self.worker.read().busy)
        with self.assertRaises(ProcessWorkerDenied):self.worker.cancel(replace(ticket),user_confirmed=True)
        self.worker.cancel(ticket,user_confirmed=True)
        outcome=self.worker.drain_results()[0]
        self.assertIsNone(outcome.response);self.assertIsNone(outcome.digest);self.assertEqual(outcome.code,'cancelled')

    def test_completed_body_context_change_before_drain_is_erased(self):
        self.submit();self.until(lambda:not self.worker.read().busy)
        self.worker.advance(replace(self.context,epoch=3),user_confirmed=True)
        outcome=self.worker.drain_results()[0]
        self.assertIsNone(outcome.response);self.assertEqual(outcome.code,'context_changed')

    def test_completed_body_stop_before_drain_is_erased(self):
        self.submit();self.until(lambda:not self.worker.read().busy);self.worker.close()
        outcome=self.worker.drain_results()[0]
        self.assertIsNone(outcome.response);self.assertEqual(outcome.code,'cancelled')

    def test_result_backpressure_and_stop_reservation(self):
        for index in range(8):self.submit(index);self.until(lambda:not self.worker.read().busy)
        self.assertEqual(self.worker.read().results_pending,8)
        with self.assertRaises(ProcessWorkerDenied):self.submit(8)
        self.worker.close()
        outcomes=self.worker.drain_results();self.assertEqual(len(outcomes),8)
        self.assertTrue(all(o.response is None and o.digest is None for o in outcomes))

    def test_deadline_expires_with_no_response_body(self):
        self.submit(ttl_ms=30,delay_ms=150);self.until(lambda:not self.worker.read().busy)
        outcome=self.worker.drain_results()[0]
        self.assertEqual(outcome.code,'expired');self.assertIsNone(outcome.response)

    def test_profile_request_limit_cannot_be_bypassed(self):
        with self.assertRaises(ProcessWorkerDenied):self.worker.submit('too-large',b'x'*32769,expected=self.context,user_confirmed=True)


class GroundedQueuedAdmissionTests(unittest.TestCase):
    def test_large_queued_cancel_epoch_and_stop_never_write_job(self):
        for action in ('cancel','epoch','stop'):
            with self.subTest(action=action):
                req=wire_request();req=replace(req,sources=(replace(req.sources[0],text='합성 '+('발언조건 '*400)[:1997]),))
                message=wire_job(req);context=hp.ProcessContext(message['session_id'],2,3,2)
                worker=SyntheticProcessWorker(context,synthetic_mode=True,operation=SyntheticOperation.GROUNDED)
                obtained=threading.Event();release=threading.Event();written=[]
                original_get=worker._out.get;original_write=gp.write_frame
                def get(*args,**kwargs):
                    value=original_get(*args,**kwargs)
                    if value['type']=='job':
                        obtained.set()
                        if not release.wait(1):raise AssertionError('synthetic queue barrier timeout')
                    return value
                def write(write_fn,value):
                    written.append(value['type']);return original_write(write_fn,value)
                with patch.object(worker._out,'get',get),patch.object(gp,'write_frame',write):
                    try:
                        worker.start(user_confirmed=True);end=time.monotonic()+3
                        while not worker.read().ready and time.monotonic()<end:time.sleep(.005)
                        self.assertTrue(worker.read().ready)
                        ticket=worker.submit(message['request_id'],encode_request(req),expected=context,user_confirmed=True)
                        self.assertTrue(obtained.wait(1));self.assertEqual(worker.read().active_stage,'enqueued')
                        if action=='cancel':worker.cancel(ticket,user_confirmed=True)
                        elif action=='epoch':worker.advance(replace(context,epoch=3),user_confirmed=True)
                        else:worker.close()
                        release.set();end=time.monotonic()+3
                        while worker.read().busy and time.monotonic()<end:time.sleep(.005)
                        result=worker.drain_results()[0]
                        self.assertEqual(result.code,'context_changed' if action=='epoch' else 'cancelled')
                        self.assertIsNone(result.response);self.assertNotIn('job',written)
                    finally:
                        release.set();worker.close()
                        with ThreadPoolExecutor(1) as joiner:self.assertTrue(joiner.submit(worker.wait_stopped,3).result(timeout=4))


class GroundedProcessGenerationTests(unittest.TestCase):
    def setUp(self):
        self.pool=ThreadPoolExecutor(1,thread_name_prefix='GroundedProcessOwner');self.provider=None

    def tearDown(self):
        try:
            if self.provider and self.provider.read() is not None:
                self.pool.submit(self.provider.close).result(timeout=4)
                with ThreadPoolExecutor(1) as joiner:self.assertTrue(joiner.submit(self.provider.wait_stopped,3).result(timeout=4))
                v=self.provider.read();self.assertTrue(v.cleanup_confirmed);self.assertTrue(v.child_exit_confirmed)
                self.assertFalse(v.supervisor_alive);self.assertFalse(v.io_threads_alive)
            if hasattr(self,'p'):self.p.close();self.i.close()
        finally:self.pool.shutdown(wait=True)

    def create(self,*,fault=SyntheticFault.NONE,delay=0,start=True):
        self.provider=ProcessGroundedProvider(synthetic_mode=True,fault=fault,delay_ms=delay)
        self.session=EngineSession('synthetic.process:session',SimulationRegistry(llm=(self.provider,)))
        self.p=MaterialPresentation(self.session,encoder=pe,validator=pv)
        self.i=ExperienceInterview(self.session,encoder=ie,validator=iv)
        self.service=SyntheticGeneration(self.p,self.i,self.provider,synthetic_mode=True)
        if start:self.pool.submit(self.provider.start,self.session,user_confirmed=True).result(timeout=4)

    def speech(self,text='합성 배터리 충전 조건을 설명합니다.'):
        admit_manual_speech(self.p,expected=self.session.snapshot(),cancellation=token(),segment_id='speech',revision=1,
                           text=text,user_confirmed=True)
        self.session.resume()

    def interview(self):
        question=self.i.set_question('합성 점검 경험의 본인 행동은 무엇인가요?')
        text='합성 상황이다. 본인 점검을 수행했다. 합성 결과다. 미등록 메모 표식.'
        end=text.index(' 미등록')
        starts=[0,text.index('본인'),text.index('합성 결과')]
        ends=[text.index('.')+1,text.index('.',starts[1])+1,end]
        facts=tuple(RegisteredFact(name,section,start,stop) for name,section,start,stop in zip(
            ('s','a','r'),(STARSection.SITUATION,STARSection.ACTION,STARSection.RESULT),starts,ends))
        experience=self.i.put_experience('e',text,facts)
        self.i.confirm_experience(experience.experience_id,experience.revision,user_confirmed=True)
        self.i.confirm_question(question.revision,user_confirmed=True)
        self.i.select_experiences(((experience.experience_id,experience.revision),),user_confirmed=True)
        self.session.resume();return experience

    def run_command(self,command=None,cancellation=None):
        return self.pool.submit(self.service.run,command or C(M.PRESENTATION,'합성 질문','easy'),
            self.session.snapshot(),cancellation or token(),user_confirmed=True)

    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if predicate():return
            time.sleep(.005)
        self.fail('actual grounded process observation timeout')

    def not_completed(self,future):
        try:self.assertNotEqual(future.result(timeout=4).status,'completed')
        except SyntheticGenerationDenied:pass
        self.assertFalse(self.p._drafts);self.assertFalse(self.i._drafts);self.assertFalse(self.session._active)

    def test_cold_explicit_start_no_session_resume(self):
        self.create(start=False);self.assertIsNone(self.provider.read());self.assertTrue(self.session.snapshot().paused)
        with self.assertRaises(ProcessGroundedDenied):self.provider.start(self.session,user_confirmed=True)
        self.pool.submit(self.provider.start,self.session,user_confirmed=True).result(timeout=4)
        self.assertTrue(self.session.snapshot().paused);self.assertEqual(self.provider.calls,0)
        self.assertEqual(self.provider.read().operation,'grounded')

    def test_presentation_three_difficulties_reach_original_cards(self):
        self.create();self.speech()
        for difficulty in ('easy','medium','hard'):
            result=self.run_command(C(M.PRESENTATION,'합성 질문',difficulty)).result(timeout=4)
            self.assertEqual(result.status,'completed')
            card=PresentationCardProjector(self.p).project(self.p.drafts()[0],token())
            self.assertEqual(card.difficulty,difficulty);self.assertEqual(card.transcript_evidence[0].origin,'manual_confirmed')
            self.assertIn('합성 예시',card.text)
        self.assertEqual(self.provider.calls,3);self.assertTrue(self.provider.read().sdk_free)

    def test_selected_reference_and_large_korean_payload(self):
        self.create()
        text='합성 질문 관련자료0 '+''.join('자료'+str(i)+' ' for i in range(250))
        doc=self.p.put_material('ref',TextFormat.DIRECT,text)
        self.p.put_material('excluded',TextFormat.DIRECT,'비선택 합성 표식')
        self.p.select_materials(((doc.document_id,doc.revision),),user_confirmed=True)
        self.speech('합성 '+('발언조건 '*400)[:1997])
        result=self.run_command().result(timeout=4);self.assertEqual(result.status,'completed')
        card=PresentationCardProjector(self.p).project(self.p.drafts()[0],token())
        self.assertEqual(card.reference_evidence[0].document_id,'ref');self.assertEqual(len(card.reference_evidence),1)

    def test_interview_uses_original_registered_facts_not_notes(self):
        self.create();experience=self.interview()
        result=self.run_command(C(M.INTERVIEW)).result(timeout=4);self.assertEqual(result.status,'completed')
        card=InterviewCardProjector(self.i).project(self.i.drafts()[0],token())
        texts=[f.text for f in card.experiences[0].facts]
        self.assertIn(experience.quote('a'),texts);self.assertFalse(any('미등록' in t for t in texts))
        self.assertEqual(len(texts),3)

    def test_many_overlapping_registered_facts_use_original_ticket(self):
        self.create();q=self.i.set_question('합성 경험 질문')
        text='x'*400+' UNREGISTERED_SYNTHETIC_NOTE'
        facts=tuple(RegisteredFact('f'+str(i),STARSection.ACTION if i==9 else STARSection.SITUATION,0,400) for i in range(10))
        e=self.i.put_experience('dense',text,facts)
        self.i.confirm_experience(e.experience_id,e.revision,user_confirmed=True)
        self.i.confirm_question(q.revision,user_confirmed=True)
        self.i.select_experiences(((e.experience_id,e.revision),),user_confirmed=True);self.session.resume()
        result=self.run_command(C(M.INTERVIEW)).result(timeout=4)
        self.assertEqual(result.status,'completed')
        card=InterviewCardProjector(self.i).project(self.i.drafts()[0],token())
        self.assertTrue(any(f.section==STARSection.ACTION for f in card.experiences[0].facts))
        self.assertIsNone(self.provider._request)

    def test_service_cannot_auto_start_process_provider(self):
        self.create(start=False);self.speech()
        with self.assertRaises(SyntheticGenerationDenied):self.run_command().result(timeout=4)
        self.assertIsNone(self.provider.read());self.assertEqual(self.provider.calls,0)

    def test_stop_started_child_discards_old_reply(self):
        self.create(fault=SyntheticFault.IGNORE_CANCEL,delay=150);self.speech()
        future=self.run_command();self.until(lambda:self.provider.read().active_stage=='started')
        self.session.stop();self.not_completed(future)

    def test_external_generation_cancel_reaches_child_without_session_pause(self):
        self.create(fault=SyntheticFault.IGNORE_CANCEL,delay=100);self.speech();outer=token()
        future=self.run_command(cancellation=outer);self.until(lambda:self.provider.read().active_stage=='started')
        outer.cancel();self.not_completed(future)
        self.assertFalse(self.session.snapshot().paused)
        self.assertIsNone(self.provider._outer)

    def test_context_edit_during_job_discards_old_reply(self):
        self.create(fault=SyntheticFault.IGNORE_CANCEL,delay=100);self.speech()
        future=self.run_command();self.until(lambda:self.provider.read().active_stage=='started')
        self.p.put_material('edit',TextFormat.DIRECT,'합성 새 맥락');self.not_completed(future)

    def test_llm_settings_change_has_no_cloud_fallback(self):
        self.create(fault=SyntheticFault.IGNORE_CANCEL,delay=100);self.speech()
        future=self.run_command();self.until(lambda:self.provider.read().active_stage=='started')
        state=self.session.snapshot();self.session.update_llm(LLMSettings(provider=LLMEngine.GEMINI,model='synthetic',revision='fixed',device='cloud'),expected_revision=state.config_revision)
        self.not_completed(future);self.session.resume();before=self.provider.calls
        with self.assertRaises(SyntheticGenerationDenied):self.run_command().result(timeout=4)
        self.assertEqual(self.provider.calls,before)

    def test_cloud_stt_and_local_llm_remain_independent(self):
        self.create();self.speech();state=self.session.snapshot()
        self.session.update_stt(STTSettings(provider=STTEngine.GEMINI_LIVE,model='synthetic',revision='fixed',device='cloud'),expected_revision=state.config_revision)
        self.session.resume();self.assertEqual(self.run_command().result(timeout=4).status,'completed')

    def test_unconfirmed_input_has_no_process_job(self):
        self.create();self.session.resume()
        with self.assertRaises(SyntheticGenerationDenied):self.run_command().result(timeout=4)
        self.assertEqual(self.provider.calls,0)
        self.i.set_question('미확인 합성 질문');self.session.resume()
        with self.assertRaises(SyntheticGenerationDenied):self.run_command(C(M.INTERVIEW)).result(timeout=4)
        self.assertEqual(self.provider.calls,0)

    def test_direct_unbound_provider_dispatch_is_rejected(self):
        self.create();self.speech()
        result=self.pool.submit(self.session.generate,'direct','synthetic',snapshot=self.session.snapshot()).result(timeout=4)
        self.assertEqual(result.status,'error');self.assertEqual(self.provider.calls,0)

    def test_child_crash_does_not_restart(self):
        self.create(fault=SyntheticFault.CRASH);self.speech();pid=self.provider.read().pid
        self.not_completed(self.run_command());self.until(lambda:self.provider.read().cleanup_confirmed)
        self.not_completed(self.run_command());self.assertEqual(self.provider.read().pid,pid)
        self.assertEqual(self.provider.calls,1)

    def test_cancel_ignoring_stall_forces_actual_exit(self):
        self.create(fault=SyntheticFault.STALL);self.speech();outer=token()
        future=self.run_command(cancellation=outer);self.until(lambda:self.provider.read().active_stage=='started')
        outer.cancel();self.not_completed(future);self.until(lambda:self.provider.read().cleanup_confirmed)
        self.assertTrue(self.provider.read().forced)

    def test_bad_instance_result_is_not_a_review(self):
        self.create(fault=SyntheticFault.BAD_INSTANCE);self.speech();self.not_completed(self.run_command())
        self.until(lambda:self.provider.read().cleanup_confirmed)
        self.assertEqual(self.provider.read().error_code,'child_protocol_rejected')

    def test_valid_transport_but_fabricated_speech_is_not_a_review(self):
        self.create(fault=SyntheticFault.BAD_GROUNDING);self.speech()
        self.not_completed(self.run_command())
        self.assertEqual(self.provider.calls,1)
        self.assertTrue(self.provider.read().ready)
        self.assertIsNone(self.provider.read().error_code)

    def test_valid_transport_but_unregistered_fact_is_not_a_direction(self):
        self.create(fault=SyntheticFault.BAD_GROUNDING);self.interview()
        self.not_completed(self.run_command(C(M.INTERVIEW)))
        self.assertEqual(self.provider.calls,1);self.assertTrue(self.provider.read().ready)

    def test_oversized_result_prefix_rejects_without_body(self):
        self.create(fault=SyntheticFault.OVERSIZED);self.speech();self.not_completed(self.run_command())
        self.until(lambda:self.provider.read().cleanup_confirmed)
        self.assertEqual(self.provider.read().error_code,'child_protocol_rejected')


if __name__=='__main__':unittest.main()
