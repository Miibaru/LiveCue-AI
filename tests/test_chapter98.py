"""Retired model choices fail closed; shared adapters require explicit ports."""
from contextlib import redirect_stderr
from io import BytesIO, StringIO
import sys
import unittest
from unittest.mock import Mock, patch
from apps.windows.livecue_desktop.bootstrap import parse_options
from apps.windows.livecue_desktop.provider_composition import compose
from backend.livecue.providers.audited_transcript import AuditedTranscriptProvider
from backend.livecue.providers.grounded_text import GroundedTextProvider


class Chapter98Tests(unittest.TestCase):
    def test_local_cli_choices_are_rejected_without_runtime_construction(self):
        for argv in (['--local-engines'], ['--provider', 'local']):
            with self.subTest(argv=argv), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                parse_options(argv)
            self.assertEqual(error.exception.code, 2)
        self.assertEqual(parse_options(['--provider', 'groq']).provider, 'groq')
        self.assertTrue(parse_options(['--synthetic-demo']).synthetic_demo)

    def test_local_composition_has_no_fallback_or_io(self):
        with patch('socket.socket', side_effect=AssertionError('no socket')), \
             patch('subprocess.Popen', side_effect=AssertionError('no child')):
            with self.assertRaisesRegex(ValueError, 'provider_not_implemented'):
                compose('local')

    def test_shared_adapters_cannot_create_a_default_model_runtime(self):
        for provider in (AuditedTranscriptProvider, GroundedTextProvider):
            with self.subTest(provider=provider.__name__):
                with self.assertRaises(TypeError):
                    provider()
                with self.assertRaises(ValueError):
                    provider(None)

    def test_capture_child_rejects_model_commands_and_keeps_explicit_capture_gate(self):
        with patch('sys.addaudithook'):
            from scripts.local_capture_child import Child
        child = Child(fake=True)
        child.send = Mock()
        with self.assertRaises(ValueError):
            child.capture_start(dict(request_id='fake', user_started=False))
        commands = BytesIO(b'{"request_id":"fake1","command":"load"}\n'
                           b'{"request_id":"fake2","command":"transcribe"}\n'
                           b'{"request_id":"fake3","command":"close"}\n')
        with patch.object(sys, 'stdin', Mock(buffer=commands)):
            child.run()
        self.assertEqual([(c.args[0], c.kwargs.get('code')) for c in child.send.call_args_list],
                         [('error', 'unknown_command'), ('error', 'unknown_command'), ('bye', None)])
        self.assertIsNone(child.capture)

    def test_remaining_test_modules_have_no_import_errors_after_removal(self):
        loader = unittest.TestLoader()
        loader.discover('tests', pattern='test_*.py')
        for error in loader.errors:
            print(error.splitlines()[0], error.splitlines()[-1])
        self.assertEqual(loader.errors, [])
