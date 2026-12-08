"""Pairing endpoint over native TLS buffers only; synthetic PKI never hits a socket."""
import asyncio,json,logging,unittest
from optional_dependency import require_dependencies
require_dependencies('websockets','fastapi')
from unittest.mock import patch
from websockets.client import ClientProtocol
from websockets.uri import parse_uri
from synthetic_tls import SyntheticPKI
from tls_control_pair import TLSControlPair
from backend.livecue.api.tls_control_transport import TLSControlTransport,TLSControlDenied
from backend.livecue.security.network_pairing import PairingInbox
from backend.livecue.security.pairing_payload import parse
import memory_asgi

class NetworkPairingTLSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.pki=SyntheticPKI()
    @classmethod
    def tearDownClass(cls):cls.pki.close()
    def setUp(self):
        guard=patch('socket.socket',side_effect=AssertionError('no_socket'));mock=guard.start()
        self.addCleanup(guard.stop);self.addCleanup(mock.assert_not_called)
    def pair(self):
        p=TLSControlPair(self.pki);self.addCleanup(p.close);p.endpoint.close()
        p.registry.revoke_device(p.credential.device_id,user_confirmed=True)
        inbox=PairingInbox(p.registry,clock=lambda:p.clock[0])
        qr,_=inbox.open('10.200.0.49',48765,self.pki.fingerprint('server'));payload=parse(qr)
        p.endpoint=TLSControlTransport(p.registry,p.dispatcher,certificate=self.pki.directory/'server.pem',private_key=self.pki.directory/'server.key',
            hostname='livecue.synthetic.invalid',enabled=True,user_confirmed=True,pairing_inbox=inbox)
        quiet=logging.Logger('silent-pairing');quiet.disabled=True
        p.ws=ClientProtocol(parse_uri('wss://livecue.synthetic.invalid:8765/v1/pair'),subprotocols=['livecue.pair.v1'],logger=quiet)
        request=json.dumps(dict(type='pairing.request',offer_id=payload.offer_id,challenge=payload.secret,device_id='synthetic-python',
            device_name='<b>Synthetic</b>',scopes=['control','audio','results'])).encode()
        return p,inbox,request
    def test_real_tls_pairing_waits_for_local_approval_and_delivers_on_same_channel(self):
        p,inbox,request=self.pair();before=p.session.snapshot()
        async def scenario():
            p.tls_handshake();p.ws.send_request(p.ws.connect());p.send_plain(b''.join(p.ws.data_to_send()));p.receive_client()
            self.assertTrue(p.observed_response);self.assertFalse(p.messages)
            p.client_send(request)
            async def flush():p.transfer();p.receive_client()
            task=asyncio.create_task(p.endpoint.finish_pairing(flush));await asyncio.sleep(0)
            self.assertFalse(p.messages);inbox.decide(inbox.pending().request_id,True);await task
            self.assertEqual([m['type'] for m in p.messages],['pairing.approved'])
            self.assertEqual(p.session.snapshot(),before)
        memory_asgi.run(scenario())
    def test_second_pairing_message_closes_without_token(self):
        p,inbox,request=self.pair();before=p.session.snapshot()
        async def scenario():
            p.tls_handshake();p.ws.send_request(p.ws.connect());p.send_plain(b''.join(p.ws.data_to_send()));p.receive_client();p.client_send(request)
            with self.assertRaises(TLSControlDenied):p.client_send(request)
            self.assertFalse(p.messages);self.assertEqual(p.session.snapshot(),before);self.assertFalse(inbox.devices())
        memory_asgi.run(scenario())
    def test_pairing_message_on_control_channel_is_denied_without_session_change(self):
        p=TLSControlPair(self.pki);self.addCleanup(p.close);p.authenticate();before=p.session.snapshot()
        async def scenario(pair,task):
            await pair.until(lambda:pair.messages)
            pair.client_send(b'{"type":"pairing.request"}')
            await pair.until(lambda:task.done())
            self.assertEqual(pair.session.snapshot(),before)
        memory_asgi.run(p.run_app(scenario))
