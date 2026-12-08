"""13-0: socket-free continuity, push, admission and permission regressions."""
import asyncio,json,math,struct,time,unittest
from optional_dependency import require_dependencies
require_dependencies('websockets','fastapi','PySide6')
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch
import memory_asgi
import test_mobile_lan as fixtures
from test_local_session_runtime import until
from backend.livecue.application.api_control_worker import APIControlWorker
from backend.livecue.application.remote_control import OfflineControlDispatcher
from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio
from backend.livecue.security.device_messages import OfflineMessageGate,DeviceMessage,DeviceMessageKind,DeviceMessageDenied
from backend.livecue.providers.contracts import Cancellation


class ContinuousPhoneTests(unittest.TestCase):
    setUp=fixtures.MobileLocalPipelineTests.setUp
    cleanup=fixtures.MobileLocalPipelineTests.cleanup
    def test_three_segments_push_three_v7_cards_after_one_empty_subscription(self):
        clock=[100.];self.pipeline._clock=lambda:clock[0]
        worker=APIControlWorker(OfflineControlDispatcher(self.r.session,self.registry),self.gate,
            publication=self.pipeline.state_publisher(self.registry),review_publication=self.pipeline.publisher(self.registry),mobile_pipeline=self.pipeline)
        worker.start()
        def stop():worker.close();self.assertTrue(worker.wait_stopped(3))
        self.addCleanup(stop)
        n=0
        def send(kind,payload):
            nonlocal n
            n+=1
            wire=json.dumps(dict(protocol_version=1,type=kind,connection_id=self.lease.connection_id,session_id=self.gate._session_id,
                request_id='wire-'+str(n),sequence=n,payload=payload)).encode()
            ticket=worker.submit(wire);result=[]
            until(lambda:(result.append(worker.take(ticket)) or result[-1] is not None))
            self.assertEqual(result[-1].status,'completed')
        def state():
            send('results.subscribe',{'events':['session.state']})
            self.assertTrue(worker.request_state_delivery());until(lambda:worker.metadata()['state_ready'])
            return json.loads(worker.take_state_delivery().wire)
        observed=state()
        send('results.subscribe',{'events':['question.result']})
        self.assertFalse(worker.metadata()['review_pending'])
        initial=observed.copy();start=0
        for turn in range(3):
            # Keep the original context/epoch for ALL audio, just as an independent phone can.
            for i in range(16):
                n+=1
                pcm=struct.pack('<1600h',*(int(2000*math.sin(2*math.pi*440*j/16000)) if i<6 else 0 for j in range(1600)))
                frame=DeviceAudioFrame(self.lease.connection_id,initial['session_id'],'audio-'+str(n),'continuous',n,start,
                    initial['config_revision'],initial['context_revision'],initial['epoch'],pcm);start+=1600
                ticket=worker.submit(encode_device_audio(frame));result=[]
                until(lambda:(result.append(worker.take(ticket)) or result[-1] is not None))
                self.assertEqual(result[-1].status,'completed')
            until(lambda:self.pipeline.segments==turn+1)
            clock[0]+=10
            until(lambda:worker.metadata()['review_pending'])
            self.assertTrue(worker.request_review_delivery());until(lambda:worker.metadata()['review_ready'])
            card=json.loads(worker.take_review_delivery().wire)
            self.assertFalse(card['synthetic']);self.assertEqual(card['payload']['protocol_version'],7)
            self.assertTrue(all(e['origin']=='android_stt' for e in card['payload']['card']['transcript_evidence']))
            observed=state();self.assertGreater(observed['context_revision'],initial['context_revision'])
        self.assertEqual(self.pipeline.cards,3);self.assertEqual(self.pipeline.link.source.diagnostics()['gaps'],0)
        self.assertEqual(self.pipeline.link.source.status().state,'on')
    def test_gap_requires_new_stream_then_resynchronizes(self):
        source=self.pipeline.link.source;s=self.r.session.snapshot();source.start(user_started=True)
        f=DeviceAudioFrame(self.lease.connection_id,s.session_id,'one','old',1,0,s.config_revision,s.context_revision,s.epoch,b'\0'*3200)
        self.assertTrue(source.feed(f));self.assertFalse(source.feed(replace(f,sequence=3,start_sample=3200,request_id='gap')))
        self.assertFalse(source.feed(replace(f,sequence=4,start_sample=4800,request_id='old')))
        self.assertTrue(source.feed(replace(f,sequence=5,start_sample=6400,request_id='new',stream_id='new')))
        self.assertEqual(source.diagnostics()['gaps'],1);self.assertEqual(source.diagnostics()['queued_frames'],1)


class SustainedMessageTests(unittest.TestCase):
    def test_18000_messages_use_bounded_replay_window_and_controls_survive_cap(self):
        from backend.livecue.security.pairing import PairingRegistry,DeviceScope
        with patch('socket.socket',side_effect=AssertionError('no_socket')):
            registry=PairingRegistry();self.addCleanup(registry.close);registry.set_lan_permission(True,user_confirmed=True)
            offer=registry.open_window('a'*64,frozenset(DeviceScope),user_confirmed=True)
            pending=registry.request_pairing(offer.offer_id,offer.challenge,'synthetic',frozenset(DeviceScope),'a'*64)
            c=registry.approve(pending,user_confirmed=True,token_ttl=3600)
            lease=registry.open_connection(c.token_id,c.token,c.device_id,'a'*64)
            gate=OfflineMessageGate(registry,lease,'synthetic',continuous_audio=True);self.addCleanup(gate.close)
            token=Cancellation(time.monotonic()+30,time.monotonic)
            for n in range(1,20001):gate.record(DeviceMessage(lease.connection_id,'synthetic','r'+str(n),n,DeviceMessageKind.AUDIO,b''),token)
            self.assertLessEqual(len(gate._state.seen),8);self.assertEqual(gate.metadata()['recorded_count'],20000)
            gate.record(DeviceMessage(lease.connection_id,'synthetic','pause',20001,DeviceMessageKind.CONTROL,b''),token)
            with self.assertRaises(DeviceMessageDenied):gate.record(DeviceMessage(lease.connection_id,'synthetic','old',1,DeviceMessageKind.AUDIO,b''),token)
    def test_pre_auth_connections_do_not_occupy_authenticated_slot(self):
        from backend.livecue.api.mobile_lan_server import MobileLANServer
        from backend.livecue.application.mobile_probe_pipeline import MobileProbePipeline
        from backend.livecue.security.pairing import PairingRegistry
        from test_mobile_lan import config,interface
        from backend.livecue.api.mobile_link_server import ROOT
        p=MobileProbePipeline(enabled=True,user_confirmed=True);r=PairingRegistry();self.addCleanup(p.close);self.addCleanup(r.close)
        server=MobileLANServer(r,p,config=config(),certificate=ROOT/'.work/mobile-link/lan-fake/server.pem',private_key=ROOT/'.work/mobile-link/lan-fake/server.key',interfaces=lambda:(interface(),))
        async def scenario():
            release=asyncio.Event()
            async def serve(reader,writer):
                try:await release.wait()
                finally:server._preauth.discard(asyncio.current_task())
            with patch.object(server,'_serve',side_effect=serve):
                writers=[SimpleNamespace(close=Mock()) for _ in range(3)]
                for w in writers:server._connected(None,w)
                self.assertIsNone(server._active);self.assertEqual(len(server._preauth),2);writers[2].close.assert_called_once()
                release.set();await asyncio.gather(*server._tasks)
                self.assertFalse(server._preauth)
                server._connected(None,SimpleNamespace(close=Mock()));await asyncio.gather(*server._tasks)
        memory_asgi.run(scenario())


class ReviewedMemoryTLSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from synthetic_tls import SyntheticPKI
        cls.pki=SyntheticPKI()
    @classmethod
    def tearDownClass(cls):cls.pki.close()
    def pair(self,**kwargs):
        from tls_control_pair import TLSControlPair
        pair=TLSControlPair(self.pki,**kwargs);self.addCleanup(pair.close);return pair
    def setUp(self):
        guard=patch('socket.socket',side_effect=AssertionError('no_socket'));m=guard.start()
        self.addCleanup(guard.stop);self.addCleanup(m.assert_not_called)
    def test_optional_headers_are_ignored_without_extension_negotiation(self):
        p=self.pair()
        def mutate(request):
            for name,value in [('User-Agent','synthetic'),('Accept-Encoding','gzip'),('Sec-WebSocket-Extensions','permessage-deflate')]:request.headers[name]=value
        p.authenticate(mutate)
        self.assertNotIn('Sec-WebSocket-Extensions',p.endpoint._response.headers)
    def test_lan_bad_token_returns_empty_http_401_without_worker(self):
        from backend.livecue.api.tls_control_transport import TLSControlTransport
        from backend.livecue.security.network_pairing import PairingInbox
        p=self.pair();p.endpoint.close();before=p.session.snapshot()
        p.endpoint=TLSControlTransport(p.registry,p.dispatcher,certificate=self.pki.directory/'server.pem',private_key=self.pki.directory/'server.key',
            hostname='livecue.synthetic.invalid',enabled=True,user_confirmed=True,pairing_inbox=PairingInbox(p.registry))
        p.tls_handshake()
        def mutate(request):del request.headers['Authorization'];request.headers['Authorization']='Bearer '+'z'*43
        p.send_plain(p.request_bytes(mutate));plain=p.client.read_plaintext()
        self.assertTrue(plain.startswith(b'HTTP/1.1 401 Unauthorized'))
        self.assertTrue(plain.endswith(b'Content-Length: 0\r\nConnection: close\r\n\r\n'))
        self.assertFalse(p.endpoint.metadata()['worker_created']);self.assertEqual(p.session.snapshot(),before)
    def test_two_tls_records_are_drained_by_single_step(self):
        p=self.pair();p.authenticate()
        async def scenario(pair,task):
            await p.until(lambda:p.messages)
            first=p.wire(sequence=1,request_id='one');second=p.wire('session.pause',sequence=2,request_id='two')
            p.ws.send_binary(first);p.client.write_plaintext(b''.join(p.ws.data_to_send()))
            p.ws.send_binary(second);p.client.write_plaintext(b''.join(p.ws.data_to_send()))
            p.transfer();p.endpoint.step();p.transfer()
            await p.until(lambda:len([m for m in p.messages if m['type']=='control.outcome'])==2)
            self.assertEqual(len([m for m in p.messages if m['type']=='control.outcome']),2)
        memory_asgi.run(p.run_app(scenario))
    def test_revocation_before_101_also_returns_401(self):
        from backend.livecue.security.network_pairing import PairingInbox
        p=self.pair();p.endpoint._pairing_inbox=PairingInbox(p.registry);p.authenticate()
        p.registry.revoke_device(p.credential.device_id,user_confirmed=True)
        async def scenario(pair,task):
            await p.until(task.done)
            self.assertFalse(p.observed_response)
            self.assertEqual(p.ws.handshake_exc.response.status_code,401)
        memory_asgi.run(p.run_app(scenario))
    def test_server_ping_pong_and_missing_pong_deadline(self):
        from backend.livecue.api.tls_control_transport import TLSControlDenied
        clock=[100.];p=self.pair(endpoint_clock=lambda:clock[0]);p.authenticate()
        async def scenario(pair,task):
            await p.until(lambda:p.messages)
            clock[0]=115;p.endpoint.heartbeat();p.transfer();p.receive_client()
            self.assertIsNotNone(p.endpoint._ping_pending)
            pong=b''.join(p.ws.data_to_send());self.assertTrue(pong);p.send_plain(pong)
            self.assertIsNone(p.endpoint._ping_pending)
            clock[0]=130;p.endpoint.heartbeat();clock[0]=160
            with self.assertRaises(TLSControlDenied):p.endpoint.heartbeat()
        memory_asgi.run(p.run_app(scenario))
    def test_pending_gets_120_seconds_even_at_end_of_qr_window(self):
        from backend.livecue.security.network_pairing import PairingInbox,PairingExchange
        from backend.livecue.security.pairing_payload import parse
        p=self.pair();p.registry.revoke_device(p.credential.device_id,user_confirmed=True)
        inbox=PairingInbox(p.registry,clock=lambda:p.clock[0]);qr,_=inbox.open('10.200.0.49',48765,self.pki.fingerprint('server'))
        payload=parse(qr);p.clock[0]=159
        async def scenario():
            exchange=PairingExchange(inbox,self.pki.fingerprint('server'))
            try:
                exchange.submit(json.dumps(dict(type='pairing.request',offer_id=payload.offer_id,challenge=payload.secret,
                    device_id='synthetic',device_name='test',scopes=['control'])).encode())
                self.assertEqual(exchange.pending.expires_at,279)
                p.clock[0]=170;self.assertEqual(inbox.remaining(),0);self.assertIsNotNone(inbox.pending())
                inbox.decide(exchange.view.request_id,True)
                self.assertEqual((await exchange.result())['type'],'pairing.approved')
            finally:exchange.close()
        memory_asgi.run(scenario())
    def test_changed_leaf_revokes_existing_grant(self):
        from backend.livecue.security.pairing import PairingDenied,DeviceScope
        p=self.pair();c=p.credential;p.registry.bind_server_identity('b'*64)
        with self.assertRaises(PairingDenied):p.registry.check_access(c.token_id,c.token,c.device_id,DeviceScope.CONTROL,self.pki.fingerprint('server'))
