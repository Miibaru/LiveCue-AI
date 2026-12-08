"""CLI consent boundary and fixed diagnostics without any Qt runtime."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import unittest
from unittest.mock import patch
from apps.windows.livecue_desktop import bootstrap


class DesktopBootstrapArgumentsTests(unittest.TestCase):
    def assert_rejected(self,argv):
        output=StringIO()
        with patch.object(bootstrap,'run_demo') as runtime, redirect_stderr(output):
            with self.assertRaises(SystemExit) as stopped:bootstrap.main(argv)
        self.assertEqual(stopped.exception.code,2)
        runtime.assert_not_called()
        return output.getvalue()

    def test_default_never_starts_gui_or_worker(self):
        with patch('apps.windows.livecue_desktop.groq_bootstrap.run_groq',return_value=0) as runtime:
            self.assertEqual(bootstrap.main([]),0)
        runtime.assert_called_once_with(offscreen_smoke=False)

    def test_smoke_requires_explicit_synthetic_mode(self):
        self.assert_rejected(['--offscreen-smoke'])

    def test_abbreviated_flag_cannot_implicitly_enable_mode(self):
        self.assert_rejected(['--synthetic'])

    def test_unknown_options_do_not_echo_arbitrary_values(self):
        text=self.assert_rejected(['--synthetic-demo','--unexpected','synthetic-private-sentinel'])
        self.assertNotIn('synthetic-private-sentinel',text)

    def test_help_does_not_require_qt_or_start_runtime(self):
        output=StringIO()
        with patch.object(bootstrap,'run_demo') as runtime, redirect_stdout(output):
            with self.assertRaises(SystemExit) as stopped:bootstrap.main(['--help'])
        self.assertEqual(stopped.exception.code,0)
        self.assertIn('--synthetic-demo',output.getvalue())
        runtime.assert_not_called()

    def test_runtime_failure_does_not_print_raw_exception(self):
        output=StringIO()
        with patch.object(bootstrap,'run_demo',side_effect=RuntimeError('synthetic-private-sentinel')), redirect_stderr(output):
            code=bootstrap.main(['--synthetic-demo','--offscreen-smoke'])
        self.assertEqual(code,1)
        self.assertNotIn('synthetic-private-sentinel',output.getvalue())
        self.assertNotIn('Traceback',output.getvalue())

    def test_interruption_is_failure_not_a_cleanup_claim(self):
        output=StringIO()
        with patch.object(bootstrap,'run_demo',side_effect=KeyboardInterrupt), redirect_stderr(output):
            code=bootstrap.main(['--synthetic-demo'])
        self.assertEqual(code,130)
        self.assertIn('확인되지 않았습니다',output.getvalue())

    def test_process_mode_requires_explicit_demo_and_exclusive_generation_choice(self):
        self.assert_rejected(['--synthetic-process-generation'])
        self.assert_rejected(['--synthetic-demo','--synthetic-generation','--synthetic-process-generation'])
    def test_process_choice_passed_explicitly_to_runtime(self):
        with patch.object(bootstrap,'run_demo',return_value=0) as runtime:
            self.assertEqual(bootstrap.main(['--synthetic-demo','--synthetic-process-generation']),0)
        self.assertTrue(runtime.call_args.kwargs['synthetic_process_generation'])
        self.assertFalse(runtime.call_args.kwargs['synthetic_generation'])

    def test_stt_flag_requires_demo_and_disallows_unreviewed_combined_native_profiles(self):
        self.assert_rejected(['--synthetic-stt'])
        self.assert_rejected(['--synthetic-demo','--synthetic-stt','--synthetic-process-generation'])
    def test_stt_flag_does_not_implicitly_enable_generation(self):
        with patch.object(bootstrap,'run_demo',return_value=0) as runtime:
            self.assertEqual(bootstrap.main(['--synthetic-demo','--synthetic-stt']),0)
        self.assertTrue(runtime.call_args.kwargs['synthetic_stt']);self.assertFalse(runtime.call_args.kwargs['synthetic_generation'])
