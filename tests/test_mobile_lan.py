"""A-3b policy/approval/local inference with fake providers and no sockets."""
import asyncio,json,math,os,struct,tempfile,time,unittest
from optional_dependency import require_dependencies
require_dependencies('websockets','fastapi','PySide6')
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch
os.environ['QT_QPA_PLATFORM']='offscreen'
import memory_asgi
from backend.livecue.security.lan_policy import LANConfig,LANInterface,private_ipv4,require_private,firewall_notice
from backend.livecue.security.network_pairing import PairingInbox,PairingExchange,PendingDeviceView
from backend.livecue.security.pairing import PairingRegistry,DeviceScope,PairingDenied
from backend.livecue.security.pairing_payload import parse
from backend.livecue.api.mobile_lan_server import MobileLANServer
from backend.livecue.api.mobile_link_server import ROOT
from backend.livecue.application.mobile_probe_pipeline import MobileProbePipeline
from backend.livecue.application.mobile_local_pipeline import MobileLocalPipeline
from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.providers.contracts import Cancellation

IP='10.200.0.49'
def config(**kw):return LANConfig(**(dict(address=IP,interface_index=4,enabled=True,user_confirmed=True)|kw))
def interface(profile='Private',ip=IP):return LANInterface(4,ip,'Synthetic Wi-Fi',profile)

class LANPolicyTests(unittest.TestCase):
    def setUp(self):
        guard=patch('socket.socket',side_effect=AssertionError('no_socket'));m=guard.start()
        self.addCleanup(guard.stop);self.addCleanup(m.assert_not_called)
    def test_only_three_canonical_private_ipv4_ranges(self):
        for value in ('10.1.2.3','172.16.0.1','172.31.255.254',IP):self.assertEqual(private_ipv4(value),value)
        for value in ('0.0.0.0','::1','::','127.0.0.1','8.8.8.8','172.15.0.1','172.32.0.1','169.254.1.1','localhost','10.200.000.49','10.200.0.49%4'):
            with self.subTest(value=value),self.assertRaises(ValueError):private_ipv4(value)
    def test_profile_missing_ambiguous_public_domain_and_unknown_are_denied(self):
        require_private(config(),(interface(),))
        for rows in ((),(interface(),interface()),(interface('Public'),),(interface('DomainAuthenticated'),),
                     (interface('Unknown'),),(interface(ip='10.200.0.50'),),None):
            with self.subTest(rows=rows),self.assertRaises(ValueError):require_private(config(),rows)
    def test_flags_port_and_deadline_fail_closed(self):
        for changes in ({'enabled':False},{'user_confirmed':False},{'port':0},{'port':65536},{'port':True},{'lifetime':1801},{'lifetime':float('nan')}):
            with self.assertRaises(ValueError):config(**changes)
    def test_test_client_request_ids_are_unique_across_connections(self):
        from scripts.mobile_lan_client import control_envelope
        clients=[SimpleNamespace(hello=dict(connection_id=letter*32,session_id='synthetic')) for letter in ('a','b')]
        wires=[json.loads(control_envelope(c,1,'control.command',{})) for c in clients]
        self.assertNotEqual(wires[0]['request_id'],wires[1]['request_id'])
    def test_fixed_port_has_no_collision_fallback_and_private_check_precedes_bind(self):
        pipeline=MobileProbePipeline(enabled=True,user_confirmed=True);registry=PairingRegistry()
        self.addCleanup(pipeline.close);self.addCleanup(registry.close)
        def make(rows):return MobileLANServer(registry,pipeline,config=config(),certificate=ROOT/'.work/mobile-link/lan-fake/server.pem',
            private_key=ROOT/'.work/mobile-link/lan-fake/server.key',interfaces=lambda:rows)
        server=make((interface('Public'),))
        with patch('asyncio.start_server',new=AsyncMock()) as bind:
            with self.assertRaises(ValueError):memory_asgi.run(server.start())
            bind.assert_not_called()
        server=make((interface(),))
        with patch.object(server,'_validate_certificate'),patch.object(server,'_identity_options',return_value={}),patch('backend.livecue.api.mobile_link_server.load_server_identity',return_value=SimpleNamespace(fingerprint='a'*64)),patch('asyncio.start_server',new=AsyncMock(side_effect=OSError('busy'))) as bind:
            with self.assertRaisesRegex(ValueError,'lan_port_unavailable'):memory_asgi.run(server.start())
            self.assertEqual(bind.await_count,1);self.assertEqual(bind.call_args.kwargs['host'],IP);self.assertEqual(bind.call_args.kwargs['port'],48765)
    def test_profile_recheck_closes_listener_and_disables_permission(self):
        pipeline=MobileProbePipeline(enabled=True,user_confirmed=True);registry=PairingRegistry();registry.set_lan_permission(True,user_confirmed=True)
        self.addCleanup(pipeline.close);self.addCleanup(registry.close)
        server=MobileLANServer(registry,pipeline,config=config(),certificate=ROOT/'.work/mobile-link/lan-fake/server.pem',
            private_key=ROOT/'.work/mobile-link/lan-fake/server.key',interfaces=lambda:(interface('Public'),))
        raw=SimpleNamespace(close=Mock(),wait_closed=AsyncMock());server._server=raw
        self.assertFalse(memory_asgi.run(server._recheck_profile()));raw.close.assert_called_once()
        self.assertFalse(registry.lan_permission);self.assertTrue(server.closed.is_set())
    def test_firewall_missing_or_query_failure_is_advisory_and_read_only(self):
        for outcome in (False,True):
            with patch('backend.livecue.security.lan_policy._query',return_value=outcome) as query:
                self.assertIn('방화벽',firewall_notice(48765));self.assertNotIn('New-Net',query.call_args.args[0])
        with patch('backend.livecue.security.lan_policy._query',side_effect=OSError()):self.assertIn('조회하지 못했어요',firewall_notice(48765))
    def test_lan_certificate_rejects_loopback_or_additional_san(self):
        registry=PairingRegistry();pipeline=MobileProbePipeline(enabled=True,user_confirmed=True)
        self.addCleanup(registry.close);self.addCleanup(pipeline.close)
        base=ROOT/'.work/mobile-link';base.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='lan-unit-',dir=base) as directory:
            self.assertEqual(Path(directory).resolve().parent,base.resolve())
            cert=Path(directory)/'server.pem';key=Path(directory)/'server.key'
            cert.write_bytes(b'-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----');key.write_bytes(b'fake')
            server=MobileLANServer(registry,pipeline,config=config(),certificate=cert,private_key=key,interfaces=lambda:(interface(),))
            for san in ((('IP Address','127.0.0.1'),),(('IP Address',IP),('DNS','synthetic.invalid'))):
                with patch('ssl._ssl._test_decode_cert',return_value=dict(subjectAltName=san)),self.assertRaises(ValueError):server._validate_certificate()

class NetworkPairingTests(unittest.TestCase):
    def setUp(self):
        self.now=1000.;self.registry=PairingRegistry(clock=lambda:self.now);self.addCleanup(self.registry.close)
        self.registry.set_lan_permission(True,user_confirmed=True);self.inbox=PairingInbox(self.registry,clock=lambda:self.now)
        payload,_=self.inbox.open(IP,48765,'a'*64);self.payload=parse(payload)
    def request(self,**changes):
        return json.dumps(dict(type='pairing.request',offer_id=self.payload.offer_id,challenge=self.payload.secret,
            device_id='synthetic-python',device_name='<b>Synthetic</b>',scopes=['control','audio','results'])|changes).encode()
    def scenario(self,fn):
        async def run():
            exchange=PairingExchange(self.inbox,'a'*64)
            try:return await fn(exchange)
            finally:exchange.close()
        return memory_asgi.run(run())
    def test_token_only_after_explicit_approval_on_same_exchange(self):
        async def run(e):
            e.submit(self.request());self.assertIsNone(e.credential)
            pending=self.inbox.pending();self.assertEqual(pending.name,'<b>Synthetic</b>')
            self.inbox.decide(pending.request_id,True)
            result=await e.result();self.assertEqual(result['type'],'pairing.approved')
            self.assertIn('token',result);self.assertEqual(result['device_id'],'synthetic-python')
            e.delivered=True
        self.scenario(run);self.assertEqual(len(self.inbox.devices()),1)
    def test_reject_cancel_and_expiry_send_denied_without_token(self):
        for operation in ('reject','cancel','expiry'):
            self.setUp()
            async def run(e):
                e.submit(self.request())
                if operation=='reject':self.inbox.decide(e.view.request_id,False)
                elif operation=='cancel':self.inbox.cancel()
                else:self.now+=121
                result=await e.result();self.assertEqual(result,{'type':'pairing.denied'})
            with self.subTest(operation=operation):self.scenario(run)
    def test_second_message_oversize_duplicate_key_and_unexpected_type_are_rejected(self):
        async def run(e):
            e.submit(self.request())
            with self.assertRaises(PairingDenied):e.submit(self.request())
        self.scenario(run)
        for wire in (b'x'*2049,b'{"type":"pairing.request","type":"pairing.request"}',self.request(type='session.stop')):
            async def bad(e):
                with self.assertRaises((PairingDenied,ValueError)):e.submit(wire)
            self.scenario(bad)
    def test_closed_window_reuse_and_undelivered_approval_are_denied(self):
        async def run(e):
            e.submit(self.request());self.inbox.decide(e.view.request_id,True);self.assertIsNotNone(e.credential)
            credential=e.credential;e.close()
            with self.assertRaises(PairingDenied):self.registry.check_access(credential.token_id,credential.token,credential.device_id,DeviceScope.CONTROL,'a'*64)
            other=PairingExchange(self.inbox,'a'*64)
            with self.assertRaises(PairingDenied):other.submit(self.request())
            other.close()
        self.scenario(run)

class MobileLocalPipelineTests(unittest.TestCase):
    def setUp(self):
        from offline_capture_fixtures import compose_fake
        from test_local_session_runtime import until
        for name in ('socket.socket','subprocess.Popen'):
            guard=patch(name,side_effect=AssertionError('no_native_io'));m=guard.start();self.addCleanup(guard.stop);self.addCleanup(m.assert_not_called)
        self.c,self.r=compose_fake();self.r.start();until(lambda:self.r.read().ready)
        self.pool=ThreadPoolExecutor(1);self.addCleanup(self.pool.shutdown)
        self.pipeline=MobileLocalPipeline(self.r,self.c._generation.service._interview,enabled=True,user_confirmed=True)
        self.addCleanup(self.cleanup)
        self.registry=PairingRegistry();self.addCleanup(self.registry.close);self.registry.set_lan_permission(True,user_confirmed=True)
        offer=self.registry.open_window('a'*64,frozenset(DeviceScope),user_confirmed=True)
        pending=self.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic-python',frozenset(DeviceScope),'a'*64)
        cred=self.registry.approve(pending,user_confirmed=True);self.lease=self.registry.open_connection(cred.token_id,cred.token,cred.device_id,'a'*64)
        self.gate=OfflineMessageGate(self.registry,self.lease,self.r.session.snapshot().session_id);self.addCleanup(self.gate.close)
        self.r.session.resume()
    def cleanup(self):
        self.pipeline.close();self.r.shutdown();self.assertTrue(self.r.wait_closed(5));self.c._generation.service._interview.close()
    def feed(self):
        for i in range(16):
            s=self.r.session.snapshot();pcm=struct.pack('<1600h',*(int(2000*math.sin(2*math.pi*440*j/16000)) if i<6 else 0 for j in range(1600)))
            frame=DeviceAudioFrame(self.lease.connection_id,s.session_id,'f'+str(i),'synthetic',i+1,i*1600,s.config_revision,s.context_revision,s.epoch,pcm)
            self.pool.submit(self.pipeline.push,self.gate,encode_device_audio(frame),Cancellation(time.monotonic()+15,time.monotonic)).result(3)
    def test_phone_input_excludes_pc_capture_and_produces_android_stt_draft(self):
        from test_local_session_runtime import until
        with self.assertRaises(ValueError):self.r.listen(user_started=True)
        self.feed();until(lambda:self.pipeline.cards==1);self.assertEqual(self.pipeline.segments,1)
        self.assertTrue(self.r.mobile_input);self.assertEqual(self.r.stt.process.starts,0)
        self.assertEqual(self.r.read().speech[0].origin,'android_stt')
    def test_revocation_during_stt_cannot_commit_transcript(self):
        from test_local_session_runtime import until
        import threading
        revoked=threading.Event()
        original=self.r.stt.process.request
        def request(command,**kw):
            if command=='transcribe':self.registry.revoke_device('synthetic-python',user_confirmed=True);revoked.set()
            return original(command,**kw)
        self.r.stt.process.request=request;before=self.r.session.snapshot()
        try:self.feed()
        except ValueError:pass
        self.assertTrue(revoked.wait(2));until(lambda:not self.r.read().stt_busy)
        self.assertEqual(self.r.session.snapshot(),before);self.assertEqual(self.pipeline.cards,0);self.assertFalse(self.r.flow._speech)
    def test_actual_mode_publishers_keep_permissions_and_mark_non_synthetic(self):
        from test_local_session_runtime import until
        self.feed();until(lambda:self.pipeline.cards==1)
        def wire(n,event):return json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=self.lease.connection_id,
            session_id=self.r.session.snapshot().session_id,request_id='result-'+str(n),sequence=n,payload={'events':[event]})).encode()
        state=self.pipeline.state_publisher(self.registry);review=self.pipeline.publisher(self.registry)
        self.addCleanup(state.close);self.addCleanup(review.close)
        def publish():
            token=Cancellation(time.monotonic()+3,time.monotonic)
            handle=state.prepare(self.gate,wire(17,'session.state'),token)
            self.assertFalse(json.loads(state.release(handle,token))['synthetic'])
            handle=review.prepare_latest(self.gate,wire(18,'question.result'),token)
            result=json.loads(review.release(handle,token));self.assertFalse(result['synthetic'])
            self.assertEqual(result['payload']['protocol_version'],7)
            self.assertTrue(all(e['origin']=='android_stt' for e in result['payload']['card']['transcript_evidence']))
        self.pool.submit(publish).result(3)
    def test_pause_during_llm_cancels_without_listener_failure_or_draft(self):
        from test_local_session_runtime import until
        import threading
        entered=threading.Event()
        def chat(*args,**kw):
            entered.set()
            while not kw['cancellation'].cancelled:time.sleep(.005)
            raise ValueError('cancelled')
        self.r.llm.server.chat=chat;self.feed();self.assertTrue(entered.wait(2))
        self.r.session.pause();self.pipeline.after_control();until(lambda:not self.r.read().stt_busy)
        self.assertIsNone(self.pipeline.error);self.assertFalse(self.r.flow.drafts());self.assertEqual(self.pipeline.link.source.status().state,'off')

class MobileApprovalQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from qt_lifecycle import application
        cls.app=application()
    def test_approval_default_is_reject_plain_text_and_no_automatic_decision(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QMessageBox
        from apps.windows.livecue_desktop.mobile_dialogs import MobileSettingsDialog
        from backend.livecue.application.mobile_mode import MobileModeView
        mode=SimpleNamespace(view=lambda:MobileModeView(),stop=Mock(),pairing=None)
        from qt_lifecycle import dispose_dialog
        dialog=MobileSettingsDialog(mode,interfaces=lambda:());self.addCleanup(dispose_dialog,dialog)
        view=PendingDeviceView('id','synthetic-id','<b>Synthetic</b>',time.time(),'123456')
        approval=dialog.approval_dialog(view)
        self.assertEqual(approval.defaultButton(),approval.button(QMessageBox.StandardButton.No))
        self.assertEqual(approval.textFormat(),Qt.TextFormat.PlainText);self.assertIn('<b>Synthetic</b>',approval.text())
        self.assertFalse(approval.isVisible());mode.stop.assert_not_called()
    def test_enabling_requires_confirmation_and_keeps_selected_port(self):
        from PySide6.QtWidgets import QMessageBox
        from apps.windows.livecue_desktop.mobile_dialogs import MobileSettingsDialog
        from backend.livecue.application.mobile_mode import MobileModeView
        mode=SimpleNamespace(view=lambda:MobileModeView(),stop=Mock(),start=Mock(),pairing=None)
        from qt_lifecycle import dispose_dialog
        dialog=MobileSettingsDialog(mode,interfaces=lambda:());self.addCleanup(dispose_dialog,dialog)
        dialog.inventory_loaded((interface(),));dialog.port.setValue(51234)
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.No):dialog.enable_mobile()
        mode.start.assert_not_called()
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes):dialog.enable_mobile()
        selected=mode.start.call_args.args[0];self.assertEqual(selected.port,51234);self.assertTrue(selected.user_confirmed)
    def test_qr_is_cleared_and_offer_cancelled_on_close(self):
        from apps.windows.livecue_desktop.mobile_dialogs import PairingQRDialog
        registry=PairingRegistry();self.addCleanup(registry.close);registry.set_lan_permission(True,user_confirmed=True)
        inbox=PairingInbox(registry);captured=[]
        def open_pairing():
            value=inbox.open(IP,48765,'a'*64);captured.append(parse(value[0]));return value
        mode=SimpleNamespace(pairing=inbox,open_pairing=open_pairing)
        from qt_lifecycle import dispose_dialog
        dialog=PairingQRDialog(mode);self.addCleanup(dispose_dialog,dialog)
        dialog.reject();self.assertTrue(dialog.picture.pixmap().isNull());self.assertFalse(dialog.number.text())
        payload=captured[0]
        with self.assertRaises(PairingDenied):registry.request_pairing(payload.offer_id,payload.secret,'fake',frozenset(DeviceScope),'a'*64)
