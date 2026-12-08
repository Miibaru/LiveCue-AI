"""Explicit offscreen fixture only. Never imported by the real launcher path."""
import base64,queue,time
from backend.livecue.providers.audited_transcript import AuditedTranscriptProvider as LocalWhisperProvider
from backend.livecue.providers.grounded_text import GroundedTextProvider as LocalGemmaProvider
class FakeProcess:
    def __init__(self):self.segments=queue.Queue(maxsize=2);self._capture_id=None;self.on=False;self.dropped_segments=0;self.starts=0
    def start(self):pass
    def request(self,command,**kw):
        if command=='inspect_microphone':return dict(type='microphone_info',name='합성 마이크',available=True,code=None)
        if command=='prepare':self.device=kw['device'];return dict(type='ready',fake=False,actual_device=self.device)
        if command=='transcribe':return dict(type='text',text='합성 검증에서는 원음을 저장하지 않고 음성을 로컬에서 분석합니다.',fake=False,actual_device=self.device,stt_ms=1.0)
        if command=='capture_start':
            if kw.get('user_started') is not True:raise ValueError('explicit_start_required')
            self.starts+=1;self.on=True;self._capture_id='fake-'+str(self.starts)
            self.segments.put_nowait(dict(request_id=self._capture_id,sequence=1,start_sample=0,ended_at=time.monotonic(),pcm=base64.b64encode(b'\0\1'*32000).decode('ascii')))
            return dict(type='mic',state='on')
        if command=='capture_stop':self.on=False;return dict(type='mic',state='off')
        raise ValueError('fake_command')
    def clear_segments(self):
        while True:
            try:self.segments.get_nowait()
            except queue.Empty:break
    def mic_status(self):return dict(state='on' if self.on else 'off',level=.01)
    def abort(self):self.on=False
    def close(self):self.on=False;self.clear_segments();return dict(cleanup_verified=True)
class FakeServer:
    last_ms=2.0
    def prepare(self,settings):pass
    def chat(self,*args,**kw):return '{"question":"원음을 저장하지 않을 때 어떤 제한이 있나요?","transcripts":[1],"references":[]}'
    def close(self):return dict(cleanup_verified=True)
def compose_fake():
    return compose(stt=LocalWhisperProvider(FakeProcess),llm=LocalGemmaProvider(FakeServer()),model_check=lambda **kw:(True,''))

from backend.livecue.application.engine_session import EngineSession,LocalEngineRegistry
from backend.livecue.domain.engines import EngineSettings
from backend.livecue.domain.audited_settings import LOCAL_STT,LOCAL_LLM
from backend.livecue.providers.audited_transcript import AuditedTranscriptProvider as LocalWhisperProvider
from backend.livecue.providers.grounded_text import GroundedTextProvider as LocalGemmaProvider
from backend.livecue.application.audio_source import PCMicSource
from backend.livecue.application.local_session_runtime import LocalSessionRuntime
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.presentation_contract import encode as pe,validate as pv
from backend.livecue.application.interview_contract import encode as ie,validate as iv
from backend.livecue.application.material_editor import MaterialEditor
from backend.livecue.application.experience_editor import ExperienceEditor
from backend.livecue.application.manual_input_editor import ManualInputEditor
from backend.livecue.application.local_generation import LocalGeneration
from backend.livecue.application.desktop_controller import DesktopController
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector

def compose(*,stt,llm,model_check=None):
    session=EngineSession('local-pc-session',LocalEngineRegistry((stt,),(llm,)),EngineSettings(LOCAL_STT,LOCAL_LLM))
    materials=MaterialPresentation(session,encoder=pe,validator=pv)
    experiences=ExperienceInterview(session,encoder=ie,validator=iv)
    runtime=LocalSessionRuntime(session,materials,stt,llm,PCMicSource(lambda:stt.process),model_check=model_check)
    controller=DesktopController(session,material_editor=MaterialEditor(materials),experience_editor=ExperienceEditor(experiences),
        manual_input_editor=ManualInputEditor(materials,experiences),generation=LocalGeneration(materials,experiences,llm),
        review_projectors=(PresentationCardProjector(materials),InterviewCardProjector(experiences)))
    return controller,runtime
