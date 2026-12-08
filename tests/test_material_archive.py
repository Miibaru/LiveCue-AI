from dataclasses import replace
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event,Thread
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'scripts'))
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.material_archive import MaterialDraftArchive,MaterialArchiveDenied
from backend.livecue.application.session_archive import ArchiveDenied,StorageChoice
from backend.livecue.domain.engines import LLMSettings
from backend.livecue.domain.materials import TextFormat
from backend.livecue.providers.contracts import Cancellation,TranscriptEvent
from backend.livecue.storage.protected_session import ProtectedSessionStore
from backend.livecue.storage.session_content import SessionContentStore
from archive_protection_fake import fake_protection_type
from test_private_directory import FakeDirectorySecurity
from material_contract_v2 import encode,validate
from synthetic_presentation import SyntheticPresentationProvider


class MaterialArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory(prefix='livecue-5d3-');self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name).resolve()
        for target,value in [('backend.livecue.security.private_directory.WindowsDirectorySecurity',FakeDirectorySecurity),
                             ('backend.livecue.storage.protected_session.CurrentUserProtection',fake_protection_type())]:
            p=patch(target,value);p.start();self.addCleanup(p.stop)
        self.flow,self.session,self.provider=self.new_flow();self.doc=self.seed(self.flow,self.session)
        self.sink=self.new_sink(self.flow,self.session,'private');self.path=self.root/'private'/'sessions.db'
        self.network=[]
        def denied(*a,**k):self.network.append(True);raise AssertionError('Network forbidden')
        for target in ['socket.create_connection','socket.socket.connect','socket.socket.connect_ex','socket.getaddrinfo']:
            p=patch(target,side_effect=denied);p.start();self.addCleanup(p.stop)
    def tearDown(self):self.assertEqual(self.network,[])
    def new_flow(self):
        p=SyntheticPresentationProvider();s=EngineSession('synthetic-session',SimulationRegistry(llm=(p,)))
        f=MaterialPresentation(s,encoder=encode,validator=validate);self.addCleanup(f.close);return f,s,p
    def new_sink(self,flow,session,name):
        result=MaterialDraftArchive.create(flow,session,self.root,name,user_confirmed=True);self.addCleanup(result.close);return result
    def seed(self,flow,session):
        d=flow.put_material('doc-1',TextFormat.DIRECT,'합성 배터리 충전 시간은 30분😀이다.')
        flow.select_materials((('doc-1',d.revision),),user_confirmed=True)
        flow.put_transcript(TranscriptEvent('speech-1',1,'합성 발표의 충전 조건입니다.'));session.resume();return d
    def token(self):return Cancellation(time.monotonic()+20,time.monotonic)
    def draft(self,request='request-1',flow=None):
        f=flow or self.flow
        self.assertEqual(f.run(f.prepare(request,'배터리 충전'),self.token()).status,'completed')
        return f.drafts()[-1]
    def enable(self,sink=None):
        (sink or self.sink).set_choice(StorageChoice(drafts=True),user_confirmed=True)
    def count(self,path=None):
        with closing(sqlite3.connect(path or self.path)) as c:return c.execute('SELECT count(*) FROM archive_entries').fetchone()[0]
    def test_default_off_creates_only_empty_private_directory(self):
        draft=self.draft();self.assertEqual(self.sink.choice,StorageChoice())
        with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token(),user_confirmed=True)
        self.assertEqual(list(self.path.parent.iterdir()),[])
    def test_explicit_create_choice_and_save_actions_are_independent(self):
        with self.assertRaises(MaterialArchiveDenied):MaterialDraftArchive.create(self.flow,self.session,self.root,'not-created')
        self.assertFalse((self.root/'not-created').exists())
        with self.assertRaises(ArchiveDenied):self.sink.set_choice(StorageChoice(drafts=True))
        self.enable();draft=self.draft()
        with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token())
        self.sink.set_choice(StorageChoice(transcripts=True),user_confirmed=True)
        with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token(),user_confirmed=True)
        self.assertFalse(self.path.exists())
    def test_valid_issued_draft_stores_protected_envelope_and_positions(self):
        draft=self.draft();self.enable();entry=self.sink.save(draft,self.token(),user_confirmed=True)
        record,=self.sink.read_saved(user_confirmed=True);payload=json.loads(record.body)
        self.assertEqual(record.entry_id,entry);self.assertEqual(payload['format'],'livecue.review-draft.v1')
        self.assertTrue(payload['card']['review_required']);self.assertEqual(payload['reference_spans'][0]['document_id'],'doc-1')
        self.assertEqual({r.kind for r in record.evidence},{'transcript','reference'})
        self.assertNotIn(self.doc.text,self.path.read_bytes().decode('latin1'))
        with closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT typeof(payload) FROM archive_entries').fetchone()[0],'blob')
    def test_forged_raw_copied_or_other_flow_draft_cannot_create_db(self):
        draft=self.draft();other,os,_=self.new_flow();self.seed(other,os);other_draft=self.draft(flow=other)
        self.enable()
        for value in [draft.body,replace(draft),other_draft]:
            with self.assertRaises(MaterialArchiveDenied):self.sink.save(value,self.token(),user_confirmed=True)
        self.assertFalse(self.path.exists())
    def test_wrong_session_object_rejected_before_new_directory(self):
        _,other,_=self.new_flow()
        with self.assertRaises(MaterialArchiveDenied):MaterialDraftArchive.create(self.flow,other,self.root,'wrong',user_confirmed=True)
        self.assertFalse((self.root/'wrong').exists())
    def test_material_edit_delete_and_deselect_revoke_old_review(self):
        for index,action in enumerate(['edit','delete','deselect']):
            f,s,_=self.new_flow();d=self.seed(f,s);sink=self.new_sink(f,s,'scope'+str(index));self.enable(sink);draft=self.draft(flow=f)
            if action=='edit':f.put_material('doc-1',TextFormat.DIRECT,d.text,expected_revision=d.revision)
            elif action=='delete':f.delete_material('doc-1',expected_revision=d.revision)
            else:f.select_materials((),user_confirmed=True)
            with self.assertRaises(MaterialArchiveDenied):sink.save(draft,self.token(),user_confirmed=True)
            self.assertFalse((self.root/('scope'+str(index))/'sessions.db').exists())
    def test_pause_config_context_and_stop_revoke_old_review(self):
        for index,action in enumerate(['pause','config','context','stop']):
            f,s,_=self.new_flow();self.seed(f,s);sink=self.new_sink(f,s,'state'+str(index));self.enable(sink);draft=self.draft(flow=f)
            state=s.snapshot()
            if action=='config':s.update_llm(LLMSettings(device='CPU'),expected_revision=state.config_revision)
            elif action=='context':s.update_context(expected_revision=state.context_revision)
            else:getattr(s,action)()
            with self.assertRaises(MaterialArchiveDenied):sink.save(draft,self.token(),user_confirmed=True)
            self.assertFalse((self.root/('state'+str(index))/'sessions.db').exists())
    def test_cancel_before_save_creates_no_db(self):
        draft=self.draft();self.enable();token=self.token();token.cancel()
        with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,token,user_confirmed=True)
        self.assertFalse(self.path.exists())
    def test_cancel_after_row_protection_rolls_back_before_sqlite_commit(self):
        draft=self.draft();self.enable();token=self.token();original=ProtectedSessionStore._encode_payload
        def encode_then_cancel(store,record):
            blob=original(store,record);token.cancel();return blob
        with patch.object(ProtectedSessionStore,'_encode_payload',encode_then_cancel):
            with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,token,user_confirmed=True)
        self.assertEqual(self.count(),0)
        with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token(),user_confirmed=True)
    def test_expiry_after_protection_rolls_back(self):
        draft=self.draft();self.enable();now=[0.];token=Cancellation(10.,lambda:now[0]);original=ProtectedSessionStore._encode_payload
        def expire(store,record):
            value=original(store,record);now[0]=11.;return value
        with patch.object(ProtectedSessionStore,'_encode_payload',expire):
            with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,token,user_confirmed=True)
        self.assertEqual(self.count(),0)
    def test_reentrant_opt_out_after_insert_preparation_rolls_back(self):
        draft=self.draft();self.enable();original=ProtectedSessionStore._encode_payload
        def revoke(store,record):
            value=original(store,record);self.sink.set_choice(StorageChoice(),user_confirmed=True);return value
        with patch.object(ProtectedSessionStore,'_encode_payload',revoke):
            with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token(),user_confirmed=True)
        self.assertEqual(self.count(),0);self.assertFalse(self.sink.choice.drafts)
    def test_acl_failure_after_protection_rolls_back(self):
        draft=self.draft();self.enable();original=ProtectedSessionStore._encode_payload
        def revoke(store,record):
            value=original(store,record);self.sink._workspace.directory._api.failed=True;return value
        with patch.object(ProtectedSessionStore,'_encode_payload',revoke):
            with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token(),user_confirmed=True)
        self.assertEqual(self.count(),0)
    def test_duplicate_review_not_retried_after_choice_toggle(self):
        draft=self.draft();self.enable();self.sink.save(draft,self.token(),user_confirmed=True)
        self.sink.set_choice(StorageChoice(),user_confirmed=True);self.enable()
        with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token(),user_confirmed=True)
        self.assertEqual(self.count(),1)
    def test_pending_validator_cannot_authorize_a_body_without_active_save(self):
        draft=self.draft();self.enable()
        with self.assertRaises(ArchiveDenied):self.sink._validate_pending(draft.identity,draft.body)
        self.assertFalse(self.path.exists())
    def test_read_and_delete_require_action_delete_resets_choice(self):
        draft=self.draft();self.enable();self.sink.save(draft,self.token(),user_confirmed=True)
        with self.assertRaises(ArchiveDenied):self.sink.read_saved()
        with self.assertRaises(ArchiveDenied):self.sink.delete_saved()
        result=self.sink.delete_saved(user_confirmed=True)
        self.assertEqual(result['deleted_drafts'],1);self.assertEqual(self.sink.choice,StorageChoice());self.assertEqual(self.count(),0)
    def test_explicit_opt_out_wins_before_waiting_save_admission(self):
        draft=self.draft();self.enable();attempt=Event();errors=[]
        def save():
            attempt.set()
            try:self.sink.save(draft,self.token(),user_confirmed=True)
            except MaterialArchiveDenied:errors.append('denied')
        with self.flow._lock:
            thread=Thread(target=save);thread.start();self.assertTrue(attempt.wait(2))
            self.sink.set_choice(StorageChoice(),user_confirmed=True)
        thread.join(3);self.assertFalse(thread.is_alive());self.assertEqual(errors,['denied']);self.assertFalse(self.path.exists())
    def commit_race(self,action):
        draft=self.draft();self.enable();entered=Event();release=Event();attempt=Event();done=Event();results=[];errors=[];original=SessionContentStore._commit
        def blocked(store):
            if store._conn.execute('SELECT count(*) FROM archive_entries').fetchone()[0]==1:
                entered.set()
                if not release.wait(3):raise RuntimeError('Synthetic timeout')
            return original(store)
        def save():
            try:results.append(self.sink.save(draft,self.token(),user_confirmed=True))
            except Exception as exc:errors.append(type(exc).__name__)
        def mutate():
            attempt.set()
            try:
                if action=='choice':self.sink.set_choice(StorageChoice(),user_confirmed=True)
                elif action=='edit':self.flow.put_material('doc-1',TextFormat.DIRECT,self.doc.text,expected_revision=self.doc.revision)
                else:self.session.stop()
            except Exception as exc:errors.append(type(exc).__name__)
            finally:done.set()
        saver=Thread(target=save);mutation=Thread(target=mutate)
        with patch.object(SessionContentStore,'_commit',blocked):
            saver.start()
            try:
                self.assertTrue(entered.wait(2));mutation.start();self.assertTrue(attempt.wait(2));self.assertFalse(done.wait(.03))
            finally:
                release.set();saver.join(3)
                if mutation.ident is not None:mutation.join(3)
        self.assertFalse(saver.is_alive());self.assertFalse(mutation.is_alive());self.assertEqual(errors,[])
        self.assertEqual(len(results),1);self.assertTrue(done.is_set());self.assertEqual(self.count(),1)
        # The committed historical row is kept. It cannot authorize another save.
        with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token(),user_confirmed=True)
    def test_save_commit_wins_then_opt_out_completes_no_further_save(self):self.commit_race('choice')
    def test_save_commit_wins_then_material_edit_revokes_memory_review(self):
        self.commit_race('edit');self.assertEqual(self.flow.drafts(),())
        self.assertLess(self.sink.read_saved(user_confirmed=True)[0].identity.context_revision,self.session.snapshot().context_revision)
    def test_save_commit_wins_then_stop_completes(self):self.commit_race('stop')
    def test_commit_io_failure_rolls_back_and_does_not_auto_retry(self):
        draft=self.draft();self.enable();original=SessionContentStore._commit
        def fail_row(store):
            if store._conn.execute('SELECT count(*) FROM archive_entries').fetchone()[0]:raise OSError('Synthetic IO failure')
            return original(store)
        with patch.object(SessionContentStore,'_commit',fail_row):
            with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token(),user_confirmed=True)
        self.assertEqual(self.count(),0)
        with self.assertRaises(MaterialArchiveDenied):self.sink.save(draft,self.token(),user_confirmed=True)


if __name__=='__main__':unittest.main()
