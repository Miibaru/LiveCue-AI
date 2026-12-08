"""Execution-mode defaults and PC-owned Groq contracts; fake/offscreen only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json,os,threading,unittest
from unittest.mock import Mock,patch

os.environ['QT_QPA_PLATFORM']='offscreen'
from PySide6.QtWidgets import QMessageBox
from qt_lifecycle import application,dispose_dialog
from backend.livecue.application.mobile_mode import MobileMode,MobileModeView
from backend.livecue.security.lan_policy import LANInterface
from backend.livecue.providers.contracts import AudioSegment
from backend.livecue.security.credentials import WindowsCredentialStore
import test_groq_desktop as groq_ui
import test_groq_llm as llm_fixture
import test_session_state_negotiation as state_fixture
from test_groq_session import FakeStore,SYNTHETIC_KEY


class PCExecutionModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=application()

    def setUp(self):
        for target in ('socket.socket','socket.create_connection','socket.getaddrinfo','subprocess.run','subprocess.Popen',
                'backend.livecue.api.mobile_lan_server.MobileLANServer.start',
                'backend.livecue.security.network_pairing.PairingInbox.open',
                'backend.livecue.application.mobile_mode.MobileMode.start'):
            guard=patch(target,side_effect=AssertionError('no implicit IO or persisted mobile mode'))
            mock=guard.start();self.addCleanup(guard.stop);self.addCleanup(mock.assert_not_called)
        guard=patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('fake credential store only'))
        mock=guard.start();self.addCleanup(guard.stop);self.addCleanup(mock.assert_not_called)

    def test_fresh_mobile_mode_never_restores_previous_runtime_or_environment(self):
        first=MobileMode(Mock(),Mock(),interfaces=Mock(side_effect=AssertionError('no network inventory')))
        first.set_input_source('phone');first._view=MobileModeView('enabled',cleanup=False)
        with patch.dict(os.environ,{'LIVECUE_MOBILE_ENABLED':'true','LIVECUE_INPUT_SOURCE':'phone'}):
            fresh=MobileMode(Mock(),Mock(),interfaces=Mock(side_effect=AssertionError('no network inventory')))
        self.assertEqual((fresh.view().phase,fresh.input_source),('off','pc'))
        self.assertIsNone(fresh.server);self.assertIsNone(fresh._thread);self.assertIsNone(fresh.pairing)
        fresh.interfaces.assert_not_called();self.assertTrue(fresh.wait_closed(0))

    def test_default_groq_window_is_pc_only_without_implicit_servers_or_pairing(self):
        fixture=groq_ui.GroqDesktopTests();fixture.app=self.app
        self.addCleanup(lambda:self.assertTrue(fixture.doCleanups(),'fake Groq UI cleanup'));fixture.setUp()
        fixture.window.show();self.app.processEvents()
        self.assertEqual(fixture.window.execution_mode_label.text(),'실행 방식: PC 단독')
        self.assertTrue(fixture.window.execution_mode_label.isVisible())
        self.assertIsNone(fixture.access.store.secret)
        self.assertFalse(fixture.access.view().cloud_transfer)
        self.assertFalse(fixture.access.view().ready)
        from apps.windows.livecue_desktop.groq_window import GroqWindow
        from apps.windows.livecue_desktop.window import LiveCueWindow
        self.assertFalse(hasattr(fixture.window,'mobile_mode'))
        self.assertIs(GroqWindow._execution_mode_text,LiveCueWindow._execution_mode_text)
        for value in (fixture.controller,fixture.access):
            self.assertFalse(hasattr(value,'mobile_mode'));self.assertFalse(hasattr(value,'pairing'))

    def test_io_guards_are_not_bypassed_by_imported_aliases(self):
        import ast
        from pathlib import Path
        root=Path(__file__).resolve().parents[1]
        paths=list((root/'apps/windows/livecue_desktop').glob('*.py'))+list((root/'backend/livecue').rglob('*.py'))
        for path in paths:
            with self.subTest(path=path.name):
                self.assertFalse(any(isinstance(n,ast.ImportFrom) and n.module in ('socket','subprocess') for n in ast.walk(ast.parse(path.read_text(encoding='utf-8')))))
                self.assertFalse(any(isinstance(n,ast.Call) and (isinstance(n.func,ast.Name) and n.func.id=='QSettings' or isinstance(n.func,ast.Attribute) and n.func.attr=='QSettings') for n in ast.walk(ast.parse(path.read_text(encoding='utf-8')))))


    def test_mobile_settings_require_enable_click_and_local_confirmation(self):
        from apps.windows.livecue_desktop.mobile_dialogs import MobileSettingsDialog
        mode=MobileMode(Mock(),Mock());mode.start=Mock()
        interface=LANInterface(1,'10.200.0.49','synthetic-interface','Private')
        dialog=MobileSettingsDialog(mode,interfaces=lambda:(interface,))
        self.addCleanup(dispose_dialog,dialog)
        dialog._inventory.join(2);self.app.processEvents()
        self.assertEqual(dialog.source.currentData(),'pc');mode.start.assert_not_called()
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.No):dialog.enable.click()
        mode.start.assert_not_called()
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes):dialog.enable.click()
        mode.start.assert_called_once()
        config=mode.start.call_args.args[0]
        self.assertTrue(config.enabled);self.assertTrue(config.user_confirmed)
        self.assertIsNone(mode.server);self.assertIsNone(mode.pairing)

    def test_enabled_memory_link_keeps_groq_calls_on_pc_and_key_out_of_state_wire(self):
        # Component contract only: the Groq desktop has no integrated-mode entry point yet.
        from backend.livecue.application.groq_session import GroqSession
        from backend.livecue.application.mobile_link import MobileLink
        from backend.livecue.application.session_state_v2 import FIELDS
        from backend.livecue.providers.groq_stt import GroqSTTProvider
        from backend.livecue.providers.groq_llm import GroqLLMProvider
        from backend.livecue.providers.groq_http import HTTPReply
        from test_groq_stt import response
        calls=[]
        class MemoryHTTP:
            def post(self,path,body,content_type,cancellation):
                calls.append((path,threading.current_thread().name))
                return HTTPReply(200,{},response() if '/audio/' in path else llm_fixture.completion(llm_fixture.QUESTION))
            def close(self):pass
        transport=MemoryHTTP()
        pc=GroqSession(store=FakeStore(),stt=GroqSTTProvider(transport=transport),llm=GroqLLMProvider(transport=transport))
        self.addCleanup(pc.close)
        link=MobileLink(pc.session,enabled=True,user_confirmed=True);self.addCleanup(link.close)
        pc.register_key(SYNTHETIC_KEY);pc.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);pc.session.resume()
        helper=state_fixture.StateNegotiationTests();self.addCleanup(lambda:self.assertTrue(helper.doCleanups(),'fake wire cleanup'));helper.setUp()
        fx,_,worker,_,_=helper.new(access=pc)
        with ThreadPoolExecutor(1,thread_name_prefix='SyntheticPCGroq') as pool:
            result=pool.submit(pc.session.transcribe,'audio-1',AudioSegment('synthetic-phone',0,bytes(3200)),
                snapshot=pc.session.snapshot(),authorization=pc.authorization('stt')).result(3)
            self.assertEqual(result.status,'completed')
            state=pc.session.snapshot()
            request=replace(llm_fixture.request(),session_id=state.session_id,config_revision=state.config_revision,context_revision=state.context_revision)
            _,sources=llm_fixture.prepare(request)
            result=pool.submit(pc.session.generate,request.request_id,llm_fixture.provider_payload(request,sources),
                snapshot=state,authorization=pc.authorization('llm')).result(3)
            self.assertEqual(result.status,'completed')
        helper.start(worker)
        self.assertEqual(helper.outcome(worker,worker.submit(helper.wire(fx,choice=2))).status,'completed')
        phone_wire=helper.deliver(worker);row=json.loads(phone_wire)
        self.assertEqual(set(row),FIELDS|{'cloud_transfer'});self.assertIs(row['cloud_transfer'],True)
        self.assertNotIn(SYNTHETIC_KEY.encode(),phone_wire)
        self.assertEqual([path for path,_ in calls],['/openai/v1/audio/transcriptions','/openai/v1/chat/completions'])
        self.assertTrue(all(name.startswith('SyntheticPCGroq') for _,name in calls))
        self.assertIs(link.session,pc.session);self.assertEqual(pc.view().requests,2)


if __name__=='__main__':unittest.main()
