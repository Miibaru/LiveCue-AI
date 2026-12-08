from dataclasses import replace
import importlib.util
import unittest
import json,time
from unittest.mock import patch

APP_AVAILABLE = all(importlib.util.find_spec(name) is not None for name in ('fastapi','websockets'))
if APP_AVAILABLE:
    from backend.livecue.api.tls_control_transport import TLSControlTransport, TLSControlDenied
    from backend.livecue.security.pairing import DeviceScope
    from backend.livecue.security.tls_memory import TLSVerificationDenied
    from synthetic_tls import SyntheticPKI, OPENSSL
    from tls_control_pair import TLSControlPair
    from websockets.frames import Frame, OP_BINARY
    import memory_asgi


@unittest.skipUnless(APP_AVAILABLE, 'Dedicated app environment required')
class TLSControlTransportTests(unittest.TestCase):
    def setUp(self):
        guard=patch('socket.socket',side_effect=AssertionError('memory_tls_must_not_open_socket'))
        guard.start();self.addCleanup(guard.stop)
    @classmethod
    def setUpClass(cls):
        if not OPENSSL.is_file():
            raise unittest.SkipTest('Existing certificate CLI unavailable')
        cls.pki = SyntheticPKI()

    @classmethod
    def tearDownClass(cls):
        cls.pki.close()
        if cls.pki.directory.exists():
            raise AssertionError('Temporary synthetic keys remain')

    def pair(self, **kwargs):
        pair = TLSControlPair(self.pki, **kwargs)
        self.addCleanup(pair.close)
        return pair

    def state_pair(self,enabled,**kwargs):
        from backend.livecue.application.synthetic_session_publication import SyntheticSessionStatePublisher
        from backend.livecue.application.session_state_v2 import CloudTransferSnapshot
        from backend.livecue.providers.contracts import Cancellation
        pair=self.pair(scopes=frozenset({DeviceScope.CONTROL,DeviceScope.RESULTS}),**kwargs)
        pair.endpoint.close()
        pub=SyntheticSessionStatePublisher(pair.session,pair.registry,synthetic_mode=True)
        pub.allow(user_confirmed=True);self.addCleanup(pub.close)
        lifetime=Cancellation(time.monotonic()+30,time.monotonic)
        def cloud(expected,cancellation,consume):return consume(CloudTransferSnapshot(False,0,lifetime))
        pair.endpoint=TLSControlTransport(pair.registry,pair.dispatcher,
            certificate=self.pki.directory/'server.pem',private_key=self.pki.directory/'server.key',
            hostname='livecue.synthetic.invalid',enabled=True,user_confirmed=True,
            publication=pub,session_state_v2=enabled,cloud_transfer=cloud)
        return pair

    def test_default_101_and_logs_are_exact_legacy_bytes(self):
        with patch('websockets.client.generate_key',return_value='dGhlIHNhbXBsZSBub25jZQ=='),\
                patch('websockets.server.email.utils.formatdate',return_value='Wed, 21 Oct 2026 00:00:00 GMT'),\
                patch('logging.Logger._log') as logs:
            pair=self.pair();binding=pair.authenticate()
            original=pair.endpoint._write_tls;plain=[]
            def capture(data):plain.append(data);return original(data)
            with patch.object(pair.endpoint,'_write_tls',side_effect=capture):
                pair.endpoint.send_asgi(binding,{'type':'websocket.accept'})
            self.assertEqual([v for v in plain if v.startswith(b'HTTP/')],[
                b'HTTP/1.1 101 Switching Protocols\r\nDate: Wed, 21 Oct 2026 00:00:00 GMT\r\n'
                b'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n'
                b'Sec-WebSocket-Protocol: livecue.control.v1\r\n\r\n'])
            self.assertEqual(logs.mock_calls,[])

    def test_state_version_announcement_and_selection_over_real_memory_tls_asgi(self):
        for enabled,choice,expected in ((False,None,1),(False,2,1),(True,None,1),(True,2,2),(True,3,1),(True,1,1)):
            with self.subTest(enabled=enabled,choice=choice):
                pair=self.state_pair(enabled);pair.authenticate();original=pair.endpoint._write_tls;plain=[]
                def capture(data):plain.append(data);return original(data)
                async def scenario(pair,task):
                    await pair.until(lambda:pair.observed_response and bool(pair.messages))
                    self.assertEqual(set(pair.messages[0]),{'type','protocol_version','connection_id','session_id'})
                    self.assertEqual(pair.messages[0]['protocol_version'],1)
                    headers=b''.join(data for data in plain if data.startswith(b'HTTP/'))
                    self.assertEqual(b'X-LiveCue-Session-State-Versions: 1,2\r\n' in headers,enabled)
                    payload={'events':['session.state']}
                    if choice is not None:payload['session_state_version']=choice
                    pair.client_send(json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=pair.messages[0]['connection_id'],
                        session_id=pair.messages[0]['session_id'],request_id='state-1',sequence=1,payload=payload)).encode())
                    await pair.until(lambda:any(m['type']=='session.state' for m in pair.messages))
                    row=next(m for m in pair.messages if m['type']=='session.state')
                    self.assertEqual(row['protocol_version'],expected);self.assertEqual(len(row),15 if expected==2 else 14)
                    if expected==2:self.assertIs(row['cloud_transfer'],False)
                    self.assertFalse(pair.session.snapshot().closed)
                with patch.object(pair.endpoint,'_write_tls',side_effect=capture),patch('logging.Logger._log') as logs:
                    memory_asgi.run(pair.run_app(scenario));self.assertEqual(logs.mock_calls,[])

    def test_v2_cannot_be_announced_before_worker_authorization_or_after_tls_auth_denial(self):
        pair=self.state_pair(True);binding=pair.authenticate();plain=[];original=pair.endpoint._write_tls
        def capture(data):plain.append(data);return original(data)
        with patch.object(pair.endpoint,'_write_tls',side_effect=capture):
            with self.assertRaises(TLSControlDenied):pair.endpoint.send_asgi(binding,{'type':'websocket.accept'})
        self.assertNotIn(b'X-LiveCue-Session-State-Versions',b''.join(plain))
        for kind in ('expired','revoked','host','token','pin'):
            with self.subTest(kind=kind):
                pair=self.state_pair(True,**({'client_pin':'0'*64} if kind=='pin' else {}))
                if kind=='expired':pair.clock[0]+=11
                if kind=='revoked':pair.registry.revoke_device(pair.credential.device_id,user_confirmed=True)
                def mutate(request):
                    if kind=='host':
                        del request.headers['Host'];request.headers['Host']='other.synthetic.invalid'
                    if kind=='token':
                        del request.headers['Authorization'];request.headers['Authorization']='Bearer '+'A'*43
                if kind=='pin':
                    with self.assertRaises(TLSVerificationDenied):pair.tls_handshake()
                else:
                    with self.assertRaises(TLSControlDenied):pair.authenticate(mutate if kind in ('host','token') else None)
                self.assertFalse(pair.endpoint.metadata()['worker_created'])

    def pairing_v2(self):
        from backend.livecue.security.network_pairing import PairingInbox
        pair=self.state_pair(True);pub=pair.endpoint._state_publication;cloud=pair.endpoint._cloud_transfer
        pair.endpoint.close();inbox=PairingInbox(pair.registry,clock=lambda:pair.clock[0])
        pair.endpoint=TLSControlTransport(pair.registry,pair.dispatcher,
            certificate=self.pki.directory/'server.pem',private_key=self.pki.directory/'server.key',
            hostname='livecue.synthetic.invalid',enabled=True,user_confirmed=True,pairing_inbox=inbox,
            publication=pub,session_state_v2=True,cloud_transfer=cloud)
        return pair

    def test_v2_control_denials_emit_exact_401_without_state_advertisement(self):
        for kind in ('token','expired','revoked'):
            with self.subTest(kind=kind):
                pair=self.pairing_v2();before=pair.session.snapshot();pair.tls_handshake()
                if kind=='expired':pair.clock[0]+=11
                if kind=='revoked':pair.registry.revoke_device(pair.credential.device_id,user_confirmed=True)
                def mutate(request):
                    if kind=='token':
                        del request.headers['Authorization'];request.headers['Authorization']='Bearer '+'A'*43
                plain=[];original=pair.endpoint._write_tls
                def capture(data):plain.append(data);return original(data)
                with patch.object(pair.endpoint,'_write_tls',side_effect=capture):pair.send_plain(pair.request_bytes(mutate))
                self.assertEqual(plain,[b'HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'])
                self.assertFalse(pair.endpoint.metadata()['worker_created']);self.assertEqual(pair.session.snapshot(),before)

    def test_v2_pair_upgrade_emits_exact_101_without_state_advertisement(self):
        from websockets.client import ClientProtocol
        from websockets.uri import parse_uri
        with patch('websockets.client.generate_key',return_value='dGhlIHNhbXBsZSBub25jZQ=='), \
                patch('websockets.server.email.utils.formatdate',return_value='Mon, 26 Oct 2026 00:00:00 GMT'):
            pair=self.pairing_v2();pair.registry.revoke_device(pair.credential.device_id,user_confirmed=True)
            pair.endpoint._pairing_inbox.open('10.200.0.49',48765,self.pki.fingerprint('server'))  # Inert metadata, no bind.
            pair.ws=ClientProtocol(parse_uri('wss://livecue.synthetic.invalid:8765/v1/pair'),subprotocols=['livecue.pair.v1'])
            pair.tls_handshake();plain=[];original=pair.endpoint._write_tls
            def capture(data):plain.append(data);return original(data)
            pair.ws.send_request(pair.ws.connect())
            with patch.object(pair.endpoint,'_write_tls',side_effect=capture):pair.send_plain(b''.join(pair.ws.data_to_send()))
        self.assertEqual(plain,[b'HTTP/1.1 101 Switching Protocols\r\nDate: Mon, 26 Oct 2026 00:00:00 GMT\r\n'
            b'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n'
            b'Sec-WebSocket-Protocol: livecue.pair.v1\r\n\r\n'])
        self.assertFalse(pair.endpoint.metadata()['worker_created'])

    def test_directional_card_send_boundaries_survive_tls_chunking(self):
        prefix=b'{"type":"synthetic.card","padding":"';suffix=b'"}'
        for text in (False,True):
            for size in (16385,65536,65537):
                with self.subTest(text=text,size=size):
                    pair=self.pair();binding=pair.authenticate()
                    pair.endpoint.send_asgi(binding,{'type':'websocket.accept'})
                    pair.transfer();pair.receive_client()
                    room=size-len(prefix)-len(suffix)
                    padding=(b'\xed\x95\x9c'*(room//3)+b'x'*(room%3)) if text else b'x'*room
                    payload=prefix+padding+suffix
                    message={'type':'websocket.send',('text' if text else 'bytes'):payload.decode() if text else payload}
                    if size>65536:
                        with self.assertRaises(TLSControlDenied):pair.endpoint.send_asgi(binding,message)
                        self.assertEqual(pair.endpoint.state,'failed')
                    else:
                        pair.endpoint.send_asgi(binding,message)
                        self.assertLessEqual(pair.endpoint._outgoing.pending,pair.endpoint.BUFFER_LIMIT)
                        pair.transfer();pair.receive_client()
                        self.assertEqual(pair.endpoint.state,'open')
                        self.assertEqual(len(pair.messages[-1]['padding'].encode('utf-8')),room)
                        self.assertIsNone(pair.ws.parser_exc)

    def test_inbound_oversize_still_generates_close_1009(self):
        pair=self.pair();binding=pair.authenticate()
        pair.endpoint.send_asgi(binding,{'type':'websocket.accept'})
        pair.transfer();pair.receive_client();protocol=pair.endpoint._protocol
        with self.assertRaises(TLSControlDenied):pair.client_send(b'x'*16385)
        self.assertEqual(protocol.close_sent.code,1009)
        self.assertEqual(pair.endpoint.state,'failed')

    def test_native_tls_auth_websocket_actual_asgi_resume_stop(self):
        pair = self.pair(); binding = pair.authenticate()
        self.assertFalse(binding.worker.metadata()['started'])
        async def scenario(pair, task):
            await pair.until(lambda:pair.observed_response and bool(pair.messages))
            self.assertEqual(pair.ws.subprotocol, TLSControlTransport.SUBPROTOCOL)
            old = pair.session.snapshot()
            pair.client_send(pair.wire(expected=old))
            await pair.until(lambda:any(m['type']=='control.outcome' for m in pair.messages))
            self.assertFalse(pair.session.snapshot().paused)
            pair.client_send(pair.wire('session.stop',sequence=2,request_id='synthetic-stop',expected=old))
            await pair.until(task.done)
            self.assertTrue(pair.session.snapshot().closed)
            outcomes = [m for m in pair.messages if m['type']=='control.outcome']
            self.assertEqual([m['status'] for m in outcomes], ['completed','completed'])
            self.assertTrue(all(m['historical'] for m in outcomes))
            self.assertFalse(pair.ciphertext_contains_token)
            self.assertNotIn(pair.credential.token, repr(pair.endpoint.metadata()))
            task.result()
        memory_asgi.run(pair.run_app(scenario))
        self.assertTrue(binding.worker.metadata()['cleanup_confirmed'])
        self.assertFalse(binding.worker.metadata()['running'])

    def test_plain_http_cannot_create_binding(self):
        pair = self.pair()
        pair.endpoint.feed_ciphertext(pair.request_bytes())
        with self.assertRaises(TLSControlDenied):pair.endpoint.step()
        self.assertFalse(pair.endpoint.metadata()['worker_created'])

    def test_wrong_client_pin_stops_before_token_transfer(self):
        pair = self.pair(client_pin='0'*64)
        with self.assertRaises(TLSVerificationDenied):pair.tls_handshake()
        self.assertFalse(pair.endpoint.metadata()['worker_created'])

    def test_server_certificate_rotation_requires_repairing(self):
        pair = self.pair(certificate='rotated')
        with self.assertRaises(TLSVerificationDenied):pair.tls_handshake()

    def test_registry_fingerprint_bound_to_served_certificate(self):
        pair = self.pair(grant_pin='0'*64)
        with self.assertRaises(TLSControlDenied):pair.authenticate()
        self.assertFalse(pair.endpoint.metadata()['worker_created'])

    def test_grant_requires_control_scope(self):
        pair = self.pair(scopes=frozenset({DeviceScope.RESULTS}))
        with self.assertRaises(TLSControlDenied):pair.authenticate()

    def test_expired_and_revoked_grants_rejected_before_worker(self):
        for kind in ('expired','revoked','lan_off'):
            pair = self.pair()
            if kind == 'expired':pair.clock[0] = 111.0
            elif kind == 'revoked':pair.registry.revoke_device('synthetic-android',user_confirmed=True)
            else:pair.registry.set_lan_permission(False,user_confirmed=True)
            with self.assertRaises(TLSControlDenied):pair.authenticate()
            self.assertFalse(pair.endpoint.metadata()['worker_created'])

    def test_request_path_origin_duplicate_header_and_claims_are_rejected(self):
        def set_path(r):r.path = '/v1/control?token=synthetic'
        mutations = [set_path,
            lambda r:r.headers.__setitem__('Origin','https://synthetic.invalid'),
            lambda r:r.headers.__setitem__('Authorization','Bearer '+'z'*43),
            lambda r:r.headers.__setitem__('X-LiveCue-Device-Id','other'),
            lambda r:r.headers.__setitem__('X-LiveCue-Server-Fingerprint','a'*64),
            lambda r:r.headers.__setitem__('X-Forwarded-Proto','wss')]
        for mutate in mutations:
            pair = self.pair()
            with self.assertRaises(TLSControlDenied):pair.authenticate(mutate)
            self.assertFalse(pair.endpoint.metadata()['worker_created'])

    def test_wrong_token_id_device_host_subprotocol_and_upgrade(self):
        def change(name,value):
            def mutate(r):del r.headers[name];r.headers[name]=value
            return mutate
        for name,value in [('Authorization','Bearer '+'z'*43),('X-LiveCue-Token-Id','0'*32),
                ('X-LiveCue-Device-Id','other-device'),('Host','other.synthetic.invalid:8765'),
                ('Sec-WebSocket-Protocol','other'),('Sec-WebSocket-Version','12')]:
            pair = self.pair()
            with self.assertRaises(TLSControlDenied):pair.authenticate(change(name,value))

    def test_bootstrap_replay_and_binding_copy_do_not_gain_scope(self):
        pair = self.pair(); binding = pair.authenticate()
        with self.assertRaises(TLSControlDenied):pair.endpoint.asgi_scope(replace(binding))
        pair2 = self.pair();pair2.authenticate()
        with self.assertRaises(TLSControlDenied):pair2.endpoint.take_binding()

    def test_revocation_after_tls_before_asgi_accept_is_denied(self):
        pair = self.pair(); binding = pair.authenticate()
        pair.registry.revoke_device('synthetic-android',user_confirmed=True)
        async def scenario(pair,task):
            await pair.until(task.done)
            self.assertFalse(pair.observed_response)
            self.assertTrue(pair.session.snapshot().paused)
        memory_asgi.run(pair.run_app(scenario))
        self.assertTrue(binding.worker.metadata()['cleanup_confirmed'])

    def test_revocation_after_upgrade_closes_actual_worker(self):
        pair = self.pair();binding=pair.authenticate()
        async def scenario(pair,task):
            await pair.until(lambda:pair.observed_response)
            pair.registry.revoke_device('synthetic-android',user_confirmed=True)
            await pair.until(task.done)
            self.assertTrue(pair.session.snapshot().paused)
        memory_asgi.run(pair.run_app(scenario))
        self.assertTrue(binding.worker.metadata()['permission_lost'])

    def test_bounded_http_and_early_pipelined_frame(self):
        for extra in (b'x'*8193, None):
            pair=self.pair();pair.tls_handshake()
            data=extra if extra is not None else pair.request_bytes()+b'early-frame'
            with self.assertRaises(TLSControlDenied):pair.send_plain(data)
            self.assertFalse(pair.endpoint.metadata()['worker_created'])

    def test_fragmented_json_reassembled_and_oversized_frame_denied(self):
        pair=self.pair();pair.authenticate()
        async def scenario(pair,task):
            await pair.until(lambda:bool(pair.messages))
            wire=pair.wire();pair.client_send(wire[:20],fin=False)
            pair.ws.send_continuation(wire[20:],fin=True)
            pair.send_plain(b''.join(pair.ws.data_to_send()))
            await pair.until(lambda:any(m['type']=='control.outcome' for m in pair.messages))
            self.assertFalse(pair.session.snapshot().paused)
            with self.assertRaises(TLSControlDenied):pair.client_send(b'x'*16385)
            await pair.until(task.done)
        memory_asgi.run(pair.run_app(scenario))

    def test_unmasked_frame_rejected_by_real_protocol_parser(self):
        pair=self.pair();pair.authenticate()
        async def scenario(pair,task):
            await pair.until(lambda:bool(pair.messages))
            wire=Frame(OP_BINARY,b'synthetic',fin=True).serialize(mask=False)
            with self.assertRaises(TLSControlDenied):pair.send_plain(wire)
            await pair.until(task.done)
            self.assertTrue(pair.session.snapshot().paused)
        memory_asgi.run(pair.run_app(scenario))

    def test_handshake_deadline_steps_and_cancellation(self):
        now=[1.0];pair=self.pair(endpoint_clock=lambda:now[0]);now[0]=4.0
        with self.assertRaises(TLSControlDenied):pair.endpoint.step()
        pair=self.pair(endpoint_clock=lambda:1.0)
        for _ in range(64):pair.endpoint.step()
        with self.assertRaises(TLSControlDenied):pair.endpoint.step()
        pair=self.pair();binding=pair.authenticate();pair.endpoint.close()
        self.assertTrue(binding.worker.metadata()['exited'])
        self.assertEqual(pair.endpoint.pop_asgi(binding)['type'],'websocket.disconnect')
        self.assertIsNone(pair.endpoint._native)

    def test_explicit_configuration_required_before_key_access(self):
        pair=self.pair()
        with patch.object(__import__('pathlib').Path,'read_text',side_effect=AssertionError):
            with self.assertRaises(TLSControlDenied):
                TLSControlTransport(pair.registry,pair.dispatcher,certificate='unused',private_key='unused',
                    hostname='livecue.synthetic.invalid')

    def test_plaintext_buffers_ciphertext_and_output_are_bounded(self):
        for data in (b'',b'x'*65537,bytearray(b'x')):
            pair=self.pair()
            with self.assertRaises(TLSControlDenied):pair.endpoint.feed_ciphertext(data)
        pair=self.pair()
        pair.endpoint.feed_ciphertext(b'x'*65536);pair.endpoint.feed_ciphertext(b'x'*65536)
        with self.assertRaises(TLSControlDenied):pair.endpoint.feed_ciphertext(b'x')
        pair=self.pair();pair.authenticate()
        async def scenario(pair,task):
            await pair.until(lambda:bool(pair.messages))
            # One synchronous burst cannot grow an unbounded ASGI receive queue.
            for _ in range(17):pair.ws.send_binary(b'synthetic')
            with self.assertRaises(TLSControlDenied):pair.send_plain(b''.join(pair.ws.data_to_send()))
            await pair.until(task.done)
            self.assertLessEqual(pair.endpoint.metadata()['event_count'],1)
        memory_asgi.run(pair.run_app(scenario))

    def test_native_ciphertext_tampering_cannot_create_credential_binding(self):
        pair=self.pair();pair.tls_handshake()
        pair.client.write_plaintext(pair.request_bytes())
        data=bytearray(pair.client.drain_ciphertext());data[-1]^=1
        pair.endpoint.feed_ciphertext(bytes(data))
        with self.assertRaises(TLSControlDenied):pair.endpoint.step()
        self.assertFalse(pair.endpoint.metadata()['worker_created'])

    def test_eof_discards_connection_without_stopping_shared_session(self):
        pair=self.pair();binding=pair.authenticate()
        async def scenario(pair,task):
            await pair.until(lambda:bool(pair.messages))
            with self.assertRaises(TLSControlDenied):pair.endpoint.transport_eof()
            await pair.until(task.done)
            self.assertFalse(pair.session.snapshot().closed)
        memory_asgi.run(pair.run_app(scenario))
        self.assertTrue(binding.worker.metadata()['cleanup_confirmed'])

    def test_credentials_removed_from_protocol_request_and_never_logged(self):
        pair=self.pair()
        logs=[]
        with patch('logging.Logger._log',side_effect=lambda *a,**k:logs.append(a)):
            pair.authenticate()
        self.assertFalse(logs)
        self.assertFalse(pair.endpoint._http)
        self.assertNotIn(pair.credential.token,repr(pair.binding))
        self.assertNotIn(pair.credential.token,repr(pair.endpoint.metadata()))

    def test_token_expiry_after_upgrade_denies_control_execution(self):
        pair=self.pair();binding=pair.authenticate()
        async def scenario(pair,task):
            await pair.until(lambda:bool(pair.messages))
            pair.clock[0]=111.0
            pair.client_send(pair.wire())
            await pair.until(task.done)
            self.assertTrue(pair.session.snapshot().paused)
            self.assertFalse(any(m.get('status')=='completed' for m in pair.messages))
        memory_asgi.run(pair.run_app(scenario))
        self.assertTrue(binding.worker.metadata()['permission_lost'])

    def test_second_tls_connection_with_same_token_cannot_replace_live_binding(self):
        pair=self.pair();pair.authenticate()
        other=self.pair()
        # Same genuine grant and dispatcher, different actual native TLS channel.
        other.endpoint.close();other.registry.close();other.session.stop()
        other.endpoint=TLSControlTransport(pair.registry,pair.dispatcher,
            certificate=self.pki.directory/'server.pem',private_key=self.pki.directory/'server.key',
            hostname='livecue.synthetic.invalid',enabled=True,user_confirmed=True)
        other.credential=pair.credential
        with self.assertRaises(TLSControlDenied):other.authenticate()
        self.assertEqual(pair.endpoint.state,'ready')
        self.assertFalse(other.endpoint.metadata()['worker_created'])


if __name__ == '__main__':unittest.main()
