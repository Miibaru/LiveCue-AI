"""89: fake credentials and fake clients only; never read Windows keys."""
import unittest,time
from unittest.mock import Mock,patch
from backend.livecue.application.groq_session import GroqSession
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.security.policy import PolicyDenied
from backend.livecue.security.credentials import CredentialError
from test_groq_session import FakeStore,SYNTHETIC_KEY

class ExternalAppTests(unittest.TestCase):
    def setUp(self):
        for name in ('socket.socket','socket.getaddrinfo','sounddevice.RawInputStream'):
            p=patch(name,side_effect=AssertionError('fake only'));p.start();self.addCleanup(p.stop)
    def make(self,missing=None):
        now=[100.];access=GroqSession(store=FakeStore(),external_enabled=True,clock=lambda:now[0]);self.addCleanup(access.close)
        factory=Mock();factory.return_value.post.return_value='fake'
        for provider in (access.stt,access.llm):provider.transport.factory=factory
        if missing!='key':access.register_key(SYNTHETIC_KEY)
        if missing not in ('key','consent','free','zdr'):
            access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True)
        elif missing!='key':
            with self.assertRaises(PolicyDenied):
                access.enable(user_confirmed=missing!='consent',free_confirmed=missing!='free',zdr_confirmed=missing!='zdr')
        if missing!='start':access.session.resume()
        return access,factory,now
    def send(self,access):return access.stt.transport.post('/openai/v1/audio/transcriptions',b'fake','x',Cancellation(time.monotonic()+1,time.monotonic))
    def test_each_missing_condition_creates_zero_external_clients(self):
        for missing in ('key','consent','free','zdr','start'):
            with self.subTest(missing=missing):
                access,factory,now=self.make(missing)
                with self.assertRaises(PolicyDenied):self.send(access)
                factory.assert_not_called()
    def test_ready_uses_verified_default_host_and_credential_callback_without_repr_leak(self):
        access,factory,now=self.make();self.assertEqual(self.send(access),'fake')
        options=factory.call_args.kwargs;self.assertEqual(set(options),{'external','credential','timeout'});self.assertTrue(options['external'])
        self.assertEqual(options['timeout'],2.)
        self.assertEqual(options['credential']()._value,SYNTHETIC_KEY)
        self.assertNotIn(SYNTHETIC_KEY,repr(access.stt.transport));self.assertNotIn(SYNTHETIC_KEY,repr(options['credential']))
        access.store.delete()
        with self.assertRaises(CredentialError) as caught:options['credential']()
        self.assertNotIn(SYNTHETIC_KEY,str(caught.exception))
    def test_expiry_stop_and_window_close_close_active_clients(self):
        for action in ('expiry','stop','close'):
            access,factory,now=self.make();self.send(access);client=factory.return_value
            if action=='expiry':now[0]+=1801;access.poll_consent()
            elif action=='stop':access.interrupt();access.session.stop()
            else:access.close()
            client.close.assert_called()
            with self.assertRaises(PolicyDenied):self.send(access)
    def test_file_route_and_off_wait_transmitting_states(self):
        access,factory,now=self.make('start');self.assertEqual(access.external_status(),'대기')
        access.session.resume()
        factory.return_value.post.side_effect=lambda *args:self.assertEqual(access.external_status(),'전송 중')
        self.send(access);self.assertEqual(access.external_status(),'대기')
        access.stt.transport.post_file(b'fake','x',Cancellation(time.monotonic()+1,time.monotonic),seconds=360)
        factory.return_value.post_file.assert_called_once();access.revoke();self.assertEqual(access.external_status(),'꺼짐')
    def test_external_mode_cannot_target_loopback_or_another_host(self):
        from backend.livecue.providers.groq_http import GroqHTTP,GroqError
        for host in ('http://127.0.0.1','https://127.0.0.1','https://other.invalid'):
            with self.assertRaises(GroqError):GroqHTTP(host,external=True)
    def test_credential_failure_has_no_key_in_logs_exception_or_traceback(self):
        import traceback
        from backend.livecue.providers.groq_http import GroqHTTP,GroqError
        access,factory,now=self.make();access.stt.transport.factory=GroqHTTP
        access.store.load=Mock(side_effect=RuntimeError(SYNTHETIC_KEY))
        with self.assertNoLogs():
            try:self.send(access)
            except GroqError as error:
                rendered=''.join(traceback.format_exception(error))
                self.assertNotIn(SYNTHETIC_KEY,rendered)
                self.assertEqual(str(error),'credential_unavailable')
            else:self.fail('credential error must reject before DNS/socket')
