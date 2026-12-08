import hashlib
import json
from pathlib import Path
import sys
import unittest
from dataclasses import replace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.livecue.domain.experiences import ExperienceLibrary, RegisteredFact, STARSection
from backend.livecue.storage.experience_codec import (encode_experience, decode_experience, ExperienceCodecError, MAX_BYTES,
    encode_experience_history, decode_experience_history, MAX_HISTORY_BYTES, MAX_HISTORY_EVENTS)


class ExperienceCodecTests(unittest.TestCase):
    def setUp(self):
        self.lib = ExperienceLibrary(); self.addCleanup(self.lib.close)
        self.snapshot = self.lib.put('synthetic', '합성😀 점검을 수행했다.\r\n결과 기록.',
            (RegisteredFact('action', STARSection.ACTION, 0, 13, ('testing',)),))

    def payload(self):
        return encode_experience(self.snapshot, event_sequence=1)

    def modified(self, change):
        value = json.loads(self.payload()); change(value['body'])
        canonical = json.dumps(value['body'], ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        value['sha256'] = hashlib.sha256(canonical).hexdigest()
        return json.dumps(value, ensure_ascii=False).encode()

    def test_roundtrip_exact_unicode_spans(self):
        history = decode_experience(self.payload())
        self.assertEqual(history.snapshot, self.snapshot)
        self.assertEqual(history.event_sequence, 1)
        self.assertEqual(history.snapshot.quote('action'), self.snapshot.quote('action'))

    def test_confirmation_is_historical_only(self):
        snapshot = self.lib.confirm('synthetic', self.snapshot.revision, user_confirmed=True)
        history = decode_experience(encode_experience(snapshot, event_sequence=2))
        self.assertTrue(history.historically_confirmed)
        self.assertEqual(history.historical_confirmation_revision, snapshot.confirmation_revision)
        self.assertFalse(history.snapshot.confirmed)
        self.assertIsNone(history.snapshot.confirmation_revision)
        self.assertNotIn(snapshot.text, repr(history))

    def test_corruption_and_duplicate_keys(self):
        for payload in [self.payload().replace('합성'.encode(), '변조'.encode()), b'{"body":{},"body":{}}', b'{"body":NaN,"sha256":"x"}']:
            with self.subTest(payload_length=len(payload)), self.assertRaises(ExperienceCodecError):
                decode_experience(payload)

    def test_recomputed_checksum_does_not_bypass_domain_validation(self):
        changes = [lambda b: b.update(revision=True), lambda b: b.update(event_sequence=0),
            lambda b: b.update(unknown=1), lambda b: b.update(confirmed=1),
            lambda b: b.update(confirmation_revision=2), lambda b: b.update(content_sha256='0'*64),
            lambda b: b['facts'][0].update(end=999), lambda b: b['facts'].append(b['facts'][0]),
            lambda b: b['facts'][0].update(tags=['same', 'same']), lambda b: b.update(schema='future')]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ExperienceCodecError):
                decode_experience(self.modified(change))

    def test_payload_limits_and_invalid_utf8(self):
        for payload in [b'', b'x'*(MAX_BYTES+1), b'\xff', 'text', b'['*1000]:
            with self.subTest(kind=type(payload)), self.assertRaises(ExperienceCodecError):
                decode_experience(payload)

    def test_encode_invalid_snapshot_and_revision(self):
        for snapshot in [None, replace(self.snapshot, revision=0), replace(self.snapshot, content_sha256='bad')]:
            with self.assertRaises(ExperienceCodecError): encode_experience(snapshot, event_sequence=1)

    def test_content_revisions_remain_distinct(self):
        newer = self.lib.put('synthetic', self.snapshot.text, self.snapshot.facts, expected_revision=self.snapshot.revision)
        history = [decode_experience(encode_experience(s, event_sequence=i)) for i, s in enumerate((self.snapshot, newer), 1)]
        self.assertLess(history[0].snapshot.revision, history[1].snapshot.revision)
        self.assertFalse(history[1].snapshot.confirmed)

    def history(self, snapshots):
        return tuple(encode_experience(s, event_sequence=i) for i, s in enumerate(snapshots, 1))

    def test_native_invalid_domain_types_are_not_silently_converted(self):
        for s in [replace(self.snapshot, facts=list(self.snapshot.facts)),
                  replace(self.snapshot, facts=(replace(self.snapshot.facts[0], tags=['testing']),))]:
            with self.assertRaises(ExperienceCodecError): encode_experience(s, event_sequence=1)

    def test_history_confirm_revoke_edit_and_reconfirm(self):
        original = self.snapshot
        confirmed = self.lib.confirm('synthetic', original.revision, user_confirmed=True)
        revoked = self.lib.revoke_confirmation('synthetic', original.revision)
        edited = self.lib.put('synthetic', '새 합성 점검.', (RegisteredFact('action', STARSection.ACTION, 0, 7),), expected_revision=original.revision)
        confirmed_again = self.lib.confirm('synthetic', edited.revision, user_confirmed=True)
        records = self.history((original, confirmed, revoked, edited, confirmed_again))
        decoded = decode_experience_history(encode_experience_history(records))
        self.assertEqual([r.historically_confirmed for r in decoded], [False, True, False, False, True])
        self.assertTrue(all(not r.snapshot.confirmed and r.snapshot.confirmation_revision is None for r in decoded))
        self.assertEqual(decoded[0].snapshot.text, original.text)

    def test_history_duplicate_event_gap_and_reorder_denied(self):
        confirmed = self.lib.confirm('synthetic', self.snapshot.revision, user_confirmed=True)
        first, second = self.history((self.snapshot, confirmed))
        for records in [(first, first), (second, first), (second,), (first, encode_experience(confirmed, event_sequence=3))]:
            with self.assertRaises(ExperienceCodecError): encode_experience_history(records)

    def test_history_duplicate_state_with_fresh_sequence_denied(self):
        with self.assertRaises(ExperienceCodecError):
            encode_experience_history(self.history((self.snapshot, self.snapshot)))

    def test_fact_mutation_at_same_revision_is_denied_even_with_same_text_hash(self):
        changed = replace(self.snapshot, facts=(replace(self.snapshot.facts[0], tags=('changed',)),))
        with self.assertRaises(ExperienceCodecError): encode_experience_history(self.history((self.snapshot, changed)))

    def test_revision_rollback_and_new_revision_already_confirmed_denied(self):
        edited = self.lib.put('synthetic', self.snapshot.text, self.snapshot.facts, expected_revision=self.snapshot.revision)
        confirmed = self.lib.confirm('synthetic', edited.revision, user_confirmed=True)
        for snapshots in [(edited, self.snapshot), (self.snapshot, confirmed)]:
            with self.assertRaises(ExperienceCodecError): encode_experience_history(self.history(snapshots))

    def test_first_opt_in_can_capture_historical_confirmation_without_authority(self):
        confirmed = self.lib.confirm('synthetic', self.snapshot.revision, user_confirmed=True)
        result = decode_experience_history(encode_experience_history(self.history((confirmed,))))
        self.assertTrue(result[0].historically_confirmed)
        self.assertFalse(result[0].snapshot.confirmed)

    def test_interleaved_experiences_use_separate_content_revision_checks(self):
        other = self.lib.put('other', '합성 다른 경험')
        confirmed = self.lib.confirm('synthetic', self.snapshot.revision, user_confirmed=True)
        payload = encode_experience_history(self.history((self.snapshot, other, confirmed)))
        self.assertEqual(len(decode_experience_history(payload)), 3)

    def test_malformed_history_and_limits(self):
        for payload in [b'', b'\xff', b'x'*(MAX_HISTORY_BYTES+1), b'{"schema":1,"schema":2,"records":[]}',
                        b'{"schema":"livecue.experience-history-set.v1","records":[]}',
                        b'{"schema":"livecue.experience-history-set.v1","records":{},"extra":0}',
                        b'{"schema":"future","records":[{}]}']:
            with self.assertRaises(ExperienceCodecError): decode_experience_history(payload)
        for records in [(), [], (self.payload(),)*(MAX_HISTORY_EVENTS+1)]:
            with self.assertRaises(ExperienceCodecError): encode_experience_history(records)

    def test_decode_cannot_bypass_collection_checks(self):
        value = json.loads(encode_experience_history((self.payload(),)))
        value['records'].append(value['records'][0])
        with self.assertRaises(ExperienceCodecError): decode_experience_history(json.dumps(value).encode())

    def test_history_unique_experience_count_bound(self):
        records = tuple(encode_experience(replace(self.snapshot, experience_id=f'synthetic-{i}'), event_sequence=i+1) for i in range(65))
        with self.assertRaises(ExperienceCodecError): encode_experience_history(records)


if __name__ == '__main__': unittest.main()
