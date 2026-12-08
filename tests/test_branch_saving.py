from contextlib import closing
from dataclasses import replace
import sqlite3
from threading import Event,Thread
import unittest
from unittest.mock import patch

from backend.livecue.application.experience_branch_archive import BranchArchiveDenied
from backend.livecue.storage.protected_branch import ProtectedBranchStore
import test_branch_creation as fixtures


class BranchSavingTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.BranchCreationTests('test_owned_current_plan_creates_copy_with_saving_off_and_original_unchanged')
        self.addCleanup(self.fixture.doCleanups);self.fixture.setUp()
        self.node=self.fixture.create();self.flow=self.fixture.flow;self.session=self.fixture.session
        self.base=self.flow.get_experience('one');self.token=self.fixture.fixture.token
        self.path=self.fixture.path;self.original_hash=self.fixture.original_hash

    def enable(self):self.node.set_choice(True,user_confirmed=True)
    def save(self,snapshot=None,token=None):
        return self.node.save(snapshot or self.flow.get_experience('one'),token or self.token(),user_confirmed=True)
    def read(self):return self.node.read_saved(user_confirmed=True)
    def row(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute('SELECT generation,payload FROM branch_state').fetchone()
    def edit(self):
        current=self.flow.get_experience('one')
        return self.flow.put_experience('one',current.text+' 합성 수정',current.facts,expected_revision=current.revision)

    def test_creation_is_not_append_permission_and_actions_are_explicit(self):
        confirmed=self.flow.confirm_experience('one',self.base.revision,user_confirmed=True)
        before=self.row()
        with self.assertRaises(BranchArchiveDenied):self.save(confirmed)
        with self.assertRaises(BranchArchiveDenied):self.node.set_choice(True)
        with self.assertRaises(BranchArchiveDenied):self.node.set_choice(1,user_confirmed=True)
        self.enable()
        with self.assertRaises(BranchArchiveDenied):self.node.save(confirmed,self.token())
        self.assertEqual(before,self.row());self.assertEqual(self.save(confirmed),1)

    def test_live_confirmation_appends_canonical_revision_with_origin_unchanged(self):
        self.enable();seed=self.read()
        confirmed=self.flow.confirm_experience('one',self.base.revision,user_confirmed=True)
        self.assertEqual(self.save(confirmed),1);data=self.read()
        self.assertEqual(data.history[:-1],seed.history);self.assertEqual(data.event_origins,seed.event_origins)
        last=data.history[-1];self.assertEqual(last.snapshot.revision,4)
        self.assertTrue(last.historically_confirmed);self.assertFalse(last.snapshot.confirmed)
        self.assertEqual(last.historical_confirmation_revision,confirmed.confirmation_revision)
        self.assertEqual(self.fixture.source_hash(),self.original_hash)

    def test_edit_unconfirmed_then_confirm_preserves_mapped_revision(self):
        self.enable();edited=self.edit();self.assertEqual(self.save(edited),1)
        confirmed=self.flow.confirm_experience('one',edited.revision,user_confirmed=True);self.assertEqual(self.save(confirmed),2)
        history=self.read().history
        self.assertEqual([h.snapshot.revision for h in history[-2:]],[5,5])
        self.assertEqual([h.historically_confirmed for h in history[-2:]],[False,True])

    def test_revision_gaps_from_other_experiences_are_retained(self):
        self.enable();self.flow.put_experience('unrelated','합성 별도 내용')
        current=self.edit();self.save(current)
        self.assertEqual(self.read().history[-1].snapshot.revision,6)

    def test_revoke_same_body_as_seed_is_a_distinct_current_state(self):
        self.enable();confirmed=self.flow.confirm_experience('one',self.base.revision,user_confirmed=True);self.save(confirmed)
        self.flow.revoke_experience('one',self.base.revision);revoked=self.flow.get_experience('one')
        self.assertEqual(revoked,self.base);self.assertIsNot(revoked,self.base)
        self.assertEqual(self.save(revoked),2);self.assertFalse(self.read().history[-1].historically_confirmed)

    def test_repeated_object_cannot_add_duplicate_event(self):
        self.enable();current=self.edit();self.save(current);before=self.row()
        with self.assertRaises(BranchArchiveDenied):self.save(current)
        self.assertEqual(self.row(),before)

    def test_seed_duplicate_denied_without_sticky_failure(self):
        self.enable();before=self.row()
        with self.assertRaises(BranchArchiveDenied):self.save(self.base)
        self.assertEqual(before,self.row());self.assertEqual(self.save(self.edit()),1)

    def test_copied_snapshot_is_not_current_owned_object(self):
        self.enable();current=self.edit();before=self.row()
        with self.assertRaises(BranchArchiveDenied):self.save(replace(current))
        self.assertEqual(before,self.row());self.assertEqual(self.save(current),1)

    def test_foreign_workflow_same_fields_and_session_id_denied(self):
        self.enable();other,_,_=self.fixture.fixture.flow()
        foreign=other.put_experience('one',self.base.text,self.base.facts)
        with self.assertRaises(BranchArchiveDenied):self.save(foreign)
        self.assertEqual(len(self.read().history),6)

    def test_old_snapshot_after_edit_is_denied(self):
        self.enable();current=self.edit()
        with self.assertRaises(BranchArchiveDenied):self.save(self.base)
        self.save(current)

    def test_experience_outside_original_selection_denied(self):
        self.enable();other=self.flow.put_experience('other','합성 별도 경험')
        with self.assertRaises(BranchArchiveDenied):self.save(other)
        self.assertEqual(len(self.read().history),6)

    def test_deleted_and_reregistered_id_does_not_inherit_lineage(self):
        self.enable();lineage=self.flow.experience_lineage(self.base)
        self.flow.delete_experience('one',expected_revision=self.base.revision)
        recreated=self.flow.put_experience('one',self.base.text,self.base.facts)
        self.assertFalse(self.flow.lineage_is_current(lineage))
        with self.assertRaises(BranchArchiveDenied):self.save(recreated)
        self.assertEqual(len(self.read().history),6)

    def test_lineage_equal_copy_or_other_workflow_never_grants_authority(self):
        lineage=self.flow.experience_lineage(self.base)
        self.assertFalse(self.flow.lineage_is_current(replace(lineage)))
        other,_,_=self.fixture.fixture.flow();current=other.put_experience('one',self.base.text,self.base.facts)
        self.assertFalse(self.flow.lineage_is_current(other.experience_lineage(current)))
        self.assertTrue(self.flow.lineage_is_current(lineage))

    def test_lineage_stays_current_across_edit_confirm_and_revoke(self):
        lineage=self.flow.experience_lineage(self.base);current=self.edit()
        self.assertIs(self.flow.experience_lineage(current),lineage)
        confirmed=self.flow.confirm_experience('one',current.revision,user_confirmed=True)
        self.assertIs(self.flow.experience_lineage(confirmed),lineage)
        self.flow.revoke_experience('one',current.revision);self.assertTrue(self.flow.lineage_is_current(lineage))

    def test_skipped_new_unconfirmed_revision_is_not_fabricated(self):
        self.enable();edited=self.edit();confirmed=self.flow.confirm_experience('one',edited.revision,user_confirmed=True)
        before=self.row()
        with self.assertRaises(BranchArchiveDenied):self.save(confirmed)
        self.assertEqual(before,self.row());self.assertTrue(self.node.saving_enabled)

    def test_choice_off_on_does_not_replay_already_attempted_object(self):
        self.enable();current=self.edit();self.save(current)
        self.node.set_choice(False,user_confirmed=True);self.enable()
        with self.assertRaises(BranchArchiveDenied):self.save(current)

    def test_cancelled_before_save_does_not_write(self):
        self.enable();current=self.edit();token=self.token();token.cancel();before=self.row()
        with self.assertRaises(BranchArchiveDenied):self.save(current,token)
        self.assertEqual(before,self.row())

    def interrupted(self,mutation):
        self.enable();current=self.edit();before=self.row();seal=self.node._store._seal
        def interrupt(*args):
            result=seal(*args);mutation();return result
        with patch.object(self.node._store,'_seal',side_effect=interrupt):
            with self.assertRaises(BranchArchiveDenied):self.save(current)
        self.assertEqual(before,self.row())
        with self.assertRaises(BranchArchiveDenied):self.read()

    def test_reentrant_storage_revocation_after_seal_rolls_back(self):
        self.interrupted(lambda:self.node.set_choice(False,user_confirmed=True))

    def test_reentrant_off_on_cycle_still_invalidates_attempt(self):
        def cycle():self.node.set_choice(False,user_confirmed=True);self.enable()
        self.interrupted(cycle)

    def test_reentrant_current_edit_after_seal_rolls_back(self):self.interrupted(self.edit)

    def test_reentrant_stop_after_seal_rolls_back(self):self.interrupted(self.session.stop)

    def test_cancellation_after_seal_rolls_back(self):
        self.enable();current=self.edit();token=self.token();before=self.row();seal=self.node._store._seal
        def cancel(*args):result=seal(*args);token.cancel();return result
        with patch.object(self.node._store,'_seal',side_effect=cancel):
            with self.assertRaises(BranchArchiveDenied):self.save(current,token)
        self.assertEqual(before,self.row())

    def test_commit_io_failure_rolls_back_and_is_sanitized(self):
        self.enable();current=self.edit();before=self.row()
        with patch.object(self.node._store,'_commit',side_effect=OSError('synthetic secret content')):
            with self.assertRaises(BranchArchiveDenied) as caught:self.save(current)
        self.assertNotIn('secret',str(caught.exception));self.assertEqual(before,self.row())
        with self.assertRaises(BranchArchiveDenied):self.save(current)

    def test_postcommit_failure_is_reported_as_unconfirmed_not_retry(self):
        self.enable();current=self.edit();commit=self.node._store._commit
        def fail():commit();raise OSError('synthetic postcommit')
        with patch.object(self.node._store,'_commit',side_effect=fail):
            with self.assertRaises(BranchArchiveDenied) as caught:self.save(current)
        self.assertIn('unconfirmed',str(caught.exception));self.assertEqual(self.row()[0],1)
        with self.assertRaises(BranchArchiveDenied):self.save(current)

    def test_acl_failure_denies_writes_and_remains_failed(self):
        self.enable();current=self.edit();before=self.row();self.fixture.fixture.api.failed=True
        with self.assertRaises(BranchArchiveDenied):self.save(current)
        self.fixture.fixture.api.failed=False;self.assertEqual(before,self.row())
        with self.assertRaises(BranchArchiveDenied):self.save(current)

    def test_external_writer_denies_stale_cache(self):
        self.enable();current=self.edit()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('UPDATE branch_state SET generation=generation+1');connection.commit()
        before=self.row()
        with self.assertRaises(BranchArchiveDenied):self.save(current)
        self.assertEqual(before,self.row())

    def test_whole_copy_delete_disables_saving_without_touching_live_or_source(self):
        self.enable();current=self.edit();self.save(current)
        self.assertEqual(self.node.delete_saved(user_confirmed=True),7)
        self.assertFalse(self.node.saving_enabled);self.assertIsNone(self.read())
        self.assertIs(self.flow.get_experience('one'),current);self.assertEqual(self.fixture.source_hash(),self.original_hash)
        with self.assertRaises(BranchArchiveDenied):self.enable()
        with self.assertRaises(BranchArchiveDenied):self.save(current)

    def test_committed_branch_is_independent_of_later_source_close(self):
        self.fixture.source.close();self.enable();current=self.edit();self.assertEqual(self.save(current),1)

    def test_original_deletion_does_not_delete_existing_copy_or_its_own_opt_in(self):
        self.fixture.source.delete_saved('one',user_confirmed=True);self.enable();self.save(self.edit())
        self.assertEqual(len(self.read().history),7)

    def test_attempt_budget_is_bounded(self):
        self.node.MAX_ATTEMPTS=1;self.enable();self.save(self.edit());current=self.edit();before=self.row()
        with self.assertRaises(BranchArchiveDenied):self.save(current)
        self.assertEqual(before,self.row())

    def race(self,mutation):
        self.enable();current=self.edit();entered=Event();release=Event();started=Event();finished=Event();errors=[];results=[]
        commit=self.node._store._commit
        def blocked_commit():
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return commit()
        def saving():
            try:results.append(self.save(current))
            except Exception:errors.append('save-failed')
        def changing():
            started.set()
            try:mutation()
            except Exception:errors.append('mutation-failed')
            finally:finished.set()
        with patch.object(self.node._store,'_commit',side_effect=blocked_commit):
            saver=Thread(target=saving);saver.start();self.assertTrue(entered.wait(3))
            changer=Thread(target=changing);changer.start();self.assertTrue(started.wait(3));self.assertFalse(finished.wait(.05))
            release.set();saver.join(3);changer.join(3)
            self.assertFalse(saver.is_alive());self.assertFalse(changer.is_alive())
        self.assertEqual(errors,[]);self.assertEqual(results,[1]);self.assertTrue(finished.is_set())

    def test_real_thread_storage_revoke_serializes_after_commit(self):
        self.race(lambda:self.node.set_choice(False,user_confirmed=True));self.assertFalse(self.node.saving_enabled)
        self.assertEqual(len(self.read().history),7)

    def test_real_thread_edit_serializes_after_commit(self):
        self.race(self.edit);self.assertEqual(len(self.read().history),7)

    def test_real_thread_stop_serializes_after_commit(self):
        self.race(self.session.stop);self.assertEqual(len(self.read().history),7)


if __name__=='__main__':unittest.main()
