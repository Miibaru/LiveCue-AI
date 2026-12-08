from contextlib import closing
import hashlib
import sqlite3
import unittest

from backend.livecue.application.experience_branch_archive import ExperienceBranchArchive,BranchArchiveDenied
import test_branch_creation as fixtures


class BranchReopenTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.BranchCreationTests('test_owned_current_plan_creates_copy_with_saving_off_and_original_unchanged')
        self.addCleanup(self.fixture.doCleanups);self.fixture.setUp();self.live=self.fixture.create()
        self.root=self.fixture.root;self.path=self.fixture.path;self.expected=self.live.read_saved(user_confirmed=True)
        self.live.close();self.nodes=[];self.addCleanup(self.close_nodes)

    def close_nodes(self):
        for node in self.nodes:node.close()
    def reopen(self):
        node=ExperienceBranchArchive.open_existing(self.root,'branch',user_confirmed=True);self.nodes.append(node);return node
    def digest(self):return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_reopen_restores_only_exact_inert_history_with_saving_off(self):
        before=self.digest();node=self.reopen();data=node.read_saved(user_confirmed=True)
        self.assertEqual(data,self.expected);self.assertFalse(node.saving_enabled)
        self.assertTrue(all(not h.snapshot.confirmed for h in data.history));self.assertIsNone(node._flow)
        self.assertIsNone(node._session);self.assertEqual(node._lineages,{})
        self.assertIsNone(node._plan);self.assertEqual(before,self.digest())

    def test_reopen_requires_explicit_action(self):
        with self.assertRaises(BranchArchiveDenied):ExperienceBranchArchive.open_existing(self.root,'branch')
        self.assertEqual(self.reopen().read_saved(user_confirmed=True),self.expected)

    def test_read_and_delete_need_their_own_actions(self):
        node=self.reopen();before=self.digest()
        with self.assertRaises(BranchArchiveDenied):node.read_saved()
        with self.assertRaises(BranchArchiveDenied):node.delete_saved()
        self.assertEqual(before,self.digest())

    def test_historical_namespace_and_bindings_do_not_enable_writer(self):
        node=self.reopen();before=self.digest()
        with self.assertRaises(BranchArchiveDenied):node.set_choice(True,user_confirmed=True)
        self.assertEqual(node.set_choice(False,user_confirmed=True),0)
        with self.assertRaises(BranchArchiveDenied):node.save(self.fixture.receipts[0].snapshot,self.fixture.fixture.token(),user_confirmed=True)
        self.assertEqual(before,self.digest());self.assertFalse(node.saving_enabled)

    def test_reopen_does_not_change_target_experience_or_session(self):
        flow=self.fixture.flow;session=self.fixture.session;current=flow.get_experience('one');state=session.snapshot()
        self.reopen().read_saved(user_confirmed=True)
        self.assertIs(flow.get_experience('one'),current);self.assertEqual(session.snapshot(),state)

    def test_reopen_after_current_session_stop_still_only_reads_history(self):
        self.fixture.session.stop();node=self.reopen();self.assertEqual(node.read_saved(user_confirmed=True),self.expected)
        with self.assertRaises(BranchArchiveDenied):node.set_choice(True,user_confirmed=True)

    def test_native_owner_lease_prevents_second_controller(self):
        node=self.reopen()
        with self.assertRaises(BranchArchiveDenied):self.reopen()
        self.assertEqual(node.read_saved(user_confirmed=True),self.expected)

    def test_explicit_delete_after_reopen_preserves_source_and_current_memory(self):
        node=self.reopen();current=self.fixture.flow.get_experience('one');before=self.fixture.source_hash()
        self.assertEqual(node.delete_saved(user_confirmed=True),6);self.assertIsNone(node.read_saved(user_confirmed=True))
        self.assertEqual(before,self.fixture.source_hash());self.assertIs(self.fixture.flow.get_experience('one'),current)
        self.assertFalse(node.saving_enabled)
        with self.assertRaises(BranchArchiveDenied):node.set_choice(True,user_confirmed=True)

    def test_deleted_branch_stays_empty_across_restarts(self):
        node=self.reopen();node.delete_saved(user_confirmed=True);node.close();again=self.reopen()
        self.assertIsNone(again.read_saved(user_confirmed=True));self.assertFalse(again.saving_enabled)

    def test_missing_directory_is_not_created(self):
        with self.assertRaises(BranchArchiveDenied):ExperienceBranchArchive.open_existing(self.root,'missing',user_confirmed=True)
        self.assertFalse((self.root/'missing').exists())

    def test_missing_database_is_not_created(self):
        self.path.unlink()
        with self.assertRaises(BranchArchiveDenied):self.reopen()
        self.assertFalse(self.path.exists())

    def test_old_experience_database_is_not_migrated_or_copied(self):
        source_path=self.fixture.source._directory.path/'experiences.db';self.path.write_bytes(source_path.read_bytes());before=self.digest()
        with self.assertRaises(BranchArchiveDenied):self.reopen()
        self.assertEqual(self.digest(),before)

    def test_corrupt_database_is_preserved_and_not_repaired(self):
        self.path.write_bytes(b'owned synthetic invalid SQLite');before=self.digest()
        with self.assertRaises(BranchArchiveDenied):self.reopen()
        self.assertEqual(before,self.digest())

    def test_unexpected_schema_is_rejected_without_repair(self):
        with closing(sqlite3.connect(self.path)) as connection:connection.execute('CREATE TABLE unexpected(value)');connection.commit()
        before=self.digest()
        with self.assertRaises(BranchArchiveDenied):self.reopen()
        self.assertEqual(before,self.digest())

    def test_acl_failure_on_open_does_not_repair_acl_or_db(self):
        self.fixture.fixture.api.failed=True;before=self.digest()
        with self.assertRaises(BranchArchiveDenied):self.reopen()
        self.assertEqual(before,self.digest());self.fixture.fixture.api.failed=False
        self.reopen()

    def test_acl_failure_after_open_remains_sticky(self):
        node=self.reopen();self.fixture.fixture.api.failed=True
        with self.assertRaises(BranchArchiveDenied):node.read_saved(user_confirmed=True)
        self.fixture.fixture.api.failed=False
        with self.assertRaises(BranchArchiveDenied):node.read_saved(user_confirmed=True)

    def test_external_writer_after_open_is_not_hidden_by_cache(self):
        node=self.reopen()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('UPDATE branch_state SET generation=generation+1');connection.commit()
        with self.assertRaises(BranchArchiveDenied):node.read_saved(user_confirmed=True)

    def test_close_is_idempotent_and_cannot_reenable(self):
        node=self.reopen();node.close();node.close()
        with self.assertRaises(BranchArchiveDenied):node.read_saved(user_confirmed=True)
        with self.assertRaises(BranchArchiveDenied):node.set_choice(False,user_confirmed=True)


if __name__=='__main__':unittest.main()
