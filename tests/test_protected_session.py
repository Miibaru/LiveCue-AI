from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'scripts'))
from archive_protection_fake import fake_protection_type
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.session_archive import ArchiveDenied,SessionArchive,StorageChoice
from backend.livecue.providers.contracts import Identity
from backend.livecue.security.windows_protection import ProtectionUnavailable
from backend.livecue.storage.session_content import ArchiveRecord,SessionContentStore
from backend.livecue.storage.protected_session import ProtectedSessionStore,ROW_MAGIC,migrate_legacy_session
from backend.livecue.storage.sqlite_policy import SQLitePolicyStore,StorageUnavailable
from backend.livecue.storage.protected_backup import restore_new,write_backup


class ProtectedSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory(prefix='livecue-4c3b-');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.path=self.root/'protected.db';self.legacy_path=self.root/'legacy.db'
        self.fake=fake_protection_type()
        p=patch('backend.livecue.storage.protected_session.CurrentUserProtection',self.fake);p.start();self.addCleanup(p.stop)
        self.record=ArchiveRecord('entry-1',Identity('synthetic-session',1,1,2,'req-1'),'final_transcript',3,'synthetic-source','합성 보호 본문 587394 입니다.')
        self.network=[]
        def deny(*a,**k):self.network.append(True);raise AssertionError('Network forbidden')
        for name in ['socket.create_connection','socket.socket.connect','socket.socket.connect_ex','socket.getaddrinfo']:
            p=patch(name,side_effect=deny);p.start();self.addCleanup(p.stop)

    def tearDown(self):self.assertEqual(self.network,[])

    def legacy(self):
        store=SessionContentStore(self.legacy_path,create=True);store.append(self.record);store.close()

    def protected(self):
        store=ProtectedSessionStore(self.path,create=True);self.addCleanup(store.close)
        return store

    def test_schema_two_blob_and_routing_metadata_exposure(self):
        store=self.protected();store.append(self.record)
        self.assertEqual(store.read_session(self.record.identity.session_id),(self.record,))
        conn=sqlite3.connect(self.path)
        try:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0],2)
            row=conn.execute('SELECT session_id,kind,typeof(payload) FROM archive_entries').fetchone()
            self.assertEqual(row,(self.record.identity.session_id,'final_transcript','blob'))
        finally:conn.close()
        self.assertNotIn(self.record.body.encode(),self.path.read_bytes())
        self.assertIn(self.record.identity.session_id.encode(),self.path.read_bytes())

    def test_legacy_default_rejected_without_rewrite(self):
        self.legacy();before=self.legacy_path.read_bytes()
        with self.assertRaises(StorageUnavailable):ProtectedSessionStore(self.legacy_path)
        self.assertEqual(self.legacy_path.read_bytes(),before)

    def test_explicit_migration_preserves_source_and_selected_session(self):
        self.legacy();legacy=SessionContentStore(self.legacy_path)
        legacy.append(replace(self.record,entry_id='other',identity=replace(self.record.identity,session_id='other-session')));legacy.close()
        before=self.legacy_path.read_bytes()
        result=migrate_legacy_session(self.legacy_path,self.path,self.record.identity.session_id,user_confirmed=True)
        self.assertTrue(result['source_plaintext_retained']);self.assertEqual(result['records'],1)
        self.assertEqual(self.legacy_path.read_bytes(),before)
        store=ProtectedSessionStore(self.path);self.addCleanup(store.close)
        self.assertEqual(store.read_session(self.record.identity.session_id),(self.record,));self.assertEqual(store.read_session('other-session'),())
        self.assertNotIn(self.record.body.encode(),self.path.read_bytes())

    def test_migration_requires_action_and_absent_destination(self):
        self.legacy()
        with self.assertRaises(StorageUnavailable):migrate_legacy_session(self.legacy_path,self.path,self.record.identity.session_id)
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b'synthetic-target-preserve')
        with self.assertRaises(StorageUnavailable):migrate_legacy_session(self.legacy_path,self.path,self.record.identity.session_id,user_confirmed=True)
        self.assertEqual(self.path.read_bytes(),b'synthetic-target-preserve')

    def test_protection_preflight_failure_does_not_create_output(self):
        with patch('backend.livecue.storage.protected_session.CurrentUserProtection',side_effect=ProtectionUnavailable(self.record.body)):
            with self.assertRaises(StorageUnavailable) as caught:ProtectedSessionStore(self.path,create=True)
        self.assertNotIn(self.record.body,str(caught.exception));self.assertEqual(list(self.root.iterdir()),[])

    def test_write_protection_failure_has_no_plaintext_fallback(self):
        store=self.protected()
        with patch.object(store._protection,'protect',side_effect=ProtectionUnavailable(self.record.body)):
            with self.assertRaises(StorageUnavailable):store.append(self.record)
        self.assertNotIn(self.record.body.encode(),self.path.read_bytes())
        with self.assertRaises(StorageUnavailable):store.append(self.record)

    def test_different_user_simulation_fails_closed(self):
        store=self.protected();store.append(self.record);store.close();before=self.path.read_bytes()
        with patch('backend.livecue.storage.protected_session.CurrentUserProtection',fake_protection_type()):
            with self.assertRaises(StorageUnavailable):ProtectedSessionStore(self.path)
        self.assertEqual(self.path.read_bytes(),before)

    def test_row_swap_detected_by_protected_identity_binding(self):
        store=self.protected();store.append(self.record)
        other=replace(self.record,entry_id='entry-2',identity=replace(self.record.identity,request_id='req-2'));store.append(other);store.close()
        conn=sqlite3.connect(self.path);rows=conn.execute('SELECT entry_id,payload FROM archive_entries ORDER BY entry_id').fetchall()
        conn.execute('UPDATE archive_entries SET payload=? WHERE entry_id=?',(rows[1][1],rows[0][0]));conn.commit();conn.close()
        with self.assertRaises(StorageUnavailable):ProtectedSessionStore(self.path)

    def test_plaintext_sql_payload_rejected_by_schema(self):
        store=self.protected();store.append(self.record)
        conn=sqlite3.connect(self.path)
        try:
            with self.assertRaises(sqlite3.IntegrityError):conn.execute('UPDATE archive_entries SET payload=?',('plain synthetic body',))
            conn.rollback()
        finally:conn.close()
        self.assertEqual(store.read_session(self.record.identity.session_id),(self.record,))

    def test_wrong_domain_blob_and_inner_checksum_are_rejected(self):
        store=self.protected();store.append(self.record)
        with patch.object(store._protection,'unprotect',return_value=ROW_MAGIC+b'0'*32+b'{}'):
            with self.assertRaises(StorageUnavailable):store.read_session(self.record.identity.session_id)
        store.close()
        wrong=self.fake().protect(b'synthetic other domain',purpose=b'other-purpose')
        conn=sqlite3.connect(self.path);conn.execute('UPDATE archive_entries SET payload=?',(wrong,));conn.commit();conn.close()
        with self.assertRaises(StorageUnavailable):ProtectedSessionStore(self.path)

    def test_failed_migration_cleans_new_file_preserves_plaintext_source(self):
        self.legacy();before=self.legacy_path.read_bytes()
        with patch.object(ProtectedSessionStore,'restore_empty',side_effect=StorageUnavailable('synthetic-write-failure')):
            with self.assertRaises(StorageUnavailable):migrate_legacy_session(self.legacy_path,self.path,self.record.identity.session_id,user_confirmed=True)
        self.assertFalse(self.path.exists());self.assertEqual(self.legacy_path.read_bytes(),before)

    def test_policy_database_rejected_and_unchanged(self):
        policy=SQLitePolicyStore(self.legacy_path);policy.close();before=self.legacy_path.read_bytes()
        with self.assertRaises(StorageUnavailable):migrate_legacy_session(self.legacy_path,self.path,self.record.identity.session_id,user_confirmed=True)
        self.assertFalse(self.path.exists());self.assertEqual(self.legacy_path.read_bytes(),before)

    def test_logical_backup_restores_only_to_protected_default(self):
        backup=self.root/'selected.lcuebak'
        with patch('backend.livecue.storage.protected_backup.CurrentUserProtection',self.fake):
            write_backup((self.record,),self.record.identity.session_id,backup,user_confirmed=True)
            restore_new(backup,self.path,self.record.identity.session_id,user_confirmed=True)
        store=ProtectedSessionStore(self.path);self.addCleanup(store.close)
        self.assertEqual(store.read_session(self.record.identity.session_id),(self.record,))
        self.assertNotIn(self.record.body.encode(),self.path.read_bytes())

    def test_restored_archive_choice_stays_off(self):
        self.legacy();migrate_legacy_session(self.legacy_path,self.path,self.record.identity.session_id,user_confirmed=True)
        session=EngineSession(self.record.identity.session_id,SimulationRegistry());session.resume();self.addCleanup(session.stop)
        archive=SessionArchive(session,self.path);self.addCleanup(archive.close)
        self.assertEqual(archive.choice,StorageChoice());self.assertEqual(archive.read_saved(user_confirmed=True),(self.record,))

    def test_unconfirmed_or_wrong_scope_migration_never_creates_db(self):
        self.legacy()
        for session in ['not-saved',None]:
            with self.assertRaises(StorageUnavailable):migrate_legacy_session(self.legacy_path,self.path,session,user_confirmed=True)
            self.assertFalse(self.path.exists())
