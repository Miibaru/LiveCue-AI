"""90: production admission/budgets with synthetic stores and fake sockets."""
import unittest,time
from unittest.mock import Mock,patch
import test_groq_external_app as app_fixture
import test_groq_live_http as http_fixture
from backend.livecue.application.groq_session import GroqSession
from backend.livecue.providers.groq_http import GroqHTTP,GroqError,HTTPReply
from backend.livecue.providers.groq_stt import GroqSTTProvider
from backend.livecue.providers.groq_llm import GroqLLMProvider
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.security.credentials import Secret,WindowsCredentialStore
from test_groq_session import FakeStore

class ExternalBoundaryTests(unittest.TestCase):
    def setUp(self):
        for name in ('socket.socket','socket.getaddrinfo'):
            guard=patch(name,side_effect=AssertionError('no real network'));guard.start();self.addCleanup(guard.stop)
        guard=patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('synthetic store only'))
        guard.start();self.addCleanup(guard.stop)
    def ready(self):
        f=app_fixture.ExternalAppTests();self.addCleanup(f.doCleanups)
        access,factory,now=f.make()
        for provider in (access.stt,access.llm):provider.transport.factory=GroqHTTP
        return f,access,now
    def token(self):return Cancellation(time.monotonic()+125,time.monotonic)
    def test_replaced_nonempty_stored_key_is_rejected_before_network(self):
        f,access,now=self.ready();access.store.secret=Secret('synthetic-different-key-90')
        with self.assertRaisesRegex(GroqError,'^credential_unavailable$'):f.send(access)
    def test_consent_expiring_during_credential_read_is_rechecked_before_network(self):
        f,access,now=self.ready();secret=access.store.secret
        def slow_read():now[0]+=1801;return secret
        access.store.load=Mock(side_effect=slow_read)
        with self.assertRaisesRegex(GroqError,'^credential_unavailable$'):f.send(access)
        access.store.load.assert_called_once();self.assertTrue(access.view().consent_expired)
    def test_app_stt_and_llm_forward_explicit_budgets_to_http(self):
        f,access,now=self.ready();seen=[]
        def capture(client,path,body,kind,cancellation,timeout,maximum):
            seen.append((path,timeout,maximum));return HTTPReply(200,{},b'{}')
        with patch.object(GroqHTTP,'_post',capture):
            access.stt.transport.post('/openai/v1/audio/transcriptions',b'fake','x',self.token())
            access.llm.transport.post('/openai/v1/chat/completions',b'fake','x',self.token())
        self.assertEqual(seen,[('/openai/v1/audio/transcriptions',2.,1000000),('/openai/v1/chat/completions',5.,1000000)])
    def test_file_deadline_stays_bounded_over_entire_accepted_duration_domain(self):
        # seconds <= 360 is itself an upper bound for seconds / 3. Removing
        # min(120, ...) alone is equivalent; assert both the domain and result.
        client=GroqHTTP();seen=[]
        def capture(path,body,kind,cancellation,timeout,maximum,**kwargs):seen.append(timeout)
        with patch.object(client,'_post',side_effect=capture) as post:
            for seconds in (0.01,45,60,180,359.99,360):
                client.post_file(b'fake','x',self.token(),seconds=seconds)
                self.assertEqual(seen[-1],min(120.,max(15.,seconds/3)))
                self.assertLessEqual(seen[-1],120)
            for seconds in (0,-1,360.001,720,float('nan'),float('inf'),True):
                with self.assertRaisesRegex(GroqError,'^invalid_file_duration$'):
                    client.post_file(b'fake','x',self.token(),seconds=seconds)
            self.assertEqual(post.call_count,6)
    def test_live_body_one_megabyte_accepted_and_one_byte_over_rejected(self):
        original=GroqHTTP.post
        def full_body(client,path,body,kind,cancellation):return original(client,path,b'x'*1000000,kind,cancellation)
        fixture=http_fixture.ExternalHTTPTests()
        with patch.object(GroqHTTP,'post',full_body):self.assertTrue(fixture.fake_call()['closed'])
        credential=Mock(return_value=Secret('synthetic-key-90'))
        client=GroqHTTP(external=True,credential=credential)
        for path in ('/openai/v1/audio/transcriptions','/openai/v1/chat/completions'):
            with self.assertRaisesRegex(GroqError,'^invalid_http_request$'):
                client.post(path,b'x'*1000001,'x',self.token())
        credential.assert_not_called()
    def test_external_mode_rejects_each_custom_provider_combination(self):
        for supplied in ({'stt':GroqSTTProvider()},{'llm':GroqLLMProvider()},
                         {'stt':GroqSTTProvider(),'llm':GroqLLMProvider()}):
            with self.subTest(providers=tuple(supplied)):
                with self.assertRaisesRegex(ValueError,'^external_custom_providers_denied$'):
                    GroqSession(store=FakeStore(),external_enabled=True,**supplied)
