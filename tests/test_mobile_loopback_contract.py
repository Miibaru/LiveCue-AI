"""Default regression remains socket-free; actual loopback needs the probe CLI."""
from dataclasses import replace
from pathlib import Path
import time,unittest
from optional_dependency import require_dependencies
require_dependencies('websockets','fastapi')
from unittest.mock import patch
from backend.livecue.api.mobile_link_server import MobileLinkServer,ROOT
from backend.livecue.application.mobile_probe_pipeline import MobileProbePipeline
from backend.livecue.application.remote_control import OfflineControlDispatcher
from backend.livecue.application.api_control_worker import APIControlWorker,APIControlDenied
from backend.livecue.security.pairing import PairingRegistry,DeviceScope
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio
from backend.livecue.providers.contracts import Cancellation

class MobileLoopbackContractTests(unittest.TestCase):
    def setUp(self):
        for target in ('socket.socket','subprocess.Popen'):
            g=patch(target,side_effect=AssertionError('no_native_io'));m=g.start()
            self.addCleanup(g.stop);self.addCleanup(m.assert_not_called)
        self.pipeline=MobileProbePipeline(enabled=True,user_confirmed=True);self.addCleanup(self.pipeline.close)
        self.registry=PairingRegistry();self.addCleanup(self.registry.close)
    def server(self,**options):
        defaults=dict(certificate=ROOT/'.work/mobile-link/fake-cert.pem',private_key=ROOT/'.work/mobile-link/fake-key.key',enabled=True,user_confirmed=True)
        defaults.update(options);return MobileLinkServer(self.registry,self.pipeline,**defaults)
    def gate(self,scopes):
        self.registry.set_lan_permission(True,user_confirmed=True)
        offer=self.registry.open_window('a'*64,scopes,user_confirmed=True)
        pending=self.registry.request_pairing(offer.offer_id,offer.challenge,'fake',scopes,'a'*64)
        cred=self.registry.approve(pending,user_confirmed=True)
        lease=self.registry.open_connection(cred.token_id,cred.token,'fake','a'*64)
        gate=OfflineMessageGate(self.registry,lease,self.pipeline.session.snapshot().session_id)
        self.addCleanup(gate.close);return gate,lease
    def frame(self,lease,n=1):
        s=self.pipeline.session.snapshot()
        return DeviceAudioFrame(lease.connection_id,s.session_id,'frame'+str(n),'fake',n,(n-1)*1600,
            s.config_revision,s.context_revision,s.epoch,b'\0\0'*1600)
    def test_mode_bind_deadline_and_key_directory_fail_closed_before_socket(self):
        for options in ({'enabled':False},{'user_confirmed':False},{'host':'0.0.0.0'},{'host':'::1'},
                        {'host':'localhost'},{'host':'192.168.1.1'},{'lifetime':1801},
                        {'lifetime':float('nan')},{'private_key':ROOT/'fake.key'}):
            with self.subTest(options=options),self.assertRaises(ValueError):self.server(**options)
        server=self.server();self.assertIsNone(server.port);self.assertIsNone(server._server)
    def test_changed_host_or_deadline_is_rechecked_on_start_without_socket(self):
        import memory_asgi
        for field,value in (('host','0.0.0.0'),('lifetime',3600)):
            server=self.server();setattr(server,field,value)
            with self.assertRaises(ValueError):memory_asgi.run(server.start())
    def test_other_duplicate_missing_or_extra_certificate_san_rejected_before_bind(self):
        import memory_asgi
        import tempfile
        directory=ROOT/'.work/mobile-link';directory.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='fake-san-',dir=directory) as folder:
            cert=Path(folder)/'fake.pem';key=Path(folder)/'fake.key'
            cert.write_bytes(b'-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----');key.write_bytes(b'fake')
            for san in (None,(('DNS','synthetic.invalid'),), (('IP Address','::1'),),
                        (('IP Address','127.0.0.1'),('IP Address','::1')),
                        (('IP Address','127.0.0.1'),('IP Address','127.0.0.1'))):
                server=self.server(certificate=cert,private_key=key)
                with self.subTest(san=san),patch('ssl._ssl._test_decode_cert',return_value=dict(subjectAltName=san)):
                    with self.assertRaisesRegex(ValueError,'loopback_certificate_san_required'):memory_asgi.run(server.start())
    def test_pc_composition_keeps_native_socket_count_zero(self):
        from offline_capture_fixtures import compose_fake as compose
        controller,runtime=compose()
        self.assertIsNone(runtime.stt.process);self.assertFalse(runtime.read().ready)
        self.assertEqual(runtime.source.source_kind,'pc_mic')
        runtime.flow.close();controller._generation.service._interview.close()
    def test_audio_scope_denial_precedes_source_start_and_state_changes(self):
        gate,lease=self.gate(frozenset({DeviceScope.CONTROL}));self.pipeline.session.resume()
        before=self.pipeline.session.snapshot();wire=encode_device_audio(self.frame(lease))
        with self.assertRaises(ValueError):self.pipeline.push(gate,wire,Cancellation(time.monotonic()+2,time.monotonic))
        self.assertEqual(self.pipeline.session.snapshot(),before);self.assertEqual(self.pipeline.frames,0)
        self.assertEqual(self.pipeline.link.source.status().state,'off')
    def test_audio_replay_is_denied_despite_generic_gate_cached_receipt(self):
        gate,lease=self.gate(frozenset({DeviceScope.CONTROL,DeviceScope.AUDIO}));self.pipeline.session.resume()
        token=Cancellation(time.monotonic()+2,time.monotonic);wire=encode_device_audio(self.frame(lease))
        self.pipeline.push(gate,wire,token);before=self.pipeline.session.snapshot()
        with self.assertRaises(ValueError):self.pipeline.push(gate,wire,token)
        self.assertEqual(self.pipeline.frames,1);self.assertEqual(self.pipeline.session.snapshot(),before)
    def test_stop_and_revocation_frames_do_not_change_session(self):
        gate,lease=self.gate(frozenset({DeviceScope.CONTROL,DeviceScope.AUDIO}));self.pipeline.session.resume()
        frame=self.frame(lease);self.registry.revoke_device('fake',user_confirmed=True)
        before=self.pipeline.session.snapshot()
        with self.assertRaises(ValueError):self.pipeline.push(gate,encode_device_audio(frame),Cancellation(time.monotonic()+2,time.monotonic))
        self.assertEqual(self.pipeline.session.snapshot(),before)
        self.pipeline.session.stop();before=self.pipeline.session.snapshot()
        with self.assertRaises(ValueError):self.pipeline.push(gate,encode_device_audio(frame),Cancellation(time.monotonic()+2,time.monotonic))
        self.assertEqual(self.pipeline.session.snapshot(),before)
