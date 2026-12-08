import sys,unittest,importlib
from backend.livecue.workers.local_sdk_privacy import OptionalTelemetryBlocker,install_private_sdk_imports
class LocalSDKPrivacyTests(unittest.TestCase):
    def test_hostname_metadata_allowed_but_network_and_processes_blocked(self):
        from backend.livecue.workers.local_sdk_privacy import no_external_io
        self.assertIsNone(no_external_io('socket.gethostname',()))
        self.assertIsNone(no_external_io('import',()))
        for event in ('socket.__new__','socket.connect','socket.bind','socket.getaddrinfo','socket.gethostbyname','subprocess.Popen','os.spawn','os.exec','os.system','os.startfile'):
            with self.subTest(event=event),self.assertRaisesRegex(PermissionError,'external_io_disabled'):
                no_external_io(event,())
    def test_telemetry_rejected_but_unrelated_module_resolution_unchanged(self):
        f=OptionalTelemetryBlocker()
        for name in ('openvino_telemetry','openvino_telemetry.main'):
            with self.assertRaises(ModuleNotFoundError):f.find_spec(name)
        self.assertIsNone(f.find_spec('openvino_genai'));self.assertIsNone(f.find_spec('json'))
    def test_blocker_installed_once_and_import_fails_before_package_code(self):
        before=list(sys.meta_path)
        try:
            install_private_sdk_imports();install_private_sdk_imports();self.assertEqual(sum(isinstance(f,OptionalTelemetryBlocker) for f in sys.meta_path),1)
            with self.assertRaises(ModuleNotFoundError):importlib.import_module('openvino_telemetry')
        finally:sys.meta_path[:]=before
