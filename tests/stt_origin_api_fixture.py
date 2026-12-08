"""Actual memory-ASGI fixture with explicit SDK-free STT handoff."""
import json
from unittest.mock import patch
from test_asgi_review_publication import ASGIReviewPublicationTests
from test_synthetic_generation import SyntheticGenerationTests
import test_synthetic_generation as generation
from test_stt_workflow import worker
from backend.livecue.application.engine_session import SimulationRegistry
from backend.livecue.application.stt_workflow import SyntheticSTTWorkflow
from backend.livecue.providers.persistent_session_stt import PersistentSessionSTTProvider
from backend.livecue.providers.contracts import ProviderInfo,STTReply,TranscriptEvent,AudioSegment

def prepare(*,mixed=False):
    fx=ASGIReviewPublicationTests();stt=PersistentSessionSTTProvider(synthetic_confirmed=True)
    try:
        with patch.object(generation,'SimulationRegistry',side_effect=lambda **kw:SimulationRegistry(stt=(stt,),**kw)):
            fx.setUp()
        stt.bind_session(fx.fx.session);bridge=SyntheticSTTWorkflow(fx.fx.p,stt,synthetic_confirmed=True)
        def cleanup():
            bridge.close()
            if not worker(stt.wait_closed):raise AssertionError('STT fixture cleanup failed')
        fx.addCleanup(cleanup)
        if not mixed:fx.fx.p.remove_transcript('s',expected_revision=1)
        fx.fx.session.resume()
        def fake(settings,identity,segment,token):
            return STTReply(ProviderInfo(settings.provider,settings.model,settings.revision,settings.device),(TranscriptEvent(segment.segment_id,1,'합성 배터리😀 발언'),))
        with patch.object(stt,'transcribe',side_effect=fake):
            ticket=worker(lambda:bridge.begin('stt-api',AudioSegment('stt-segment',0,b'\0\0'*100),fx.fx.session.snapshot(),user_confirmed=True))
            worker(lambda:bridge.consume(ticket,fx.fx.token()))
        if mixed:
            original=fx.fx.provider._render
            def render(data):
                body=json.loads(original(data));body['transcript_evidence']=[{k:s[k] for k in ('source_id','revision','locator')}|{'quote':s['text']} for s in data['sources'] if s['kind']=='transcript'];return json.dumps(body,ensure_ascii=False)
            fx.fx.provider._render=render
        fx.generate();return fx
    except Exception:
        stt.close();fx.doCleanups();raise
