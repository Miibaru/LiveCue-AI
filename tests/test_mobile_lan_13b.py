"""13b regressions: fake engines, memory TLS, offscreen UI; no sockets."""
import asyncio,json,tempfile,time,unittest
from optional_dependency import require_dependencies
require_dependencies('websockets','fastapi','PySide6')
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,AsyncMock,patch
import memory_asgi
import test_mobile_lan as fixtures
import test_mobile_lan_review as review_fixtures
from qt_lifecycle import application,dispose_dialog
from test_local_session_runtime import until
from backend.livecue.security.network_pairing import PairingInbox,PairingExchange
from backend.livecue.security.pairing import DeviceScope,PairingDenied
from backend.livecue.security.device_messages import DeviceMessageDenied
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.application.synthetic_review_publication import ReviewPublicationDenied

def token():return Cancellation(time.monotonic()+3,time.monotonic)

class Pairing13bTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=application()
    setUp=fixtures.NetworkPairingTests.setUp
    request=fixtures.NetworkPairingTests.request
    scenario=fixtures.NetworkPairingTests.scenario
    def test_c1_bidi_line_separator_and_unpaired_surrogate_are_rejected(self):
        for c in ('\x85','\u202e','\u2028','\u2029','\ud800','\udfff','\u200b'):
            async def run(e):
                with self.assertRaises(PairingDenied):e.submit(self.request(device_name='phone'+c))
            with self.subTest(code=ord(c)):self.scenario(run)
    def test_qr_close_after_request_and_after_qr_expiry_does_not_revoke(self):
        from PySide6.QtWidgets import QApplication
        from apps.windows.livecue_desktop.mobile_dialogs import PairingQRDialog
        for approve_first in (False,True):
            self.setUp()
            mode=SimpleNamespace(pairing=self.inbox,open_pairing=lambda:(self.inbox._qr,self.inbox._number))
            dialog=PairingQRDialog(mode)
            async def run(e):
                e.submit(self.request());self.now+=61
                if approve_first:self.inbox.decide(e.view.request_id,True);dialog.tick()
                else:dialog.reject();self.inbox.decide(e.view.request_id,True)
                row=await e.result();self.assertEqual(row['type'],'pairing.approved')
                self.registry.check_access(row['token_id'],row['token'],row['device_id'],DeviceScope.CONTROL,'a'*64)
                self.assertTrue(dialog.picture.pixmap().isNull());e.delivered=True
            try:self.scenario(run)
            finally:dispose_dialog(dialog)

class TLS13bTests(unittest.TestCase):
    setUpClass=classmethod(review_fixtures.ReviewedMemoryTLSTests.setUpClass.__func__)
    tearDownClass=classmethod(review_fixtures.ReviewedMemoryTLSTests.tearDownClass.__func__)
    setUp=review_fixtures.ReviewedMemoryTLSTests.setUp
    pair=review_fixtures.ReviewedMemoryTLSTests.pair
    def test_valid_reconnection_replaces_old_lease_and_keeps_token(self):
        from backend.livecue.api.tls_control_transport import TLSControlTransport
        p=self.pair();p.endpoint._pairing_inbox=PairingInbox(p.registry);p.authenticate()
        old=p.endpoint
        q=self.pair();q.endpoint.close();q.registry.close()
        q.registry=p.registry;q.dispatcher=p.dispatcher;q.credential=p.credential
        q.endpoint=TLSControlTransport(p.registry,p.dispatcher,certificate=self.pki.directory/'server.pem',private_key=self.pki.directory/'server.key',
            hostname='livecue.synthetic.invalid',enabled=True,user_confirmed=True,pairing_inbox=PairingInbox(p.registry))
        q.authenticate();self.assertEqual(q.endpoint.state,'ready')
        with self.assertRaises(DeviceMessageDenied):old._gate.with_current_access(DeviceScope.CONTROL,token(),lambda d,g:g())
        c=p.credential;p.registry.check_access(c.token_id,c.token,c.device_id,DeviceScope.CONTROL,self.pki.fingerprint('server'))
    def test_worker_failure_is_503_not_401(self):
        p=self.pair();p.endpoint._pairing_inbox=PairingInbox(p.registry);p.tls_handshake()
        with patch('backend.livecue.api.tls_control_transport.APIControlWorker',side_effect=RuntimeError('fake')):
            p.send_plain(p.request_bytes())
        self.assertTrue(p.client.read_plaintext().startswith(b'HTTP/1.1 503 '))
    def test_only_pongs_keep_open_for_60_seconds_then_missing_pong_closes(self):
        from backend.livecue.api.tls_control_transport import TLSControlDenied
        clock=[100.];p=self.pair(endpoint_clock=lambda:clock[0]);p.authenticate()
        async def run(pair,task):
            await p.until(lambda:p.messages)
            for t in (115,130,145,160):
                clock[0]=t;p.endpoint.heartbeat();p.transfer();p.receive_client()
                self.assertIsNotNone(p.endpoint._ping_pending)
                p.send_plain(b''.join(p.ws.data_to_send()));self.assertIsNone(p.endpoint._ping_pending)
                self.assertEqual(p.endpoint.state,'open')
            clock[0]=175;p.endpoint.heartbeat();clock[0]=204.9;p.endpoint.heartbeat()
            clock[0]=205
            with self.assertRaises(TLSControlDenied):p.endpoint.heartbeat()
        memory_asgi.run(p.run_app(run))

class Phone13bTests(unittest.TestCase):
    setUp=fixtures.MobileLocalPipelineTests.setUp
    cleanup=fixtures.MobileLocalPipelineTests.cleanup
    feed=fixtures.MobileLocalPipelineTests.feed
    def worker(self):
        from backend.livecue.application.api_control_worker import APIControlWorker
        from backend.livecue.application.remote_control import OfflineControlDispatcher
        return APIControlWorker(OfflineControlDispatcher(self.r.session,self.registry),self.gate,
            review_publication=self.pipeline.publisher(self.registry),mobile_pipeline=self.pipeline)
    def subscribe(self,p):
        # Fresh fixture: audio feed uses 1..16, subscription uses 17.
        wire=json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=self.lease.connection_id,
            session_id=self.r.session.snapshot().session_id,request_id='subscription',sequence=17,payload={'events':['question.result']})).encode()
        return self.pool.submit(p.subscribe,self.gate,wire,token()).result(2)
    def test_publisher_failure_and_permission_loss_are_distinct(self):
        worker=self.worker();self.addCleanup(worker.close);worker._subscription_ticket=object()
        with patch.object(worker._review_publication,'prepare_push',side_effect=ReviewPublicationDenied()):worker._prepare_review_push()
        self.assertTrue(worker.metadata()['review_failed']);self.assertFalse(worker.metadata()['permission_lost'])
        worker=self.worker();self.addCleanup(worker.close);worker._subscription_ticket=object()
        self.registry.revoke_device('synthetic-python',user_confirmed=True);worker._prepare_review_push()
        self.assertTrue(worker.metadata()['permission_lost']);self.assertFalse(worker.metadata()['review_failed'])
    def test_publisher_failure_closes_memory_asgi_with_1008(self):
        from backend.livecue.api.control_app import create_control_app
        worker=self.worker();self.addCleanup(worker.close)
        wire=json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=self.lease.connection_id,
            session_id=self.r.session.snapshot().session_id,request_id='subscription',sequence=1,payload={'events':['question.result']})).encode()
        async def run():
            app=create_control_app(worker,enabled=True,user_confirmed=True);life=await memory_asgi.startup(app)
            channel=memory_asgi.ASGISession(app,memory_asgi.websocket_scope(worker.capability))
            try:
                await channel.put({'type':'websocket.connect'});self.assertEqual((await channel.get())['type'],'websocket.accept')
                with patch.object(worker._review_publication,'prepare_push',side_effect=ReviewPublicationDenied()):
                    await channel.put({'type':'websocket.receive','bytes':wire})
                    for _ in range(4):
                        row=await channel.get()
                        if row['type']=='websocket.close':break
                    self.assertEqual((row['type'],row['code']),('websocket.close',1008));await channel.finished()
            finally:await memory_asgi.shutdown(life)
        memory_asgi.run(run());self.assertTrue(worker.wait_stopped(3))
    def test_followup_transcript_keeps_completed_card_but_pause_discards(self):
        from backend.livecue.providers.contracts import TranscriptEvent
        self.feed();until(lambda:self.pipeline.cards==1)
        p=self.pipeline.publisher(self.registry);self.addCleanup(p.close);self.subscribe(p)
        handle=self.pool.submit(p.prepare_push,token()).result(2)
        # Exercise the real owned confirmed-STT handoff, not a manual context edit.
        from backend.livecue.providers.contracts import AudioSegment
        segment=AudioSegment('followup',16000,b'\0\1'*32000)
        def confirm():
            t=self.pipeline.bridge.begin('followup',segment,self.r.session.snapshot(),user_confirmed=True)
            return self.pipeline.bridge.consume(t,token())
        self.assertEqual(self.pool.submit(confirm).result(2).disposition,'confirmed')
        wire=self.pool.submit(p.release,handle,p._token).result(2)
        self.assertEqual(json.loads(wire)['payload']['protocol_version'],7)
        self.assertLess(json.loads(wire)['payload']['identity']['context_revision'],self.r.session.snapshot().context_revision)
        self.assertLessEqual(len(self.r.flow._completed_cards),8)
        self.r.session.pause()
        self.assertIsNone(self.pool.submit(self.r.flow._take_completed_mobile_card).result(2))
    def test_phone_uses_mode_toggle_difficulty_debounce_and_minimum_interval(self):
        clock=[100.];self.pipeline._clock=lambda:clock[0]
        self.r.set_generation_options('interview','hard',True)
        self.feed();until(lambda:self.pipeline.segments==1)
        clock[0]+=2;time.sleep(.1);self.assertEqual(self.pipeline.cards,0)
        self.r.set_generation_options('presentation','hard',False);time.sleep(.1);self.assertEqual(self.pipeline.cards,0)
        self.r.set_generation_options('presentation','hard',True)
        until(lambda:self.pipeline.cards==1)
        self.assertEqual(self.r.flow._tickets[next(iter(self.r.flow._tickets))].difficulty,'hard')
        self.pipeline.auto.observe(('next',1),'합성 다음 발언입니다',clock[0])
        clock[0]+=2;self.pipeline._generate_pending();self.assertEqual(self.pipeline.cards,1)
        self.assertEqual(self.pipeline.auto.reason,'rate_limited')
    def test_completed_fifo_keeps_order_and_options_change_blocks_prepared_card(self):
        self.feed();until(lambda:self.pipeline.cards==1)
        def generate():
            ticket=self.r.flow.prepare('second-completed','후속 질문',difficulty='hard')
            return self.r.flow.run(ticket,token())
        self.assertEqual(self.pool.submit(generate).result(2).status,'completed')
        self.assertEqual(len(self.r.flow._completed_cards),2)
        p=self.pipeline.publisher(self.registry);self.addCleanup(p.close);self.subscribe(p)
        def deliver():
            t=token();handle=p.prepare_push(t);return json.loads(p.release(handle,t))
        first=self.pool.submit(deliver).result(2)
        self.assertNotEqual(first['payload']['identity']['request_id'],'second-completed')
        handle=self.pool.submit(p.prepare_push,token()).result(2)
        self.r.set_generation_options('interview','hard',False)
        with self.assertRaises(ReviewPublicationDenied):self.pool.submit(p.release,handle,p._token).result(2)
    def test_completed_queue_caps_at_eight_and_pause_blocks_already_prepared(self):
        self.feed();until(lambda:self.pipeline.cards==1)
        def generate(n):
            ticket=self.r.flow.prepare('queued-'+str(n),'후속 질문',difficulty='easy')
            return self.r.flow.run(ticket,token())
        for n in range(7):self.assertEqual(self.pool.submit(generate,n).result(2).status,'completed')
        self.assertEqual(len(self.r.flow._completed_cards),8)
        self.assertEqual(self.pool.submit(generate,8).result(2).status,'discarded')
        self.assertEqual(len(self.r.flow._completed_cards),8)
        p=self.pipeline.publisher(self.registry);self.addCleanup(p.close);self.subscribe(p)
        handle=self.pool.submit(p.prepare_push,token()).result(2);self.r.session.pause()
        with self.assertRaises(ReviewPublicationDenied):self.pool.submit(p.release,handle,p._token).result(2)

class ServerPolicy13bTests(unittest.TestCase):
    def make(self,interfaces):
        from backend.livecue.api.mobile_lan_server import MobileLANServer
        from backend.livecue.api.mobile_link_server import ROOT
        from backend.livecue.application.mobile_probe_pipeline import MobileProbePipeline
        from backend.livecue.security.pairing import PairingRegistry
        r=PairingRegistry();p=MobileProbePipeline(enabled=True,user_confirmed=True)
        self.addCleanup(p.close);self.addCleanup(r.close)
        return MobileLANServer(r,p,config=fixtures.config(),certificate=ROOT/'.work/mobile-link/lan-fake/server.pem',
            private_key=ROOT/'.work/mobile-link/lan-fake/server.key',interfaces=interfaces)
    def test_network_query_retries_once_and_public_profile_never_retries(self):
        query=Mock(side_effect=[ValueError('network_query_failed'),(fixtures.interface(),)])
        server=self.make(query)
        self.assertTrue(memory_asgi.run(server._recheck_profile()));self.assertEqual(query.call_count,2)
        query=Mock(side_effect=ValueError('network_query_failed'));server=self.make(query)
        self.assertFalse(memory_asgi.run(server._recheck_profile()));self.assertEqual(query.call_count,2)
        query=Mock(return_value=(fixtures.interface('Public'),));server=self.make(query)
        self.assertFalse(memory_asgi.run(server._recheck_profile()));self.assertEqual(query.call_count,1)
    def test_authenticated_read_timeout_leaves_heartbeat_in_charge(self):
        server=self.make(lambda:(fixtures.interface(),))
        self.assertEqual(server._read_timeout(SimpleNamespace(state='open'),object()),60)
        self.assertEqual(server._read_timeout(SimpleNamespace(state='http'),None),3)
    def test_promoted_reconnection_closes_old_transport_before_taking_slot(self):
        server=self.make(lambda:(fixtures.interface(),))
        async def run():
            old=asyncio.create_task(asyncio.Event().wait());await asyncio.sleep(0)
            previous=SimpleNamespace(close=Mock());current=SimpleNamespace(close=Mock())
            owner=asyncio.current_task();server._active=old;server._writer=previous;server._preauth.add(owner)
            await server._promote_control(owner,current)
            previous.close.assert_called_once();self.assertIs(server._active,owner);self.assertFalse(server._preauth)
            await asyncio.gather(old,return_exceptions=True);self.assertTrue(old.cancelled())
            server._active=None;server._writer=None
        memory_asgi.run(run())
    def test_pending_pairing_uses_separate_single_slot(self):
        server=self.make(lambda:(fixtures.interface(),))
        class Endpoint:
            def __init__(self,*a,**kw):
                self.state='pairing';self._pairing_exchange=SimpleNamespace(seen=False)
            def feed_ciphertext(self,data):self._pairing_exchange.seen=True
            def step(self):pass
            def drain_ciphertext(self):return b''
            async def finish_pairing(self,flush):await asyncio.Event().wait()
            def close(self):pass
        async def run():
            reader=Mock();reader.read=AsyncMock(side_effect=[b'request',asyncio.CancelledError()])
            writer=SimpleNamespace(write=Mock(),drain=AsyncMock(),close=Mock(),wait_closed=AsyncMock())
            blocked=asyncio.Event()
            async def read(n):
                if not blocked.is_set():blocked.set();return b'request'
                await asyncio.Event().wait()
            reader.read=read
            with patch('backend.livecue.api.mobile_link_server.TLSControlTransport',Endpoint):
                server._connected(reader,writer)
                for _ in range(8):await asyncio.sleep(0)
                self.assertEqual(len(server._preauth),0);self.assertIsNotNone(server._pairing_active)
                self.assertEqual(len(server._tasks),1)
                await server.close();self.assertIsNone(server._pairing_active)
        memory_asgi.run(run())

    def test_expired_and_other_ip_certificate_directories_are_safely_removed(self):
        import backend.livecue.api.mobile_certificates as certificates
        from datetime import datetime,timezone
        def stamp(t):return time.strftime('%b %d %H:%M:%S %Y GMT',time.gmtime(t))
        with tempfile.TemporaryDirectory() as root:
            base=Path(root)/'.work/mobile-link';base.mkdir(parents=True)
            for name in ('lan-1-old','lan-2-other','lan-3-valid'):
                folder=base/name;folder.mkdir();(folder/'server.pem').write_text('fake')
                (folder/'server.key').write_bytes(certificates.ENCRYPTED_HEADER+b'\nfake')
            now=time.time()
            def decode(path):
                expired='old' in path.parent.name
                return dict(subjectAltName=(('IP Address','10.200.0.50' if 'other' in path.parent.name else fixtures.IP),),
                    notBefore=stamp(now-86400),notAfter=stamp(now-1 if expired else now+86400))
            cleanup=certificates.cleanup_certificate_directory
            with patch.object(certificates,'ROOT',Path(root)),patch.object(certificates,'decode_loopback_certificate',side_effect=decode),\
                    patch.object(certificates,'cleanup_certificate_directory',side_effect=lambda p:cleanup(p,root=root)),\
                    patch.object(certificates,'load_lan_key_password',return_value=b'synthetic'),\
                    patch.object(certificates,'_check_key_pair'),\
                    patch.object(certificates.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=b'ASN1 OID: prime256v1')) as openssl:
                cert,key=certificates.provision_lan_certificate(fixtures.IP)
            self.assertEqual(cert.parent.name,'lan-3-valid');self.assertEqual(openssl.call_count,1)
            self.assertEqual([p.name for p in base.iterdir()],['lan-3-valid'])

class PCInput13bTests(unittest.TestCase):
    def test_mobile_connection_with_pc_input_keeps_capture_and_rejects_phone_audio(self):
        from offline_capture_fixtures import compose_fake
        from backend.livecue.application.mobile_local_pipeline import MobileLocalPipeline
        with patch('socket.socket',side_effect=AssertionError('no_socket')),patch('subprocess.Popen',side_effect=AssertionError('no_sdk')):
            c,r=compose_fake();r.start();until(lambda:r.read().ready)
            r.session.resume();r.listen(user_started=True)
            with self.assertRaises(ValueError):MobileLocalPipeline(r,c._generation.service._interview,enabled=True,user_confirmed=True,input_source='phone')
            self.assertFalse(r.flow._capture_mobile_cards)
            pipeline=MobileLocalPipeline(r,c._generation.service._interview,enabled=True,user_confirmed=True,input_source='pc')
            try:
                until(lambda:r.read().speech)
                self.assertFalse(r.mobile_input);self.assertEqual(r.read().speech[0].origin,'local_stt')
                from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio
                s=r.session.snapshot()
                frame=DeviceAudioFrame('a'*32,s.session_id,'phone-audio','stream',1,0,s.config_revision,s.context_revision,s.epoch,b'\0'*3200)
                with self.assertRaisesRegex(ValueError,'audio_not_running'):pipeline._admit(None,encode_device_audio(frame),token())
                # A connection drop/disable does not stop the independent PC session.
                pipeline.disconnected();self.assertFalse(r.session.snapshot().paused)
                pipeline.close();self.assertFalse(r.mobile_input);self.assertTrue(r.read().ready)
            finally:
                if not pipeline._closed:pipeline.close()
                r.shutdown();self.assertTrue(r.wait_closed(3));c._generation.service._interview.close()
