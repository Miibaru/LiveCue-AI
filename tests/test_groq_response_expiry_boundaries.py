"""93: provider paths and eager expiry cleanup, no UI refresh or network."""
import unittest,time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock,patch
from backend.livecue.providers.groq_stt import GroqSTTProvider
from backend.livecue.providers.groq_http import GroqError
from backend.livecue.providers.contracts import AudioSegment,FileAudioSegment,Identity,Cancellation
from backend.livecue.application.groq_audio import GroqAudioBatch
from backend.livecue.application.groq_session import CONSENT_EXPIRED
from backend.livecue.security.policy import Consent,PolicyDenied
import test_groq_external_app as app_fixture
from test_dictation_pc import MemoryHTTP
from test_groq_file_response import body

class ResponseExpiryTests(unittest.TestCase):
    def setUp(self):
        for target in ('socket.socket','socket.getaddrinfo'):
            guard=patch(target,side_effect=AssertionError('synthetic only'));guard.start();self.addCleanup(guard.stop)
    def call(self,segment,n):
        http=MemoryHTTP();http.plans.append(body(n));provider=GroqSTTProvider(transport=http)
        identity=Identity('synthetic',1,1,1,'request')
        try:
            with ThreadPoolExecutor(1) as pool:
                return pool.submit(provider.transcribe,provider.settings,identity,segment,
                                   Cancellation(time.monotonic()+5,time.monotonic)).result(6)
        finally:provider.close()
    def test_file_provider_enforces_512_from_production_constant(self):
        segment=FileAudioSegment('file',0,b'\0'*3200)
        self.assertEqual(len(self.call(segment,512).events[0].text.split()),512)
        with self.assertRaisesRegex(GroqError,'^invalid_stt_response$'):self.call(segment,513)
    def test_live_and_batched_provider_enforce_128(self):
        audio=AudioSegment('live',0,b'\0'*3200)
        for segment in (audio,GroqAudioBatch((audio,))):
            with self.subTest(kind=type(segment).__name__):
                self.assertEqual(len(self.call(segment,128).events[0].text.split()),128)
                with self.assertRaisesRegex(GroqError,'^invalid_stt_response$'):self.call(segment,129)
    def test_both_external_entrypoints_revoke_and_discard_without_refresh(self):
        for method in ('external_credential','require_external_running'):
            with self.subTest(entrypoint=method):
                fixture=app_fixture.ExternalAppTests();self.addCleanup(fixture.doCleanups)
                access,factory,now=fixture.make();state=access.session.snapshot()
                identity=Identity(state.session_id,state.config_revision,state.context_revision,state.epoch,'queued')
                access.audio.start(identity);access.audio.put(AudioSegment('pending',0,b'\0'*3200),identity)
                self.assertEqual(access.audio.pending,1);discarded=access.audio.discarded
                authorization=access._auth['stt'];lifetime=access._cloud_lifetime
                cleanup=Mock();access._cleanup.append(cleanup);access.store.load=Mock(wraps=access.store.load)
                now[0]+=1801
                # No view(), authorization(), UI refresh or explicit poll here.
                with self.assertRaises(PolicyDenied):getattr(access,method)()
                self.assertEqual(access.audio.pending,0);self.assertEqual(access.audio.discarded,discarded+1)
                self.assertFalse(access._enabled);self.assertEqual(access._auth,{})
                self.assertTrue(access._consent_expired);self.assertTrue(lifetime.cancelled)
                self.assertEqual(access.notice,CONSENT_EXPIRED)
                self.assertTrue(access.session.snapshot().paused)
                self.assertIn((Consent,authorization.consent_id),access.policy._revoked)
                cleanup.assert_called_once();access.store.load.assert_not_called();factory.assert_not_called()
