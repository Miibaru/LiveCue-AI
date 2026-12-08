"""Current EngineSession fencing and real Windows PDF-readiness byte port."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from threading import Event
import time
import unittest
from unittest.mock import patch

from backend.livecue.application.document_process import (
    SessionDocumentProcess, DocumentByteReply, DocumentProcessDenied)
from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.domain.engines import STTEngine, STTSettings
from backend.livecue.providers.contracts import Cancellation

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
AUDITS = []


class Port:
    def __init__(self, callback=None): self.calls=0; self.callback=callback
    def run(self, value, *, cancellation, timeout):
        self.calls += 1
        if self.callback: return self.callback(value, cancellation, timeout)
        return DocumentByteReply('completed', b'synthetic-private-response', True)


class DocumentProcessTests(unittest.TestCase):
    def setUp(self):
        self.session = EngineSession('synthetic-document-process', SimulationRegistry())
        self.port = Port()
        self.bridge = SessionDocumentProcess(self.session, self.port)
        self.pool = ThreadPoolExecutor(2)
        self.addCleanup(self.pool.shutdown, wait=True)
        self.addCleanup(self.bridge.close)

    def token(self): return Cancellation(time.monotonic()+5, time.monotonic)
    def run_job(self, **kwargs):
        value = kwargs.pop('value', b'synthetic-private-input')
        kwargs.setdefault('expected', self.session.snapshot())
        kwargs.setdefault('cancellation', self.token())
        kwargs.setdefault('user_confirmed', True)
        return self.pool.submit(self.bridge.run, value, **kwargs)
    def consume(self, ticket):
        return self.pool.submit(self.bridge.consume, ticket, user_confirmed=True).result(timeout=3)

    def test_paused_local_editing_one_shot_and_no_inference(self):
        before = self.session.snapshot()
        ticket = self.run_job().result(3)
        self.assertEqual(ticket.status, 'ready')
        self.assertEqual(self.consume(ticket), b'synthetic-private-response')
        self.assertEqual(self.session.snapshot(), before)
        self.assertTrue(before.paused)
        self.assertEqual(self.session._active, {})
        self.assertNotIn('private', repr(ticket))
        with self.assertRaises(DocumentProcessDenied): self.consume(ticket)

    def test_copied_and_other_bridge_tickets_cannot_consume(self):
        ticket = self.run_job().result(3)
        with self.assertRaises(DocumentProcessDenied): self.consume(replace(ticket))
        other = SessionDocumentProcess(self.session, Port())
        try:
            with self.assertRaises(DocumentProcessDenied):
                self.pool.submit(other.consume, ticket, user_confirmed=True).result(3)
        finally: other.close()
        self.assertEqual(self.consume(ticket), b'synthetic-private-response')

    def test_stop_after_staging_discards_current_owned_data(self):
        ticket = self.run_job().result(3)
        self.session.stop()
        with self.assertRaises(DocumentProcessDenied): self.consume(ticket)
        self.assertIsNone(self.bridge._pending)

    def test_context_and_settings_changes_before_consume(self):
        for change in ('context', 'settings'):
            with self.subTest(change=change):
                ticket = self.run_job().result(3)
                state = self.session.snapshot()
                if change == 'context': self.session.update_context(expected_revision=state.context_revision)
                else: self.session.update_stt(STTSettings(device='CPU'), expected_revision=state.config_revision)
                with self.assertRaises(DocumentProcessDenied): self.consume(ticket)
                self.assertIsNone(self.bridge._pending)

    def test_external_cancel_and_deadline_after_staging(self):
        now = [0]
        for expired in (False, True):
            cancellation = Cancellation(10, lambda: now[0])
            now[0] = 0
            ticket = self.run_job(cancellation=cancellation).result(3)
            if expired: now[0] = 11
            else: cancellation.cancel()
            with self.assertRaises(DocumentProcessDenied): self.consume(ticket)
            self.assertIsNone(self.bridge._pending)

    def test_context_change_between_port_completion_and_final_stage(self):
        def complete(value, cancellation, timeout):
            state = self.session.snapshot()
            self.session.update_context(expected_revision=state.context_revision)
            return DocumentByteReply('completed', b'late-private-response', True)
        self.port.callback = complete
        self.assertEqual(self.run_job().result(3).status, 'discarded')
        self.assertIsNone(self.bridge._pending)

    def test_real_material_edit_invalidates_staged_process_bytes(self):
        from backend.livecue.application.material_presentation import MaterialPresentation
        from backend.livecue.application.material_editor import MaterialEditor, MaterialEditCommand, MaterialEditAction
        from backend.livecue.domain.materials import TextFormat
        def unavailable(*args): raise AssertionError('No inference in document editing')
        flow = MaterialPresentation(self.session, encoder=unavailable, validator=unavailable)
        try:
            editor = MaterialEditor(flow)
            ticket = self.run_job().result(3)
            state = self.session.snapshot()
            command = MaterialEditCommand(MaterialEditAction.PUT, 'synthetic-doc', None,
                TextFormat.DIRECT, 'synthetic edited text', 'Synthetic document')
            view = self.pool.submit(editor.apply, command, state, self.token(), user_confirmed=True).result(3)
            self.assertEqual(view.expected.context_revision, state.context_revision+1)
            with self.assertRaises(DocumentProcessDenied): self.consume(ticket)
            self.assertIsNone(self.bridge._pending)
        finally: flow.close()

    def test_own_deadline_is_rechecked_after_port_completion(self):
        def complete(value, cancellation, timeout):
            time.sleep(.02)
            return DocumentByteReply('completed', b'expired-private-response', True)
        self.port.callback = complete
        self.assertEqual(self.run_job(timeout=.005).result(3).status, 'discarded')
        self.assertIsNone(self.bridge._pending)

    def test_close_between_completion_and_stage_never_retains(self):
        def complete(value, cancellation, timeout):
            self.bridge.close()
            return DocumentByteReply('completed', b'late-private-response', True)
        self.port.callback = complete
        self.assertEqual(self.run_job().result(3).status, 'discarded')
        self.assertIsNone(self.bridge._pending)

    def test_pending_request_is_not_overwritten_or_queued(self):
        ticket = self.run_job().result(3)
        with self.assertRaises(DocumentProcessDenied): self.run_job().result(3)
        self.assertEqual(self.port.calls, 1)
        self.assertEqual(self.consume(ticket), b'synthetic-private-response')

    def test_busy_inflight_and_nonblocking_close(self):
        entered = Event()
        def wait(value, cancellation, timeout):
            entered.set()
            end = time.monotonic()+3
            while not cancellation.is_set() and time.monotonic() < end: time.sleep(.005)
            return DocumentByteReply('cancelled')
        self.port.callback = wait
        future = self.run_job()
        self.assertTrue(entered.wait(2))
        with self.assertRaises(DocumentProcessDenied): self.run_job().result(2)
        self.bridge.close()
        self.assertEqual(future.result(3).status, 'discarded')
        self.assertEqual(self.port.calls, 1)

    def test_failed_invalid_or_unclean_port_never_retains(self):
        for reply in (DocumentByteReply('failed'), DocumentByteReply('completed', b'x', False),
                      DocumentByteReply('completed', bytearray(b'x'), True),
                      DocumentByteReply('completed', b'', True),
                      DocumentByteReply('completed', b'x'*(3*1024*1024+1), True), object()):
            self.port.callback = lambda *args: reply
            self.assertEqual(self.run_job().result(3).status, 'failed')
            self.assertIsNone(self.bridge._pending)

    def test_private_exception_is_not_exposed_or_retained(self):
        def fail(*args): raise ValueError('synthetic-private-exception')
        self.port.callback = fail
        ticket = self.run_job().result(3)
        self.assertEqual(ticket.status, 'failed')
        self.assertNotIn('private', repr(ticket))
        self.assertIsNone(self.bridge._pending)

    def test_new_request_releases_expired_pending_ticket(self):
        old = self.run_job().result(3)
        state = self.session.snapshot()
        self.session.update_context(expected_revision=state.context_revision)
        new = self.run_job().result(3)
        with self.assertRaises(DocumentProcessDenied): self.consume(old)
        self.assertEqual(self.consume(new), b'synthetic-private-response')

    def test_unconfirmed_stale_and_pre_cancelled_never_enter_port(self):
        with self.assertRaises(DocumentProcessDenied): self.run_job(user_confirmed=False).result(3)
        old = self.session.snapshot()
        self.session.update_context(expected_revision=old.context_revision)
        self.assertEqual(self.run_job(expected=old).result(3).status, 'discarded')
        token = self.token(); token.cancel()
        self.assertEqual(self.run_job(cancellation=token).result(3).status, 'discarded')
        self.assertEqual(self.port.calls, 0)

    def test_discard_and_close_release_staged_bytes(self):
        ticket = self.run_job().result(3)
        self.pool.submit(self.bridge.discard, ticket, user_confirmed=True).result(3)
        with self.assertRaises(DocumentProcessDenied): self.consume(ticket)
        ticket = self.run_job().result(3)
        self.bridge.close()
        self.assertIsNone(self.bridge._pending)
        with self.assertRaises(DocumentProcessDenied): self.consume(ticket)

    def test_ui_thread_and_event_loop_rejected_before_port(self):
        kwargs = dict(expected=self.session.snapshot(), cancellation=self.token(), user_confirmed=True)
        with self.assertRaises(DocumentProcessDenied): self.bridge.run(b'x', **kwargs)
        def loop():
            async def attempt():
                with self.assertRaises(DocumentProcessDenied): self.bridge.run(b'x', **kwargs)
            asyncio.run(attempt())
        self.pool.submit(loop).result(3)
        self.assertEqual(self.port.calls, 0)


@unittest.skipUnless(os.name=='nt' and (ROOT/'.venv-app/Lib/site-packages/pypdf').is_dir(), 'Approved native PDF runtime')
class DocumentProcessNativeTests(DocumentProcessTests):
    # Only native-specific cases run here; base deterministic cases above are
    # loaded separately to avoid duplicating a test count in reports.
    __unittest_skip__ = False

    def native_port(self, mode='runtime', after=None):
        sys.path.insert(0, str(ROOT/'scripts'))
        from pdf_transport_probe import run_probe
        class NativePort:
            def run(_, value, *, cancellation, timeout):
                result = run_probe(value, user_confirmed=True, mode=mode, cancel=cancellation, timeout=timeout)
                AUDITS.append(dict(case=self._testMethodName, **result.audit))
                if after: after()
                return DocumentByteReply(result.status, result.response, result.audit.get('cleanup_verified',False))
        self.bridge = SessionDocumentProcess(self.session, NativePort())
        self.addCleanup(self.bridge.close)

    def test_native_ready_one_shot(self):
        self.native_port()
        ticket = self.run_job().result(4)
        self.assertEqual(ticket.status, 'ready')
        self.assertEqual(json.loads(self.consume(ticket))['version'], '6.21.1')
        self.assertTrue(AUDITS[-1]['cleanup_verified'])

    def test_native_completed_response_rejected_after_context_change(self):
        def change():
            state = self.session.snapshot()
            self.session.update_context(expected_revision=state.context_revision)
        self.native_port(after=change)
        self.assertEqual(self.run_job().result(4).status, 'discarded')
        self.assertIsNone(self.bridge._pending)
        self.assertTrue(AUDITS[-1]['cleanup_verified'])

    def test_native_stop_cancels_actually_owned_live_child(self):
        from pdf_resource_job import WindowsPdfJob
        from windows_process_identity import process_identity
        import pdf_transport_probe
        self.native_port('no_read')
        entered = Event(); observed = []
        original = WindowsPdfJob.attach
        def attach(job, process):
            identity = original(job, process)
            observed.append(identity)
            return identity
        original_write = pdf_transport_probe.write_frame
        def write_frame(*args, **kwargs):
            entered.set()
            return original_write(*args, **kwargs)
        with patch.object(WindowsPdfJob, 'attach', attach), patch.object(pdf_transport_probe, 'write_frame', write_frame):
            future = self.run_job(value=b'\xaa'*(20*1024*1024))
            self.assertTrue(entered.wait(2))
            native = process_identity(observed[0]['pid'])
            self.assertTrue(native['running'])
            self.assertEqual(native['process_created_100ns'], observed[0]['process_created_100ns'])
            self.assertFalse(future.done())
            self.session.stop()
            self.assertEqual(future.result(4).status, 'discarded')
        self.assertTrue(AUDITS[-1]['cleanup_verified'])
        self.assertEqual(AUDITS[-1]['final_accounting']['active'], 0)


# Do not inherit deterministic tests into the native group. Keep shared helpers.
for _name in tuple(DocumentProcessTests.__dict__):
    if _name.startswith('test_') and _name not in DocumentProcessNativeTests.__dict__:
        setattr(DocumentProcessNativeTests, _name, None)
