from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.storage.experience_branch_codec import (encode_branch,decode_branch,BranchCodecError,
    ArchivedExperienceBranch,ArchivedRevisionBinding,MAX_BRANCH_BYTES)
from backend.livecue.storage.experience_branch import build_branch_plan,map_live_revision,ExperienceBranchDenied
from backend.livecue.storage.experience_codec import HistoricalExperience,encode_experience,encode_experience_history,decode_experience_history
import test_experience_branch as fixtures


class ExperienceBranchCodecTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.ExperienceBranchPlanTests('test_selected_full_history_and_reset_preserve_past_confirmation')
        self.addCleanup(self.fixture.doCleanups);self.fixture.setUp();self.plan=self.fixture.build()

    def payload(self):return encode_branch(self.plan)
    def mutate(self,change):
        envelope=json.loads(self.payload());change(envelope['body'])
        canonical=json.dumps(envelope['body'],ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
        envelope['sha256']=hashlib.sha256(canonical).hexdigest()
        return json.dumps(envelope,ensure_ascii=False).encode()
    def records(self):
        return [encode_experience(replace(h.snapshot,confirmed=h.historically_confirmed,confirmation_revision=h.historical_confirmation_revision),
                event_sequence=h.event_sequence) for h in decode_experience_history(self.plan.history_payload)]

    def test_creation_roundtrip_keeps_origin_revisions_and_exact_history(self):
        archived=decode_branch(self.payload());self.assertIs(type(archived),ArchivedExperienceBranch)
        self.assertEqual(archived.writer_namespace,self.plan.writer_namespace)
        self.assertEqual(archived.source_generation,4);self.assertEqual(archived.source_history_sha256,self.plan.source_history_sha256)
        self.assertEqual(archived.history,decode_experience_history(self.plan.history_payload))
        self.assertEqual(archived.seed_event_count,4);self.assertEqual(archived.event_origins,self.plan.event_origins)
        binding,=archived.bindings;self.assertEqual(binding.source_revision,2)
        self.assertEqual(binding.historical_live_base_revision,1)
        self.assertNotIn(self.fixture.current.text,repr(archived))

    def test_decoded_bindings_cannot_be_used_as_live_mapping_or_confirmation(self):
        archived=decode_branch(self.payload());binding,=archived.bindings
        self.assertIs(type(binding),ArchivedRevisionBinding);self.assertFalse(hasattr(binding,'live_base'))
        with self.assertRaises(ExperienceBranchDenied):map_live_revision(binding,self.fixture.current)
        self.assertTrue(all(not h.snapshot.confirmed and h.snapshot.confirmation_revision is None for h in archived.history))
        self.assertTrue(archived.history[2].historically_confirmed)

    def test_checksum_corruption_and_duplicate_json_keys_rejected(self):
        payload=self.payload();corrupt=payload.replace(b'"source_generation":4',b'"source_generation":5')
        self.assertNotEqual(payload,corrupt)
        for value in [corrupt,b'{"body":{},"body":{},"sha256":"x"}',b'{"body":{"nested":1,"nested":2},"sha256":"x"}',
                      b'{"body":NaN,"sha256":"x"}']:
            with self.assertRaises(BranchCodecError):decode_branch(value)

    def test_unknown_schema_and_fields_rejected(self):
        for change in [lambda b:b.update(schema='future'),lambda b:b.update(extra=0),
                       lambda b:b['bindings'][0].update(extra=0),lambda b:b['event_origins'][0].update(extra=0),
                       lambda b:b['history'].update(extra=0)]:
            with self.assertRaises(BranchCodecError):decode_branch(self.mutate(change))

    def test_scalar_types_ranges_and_formats_are_strict(self):
        for change in [lambda b:b.update(writer_namespace=True),lambda b:b.update(writer_namespace='bad'),
                       lambda b:b.update(source_generation=True),lambda b:b.update(source_generation=0),
                       lambda b:b.update(source_generation=2**63-1),lambda b:b.update(source_history_sha256='bad'),
                       lambda b:b.update(seed_event_count=True),lambda b:b.update(seed_event_count=0),
                       lambda b:b.update(seed_event_count=257),lambda b:b['bindings'][0].update(live_base_revision=True),
                       lambda b:b['bindings'][0].update(live_base_revision=0)]:
            with self.assertRaises(BranchCodecError):decode_branch(self.mutate(change))

    def test_source_record_hash_checked_after_outer_checksum_recomputed(self):
        with self.assertRaises(BranchCodecError):decode_branch(self.mutate(lambda b:b['bindings'][0].update(source_record_sha256='0'*64)))

    def test_source_revision_and_event_position_must_match_original_record(self):
        for change in [lambda b:b['bindings'][0].update(source_revision=9),
                       lambda b:b['bindings'][0].update(source_event_sequence=1),
                       lambda b:b['bindings'][0].update(source_event_sequence=True),
                       lambda b:b['bindings'][0].update(source_event_sequence=257)]:
            with self.assertRaises(BranchCodecError):decode_branch(self.mutate(change))

    def test_origin_positions_are_contiguous_and_source_positions_increasing(self):
        for change in [lambda b:b['event_origins'][0].update(branch_sequence=True),
                       lambda b:b['event_origins'][0].update(branch_sequence=2),
                       lambda b:b['event_origins'][0].update(source_sequence=0),
                       lambda b:b['event_origins'][0].update(source_sequence=True),
                       lambda b:b['event_origins'][0].update(source_sequence=257),
                       lambda b:b['event_origins'][0].update(source_sequence=2),
                       lambda b:b['event_origins'][0].update(source_sequence=None)]:
            with self.assertRaises(BranchCodecError):decode_branch(self.mutate(change))

    def test_missing_reset_cannot_be_reclassified_as_a_future_event(self):
        def change(body):
            body['seed_event_count']=3;body['event_origins'].pop()
        with self.assertRaises(BranchCodecError):decode_branch(self.mutate(change))

    def test_reset_cannot_be_claimed_as_another_source_event(self):
        with self.assertRaises(BranchCodecError):decode_branch(self.mutate(lambda b:b['event_origins'][-1].update(source_sequence=4)))

    def test_duplicate_and_missing_bindings_rejected(self):
        for change in [lambda b:b['bindings'].append(b['bindings'][0]),lambda b:b.update(bindings=[]),
                       lambda b:b['bindings'][0].update(experience_id='other')]:
            with self.assertRaises(BranchCodecError):decode_branch(self.mutate(change))

    def test_origin_list_length_and_shapes_rejected(self):
        for change in [lambda b:b['event_origins'].pop(),lambda b:b.update(event_origins={}),
                       lambda b:b['event_origins'].__setitem__(0,[1,1]),lambda b:b.update(bindings={})]:
            with self.assertRaises(BranchCodecError):decode_branch(self.mutate(change))

    def test_native_plan_types_and_changed_live_base_facts_rejected(self):
        binding,=self.plan.bindings
        bad_base=replace(binding.live_base,facts=())
        plans=[None,replace(self.plan,bindings=list(self.plan.bindings)),
               replace(self.plan,event_origins=list(self.plan.event_origins)),
               replace(self.plan,bindings=(replace(binding,live_base=bad_base),)),
               replace(self.plan,bindings=(replace(binding,live_base=replace(binding.live_base,confirmed=True,confirmation_revision=2)),))]
        for plan in plans:
            with self.assertRaises(BranchCodecError):encode_branch(plan)

    def test_appended_confirmation_and_edit_preserve_seed_and_grant_no_live_permission(self):
        binding,=self.plan.bindings;records=self.records()
        current=self.fixture.current
        confirmed=self.fixture.target.confirm('one',current.revision,user_confirmed=True)
        records.append(encode_experience(map_live_revision(binding,confirmed),event_sequence=5))
        edited=self.fixture.target.put('one',current.text,current.facts,expected_revision=current.revision)
        records.append(encode_experience(map_live_revision(binding,edited),event_sequence=6))
        archived=decode_branch(encode_branch(self.plan,history_payload=encode_experience_history(tuple(records))))
        self.assertEqual(archived.seed_event_count,4);self.assertEqual(len(archived.history),6)
        self.assertTrue(archived.history[4].historically_confirmed);self.assertEqual(archived.history[-1].snapshot.revision,3)
        self.assertTrue(all(not h.snapshot.confirmed for h in archived.history))

    def test_changed_seed_prefix_not_allowed_in_appended_state(self):
        records=self.records();first=decode_experience_history(self.plan.history_payload)[0]
        snapshot=replace(first.snapshot,facts=(replace(first.snapshot.facts[0],tags=('changed',)),))
        records[0]=encode_experience(snapshot,event_sequence=1)
        with self.assertRaises(BranchCodecError):encode_branch(self.plan,history_payload=encode_experience_history(tuple(records)))

    def test_unselected_id_cannot_be_added_by_appended_history(self):
        records=self.records();other=self.fixture.source.get('unselected')
        records.append(encode_experience(other,event_sequence=5))
        with self.assertRaises(BranchCodecError):encode_branch(self.plan,history_payload=encode_experience_history(tuple(records)))

    def test_already_unconfirmed_source_needs_no_synthetic_reset(self):
        plan=build_branch_plan(self.fixture.history[:2],(self.fixture.current,),source_generation=2,writer_namespace='a'*32)
        archived=decode_branch(encode_branch(plan));self.assertEqual(archived.seed_event_count,2)
        self.assertTrue(all(source is not None for _,source in archived.event_origins))

    def test_multiple_selected_experiences_share_only_their_history(self):
        other=self.fixture.source.get('unselected')
        live=self.fixture.target.put(other.experience_id,other.text,other.facts)
        plan=build_branch_plan(self.fixture.history,(self.fixture.current,live),source_generation=4,writer_namespace='a'*32)
        archived=decode_branch(encode_branch(plan))
        self.assertEqual(len(archived.bindings),2);self.assertEqual(archived.seed_event_count,5)
        self.assertEqual({h.snapshot.experience_id for h in archived.history},{'one','unselected'})

    def test_non_bmp_and_crlf_original_spans_are_not_normalized(self):
        text='합성😀 점검\r\n원문'
        source=self.fixture.source.put('unicode',text)
        live=self.fixture.target.put('unicode',text)
        history=(HistoricalExperience(1,source,False,None),)
        plan=build_branch_plan(history,(live,),source_generation=1,writer_namespace='a'*32)
        archived=decode_branch(encode_branch(plan))
        self.assertEqual(archived.history[0].snapshot.text,text)
        self.assertEqual(archived.history[0].snapshot.content_sha256,source.content_sha256)

    def test_coherent_document_checksum_is_not_authentication(self):
        payload=self.mutate(lambda b:b.update(writer_namespace='c'*32,source_history_sha256='0'*64))
        archived=decode_branch(payload)
        self.assertEqual(archived.writer_namespace,'c'*32)
        self.assertIs(type(archived.bindings[0]),ArchivedRevisionBinding)

    def test_payload_limits_invalid_utf8_and_deep_json(self):
        for payload in [b'',b'\xff',b'x'*(MAX_BRANCH_BYTES+1),'text',bytearray(self.payload()),b'['*1000]:
            with self.assertRaises(BranchCodecError):decode_branch(payload)


if __name__=='__main__':unittest.main()
