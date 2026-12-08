"""Bounded Windows file reader, synthetic local PPTX only."""
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_pptx_materials import raw_deck
from backend.livecue.application.material_edit_channel import PptxFileImport,MaterialFileImport,validate_import,load_import
from backend.livecue.application.material_editor import MaterialEditDenied,PptxMaterialCommand
from backend.livecue.domain.materials import MaterialLibrary
from backend.livecue.providers.contracts import Cancellation


class PptxFileImportTests(unittest.TestCase):
    def token(self):return Cancellation(time.monotonic()+3,time.monotonic)
    def command(self,path=r'C:\synthetic.pptx',**kw):return PptxFileImport('deck',path,'Synthetic PPTX',('slide','notes'),**kw)
    def test_explicit_streams_and_file_type_checked_before_io(self):
        good=self.command();validate_import(good)
        for cmd in (replace(good,streams=()),replace(good,streams=('notes','slide')),
                replace(good,expected_import_revision=True),replace(good,title=''),
                MaterialFileImport('doc',r'C:\synthetic.pptx','Synthetic')):
            with self.assertRaises(MaterialEditDenied):validate_import(cmd)
        self.assertNotIn(good.path,repr(good));self.assertNotIn(good.title,repr(good))
    def test_network_device_ads_relative_traversal_and_wrong_suffix_denied(self):
        for path in (r'\\server\share\a.pptx',r'\\?\C:\a.pptx',r'\\.\COM1.pptx',
                'relative.pptx',r'C:\a.pptx:secret',r'C:\folder\..\a.pptx',r'C:\a.pptm',r'C:\a.docx'):
            with self.subTest(path=path),patch.object(Path,'open',side_effect=AssertionError):
                with self.assertRaises(MaterialEditDenied):load_import(self.command(path),self.token())
    @unittest.skipUnless(os.name=='nt','Windows bounded local file reader')
    def test_actual_synthetic_file_retains_bytes_stream_choice_and_asset_cas(self):
        work=(Path(__file__).resolve().parents[1]/'.work').resolve()
        with tempfile.TemporaryDirectory(prefix='livecue-pptx-file-',dir=work) as folder:
            directory=Path(folder).resolve();self.assertEqual(directory.parent,work)
            raw=raw_deck();p=directory/'synthetic.PPTX';p.write_bytes(raw)
            cmd=self.command(str(p),expected_import_revision=5);loaded=load_import(cmd,self.token())
            self.assertIs(type(loaded),PptxMaterialCommand);self.assertEqual(loaded.value,raw)
            self.assertEqual(loaded.streams,('slide','notes'));self.assertEqual(loaded.expected_import_revision,5)
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(),hashlib.sha256(raw).hexdigest())
    @unittest.skipUnless(os.name=='nt','Windows file flags')
    def test_reparse_and_reserved_names_denied_before_open(self):
        for path in (r'C:\NUL.pptx',r'C:\synthetic.pptx'):
            with patch.object(Path,'lstat',return_value=SimpleNamespace(st_file_attributes=1024)),patch.object(Path,'open',side_effect=AssertionError):
                with self.assertRaises(MaterialEditDenied):load_import(self.command(path),self.token())
    def test_precancelled_file_never_opened(self):
        token=self.token();token.cancel()
        with patch.object(Path,'lstat',side_effect=AssertionError):
            with self.assertRaises(MaterialEditDenied):load_import(self.command(),token)

