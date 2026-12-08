from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT));sys.path.insert(0, str(ROOT/'scripts'))

from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.application.session_archive import ArchiveDenied, SessionArchive, StorageChoice
from backend.livecue.providers.contracts import Cancellation, Identity, TranscriptEvent
from backend.livecue.storage.session_content import decode
from backend.livecue.storage.protected_session import ProtectedSessionStore as SessionContentStore
from archive_protection_fake import fake_protection_type
from backend.livecue.storage.sqlite_policy import SQLitePolicyStore, StorageUnavailable
from archive_contract_v2 import validator_for
from llm_contract import request_from_dict


class SessionArchiveTests(unittest.TestCase):
    def setUp(self):
        p=patch('backend.livecue.storage.protected_session.CurrentUserProtection',fake_protection_type());p.start();self.addCleanup(p.stop)
        self.temp = TemporaryDirectory(prefix='livecue-4c2-');self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'synthetic-content.db'
        self.session = EngineSession('synthetic-session', SimulationRegistry())
        self.state = self.session.resume();self.addCleanup(self.session.stop)
        self.identity = Identity(self.state.session_id, 1, 1, self.state.epoch, 'request-1')
        self.archive = SessionArchive(self.session, self.path);self.addCleanup(self.archive.close)
        self.event = TranscriptEvent('synthetic-segment', 3, '합성 저장 검사입니다.')
        self.token = Cancellation(time.monotonic()+30, time.monotonic)
        self.network = []
        def deny(*a, **k):self.network.append(True);raise AssertionError('Network forbidden')
        for target in ['socket.create_connection','socket.socket.connect','socket.socket.connect_ex','socket.getaddrinfo']:
            p=patch(target,side_effect=deny);p.start();self.addCleanup(p.stop)

    def tearDown(self):self.assertEqual(self.network, [])

    def ticket(self, kind='final_transcript'):
        self.archive.set_choice(StorageChoice(True, kind=='review_draft'), user_confirmed=True)
        return self.archive.reserve(kind,self.identity)

    def save(self, ticket=None):
        return self.archive.save_transcript(ticket or self.ticket(),self.event,self.token)

    def grounded(self, index=0):
        fixture=json.loads((ROOT/'tests/fixtures/synthetic/llm-contract-v2-cases.json').read_text(encoding='utf-8'))
        self.assertTrue(fixture['synthetic']);self.assertFalse(fixture['contains_user_data'])
        case=fixture['cases'][index];ids={'session_id':self.identity.session_id,'request_id':self.identity.request_id,'config_revision':1,'context_revision':1}
        request=request_from_dict({**case['request'],**ids})
        self.archive._validator=validator_for(request)
        return json.dumps({**case['response'],**ids},ensure_ascii=False)

    def test_default_off_does_not_create_any_file(self):
        with self.assertRaises(ArchiveDenied):self.archive.reserve('final_transcript',self.identity)
        with self.assertRaises(ArchiveDenied):self.archive.read_saved()
        self.assertEqual(list(self.path.parent.iterdir()),[])

    def test_explicit_action_and_separate_choices(self):
        with self.assertRaises(ArchiveDenied):self.archive.set_choice(StorageChoice(True,True))
        with self.assertRaises(ValueError):StorageChoice(transcripts=1)
        self.archive.set_choice(StorageChoice(drafts=True),user_confirmed=True)
        with self.assertRaises(ArchiveDenied):self.archive.reserve('final_transcript',self.identity)
        self.assertFalse(self.path.exists())

    def test_final_transcript_reopens_and_choice_resets(self):
        self.save();self.archive.close()
        reopened=SessionArchive(self.session,self.path);self.addCleanup(reopened.close)
        self.assertEqual(reopened.choice,StorageChoice())
        with self.assertRaises(ArchiveDenied):reopened.reserve('final_transcript',self.identity)
        row,=reopened.read_saved(user_confirmed=True)
        self.assertEqual((row.body,row.source_id,row.event_revision),(self.event.text,self.event.segment_id,3))
        self.assertEqual(row.identity,self.identity)
        self.assertNotIn(self.event.text,repr(row))

    def test_partial_invalid_audio_and_raw_generation_rejected(self):
        ticket=self.ticket()
        for event in [replace(self.event,is_final=False),replace(self.event,revision=True),replace(self.event,text='\ud800'),b'raw-audio']:
            with self.assertRaises(ArchiveDenied):self.archive.save_transcript(ticket,event,self.token)
        with self.assertRaises(ArchiveDenied):self.archive.reserve('raw_audio',self.identity)
        draft=self.ticket('review_draft')
        with self.assertRaises(ArchiveDenied):self.archive.save_generation(draft,'{}',self.token)
        self.assertFalse(self.path.exists())

    def test_v2_draft_persists_only_validated_card_and_refs(self):
        raw=self.grounded();ticket=self.ticket('review_draft')
        self.archive.save_generation(ticket,raw,self.token)
        row,=self.archive.read_saved(user_confirmed=True)
        card=json.loads(row.body)
        self.assertTrue(card['review_required']);self.assertNotIn('instruction',card)
        self.assertEqual({r.kind for r in row.evidence},{'transcript','reference'})
        self.assertEqual({r.revision for r in row.evidence},{2,3})
        conn=sqlite3.connect(self.path)
        try:
            self.assertEqual(conn.execute('PRAGMA application_id').fetchone()[0],0x4C435332)
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0],'delete')
            self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),[('archive_entries',)])
        finally:conn.close()

    def test_bad_grounding_and_identity_never_write(self):
        raw=json.loads(self.grounded());ticket=self.ticket('review_draft')
        for mutation in [lambda d:d.update(request_id='wrong'),lambda d:d['transcript_evidence'][0].update(quote='합성 없는 인용'),lambda d:d['reference_evidence'][0].update(revision=999)]:
            data=json.loads(json.dumps(raw));mutation(data)
            with self.assertRaises(ArchiveDenied):self.archive.save_generation(ticket,json.dumps(data,ensure_ascii=False),self.token)
        self.assertFalse(self.path.exists())

    def test_opt_out_revokes_old_ticket_even_after_reenable(self):
        ticket=self.ticket();self.archive.set_choice(StorageChoice(),user_confirmed=True)
        self.archive.set_choice(StorageChoice(True),user_confirmed=True)
        with self.assertRaises(ArchiveDenied):self.save(ticket)
        self.assertFalse(self.path.exists())

    def test_cancel_pause_stop_and_context_change_block_save(self):
        for action in ['cancel','pause','stop','context']:
            with self.subTest(action=action):
                session=EngineSession('session-'+action,SimulationRegistry());state=session.resume()
                archive=SessionArchive(session,self.path);self.addCleanup(archive.close)
                archive.set_choice(StorageChoice(True),user_confirmed=True)
                token=Cancellation(time.monotonic()+30,time.monotonic)
                ticket=archive.reserve('final_transcript',Identity(state.session_id,1,1,state.epoch,'req'))
                if action=='cancel':token.cancel()
                elif action=='context':session.update_context(expected_revision=1)
                else:getattr(session,action)()
                with self.assertRaises(ArchiveDenied):archive.save_transcript(ticket,self.event,token)
                archive.close();session.stop()
        self.assertFalse(self.path.exists())

    def test_validator_race_with_revocation_returns_without_waiting(self):
        entered=Event();release=Event();out=[];base=validator_for(request_from_dict({**json.loads((ROOT/'tests/fixtures/synthetic/llm-contract-v2-cases.json').read_text(encoding='utf-8'))['cases'][0]['request'], 'session_id':self.identity.session_id,'request_id':self.identity.request_id,'config_revision':1,'context_revision':1}))
        raw=self.grounded()
        def slow(identity,text):entered.set();release.wait(3);return base(identity,text)
        self.archive._validator=slow;ticket=self.ticket('review_draft')
        def work():
            try:self.archive.save_generation(ticket,raw,self.token);out.append('saved')
            except ArchiveDenied:out.append('denied')
        thread=Thread(target=work);thread.start()
        try:
            self.assertTrue(entered.wait(2));self.archive.set_choice(StorageChoice(),user_confirmed=True)
        finally:release.set();thread.join(3)
        self.assertFalse(thread.is_alive());self.assertEqual(out,['denied']);self.assertFalse(self.path.exists())

    def test_duplicate_and_forged_ticket_rejected(self):
        ticket=self.ticket()
        with self.assertRaises(ArchiveDenied):self.save(replace(ticket))
        self.save(ticket)
        with self.assertRaises(ArchiveDenied):self.save(ticket)
        with self.assertRaises(ArchiveDenied):self.archive.reserve('final_transcript',self.identity)
        self.assertEqual(len(self.archive.read_saved(user_confirmed=True)),1)

    def test_commit_failure_is_sticky_and_no_success_or_response_leak(self):
        self.save();ticket=self.archive.reserve('final_transcript',replace(self.identity,request_id='req-2'))
        with patch.object(self.archive._store,'_commit',side_effect=OSError(self.event.text)):
            with self.assertRaises(ArchiveDenied) as caught:self.save(ticket)
        self.assertNotIn(self.event.text,str(caught.exception))
        with self.assertRaises(ArchiveDenied):self.archive.reserve('final_transcript',replace(self.identity,request_id='req-3'))
        self.archive.close();store=SessionContentStore(self.path);self.addCleanup(store.close)
        self.assertEqual(len(store.read_session(self.identity.session_id)),1)

    def test_policy_database_cannot_be_repurposed(self):
        store=SQLitePolicyStore(self.path);store.close();before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        with self.assertRaises(ArchiveDenied):self.save()
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),before)

    def test_foreign_schema_future_version_and_corruption_rejected(self):
        self.save();self.archive.close()
        conn=sqlite3.connect(self.path);conn.execute('PRAGMA user_version=3');conn.commit();conn.close()
        with self.assertRaises(StorageUnavailable):SessionContentStore(self.path)

    def test_external_writer_and_missing_read_dont_create_history(self):
        with self.assertRaises(ArchiveDenied):self.archive.read_saved(user_confirmed=True)
        self.assertFalse(self.path.exists())
        self.save()
        conn=sqlite3.connect(self.path);conn.execute('DELETE FROM archive_entries');conn.commit();conn.close()
        with self.assertRaises(ArchiveDenied):self.archive.read_saved(user_confirmed=True)

    def test_row_corruption_semantic_validation(self):
        self.save();self.archive.close()
        conn=sqlite3.connect(self.path);row=conn.execute('SELECT payload FROM archive_entries').fetchone()[0]
        # A plaintext payload is invalid in the protected schema, even if it
        # contains otherwise plausible record JSON.
        conn.execute('UPDATE archive_entries SET payload=?',(b'invalid-protected-payload',));conn.commit();conn.close()
        with self.assertRaises(StorageUnavailable):SessionContentStore(self.path)
        with self.assertRaises(ValueError):decode('{"entry_id":1,"entry_id":2}')

    def test_row_capacity_and_owner_are_bounded(self):
        self.save()
        with self.assertRaises(StorageUnavailable):SessionContentStore(self.path)
        ticket=self.archive.reserve('final_transcript',replace(self.identity,request_id='req-2'))
        with patch('backend.livecue.storage.session_content.MAX_ROWS',1):
            with self.assertRaises(ArchiveDenied):self.save(ticket)

    def test_session_stop_during_validation_blocks_commit(self):
        raw=self.grounded();base=self.archive._validator;entered=Event();release=Event();out=[]
        def slow(identity,text):entered.set();release.wait(3);return base(identity,text)
        self.archive._validator=slow;ticket=self.ticket('review_draft')
        def work():
            try:self.archive.save_generation(ticket,raw,self.token);out.append('saved')
            except ArchiveDenied:out.append('denied')
        thread=Thread(target=work);thread.start()
        try:self.assertTrue(entered.wait(2));self.session.stop()
        finally:release.set();thread.join(3)
        self.assertEqual(out,['denied']);self.assertFalse(thread.is_alive());self.assertFalse(self.path.exists())

    def test_config_change_and_pause_resume_invalidate_epoch(self):
        ticket=self.ticket();self.session.pause();self.session.resume()
        with self.assertRaises(ArchiveDenied):self.save(ticket)
        identity=replace(self.identity,epoch=self.session.snapshot().epoch,request_id='req-2')
        ticket=self.archive.reserve('final_transcript',identity)
        self.session.update_stt(replace(self.state.settings.stt,device='CPU'),expected_revision=1)
        with self.assertRaises(ArchiveDenied):self.save(ticket)
        self.assertFalse(self.path.exists())

    def test_session_isolation_and_byte_capacity(self):
        self.save()
        other=EngineSession('other-session',SimulationRegistry());other.resume()
        self.archive.close();archive=SessionArchive(other,self.path);self.addCleanup(archive.close)
        self.assertEqual(archive.read_saved(user_confirmed=True),())
        archive.close();store=SessionContentStore(self.path);self.addCleanup(store.close)
        record=replace(store.read_session(self.identity.session_id)[0],entry_id='new-entry',identity=replace(self.identity,request_id='new-req'))
        with patch('backend.livecue.storage.session_content.MAX_TOTAL_BYTES',1):
            with self.assertRaises(StorageUnavailable):store.append(record)

    def test_postcommit_ack_failure_keeps_one_row_without_retry(self):
        self.save();ticket=self.archive.reserve('final_transcript',replace(self.identity,request_id='req-2'))
        commit=self.archive._store._commit
        def ack_failure():commit();raise OSError('synthetic-ack-loss')
        with patch.object(self.archive._store,'_commit',side_effect=ack_failure):
            with self.assertRaises(ArchiveDenied):self.save(ticket)
        with self.assertRaises(ArchiveDenied):self.save(ticket)
        self.archive.close();store=SessionContentStore(self.path);self.addCleanup(store.close)
        self.assertEqual(len(store.read_session(self.identity.session_id)),2)


if __name__=='__main__':unittest.main()
