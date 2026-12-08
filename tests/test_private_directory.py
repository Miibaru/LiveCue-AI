import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.security.private_directory import PrivateDirectory,PrivateDirectoryUnavailable
from backend.livecue.application.private_workspace import PrivateArchiveWorkspace
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.session_archive import ArchiveDenied,StorageChoice
from backend.livecue.providers.contracts import Identity,Cancellation,TranscriptEvent


class FakeDirectorySecurity:
    def __init__(self):self.created=[];self.closed=[];self.failed=False;self.opened=[]
    def create(self,path):path.mkdir();self.created.append(path)
    def open(self,path):self.opened.append(path);return path
    def inspect(self,handle,*,directory):
        if self.failed:raise PrivateDirectoryUnavailable('synthetic-acl-failure')
        return {'verified':True,'unexpected_allow_rules':0,'inheritance_blocked':directory}
    def close(self,handle):self.closed.append(handle)


class PrivateDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory(prefix='livecue-4c3c-');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();self.api=FakeDirectorySecurity()

    def create(self):
        result=PrivateDirectory.create(self.root,'synthetic-private',user_confirmed=True,_api=self.api)
        self.addCleanup(result.close);return result

    def test_explicit_action_required_without_creating_paths(self):
        with self.assertRaises(PrivateDirectoryUnavailable):PrivateDirectory.create(self.root,'synthetic-private',_api=self.api)
        self.assertEqual(list(self.root.iterdir()),[]);self.assertEqual(self.api.created,[])

    def test_invalid_components_and_relative_parent_rejected(self):
        for name in ['../escape','C:escape','nested/name','CON','LPT1','bad..name','space name','end.']:
            with self.subTest(name=name),self.assertRaises(PrivateDirectoryUnavailable):PrivateDirectory.create(self.root,name,user_confirmed=True,_api=self.api)
        with self.assertRaises(PrivateDirectoryUnavailable):PrivateDirectory.create(Path('relative'),'safe',user_confirmed=True,_api=self.api)
        self.assertEqual(self.api.created,[])

    def test_existing_directory_and_contents_preserved(self):
        target=self.root/'synthetic-private';target.mkdir();(target/'keep.txt').write_text('synthetic-preserve')
        with self.assertRaises(PrivateDirectoryUnavailable):self.create()
        self.assertEqual((target/'keep.txt').read_text(),'synthetic-preserve');self.assertEqual(self.api.created,[])

    def test_racing_creation_does_not_remove_competitors_content(self):
        def race(path):path.mkdir();(path/'keep.txt').write_text('synthetic-competitor');raise FileExistsError()
        with patch.object(self.api,'create',side_effect=race):
            with self.assertRaises(PrivateDirectoryUnavailable):self.create()
        self.assertEqual((self.root/'synthetic-private/keep.txt').read_text(),'synthetic-competitor')

    def test_audit_failure_closes_handle_retains_empty_new_directory(self):
        self.api.failed=True
        with self.assertRaises(PrivateDirectoryUnavailable):self.create()
        self.assertEqual(self.api.closed,[self.root/'synthetic-private']);self.assertEqual(list((self.root/'synthetic-private').iterdir()),[])

    def test_false_audit_cannot_return_usable_workspace(self):
        with patch.object(self.api,'inspect',return_value={'verified':False,'unexpected_allow_rules':1}):
            with self.assertRaises(PrivateDirectoryUnavailable):self.create()
        self.assertEqual(len(self.api.closed),1)

    def test_close_is_idempotent_and_paths_unavailable_after_close(self):
        result=self.create();self.assertEqual(result.file_path('sessions.db'),result.path/'sessions.db')
        result.close();result.close();self.assertEqual(len(self.api.closed),1)
        with self.assertRaises(PrivateDirectoryUnavailable):result.file_path('sessions.db')

    def test_child_escape_directory_and_hardlink_rejected(self):
        result=self.create()
        with self.assertRaises(PrivateDirectoryUnavailable):result.file_path('../escape.db')
        (result.path/'nested').mkdir()
        with self.assertRaises(PrivateDirectoryUnavailable):result.file_path('nested')
        source=result.path/'source.db';source.write_bytes(b'synthetic-only')
        os.link(source,result.path/'linked.db')
        with self.assertRaises(PrivateDirectoryUnavailable):result.file_path('linked.db')

    def test_changed_root_or_child_acl_blocks_future_access(self):
        result=self.create();(result.path/'sessions.db').write_bytes(b'synthetic-only')
        self.assertEqual(result.file_path('sessions.db'),result.path/'sessions.db')
        self.api.failed=True
        with self.assertRaises(PrivateDirectoryUnavailable):result.file_path('sessions.db')

    def test_reparse_parent_rejected_before_native_creation(self):
        original=Path.lstat
        def fake(path,*a,**k):
            if path==self.root:return SimpleNamespace(st_mode=0o040700,st_file_attributes=0x400)
            return original(path,*a,**k)
        with patch.object(Path,'lstat',fake):
            with self.assertRaises(PrivateDirectoryUnavailable):self.create()
        self.assertEqual(self.api.created,[])

    def test_workspace_default_off_and_guard_failure_blocks_before_db_creation(self):
        directory=self.create();session=EngineSession('synthetic-session',SimulationRegistry());state=session.resume();self.addCleanup(session.stop)
        with patch('backend.livecue.application.private_workspace.PrivateDirectory.create',return_value=directory):
            workspace=PrivateArchiveWorkspace.create(session,self.root,'ignored',user_confirmed=True)
        self.addCleanup(workspace.close)
        self.assertEqual(workspace.archive.choice,StorageChoice());self.assertEqual(list(directory.path.iterdir()),[])
        workspace.archive.set_choice(StorageChoice(True),user_confirmed=True)
        ticket=workspace.archive.reserve('final_transcript',Identity(state.session_id,1,1,state.epoch,'req-1'));self.api.failed=True
        with self.assertRaises(ArchiveDenied):workspace.archive.save_transcript(ticket,TranscriptEvent('seg-1',1,'합성 guard 검사'),Cancellation(time.monotonic()+10,time.monotonic))
        self.assertFalse((directory.path/'sessions.db').exists())
        with self.assertRaises(ArchiveDenied):workspace.archive.reserve('final_transcript',Identity(state.session_id,1,1,state.epoch,'req-2'))

    def test_workspace_constructor_failure_closes_directory(self):
        directory=self.create()
        with patch('backend.livecue.application.private_workspace.PrivateDirectory.create',return_value=directory),patch('backend.livecue.application.private_workspace.SessionArchive',side_effect=ValueError('synthetic')):
            with self.assertRaises(ValueError):PrivateArchiveWorkspace.create(None,self.root,'ignored',user_confirmed=True)
        self.assertIsNone(directory._handle)
