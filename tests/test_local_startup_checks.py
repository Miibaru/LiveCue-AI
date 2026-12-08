"""Offscreen startup/recovery via fake process/server only; no native devices."""
import os,time,unittest
from optional_dependency import require_dependencies
require_dependencies('PySide6')
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import Mock,patch
from types import SimpleNamespace

os.environ['QT_QPA_PLATFORM']='offscreen'
from PySide6.QtCore import QCoreApplication,QEvent
from PySide6.QtWidgets import QApplication
from backend.livecue.application.local_readiness import MicrophoneCheck,LocalPreparation
from backend.livecue.workers.local_engine_wire import LocalEngineError
from backend.livecue.workers.local_microphone_check import inspect_microphone




class MicrophoneCapabilityTests(unittest.TestCase):
    def test_query_and_format_check_do_not_open_stream(self):
        sd=SimpleNamespace(query_devices=Mock(return_value=dict(name='합성 입력',max_input_channels=2,default_samplerate=48000)),
            check_input_settings=Mock(),InputStream=Mock(side_effect=AssertionError('no_capture')))
        self.assertEqual(inspect_microphone(sd),dict(name='합성 입력',available=True,code=None,capture_mode='default'))
        sd.check_input_settings.assert_called_once();sd.InputStream.assert_not_called()
    def test_missing_and_unsupported_device_have_specific_codes(self):
        sd=SimpleNamespace(query_devices=Mock(side_effect=ValueError()),check_input_settings=Mock())
        self.assertEqual(inspect_microphone(sd)['code'],'microphone_missing');sd.check_input_settings.assert_not_called()
        sd.query_devices=Mock(return_value=dict(name='합성 입력',max_input_channels=1,default_samplerate=48000))
        sd.check_input_settings.side_effect=ValueError()
        self.assertEqual(inspect_microphone(sd)['code'],'microphone_unavailable')

    def test_fake_child_capability_command_never_starts_capture(self):
        with patch('sys.addaudithook'):
            from scripts.local_capture_child import Child
        child=Child(fake=True);child.send=Mock()
        child.inspect_microphone({'request_id':'synthetic'})
        self.assertEqual(child.send.call_args.args,('microphone_info','synthetic'))
        self.assertEqual(child.send.call_args.kwargs['name'],'합성 마이크')
        self.assertTrue(child.send.call_args.kwargs['available'])
        self.assertIsNone(child.capture)
        child.capture_stop(None)
