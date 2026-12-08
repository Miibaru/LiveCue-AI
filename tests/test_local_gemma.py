from concurrent.futures import ThreadPoolExecutor
import io,json,pathlib,tempfile,hashlib,time,unittest
from types import SimpleNamespace
from unittest.mock import patch
from backend.livecue.providers.grounded_text import GroundedTextProvider as LocalGemmaProvider
from backend.livecue.domain.audited_settings import LOCAL_LLM
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.application.engine_session import EngineSession,LocalEngineRegistry
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.manual_speech import admit_manual_speech
from backend.livecue.application.presentation_contract import encode as pe,validate as pv
from backend.livecue.application.interview_contract import encode as ie,validate as iv
from backend.livecue.application.local_generation import LocalGeneration
from backend.livecue.application.synthetic_generation import GenerationCommand,GenerationMode
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.domain.engines import EngineSettings
from backend.livecue.domain.materials import TextFormat
class FakeServer:
    def __init__(self,text='이 설계의 제한은 무엇인가요?'):self.text=text;self.calls=[];self.last_ms=2.;self.action=lambda:None
    def prepare(self,settings):self.settings=settings
    def chat(self,prompt,**kw):
        self.calls.append((prompt,kw));self.action()
        return 'HOLD' if self.text=='HOLD' else json.dumps(dict(question=self.text,transcripts=[1],references=[]))
    def close(self):return {'cleanup_verified':True}
def worker(fn):
    with ThreadPoolExecutor(1) as pool:return pool.submit(fn).result(5)
class LocalGemmaTests(unittest.TestCase):
    def setUp(self):
        self.server=FakeServer();self.provider=LocalGemmaProvider(self.server);worker(self.provider.prepare)
        self.s=EngineSession('local-gemma',LocalEngineRegistry(llm=(self.provider,)),EngineSettings(llm=LOCAL_LLM))
        self.p=MaterialPresentation(self.s,encoder=pe,validator=pv);self.i=ExperienceInterview(self.s,encoder=ie,validator=iv);self.service=LocalGeneration(self.p,self.i,self.provider)
        self.addCleanup(self.p.close);self.addCleanup(self.i.close)
    def token(self):return Cancellation(time.monotonic()+5,time.monotonic)
    def speech(self):
        admit_manual_speech(self.p,expected=self.s.snapshot(),cancellation=self.token(),segment_id='speech',revision=1,text='이 설계는 음성을 로컬에서 분석하고 원음을 저장하지 않습니다.',user_confirmed=True);self.s.resume()
    def run_command(self):return worker(lambda:self.service.run(GenerationCommand(GenerationMode.PRESENTATION,'설계','medium'),self.s.snapshot(),self.token(),user_confirmed=True))
    def test_question_uses_code_selected_exact_quotes_and_local_info(self):
        self.speech();r=self.run_command();self.assertEqual(r.code,'local_review_draft_ready')
        card=PresentationCardProjector(self.p).project(self.p.drafts()[0],self.token());self.assertEqual(card.text,self.server.text)
        self.assertIn(card.transcript_evidence[0].quote,self.server.calls[0][0]);self.assertEqual(self.server.calls[0][1]['max_tokens'],256)
    def test_only_selected_reference_enters_prompt(self):
        doc=self.p.put_material('ref',TextFormat.DIRECT,'관련 설계 자료에는 배터리 제약이 있습니다.');self.p.put_material('secret',TextFormat.DIRECT,'비선택 자료 표식')
        self.p.select_materials(((doc.document_id,doc.revision),),user_confirmed=True);self.speech();self.assertEqual(self.run_command().status,'completed')
        prompt=self.server.calls[0][0];self.assertNotIn('비선택 자료 표식',prompt)
    def test_no_confirmed_speech_never_calls_llm(self):
        self.s.resume()
        with self.assertRaises(ValueError):self.run_command()
        self.assertFalse(self.server.calls)
    def test_hold_keeps_no_new_draft(self):
        self.speech();self.server.text='HOLD';r=self.run_command();self.assertEqual((r.status,r.code),('held','insufficient_grounding'));self.assertFalse(self.p.drafts())
    def test_context_stop_during_llm_discards(self):
        self.speech();self.server.action=self.s.stop;r=self.run_command();self.assertNotEqual(r.status,'completed');self.assertFalse(self.p._drafts)
    def test_owned_result_can_be_discarded_after_worker_cancellation(self):
        self.speech();r=self.run_command();self.assertTrue(self.service._discard_unpublished(r));self.assertFalse(self.p.drafts())
    def test_local_no_permission_has_no_implicit_resume(self):
        self.speech()
        with self.assertRaises(ValueError):worker(lambda:self.service.run(GenerationCommand(GenerationMode.PRESENTATION,'設計','medium'),self.s.snapshot(),self.token(),user_confirmed=False))
        self.assertFalse(self.server.calls)
