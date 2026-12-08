"""A-3a SYNTHETIC ONLY composition. Never imports an SDK or a capture engine.

Audio permission is checked by the existing message gate. Fixed fake providers
discard audio semantics; no real-model or real-microphone selection is offered.
"""
import json,uuid
from .engine_session import EngineSession,LocalEngineRegistry
from .mobile_link import MobileLink
from .material_presentation import MaterialPresentation
from .experience_interview import ExperienceInterview
from .presentation_contract import encode as pe,validate as pv
from .interview_contract import encode as ie,validate as iv
from .synthetic_review_publication import SyntheticReviewPublisher
from ..domain.engines import STTEngine,LLMEngine
from ..providers.local import LocalProvider
from ..providers.contracts import ProviderInfo,STTCapabilities,STTReply,TranscriptEvent,LLMReply
from ..providers.synthetic_grounded import SyntheticGroundedProvider
from ..security.device_audio import decode_device_audio
from ..security.device_json import ResultTopic
from ..security.pairing import DeviceScope

class ProbeSTT(LocalProvider):
    engine=STTEngine.OPENVINO_WHISPER;capabilities=STTCapabilities()
    def transcribe(self,settings,identity,segment,cancellation):
        return STTReply(ProviderInfo(settings.provider,settings.model,settings.revision,settings.device,settings.device,False),
            (TranscriptEvent(segment.segment_id,1,'합성 사인파 전송을 점검합니다.'),))
    def close(self):return dict(cleanup_verified=True)

class ProbeLLM(LocalProvider):
    engine=LLMEngine.LLAMA_CPP_GEMMA
    def generate(self,settings,identity,payload,cancellation):
        return LLMReply(ProviderInfo(settings.provider,settings.model,settings.revision,settings.device,settings.device,False),
            SyntheticGroundedProvider._render(json.loads(payload)))

class MobileProbePipeline:
    def __init__(self,*,enabled=False,user_confirmed=False):
        if enabled is not True or user_confirmed is not True:raise ValueError('explicit_probe_required')
        self.stt=ProbeSTT();self.session=EngineSession('loopback-synthetic',LocalEngineRegistry((self.stt,),(ProbeLLM(),)))
        self.link=MobileLink(self.session,enabled=True,user_confirmed=True)
        self.presentation=MaterialPresentation(self.session,encoder=pe,validator=pv)
        self.interview=ExperienceInterview(self.session,encoder=ie,validator=iv)
        self.bridge=self.link.stt_workflow(self.presentation,self.stt);self.frames=0;self.segments=0;self.cards=0
        self._sequence=0;self._connection=None
    def publisher(self,registry):
        p=SyntheticReviewPublisher(self.presentation,self.interview,registry,synthetic_mode=True)
        p.allow_bodies(frozenset({ResultTopic.QUESTION}),user_confirmed=True,ttl=300)
        return p
    def after_control(self):
        s=self.session.snapshot()
        if s.paused or s.closed:self.link.source.stop()
        else:self.link.source.status()
    def push(self,gate,wire,cancellation):
        decoded=decode_device_audio(wire);frame=decoded.frame;s=self.session.snapshot()
        if s.paused or s.closed:raise ValueError('audio_not_running')
        # Exact replay is intentionally idempotent in the generic metadata gate;
        # an audio execution is stricter and never replays cached receipts.
        if frame.connection_id==self._connection and frame.sequence<=self._sequence:raise ValueError('audio_replay')
        def admit(ack,decision,guard):
            def commit():
                if not guard():raise ValueError('audio_denied')
                if self.link.source.status().state=='off':self.link.source.start(user_started=True)
                if not self.link.source.feed(frame):raise ValueError('audio_discarded')
            if not self.session.commit_local_if_current(s,cancellation,commit):raise ValueError('stale_audio')
        gate.with_message_access(decoded.message,cancellation,admit)
        self._sequence=frame.sequence;self._connection=frame.connection_id;self.frames+=1
        segment=self.link.source.read(0)
        if segment is None:return
        # Fixed, synchronous fake providers only. The real model path is absent.
        def fake_memory_work(decision,guard):
            # ONLY the two fixed pure-memory fake providers above run inside
            # this fence; never use this probe composition for actual inference.
            if not guard():raise ValueError('audio_denied')
            ticket=self.bridge.begin('stt-'+uuid.uuid4().hex,segment,self.session.snapshot(),user_confirmed=True)
            receipt=self.bridge.consume(ticket,cancellation)
            if receipt.disposition!='confirmed':return
            self.segments+=1
            ticket=self.presentation.prepare('card-'+uuid.uuid4().hex,'합성',difficulty='easy')
            if self.presentation.run(ticket,cancellation).status!='completed':raise ValueError('card_failed')
            self.cards+=1
        gate.with_current_access(DeviceScope.AUDIO,cancellation,fake_memory_work)
    def close(self):
        self.link.close();self.presentation.close();self.interview.close()
