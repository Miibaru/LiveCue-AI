from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Barrier,Thread
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.storage.protected_branch import ProtectedBranchStore,BranchStoreDenied,APPLICATION_ID
from backend.livecue.storage.experience_branch_codec import encode_branch
from backend.livecue.storage.experience_codec import encode_experience,encode_experience_history,decode_experience_history
from backend.livecue.storage.experience_branch import map_live_revision
from backend.livecue.storage.experience_store import ProtectedExperienceStore
from backend.livecue.storage.sqlite_policy import StorageUnavailable
from archive_protection_fake import fake_protection_type
import test_experience_branch_codec as fixtures


class ProtectedBranchTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.ExperienceBranchCodecTests('test_creation_roundtrip_keeps_origin_revisions_and_exact_history')
        self.addCleanup(self.fixture.doCleanups);self.fixture.setUp()
        self.plan=self.fixture.plan;self.initial=encode_branch(self.plan)
        binding,=self.plan.bindings;library=self.fixture.fixture.target;current=self.fixture.fixture.current
        confirmed=library.confirm(current.experience_id,current.revision,user_confirmed=True)
        self.records=self.fixture.records()
        self.records.append(encode_experience(map_live_revision(binding,confirmed),event_sequence=5))
        self.next=encode_branch(self.plan,history_payload=encode_experience_history(tuple(self.records)))
        self.temp=TemporaryDirectory(prefix='livecue-protected-branch-');self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name).resolve()/'branch.db';self.fake=fake_protection_type()
        for target in ['backend.livecue.storage.protected_branch.CurrentUserProtection','backend.livecue.storage.experience_store.CurrentUserProtection']:
            p=patch(target,self.fake);p.start();self.addCleanup(p.stop)
        self.stores=[];self.addCleanup(self.close_all)

    def close_all(self):
        for store in self.stores:store.close()
    def open(self,*,create=True,initial=None,guard=None,before_commit=None,path=None):
        path=path or self.path
        store=ProtectedBranchStore(path,user_confirmed=True,create=create,initial_payload=(self.initial if initial is None else initial) if create else None,
            path_guard=guard or (lambda:path),before_commit=before_commit)
        self.stores.append(store);return store
    def append(self,store,payload=None,**kwargs):
        return store.append_payload(self.next if payload is None else payload,expected_generation=store.generation,user_confirmed=True,**kwargs)
    def raw_row(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute('SELECT generation,payload FROM branch_state').fetchone()

    def test_confirmation_guard_and_valid_initial_payload_required_before_file(self):
        with self.assertRaises(BranchStoreDenied):ProtectedBranchStore(self.path,create=True,initial_payload=self.initial)
        with self.assertRaises(StorageUnavailable):ProtectedBranchStore(self.path,user_confirmed=True,create=True,initial_payload=self.initial)
        with self.assertRaises(StorageUnavailable):self.open(initial=b'invalid')
        with self.assertRaises(StorageUnavailable):self.open(initial=self.next)
        self.assertFalse(self.path.exists())

    def test_missing_reopen_creates_nothing(self):
        with self.assertRaises(StorageUnavailable):self.open(create=False)
        self.assertFalse(self.path.exists())

    def test_create_has_separate_app_id_and_complete_seed(self):
        store=self.open();self.assertEqual(store.generation,0)
        self.assertEqual(len(store.read().history),4)
        self.assertEqual(store._conn.execute('PRAGMA application_id').fetchone(),(APPLICATION_ID,))
        for pragma,expected in [('journal_mode','delete'),('synchronous',3),('secure_delete',1),('temp_store',2)]:
            self.assertEqual(store._conn.execute('PRAGMA '+pragma).fetchone(),(expected,))

    def test_payload_is_opaque_blob_and_reopen_is_historical_only(self):
        store=self.open();generation,cipher=self.raw_row()
        self.assertIs(type(cipher),bytes);self.assertNotIn(self.initial,cipher)
        self.assertNotIn(self.fixture.fixture.current.text.encode(),self.path.read_bytes())
        store.close();reopened=self.open(create=False)
        self.assertEqual(reopened.generation,generation)
        self.assertTrue(all(not h.snapshot.confirmed for h in reopened.read().history))
        self.assertFalse(hasattr(reopened.read().bindings[0],'live_base'))

    def test_existing_create_never_overwrites_and_second_owner_denied(self):
        store=self.open();before=self.path.read_bytes()
        with self.assertRaises(StorageUnavailable):self.open()
        with self.assertRaises(StorageUnavailable):self.open(create=False)
        self.assertEqual(self.path.read_bytes(),before);self.assertEqual(len(store.read().history),4)

    def test_append_keeps_seed_and_metadata_while_advancing_generation(self):
        store=self.open();old=store.read();self.assertEqual(self.append(store),1)
        new=store.read();self.assertEqual(new.history[:4],old.history)
        self.assertEqual(new.bindings,old.bindings);self.assertEqual(new.event_origins,old.event_origins)
        store.close();self.assertEqual(len(self.open(create=False).read().history),5)

    def test_noop_bad_data_and_wrong_generation_do_not_poison_store(self):
        store=self.open()
        for payload in [self.initial,b'invalid']:
            with self.assertRaises(BranchStoreDenied):self.append(store,payload)
        for generation,confirmed in [(True,True),(1,True),(0,False)]:
            with self.assertRaises(BranchStoreDenied):store.append_payload(self.next,expected_generation=generation,user_confirmed=confirmed)
        self.assertEqual(self.append(store),1)

    def test_namespace_or_source_metadata_replacement_is_denied(self):
        store=self.open();other=replace(self.plan,writer_namespace='c'*32)
        payload=encode_branch(other,history_payload=encode_experience_history(tuple(self.records)))
        with self.assertRaises(BranchStoreDenied):self.append(store,payload)
        self.assertEqual(self.append(store),1)

    def test_prior_appended_history_cannot_be_rewritten(self):
        store=self.open();self.append(store)
        history=decode_experience_history(encode_experience_history(tuple(self.records)))
        changed=self.records.copy()
        snapshot=replace(history[-1].snapshot,confirmed=True,confirmation_revision=999)
        changed[-1]=encode_experience(snapshot,event_sequence=5)
        binding,=self.plan.bindings;library=self.fixture.fixture.target;current=self.fixture.fixture.current
        edited=library.put(current.experience_id,current.text,current.facts,expected_revision=current.revision)
        changed.append(encode_experience(map_live_revision(binding,edited),event_sequence=6))
        payload=encode_branch(self.plan,history_payload=encode_experience_history(tuple(changed)))
        with self.assertRaises(BranchStoreDenied):self.append(store,payload)
        self.assertEqual(store.generation,1)

    def test_clear_and_reopen_prevent_resurrection(self):
        store=self.open();store.clear(expected_generation=0,user_confirmed=True)
        self.assertIsNone(store.read());self.assertEqual(store.generation,1)
        with self.assertRaises(BranchStoreDenied):self.append(store)
        store.close();reopened=self.open(create=False)
        self.assertIsNone(reopened.read());self.assertEqual(reopened.generation,1)

    def test_create_guard_denial_leaves_no_committed_branch(self):
        with self.assertRaises(StorageUnavailable):self.open(before_commit=lambda:False)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),[])

    def test_append_guard_denial_rolls_back_and_fails_closed(self):
        store=self.open();before=self.raw_row()
        with self.assertRaises(StorageUnavailable):self.append(store,before_commit=lambda:False)
        self.assertEqual(self.raw_row(),before)
        with self.assertRaises(StorageUnavailable):store.read()
        store.close();self.assertEqual(len(self.open(create=False).read().history),4)

    def test_commit_io_failure_rolls_back_without_sensitive_diagnostics(self):
        store=self.open();before=self.raw_row()
        with patch.object(store,'_commit',side_effect=OSError('synthetic secret detail')):
            with self.assertRaises(StorageUnavailable) as error:self.append(store)
        self.assertNotIn('secret',str(error.exception));self.assertEqual(self.raw_row(),before)

    def test_protection_failure_never_falls_back_to_plaintext(self):
        store=self.open();before=self.raw_row()
        with patch.object(store._protection,'protect',side_effect=ValueError('synthetic')):
            with self.assertRaises(StorageUnavailable):self.append(store)
        self.assertEqual(self.raw_row(),before)

    def test_preflight_failure_does_not_create_file(self):
        with patch.object(self.fake,'protect',side_effect=ValueError('synthetic')):
            with self.assertRaises(StorageUnavailable):self.open()
        self.assertFalse(self.path.exists())

    def test_external_writer_and_changed_path_fail_closed(self):
        store=self.open()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('UPDATE branch_state SET payload=?',(b'synthetic external writer',));connection.commit()
        with self.assertRaises(StorageUnavailable):store.read()
        with self.assertRaises(StorageUnavailable):store.generation

    def test_path_guard_denial_stays_failed_after_path_is_restored(self):
        enabled=[True]
        def guard():
            if not enabled[0]:raise OSError('synthetic path denied')
            return self.path
        store=self.open(guard=guard);enabled[0]=False
        with self.assertRaises(StorageUnavailable):store.read()
        enabled[0]=True
        with self.assertRaises(StorageUnavailable):store.read()

    def test_corruption_and_unexpected_schema_are_denied_on_reopen(self):
        store=self.open();store.close()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('CREATE TRIGGER unexpected AFTER UPDATE ON branch_state BEGIN SELECT 1; END;');connection.commit()
        with self.assertRaises(StorageUnavailable):self.open(create=False)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('DROP TRIGGER unexpected');connection.execute('UPDATE branch_state SET payload=?',(b'corrupt',));connection.commit()
        with self.assertRaises(StorageUnavailable):self.open(create=False)

    def test_generation_is_bound_inside_protected_payload(self):
        store=self.open();store.close()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('UPDATE branch_state SET generation=generation+1');connection.commit()
        with self.assertRaises(StorageUnavailable):self.open(create=False)

    def test_existing_experience_store_and_branch_store_are_not_interchangeable(self):
        store=self.open();store.close()
        with self.assertRaises(StorageUnavailable):
            ProtectedExperienceStore(self.path,user_confirmed=True,create=False,path_guard=lambda:self.path)
        old_path=self.path.with_name('experiences.db')
        old=ProtectedExperienceStore(old_path,user_confirmed=True,create=True,path_guard=lambda:old_path);old.close()
        with self.assertRaises(StorageUnavailable):self.open(create=False,path=old_path)

    def test_parallel_generation_cas_allows_exactly_one_append(self):
        store=self.open();barrier=Barrier(3);results=[]
        def append():
            barrier.wait()
            try:store.append_payload(self.next,expected_generation=0,user_confirmed=True);results.append('saved')
            except BranchStoreDenied:results.append('denied')
        threads=[Thread(target=append) for _ in range(2)]
        for t in threads:t.start()
        barrier.wait()
        for t in threads:t.join(3);self.assertFalse(t.is_alive())
        self.assertEqual(sorted(results),['denied','saved']);self.assertEqual(store.generation,1)


if __name__=='__main__':unittest.main()
