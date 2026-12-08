"""Bounded local PDF file intake and PDF-only request deadline; synthetic files."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from backend.livecue.application.material_edit_channel import MaterialFileImport,MaterialEditChannel,validate_import,load_import
from backend.livecue.application.material_editor import MaterialEditDenied,MaterialEditor
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.domain.materials import TextFormat,MaterialLibrary
from backend.livecue.providers.contracts import Cancellation
from pdf_synthetic import pdf,text


class PdfFileImportTests(unittest.TestCase):
    def token(self):return Cancellation(time.monotonic()+3,time.monotonic)
    def command(self,path=r'C:\synthetic.pdf',**kwargs):return MaterialFileImport('synthetic-pdf',path,'Synthetic PDF',**kwargs)
    def test_pdf_suffix_valid_and_network_device_ads_traversal_wrong_type_rejected_before_io(self):
        validate_import(self.command());validate_import(self.command(r'C:\synthetic.PDF'))
        for path in (r'\\server\share\a.pdf',r'\\?\C:\a.pdf',r'\\.\COM1.pdf','relative.pdf',
                     r'C:\a.pdf:secret',r'C:\folder\..\a.pdf',r'C:\a.exe',r'C:\a.pdf\x'):
            with self.subTest(path=path),patch.object(Path,'open',side_effect=AssertionError):
                with self.assertRaises(MaterialEditDenied):load_import(self.command(path),self.token())
    def test_precancelled_and_reparse_or_reserved_pdf_never_opened(self):
        token=self.token();token.cancel()
        with patch.object(Path,'lstat',side_effect=AssertionError):
            with self.assertRaises(MaterialEditDenied):load_import(self.command(),token)
        if os.name=='nt':
            for path in (r'C:\NUL.pdf',r'C:\synthetic.pdf'):
                with patch.object(Path,'lstat',return_value=SimpleNamespace(st_file_attributes=1024)),patch.object(Path,'open',side_effect=AssertionError):
                    with self.assertRaises(MaterialEditDenied):load_import(self.command(path),self.token())
    @unittest.skipUnless(os.name=='nt','Windows bounded local file reader')
    def test_actual_pdf_bytes_cas_title_and_original_file_are_preserved(self):
        work=(Path(__file__).resolve().parents[1]/'.work').resolve()
        with tempfile.TemporaryDirectory(prefix='pdf-file-',dir=work) as temp:
            directory=Path(temp).resolve();self.assertEqual(directory.parent,work)
            raw=pdf([text('synthetic file')]);p=directory/'synthetic.PDF';p.write_bytes(raw)
            loaded=load_import(self.command(str(p),expected_revision=7),self.token())
            self.assertEqual(loaded.format,TextFormat.PDF);self.assertEqual(loaded.value,raw)
            self.assertEqual(loaded.expected_revision,7);self.assertEqual(loaded.title,'Synthetic PDF')
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(),hashlib.sha256(raw).hexdigest())
    @unittest.skipUnless(os.name=='nt','Windows regular file and size checks')
    def test_oversized_and_mutating_file_rejected_without_partial_command(self):
        work=(Path(__file__).resolve().parents[1]/'.work').resolve()
        with tempfile.TemporaryDirectory(prefix='pdf-file-bound-',dir=work) as temp:
            directory=Path(temp).resolve();self.assertEqual(directory.parent,work);p=directory/'synthetic.pdf'
            with p.open('wb') as f:f.truncate(MaterialLibrary.MAX_INPUT_BYTES+1)
            with self.assertRaises(MaterialEditDenied):load_import(self.command(str(p)),self.token())
            p.write_bytes(pdf([text('synthetic')]))
            before=p.stat();after=SimpleNamespace(st_mode=before.st_mode,st_size=before.st_size,st_mtime_ns=before.st_mtime_ns+1)
            with patch('backend.livecue.application.material_edit_channel.os.fstat',side_effect=[before,after]):
                with self.assertRaises(MaterialEditDenied):load_import(self.command(str(p)),self.token())
    def test_pdf_deadline_ten_seconds_does_not_extend_plain_text_deadline(self):
        def unavailable(*a,**k):raise AssertionError('No provider')
        session=EngineSession('synthetic-file-deadline',SimulationRegistry())
        flow=MaterialPresentation(session,encoder=unavailable,validator=unavailable);channel=MaterialEditChannel(MaterialEditor(flow))
        try:
            with ThreadPoolExecutor(1) as pool:pool.submit(channel.publish).result(2)
            clock=[0.0]
            with patch('backend.livecue.application.material_edit_channel.time.monotonic',side_effect=lambda:clock[0]):
                channel.post(self.command(),session.snapshot())
                channel.post(self.command(r'C:\synthetic.txt'),session.snapshot())
                pdf_request,plain_request=channel._pending
                clock[0]=4.0;self.assertFalse(pdf_request.cancellation.cancelled);self.assertTrue(plain_request.cancellation.cancelled)
                clock[0]=10.1;self.assertTrue(pdf_request.cancellation.cancelled)
        finally:channel.cancel(close=True);flow.close()
    def test_only_public_error_codes_can_leave_editor_and_repr_hides_paths(self):
        command=self.command();self.assertNotIn(command.path,repr(command));self.assertNotIn(command.title,repr(command))
        for value in ('synthetic-private-path',None,True,[],{}):
            self.assertEqual(MaterialEditDenied(value).code,'material_edit_unavailable')
        self.assertEqual(str(MaterialEditDenied('pdf_no_text')),'pdf_no_text')
