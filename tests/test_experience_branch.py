from dataclasses import replace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.domain.experiences import ExperienceLibrary,RegisteredFact,STARSection
from backend.livecue.storage.experience_codec import HistoricalExperience,decode_experience_history
from backend.livecue.storage.experience_branch import build_branch_plan,map_live_revision,ExperienceBranchDenied
from backend.livecue.application.experience_archive import ExperienceArchiveDenied
import test_experience_import as fixtures


class ExperienceBranchPlanTests(unittest.TestCase):
    def setUp(self):
        self.source=ExperienceLibrary();self.addCleanup(self.source.close)
        self.target=ExperienceLibrary();self.addCleanup(self.target.close)
        first=self.source.put('one','합성 첫 점검',(RegisteredFact('action',STARSection.ACTION,0,7),))
        edited=self.source.put('one','합성 새 점검',(RegisteredFact('action',STARSection.ACTION,0,7),),expected_revision=first.revision)
        confirmed=self.source.confirm('one',edited.revision,user_confirmed=True)
        other=self.source.put('unselected','합성 비선택 표식')
        def historical(snapshot,sequence):
            return HistoricalExperience(sequence,replace(snapshot,confirmed=False,confirmation_revision=None),snapshot.confirmed,snapshot.confirmation_revision)
        self.history=tuple(historical(s,i) for i,s in enumerate((first,edited,confirmed,other),1))
        self.current=self.target.put('one',edited.text,edited.facts)

    def build(self,**kwargs):
        options=dict(source_generation=4,writer_namespace='a'*32);options.update(kwargs)
        return build_branch_plan(self.history,(self.current,),**options)

    def test_selected_full_history_and_reset_preserve_past_confirmation(self):
        plan=self.build();history=decode_experience_history(plan.history_payload)
        self.assertEqual(len(history),4)
        self.assertEqual([h.historically_confirmed for h in history],[False,False,True,False])
        self.assertEqual(plan.event_origins,((1,1),(2,2),(3,3),(4,None)))
        self.assertTrue(all(h.snapshot.experience_id=='one' for h in history))
        self.assertNotIn(b'unselected',plan.history_payload)

    def test_origin_binding_separates_live_and_canonical_revision(self):
        plan=self.build();binding,=plan.bindings
        self.assertEqual(binding.source_revision,2);self.assertEqual(binding.live_base.revision,1)
        self.assertEqual(binding.source_event_sequence,3)
        self.assertEqual(len(binding.source_record_sha256),64);self.assertEqual(len(plan.source_history_sha256),64)
        self.assertNotIn(self.current.text,repr(plan))

    def test_mapping_keeps_original_text_facts_and_confirmation_event(self):
        binding,=self.build().bindings
        confirmed=replace(self.current,confirmed=True,confirmation_revision=2)
        mapped=map_live_revision(binding,confirmed)
        self.assertEqual(mapped.revision,2);self.assertTrue(mapped.confirmed)
        self.assertEqual(mapped.text,confirmed.text);self.assertEqual(mapped.facts,confirmed.facts)
        self.assertEqual(mapped.confirmation_revision,2)

    def test_later_local_revisions_map_monotonically_with_gaps(self):
        binding,=self.build().bindings
        result=map_live_revision(binding,replace(self.current,revision=8))
        self.assertEqual(result.revision,9)

    def test_same_revision_fact_mutation_not_hidden_by_text_hash(self):
        binding,=self.build().bindings
        changed=replace(self.current,facts=(replace(self.current.facts[0],tags=('changed',)),))
        with self.assertRaises(ExperienceBranchDenied):map_live_revision(binding,changed)

    def test_invalid_mapping_and_overflow_denied(self):
        binding,=self.build().bindings
        for bad,current in [(replace(binding,source_revision=True),self.current),
                            (replace(binding,source_record_sha256='bad'),self.current),
                            (binding,replace(self.current,experience_id='wrong')),
                            (binding,replace(self.current,revision=0)),
                            (replace(binding,source_revision=2**63-1),replace(self.current,revision=2))]:
            with self.assertRaises(ExperienceBranchDenied):map_live_revision(bad,current)

    def test_invalid_namespace_generation_and_history_denied(self):
        for changes in [dict(writer_namespace='bad'),dict(writer_namespace=True),dict(source_generation=True),dict(source_generation=0)]:
            with self.assertRaises(ExperienceBranchDenied):self.build(**changes)
        with self.assertRaises(ExperienceBranchDenied):
            build_branch_plan((self.history[0],self.history[0]),(self.current,),source_generation=1,writer_namespace='a'*32)

    def test_duplicate_missing_changed_and_confirmed_live_selection_denied(self):
        for snapshots in [(self.current,self.current),(replace(self.current,experience_id='missing'),),
                          (replace(self.current,facts=()),),(replace(self.current,confirmed=True,confirmation_revision=1),)]:
            with self.assertRaises(ExperienceBranchDenied):
                build_branch_plan(self.history,snapshots,source_generation=4,writer_namespace='a'*32)

    def test_already_unconfirmed_latest_does_not_add_duplicate_reset(self):
        plan=build_branch_plan(self.history[:2],(self.current,),source_generation=2,writer_namespace='a'*32)
        self.assertEqual(len(decode_experience_history(plan.history_payload)),2)
        self.assertEqual(plan.event_origins,((1,1),(2,2)))

    def test_event_capacity_denies_instead_of_trimming_old_history(self):
        snapshot=self.history[1].snapshot
        full=tuple(HistoricalExperience(i,snapshot,i%2==0,1 if i%2==0 else None) for i in range(1,257))
        with self.assertRaises(ExperienceBranchDenied):
            build_branch_plan(full,(self.current,),source_generation=256,writer_namespace='a'*32)
        full=tuple(HistoricalExperience(i,snapshot,i%2==1,1 if i%2==1 else None) for i in range(1,257))
        plan=build_branch_plan(full,(self.current,),source_generation=256,writer_namespace='a'*32)
        self.assertEqual(len(decode_experience_history(plan.history_payload)),256)


class ExperienceBranchAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.ExperienceImportTests('test_preparing_does_not_mutate_target_or_source')
        self.addCleanup(self.fixture.doCleanups);self.fixture.setUp();self.addCleanup(self.fixture.tearDown)
        self.archive=self.fixture.archive;self.flow=self.fixture.target
        self.receipts=self.fixture.apply(self.fixture.prepare())

    def plan(self,receipts=None,token=None):
        return self.archive.prepare_branch(receipts or self.receipts,token or self.fixture.token(),user_confirmed=True)

    def test_owned_current_import_receipt_prepares_only_memory_plan(self):
        before=self.fixture.session.snapshot();directory=self.archive._directory.path
        files={p.name for p in directory.iterdir()};database=(directory/'experiences.db').read_bytes()
        ticket=self.plan();history=decode_experience_history(ticket.plan.history_payload)
        self.assertEqual(ticket.plan.bindings[0].source_revision,4)
        self.assertEqual(ticket.plan.bindings[0].live_base.revision,1)
        self.assertEqual(len(history),6);self.assertFalse(history[-1].historically_confirmed)
        self.assertEqual(self.fixture.session.snapshot(),before);self.assertFalse(self.archive.choice)
        self.assertEqual({p.name for p in directory.iterdir()},files)
        self.assertEqual((directory/'experiences.db').read_bytes(),database)
        self.assertEqual(self.fixture.provider.calls,0)

    def test_copied_receipt_is_not_source_authority(self):
        with self.assertRaises(ExperienceArchiveDenied):self.plan((replace(self.receipts[0]),))

    def test_duplicate_receipt_is_not_a_valid_selection(self):
        with self.assertRaises(ExperienceArchiveDenied):self.plan(self.receipts+self.receipts)
        self.assertEqual(self.archive._branch_bytes,0)

    def test_explicit_action_required_for_branch_plan(self):
        with self.assertRaises(ExperienceArchiveDenied):self.archive.prepare_branch(self.receipts,self.fixture.token())

    def test_receipt_after_live_edit_or_confirmation_is_stale(self):
        current=self.receipts[0].snapshot
        self.flow.confirm_experience(current.experience_id,current.revision,user_confirmed=True)
        with self.assertRaises(ExperienceArchiveDenied):self.plan()

    def test_deleted_origin_cannot_prepare_new_branch(self):
        self.archive.delete_saved('one',user_confirmed=True)
        with self.assertRaises(ExperienceArchiveDenied):self.plan()

    def test_cancelled_and_stopped_target_cannot_prepare_branch(self):
        token=self.fixture.token();token.cancel()
        with self.assertRaises(ExperienceArchiveDenied):self.plan(token=token)
        self.fixture.session.stop()
        with self.assertRaises(ExperienceArchiveDenied):self.plan()

    def test_number_and_memory_caps(self):
        with patch.object(self.archive,'MAX_BRANCH_BYTES',1):
            with self.assertRaises(ExperienceArchiveDenied):self.plan()
        self.assertEqual(self.archive._branch_bytes,0)
        with patch.object(self.archive,'MAX_BRANCH_TICKETS',1):
            self.plan()
            with self.assertRaises(ExperienceArchiveDenied):self.plan()

    def test_fresh_namespaces_do_not_change_source_fingerprint_or_history(self):
        first=self.plan();second=self.plan()
        self.assertNotEqual(first.plan.writer_namespace,second.plan.writer_namespace)
        self.assertEqual(first.plan.source_history_sha256,second.plan.source_history_sha256)
        self.assertEqual(first.plan.history_payload,second.plan.history_payload)

    def test_unrelated_context_change_is_captured_by_a_new_plan(self):
        self.flow.set_question('합성 새 질문')
        ticket=self.plan()
        self.assertEqual(ticket.target_snapshot,self.fixture.session.snapshot())


if __name__=='__main__':unittest.main()
