from contextlib import closing
from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import sys
from threading import Event,Thread
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.application.experience_archive import ExperienceArchive,ExperienceArchiveDenied
from backend.livecue.application.experience_branch_archive import ExperienceBranchArchive,BranchCreationDenied,BranchArchiveDenied
from backend.livecue.security.private_directory import PrivateDirectory
from backend.livecue.storage.protected_branch import ProtectedBranchStore
from backend.livecue.storage.sqlite_policy import StorageUnavailable
from archive_protection_fake import fake_protection_type
import test_experience_import as fixtures


class BranchCreationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.ExperienceImportTests('test_preparing_does_not_mutate_target_or_source')
        self.addCleanup(self.fixture.doCleanups);self.fixture.setUp();self.addCleanup(self.fixture.tearDown)
        p=patch('backend.livecue.storage.protected_branch.CurrentUserProtection',fake_protection_type());p.start();self.addCleanup(p.stop)
        self.nodes=[];self.addCleanup(self.close_all)
        self.source=self.fixture.archive;self.flow=self.fixture.target;self.session=self.fixture.session
        self.receipts=self.fixture.apply(self.fixture.prepare())
        self.ticket=self.source.prepare_branch(self.receipts,self.fixture.token(),user_confirmed=True)
        self.root=self.fixture.root;self.path=self.root/'branch'/'branch.db'
        self.original_hash=self.source_hash()

    def close_all(self):
        for node in self.nodes:node.close()
    def source_hash(self):return hashlib.sha256((self.source._directory.path/'experiences.db').read_bytes()).hexdigest()
    def create(self,*,ticket=None,token=None,name='branch',source=None):
        node=ExperienceBranchArchive.create(source or self.source,ticket or self.ticket,self.root,name,token or self.fixture.token(),user_confirmed=True)
        self.nodes.append(node);return node
    def no_branch(self):self.assertFalse((self.root/'branch').exists())
    def tables(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()

    def test_owned_current_plan_creates_copy_with_saving_off_and_original_unchanged(self):
        node=self.create();data=node.read_saved(user_confirmed=True)
        self.assertEqual(len(data.history),6);self.assertEqual(data.bindings[0].source_revision,4)
        self.assertEqual(data.bindings[0].historical_live_base_revision,1)
        self.assertEqual({h.snapshot.experience_id for h in data.history},{'one'})
        self.assertTrue(all(not h.snapshot.confirmed for h in data.history));self.assertFalse(data.history[-1].historically_confirmed)
        self.assertFalse(node.saving_enabled);self.assertFalse(self.source.choice);self.assertTrue(self.session.snapshot().paused)
        self.assertEqual(self.source_hash(),self.original_hash);self.assertEqual(self.fixture.provider.calls,0)

    def test_creation_read_delete_require_separate_explicit_actions(self):
        with self.assertRaises(BranchCreationDenied):
            ExperienceBranchArchive.create(self.source,self.ticket,self.root,'branch',self.fixture.token())
        self.no_branch();node=self.create()
        with self.assertRaises(BranchArchiveDenied):node.read_saved()
        with self.assertRaises(BranchArchiveDenied):node.delete_saved()

    def test_copied_or_forged_plan_cannot_create_a_directory(self):
        for ticket in [replace(self.ticket),replace(self.ticket,plan=replace(self.ticket.plan,writer_namespace='c'*32))]:
            with self.assertRaises(BranchCreationDenied) as caught:self.create(ticket=ticket)
            self.assertFalse(caught.exception.residual_possible)
        self.no_branch()

    def test_foreign_source_with_same_session_id_cannot_consume_plan(self):
        flow,session,_=self.fixture.flow()
        other=ExperienceArchive.create(flow,session,self.root,'other-source',user_confirmed=True);self.addCleanup(other.close)
        with self.assertRaises(BranchCreationDenied):self.create(source=other)
        self.no_branch()

    def test_consumed_plan_never_creates_second_copy(self):
        self.create()
        with self.assertRaises(BranchCreationDenied):self.create(name='second-copy')
        self.assertFalse((self.root/'second-copy').exists())

    def test_revoke_before_creation_prevents_any_files(self):
        self.source.revoke_branch_creation(self.ticket,user_confirmed=True)
        with self.assertRaises(BranchCreationDenied):self.create()
        self.no_branch()

    def test_revocation_requires_owned_plan_and_action(self):
        with self.assertRaises(ExperienceArchiveDenied):self.source.revoke_branch_creation(self.ticket)
        with self.assertRaises(ExperienceArchiveDenied):self.source.revoke_branch_creation(replace(self.ticket),user_confirmed=True)
        self.create()

    def test_cancelled_plan_before_creation_leaves_no_directory(self):
        token=self.fixture.token();token.cancel()
        with self.assertRaises(BranchCreationDenied):self.create(token=token)
        self.no_branch()

    def test_target_context_change_or_confirmation_invalidates_plan(self):
        current=self.receipts[0].snapshot
        self.flow.confirm_experience(current.experience_id,current.revision,user_confirmed=True)
        with self.assertRaises(BranchCreationDenied):self.create()
        self.no_branch()

    def test_target_resume_after_plan_invalidates_expected_epoch(self):
        self.session.resume()
        with self.assertRaises(BranchCreationDenied):self.create()
        self.no_branch()

    def test_source_delete_even_unselected_history_revokes_pending_copy(self):
        self.source.delete_saved('two',user_confirmed=True)
        with self.assertRaises(BranchCreationDenied):self.create()
        self.no_branch()

    def test_rogue_source_writer_fails_closed_before_directory_creation(self):
        with closing(sqlite3.connect(self.source._directory.path/'experiences.db')) as connection:
            connection.execute('UPDATE experience_history SET payload=?',(b'synthetic external writer',));connection.commit()
        with self.assertRaises(BranchCreationDenied):self.create()
        self.no_branch()

    def test_source_acl_failure_prevents_creation(self):
        self.fixture.api.failed=True
        with self.assertRaises(BranchCreationDenied):self.create()
        self.no_branch()

    def test_existing_destination_is_not_overwritten_or_deleted(self):
        destination=self.root/'branch';destination.mkdir();keep=destination/'keep.txt';keep.write_text('synthetic retained')
        with self.assertRaises(BranchCreationDenied):self.create()
        self.assertEqual(keep.read_text(),'synthetic retained')
        with self.assertRaises(BranchCreationDenied):self.create(name='retry-copy')
        self.assertFalse((self.root/'retry-copy').exists())

    def test_cancel_after_new_directory_leaves_only_reported_empty_residue(self):
        token=self.fixture.token();original=PrivateDirectory.create
        def create(*args,**kwargs):
            directory=original(*args,**kwargs);token.cancel();return directory
        with patch.object(PrivateDirectory,'create',side_effect=create):
            with self.assertRaises(BranchCreationDenied) as caught:self.create(token=token)
        self.assertTrue(caught.exception.residual_possible)
        self.assertEqual(list((self.root/'branch').iterdir()),[]);self.assertEqual(self.source_hash(),self.original_hash)

    def fail_after_seal(self,mutation):
        original=ProtectedBranchStore._seal
        def seal(store,*args):
            value=original(store,*args);mutation();return value
        with patch.object(ProtectedBranchStore,'_seal',seal):
            with self.assertRaises(BranchCreationDenied) as caught:self.create()
        self.assertTrue(caught.exception.residual_possible);self.assertEqual(self.tables(),[])
        self.assertEqual(self.source_hash(),self.original_hash)

    def test_reentrant_creation_consent_revoke_after_protection_rolls_back(self):
        self.fail_after_seal(lambda:self.source.revoke_branch_creation(self.ticket,user_confirmed=True))

    def test_reentrant_live_edit_after_protection_rolls_back(self):
        current=self.receipts[0].snapshot
        self.fail_after_seal(lambda:self.flow.put_experience(current.experience_id,current.text,current.facts,expected_revision=current.revision))

    def test_reentrant_session_stop_after_protection_rolls_back(self):
        self.fail_after_seal(self.session.stop)

    def test_commit_failure_has_sanitized_diagnostics_and_possible_residue(self):
        with patch.object(ProtectedBranchStore,'_commit',side_effect=OSError('synthetic secret detail')):
            with self.assertRaises(BranchCreationDenied) as caught:self.create()
        self.assertTrue(caught.exception.residual_possible);self.assertNotIn('secret',str(caught.exception))
        self.assertEqual(self.tables(),[]);self.assertEqual(self.source_hash(),self.original_hash)

    def test_failure_after_commit_reports_copy_may_already_exist(self):
        with patch.object(ProtectedBranchStore,'_ready',side_effect=StorageUnavailable('synthetic postcommit error')):
            with self.assertRaises(BranchCreationDenied) as caught:self.create()
        self.assertTrue(caught.exception.residual_possible)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM branch_state').fetchone(),(1,))
        with self.assertRaises(BranchCreationDenied):self.create(name='automatic-retry')
        self.assertFalse((self.root/'automatic-retry').exists())

    def test_delete_copy_does_not_delete_source_or_current_memory(self):
        node=self.create();current=self.flow.get_experience('one');state=self.session.snapshot()
        self.assertEqual(node.delete_saved(user_confirmed=True),6)
        self.assertIsNone(node.read_saved(user_confirmed=True));self.assertFalse(node.saving_enabled)
        self.assertIs(self.flow.get_experience('one'),current);self.assertEqual(self.session.snapshot(),state)
        self.assertEqual(self.source_hash(),self.original_hash)

    def test_committed_copy_remains_readable_after_source_delete_and_stop(self):
        node=self.create();self.source.delete_saved('one',user_confirmed=True);self.session.stop()
        self.assertEqual(len(node.read_saved(user_confirmed=True).history),6)

    def test_copy_acl_failure_stays_failed_after_acl_is_restored(self):
        node=self.create();self.fixture.api.failed=True
        with self.assertRaises(BranchArchiveDenied):node.read_saved(user_confirmed=True)
        self.fixture.api.failed=False
        with self.assertRaises(BranchArchiveDenied):node.read_saved(user_confirmed=True)

    def race(self,mutation):
        entered=Event();release=Event();started=Event();finished=Event();results=[];errors=[]
        original=ProtectedBranchStore._commit
        def commit(store):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return original(store)
        def creating():
            try:results.append(self.create())
            except Exception:errors.append('creation-failed')
        def changing():
            started.set()
            try:mutation()
            except Exception:errors.append('mutation-failed')
            finally:finished.set()
        with patch.object(ProtectedBranchStore,'_commit',commit):
            creator=Thread(target=creating);creator.start();self.assertTrue(entered.wait(3))
            changer=Thread(target=changing);changer.start();self.assertTrue(started.wait(3));self.assertFalse(finished.wait(.05))
            release.set();creator.join(3);changer.join(3)
            self.assertFalse(creator.is_alive());self.assertFalse(changer.is_alive())
        self.assertEqual(errors,[]);self.assertEqual(len(results),1);self.assertTrue(finished.is_set())
        self.assertEqual(len(results[0].read_saved(user_confirmed=True).history),6)

    def test_real_thread_creation_revoke_serializes_after_committing_copy(self):
        self.race(lambda:self.source.revoke_branch_creation(self.ticket,user_confirmed=True))

    def test_real_thread_source_delete_serializes_after_committing_copy(self):
        self.race(lambda:self.source.delete_saved('one',user_confirmed=True))

    def test_real_thread_stop_serializes_after_committing_copy(self):
        self.race(self.session.stop)


if __name__=='__main__':unittest.main()
