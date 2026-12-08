from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event,Thread
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'scripts'))
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.session_archive import ArchiveDenied,SessionArchive,StorageChoice
from backend.livecue.providers.contracts import Cancellation,Identity,TranscriptEvent
from backend.livecue.security.windows_protection import ProtectionUnavailable
from backend.livecue.storage.session_content import ArchiveRecord,EvidenceRef
from backend.livecue.storage.protected_session import ProtectedSessionStore as SessionContentStore
from archive_protection_fake import fake_protection_type
from backend.livecue.storage.sqlite_policy import SQLitePolicyStore,StorageUnavailable
from backend.livecue.storage.protected_backup import BackupUnavailable,MAGIC,ENVELOPE,_decode,_encode,delete_backup,read_backup,restore_new,write_backup


class ArchiveMaintenanceTests(unittest.TestCase):
    def setUp(self):
        p=patch('backend.livecue.storage.protected_session.CurrentUserProtection',fake_protection_type());p.start();self.addCleanup(p.stop)
        self.temp=TemporaryDirectory(prefix='livecue-4c3-');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.path=self.root/'synthetic-content.db';self.backup=self.root/'synthetic.lcuebak'
        self.session=EngineSession('synthetic-session',SimulationRegistry());state=self.session.resume();self.addCleanup(self.session.stop)
        self.identity=Identity(state.session_id,1,1,state.epoch,'req-1')
        self.archive=SessionArchive(self.session,self.path);self.addCleanup(self.archive.close)
        self.archive.set_choice(StorageChoice(True),user_confirmed=True)
        self.token=Cancellation(time.monotonic()+30,time.monotonic)
        self.event=TranscriptEvent('synthetic-segment',1,'합성 삭제 표식 739125 입니다.')
        self.records={};mapping=self.records
        class FakeProtection:
            # Test-only indirection, not cryptography or a production fallback.
            def protect(self,data):
                key=b'SYNTHETIC-NOT-CRYPTO-'+uuid4().hex.encode();mapping[key]=data;return key
            def unprotect(self,data):
                if data not in mapping:raise ProtectionUnavailable('synthetic-rejection')
                return mapping[data]
        p=patch('backend.livecue.storage.protected_backup.CurrentUserProtection',FakeProtection);p.start();self.addCleanup(p.stop)
        self.network=[]
        def deny(*a,**k):self.network.append(True);raise AssertionError('Network forbidden')
        for name in ['socket.create_connection','socket.socket.connect','socket.socket.connect_ex','socket.getaddrinfo']:
            p=patch(name,side_effect=deny);p.start();self.addCleanup(p.stop)

    def tearDown(self):self.assertEqual(self.network,[])

    def save(self):
        ticket=self.archive.reserve('final_transcript',self.identity)
        self.archive.save_transcript(ticket,self.event,self.token)
        return self.archive.read_saved(user_confirmed=True)[0]

    def extra(self,entry_id='draft-1',*,session_id=None,kind='review_draft',refs=None):
        return ArchiveRecord(entry_id,replace(self.identity,session_id=session_id or self.identity.session_id,request_id=entry_id),kind,1,entry_id,'합성 카드 발췌입니다.',
            refs if refs is not None else (EvidenceRef(self.event.segment_id,1,'transcript'),))

    def test_confirmations_do_not_read_or_write(self):
        for action in [lambda:self.archive.delete_saved(),lambda:self.archive.backup_saved(self.backup),lambda:read_backup(self.backup,self.identity.session_id),lambda:restore_new(self.backup,self.root/'new.db',self.identity.session_id),lambda:delete_backup(self.backup)]:
            with self.assertRaises((ArchiveDenied,BackupUnavailable)):action()
        self.assertEqual(list(self.root.iterdir()),[])

    def test_session_delete_revokes_tickets_and_keeps_other_session(self):
        self.save();pending=self.archive.reserve('final_transcript',replace(self.identity,request_id='pending'))
        self.archive._store.append(self.extra(session_id='other-session'))
        result=self.archive.delete_saved(user_confirmed=True)
        self.assertEqual(result['deleted_transcripts'],1);self.assertFalse(result['physical_erase_guaranteed'])
        self.assertEqual(self.archive.choice,StorageChoice())
        self.assertEqual(self.archive.read_saved(user_confirmed=True),())
        self.assertEqual(len(self.archive._store.read_session('other-session')),1)
        with self.assertRaises(ArchiveDenied):self.archive.save_transcript(pending,self.event,self.token)

    def test_transcript_delete_cascades_quoted_drafts_but_keeps_reference_only(self):
        self.save();self.archive._store.append(self.extra());self.archive._store.append(self.extra('ref-only',refs=(EvidenceRef('ref-1',1,'reference'),)))
        result=self.archive.delete_saved(frozenset({'final_transcript'}),user_confirmed=True)
        self.assertEqual((result['deleted_transcripts'],result['deleted_drafts']),(1,1))
        self.assertEqual([r.entry_id for r in self.archive.read_saved(user_confirmed=True)],['ref-only'])
        self.assertNotIn(self.event.text.encode('utf-8'),self.path.read_bytes())
        self.assertFalse(Path(str(self.path)+'-journal').exists())
        self.assertFalse(Path(str(self.path)+'-wal').exists())

    def test_transcript_category_removes_quotes_when_no_full_transcript_was_saved(self):
        self.save();self.archive.delete_saved(user_confirmed=True)
        self.archive._store.append(self.extra())
        result=self.archive.delete_saved(frozenset({'final_transcript'}),user_confirmed=True)
        self.assertEqual((result['deleted_transcripts'],result['deleted_drafts']),(0,1))

    def test_draft_only_delete_retains_final_transcript_and_backups(self):
        self.save();self.archive._store.append(self.extra());self.archive.backup_saved(self.backup,user_confirmed=True)
        result=self.archive.delete_saved(frozenset({'review_draft'}),user_confirmed=True)
        self.assertEqual((result['deleted_transcripts'],result['deleted_drafts']),(0,1));self.assertTrue(self.backup.exists());self.assertFalse(result['backups_affected'])

    def test_policy_database_is_unchanged_by_delete_backup_restore(self):
        policy_path=self.root/'policy.db';policy=SQLitePolicyStore(policy_path);policy.close()
        before=hashlib.sha256(policy_path.read_bytes()).hexdigest()
        self.save();self.archive.backup_saved(self.backup,user_confirmed=True);self.archive.delete_saved(user_confirmed=True)
        restore_new(self.backup,self.root/'restored.db',self.identity.session_id,user_confirmed=True)
        self.assertEqual(hashlib.sha256(policy_path.read_bytes()).hexdigest(),before)

    def test_delete_commit_failure_rolls_back_and_disables_saving(self):
        self.save()
        with patch.object(self.archive._store,'_commit',side_effect=OSError(self.event.text)):
            with self.assertRaises(ArchiveDenied) as caught:self.archive.delete_saved(user_confirmed=True)
        self.assertNotIn(self.event.text,str(caught.exception));self.assertEqual(self.archive.choice,StorageChoice())
        with self.assertRaises(ArchiveDenied):self.archive.reserve('final_transcript',replace(self.identity,request_id='new'))
        self.archive.close();store=SessionContentStore(self.path);self.addCleanup(store.close)
        self.assertEqual(len(store.read_session(self.identity.session_id)),1)

    def test_delete_postcommit_ack_failure_never_reports_success(self):
        self.save();commit=self.archive._store._commit
        def failure():commit();raise OSError('synthetic-ack')
        with patch.object(self.archive._store,'_commit',side_effect=failure):
            with self.assertRaises(ArchiveDenied):self.archive.delete_saved(user_confirmed=True)
        self.archive.close();store=SessionContentStore(self.path);self.addCleanup(store.close)
        self.assertEqual(store.read_session(self.identity.session_id),())

    def test_backup_roundtrip_metadata_and_restore_default_off(self):
        record=self.save();report=self.archive.backup_saved(self.backup,user_confirmed=True)
        self.assertTrue(report['protected']);self.assertEqual(report['policy_records'],0)
        restored_path=self.root/'restored.db';report=restore_new(self.backup,restored_path,self.identity.session_id,user_confirmed=True)
        self.assertFalse(report['saving_enabled'])
        restored=SessionArchive(self.session,restored_path);self.addCleanup(restored.close)
        self.assertEqual(restored.choice,StorageChoice());self.assertEqual(restored.read_saved(user_confirmed=True),(record,))
        self.assertNotIn(self.event.text.encode(),self.backup.read_bytes())

    def test_overwrite_and_wrong_session_are_denied_without_changes(self):
        self.save();self.archive.backup_saved(self.backup,user_confirmed=True);before=self.backup.read_bytes()
        with self.assertRaises(ArchiveDenied):self.archive.backup_saved(self.backup,user_confirmed=True)
        self.assertEqual(self.backup.read_bytes(),before)
        with self.assertRaises(BackupUnavailable):read_backup(self.backup,'other-session',user_confirmed=True)
        target=self.root/'target.db';target.write_bytes(b'synthetic-preserve')
        with self.assertRaises(BackupUnavailable):restore_new(self.backup,target,self.identity.session_id,user_confirmed=True)
        self.assertEqual(target.read_bytes(),b'synthetic-preserve')

    def test_native_protection_failure_has_no_plaintext_fallback_or_file(self):
        self.save()
        with patch('backend.livecue.storage.protected_backup.CurrentUserProtection',side_effect=ProtectionUnavailable(self.event.text)):
            with self.assertRaises(ArchiveDenied) as caught:self.archive.backup_saved(self.backup,user_confirmed=True)
        self.assertFalse(self.backup.exists());self.assertNotIn(self.event.text,str(caught.exception))

    def test_corrupt_truncated_or_plaintext_backup_is_rejected_before_target_creation(self):
        self.save();self.archive.backup_saved(self.backup,user_confirmed=True);valid=self.backup.read_bytes()
        for invalid in [b'not a backup',valid[:10],valid[:-1]+b'X']:
            self.backup.write_bytes(invalid);target=self.root/'restored.db'
            with self.assertRaises(BackupUnavailable):restore_new(self.backup,target,self.identity.session_id,user_confirmed=True)
            self.assertFalse(target.exists())

    def test_inner_format_checksum_policy_injection_and_duplicate_records_rejected(self):
        record=self.save();plain=_encode((record,),self.identity.session_id)
        with self.assertRaises(ValueError):_decode(plain[:-1]+b'X',self.identity.session_id)
        def envelope(data):
            p=json.dumps(data,ensure_ascii=False).encode();return ENVELOPE+hashlib.sha256(p).digest()+p
        payload=json.loads(plain[len(ENVELOPE)+32:]);payload['policies']=[]
        with self.assertRaises(ValueError):_decode(envelope(payload),self.identity.session_id)
        payload.pop('policies');payload['records']*=2
        with self.assertRaises(ValueError):_decode(envelope(payload),self.identity.session_id)

    def test_restore_transaction_failure_cleans_only_owned_destination(self):
        self.save();self.archive.backup_saved(self.backup,user_confirmed=True);target=self.root/'restored.db'
        with patch.object(SessionContentStore,'restore_empty',side_effect=StorageUnavailable('synthetic-failure')):
            with self.assertRaises(BackupUnavailable):restore_new(self.backup,target,self.identity.session_id,user_confirmed=True)
        self.assertFalse(target.exists());self.assertTrue(self.backup.exists());self.assertTrue(self.path.exists())

    def test_selected_backup_delete_never_removes_database_or_other_backup(self):
        self.save();self.archive.backup_saved(self.backup,user_confirmed=True)
        other=self.root/'keep.lcuebak';other.write_bytes(self.backup.read_bytes())
        self.assertTrue(delete_backup(self.backup,user_confirmed=True)['deleted']);self.assertTrue(other.exists());self.assertTrue(self.path.exists())
        with self.assertRaises(BackupUnavailable):delete_backup(self.path,user_confirmed=True)

    def test_backup_fsync_failure_cleans_ciphertext_file(self):
        self.save()
        with patch('backend.livecue.storage.protected_backup.os.fsync',side_effect=OSError('synthetic-disk-full')):
            with self.assertRaises(ArchiveDenied):self.archive.backup_saved(self.backup,user_confirmed=True)
        self.assertFalse(self.backup.exists())

    def test_invalid_delete_scope_and_restore_capacity_are_rejected(self):
        record=self.save()
        with self.assertRaises(ArchiveDenied):self.archive.delete_saved(frozenset({'policies'}),user_confirmed=True)
        with patch('backend.livecue.storage.protected_backup.MAX_ROWS',0):
            with self.assertRaises(BackupUnavailable):write_backup((record,),self.identity.session_id,self.backup,user_confirmed=True)
        self.assertFalse(self.backup.exists())
