from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Barrier, Thread
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
from backend.livecue.domain.experiences import ExperienceLibrary, RegisteredFact, STARSection
from backend.livecue.storage.experience_store import ProtectedExperienceStore, ExperienceHistoryDenied, PURPOSE
from backend.livecue.storage.sqlite_policy import StorageUnavailable
from archive_protection_fake import fake_protection_type


class ExperienceStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='livecue-experience-store-')
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'experiences.db'
        self.fake = fake_protection_type()
        self.patcher = patch('backend.livecue.storage.experience_store.CurrentUserProtection', self.fake)
        self.patcher.start(); self.addCleanup(self.patcher.stop)
        self.library = ExperienceLibrary(); self.addCleanup(self.library.close)
        self.snapshot = self.library.put('synthetic', '합성 경험만 기록했다.',
            (RegisteredFact('action', STARSection.ACTION, 0, 11),))
        self.stores = []; self.addCleanup(self.close_all)

    def close_all(self):
        for store in self.stores: store.close()

    def open(self, *, create=True, guard=None, path=None):
        path = path or self.path
        store = ProtectedExperienceStore(path, create=create, user_confirmed=True, path_guard=guard or (lambda: path))
        self.stores.append(store); return store

    def append(self, store, snapshot=None, **kwargs):
        return store.append(snapshot or self.snapshot, expected_generation=store.generation, user_confirmed=True, **kwargs)

    def raw_row(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute('SELECT generation,payload FROM experience_history').fetchone()

    def test_no_confirmation_or_path_guard_creates_nothing(self):
        with self.assertRaises(ExperienceHistoryDenied): ProtectedExperienceStore(self.path, create=True)
        with self.assertRaises(StorageUnavailable): ProtectedExperienceStore(self.path, create=True, user_confirmed=True)
        self.assertFalse(self.path.exists())

    def test_missing_reopen_does_not_create_database(self):
        with self.assertRaises(StorageUnavailable): self.open(create=False)
        self.assertFalse(self.path.exists())

    def test_explicit_empty_create_and_durability_pragmas(self):
        store = self.open()
        self.assertEqual(store.read_history(), ()); self.assertEqual(store.generation, 0)
        self.assertEqual(store._conn.execute('PRAGMA journal_mode').fetchone(), ('delete',))
        for name, expected in [('synchronous', 3), ('secure_delete', 1), ('temp_store', 2)]:
            self.assertEqual(store._conn.execute('PRAGMA '+name).fetchone(), (expected,))

    def test_protected_payload_and_restart_preserve_past_confirmation_only(self):
        store = self.open(); self.append(store)
        confirmed = self.library.confirm('synthetic', self.snapshot.revision, user_confirmed=True)
        self.append(store, confirmed)
        generation, payload = self.raw_row()
        self.assertEqual(generation, 2); self.assertIs(type(payload), bytes)
        self.assertNotIn(self.snapshot.text.encode(), payload)
        self.assertNotIn(self.snapshot.text.encode(), self.path.read_bytes())
        store.close(); reopened = self.open(create=False)
        history = reopened.read_history()
        self.assertEqual(len(history), 2); self.assertTrue(history[1].historically_confirmed)
        self.assertTrue(all(not h.snapshot.confirmed for h in history))

    def test_same_path_second_owner_is_denied(self):
        self.open()
        with self.assertRaises(StorageUnavailable): self.open(create=False)

    def test_create_never_overwrites_existing_store(self):
        store = self.open(); self.append(store); store.close()
        before = self.path.read_bytes()
        with self.assertRaises(StorageUnavailable): self.open(create=True)
        self.assertEqual(before, self.path.read_bytes())

    def test_user_action_and_generation_cas_rejection_leave_store_usable(self):
        store = self.open()
        for generation, confirmed in [(0, False), (True, True), (1, True)]:
            with self.assertRaises(ExperienceHistoryDenied):
                store.append(self.snapshot, expected_generation=generation, user_confirmed=confirmed)
        self.assertEqual(self.append(store), 1)

    def test_invalid_history_does_not_poison_valid_store(self):
        store = self.open(); self.append(store)
        with self.assertRaises(ExperienceHistoryDenied): self.append(store)
        confirmed = self.library.confirm('synthetic', self.snapshot.revision, user_confirmed=True)
        self.assertEqual(self.append(store, confirmed), 2)

    def test_final_guard_denial_rolls_back_and_fails_closed(self):
        store = self.open(); before = self.raw_row()
        with self.assertRaises(StorageUnavailable): self.append(store, before_commit=lambda: False)
        self.assertEqual(before, self.raw_row())
        with self.assertRaises(StorageUnavailable): store.read_history()
        store.close(); self.assertEqual(self.open(create=False).read_history(), ())

    def test_commit_io_failure_rolls_back(self):
        store = self.open(); before = self.raw_row()
        with patch.object(store, '_commit', side_effect=OSError('synthetic sensitive detail')):
            with self.assertRaises(StorageUnavailable) as caught: self.append(store)
        self.assertNotIn('sensitive', str(caught.exception)); self.assertEqual(before, self.raw_row())

    def test_protection_failure_has_no_plaintext_fallback(self):
        store = self.open(); before = self.raw_row()
        with patch.object(store._protection, 'protect', side_effect=ValueError('synthetic')):
            with self.assertRaises(StorageUnavailable): self.append(store)
        self.assertEqual(before, self.raw_row())

    def test_preflight_failure_leaves_no_database(self):
        with patch.object(self.fake, 'protect', side_effect=ValueError('synthetic')):
            with self.assertRaises(StorageUnavailable): self.open()
        self.assertFalse(self.path.exists())

    def test_external_writer_even_same_generation_is_denied(self):
        store = self.open()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('UPDATE experience_history SET payload=?', (b'synthetic external change',)); connection.commit()
        with self.assertRaises(StorageUnavailable): store.read_history()

    def test_foreign_schema_trigger_and_corrupt_payload_denied(self):
        store = self.open(); store.close()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("CREATE TRIGGER unexpected AFTER UPDATE ON experience_history BEGIN SELECT 1; END;")
            connection.commit()
        with self.assertRaises(StorageUnavailable): self.open(create=False)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('DROP TRIGGER unexpected')
            connection.execute('UPDATE experience_history SET payload=?', (b'invalid',)); connection.commit()
        with self.assertRaises(StorageUnavailable): self.open(create=False)

    def test_generation_is_bound_inside_protected_payload(self):
        store = self.open(); self.append(store); store.close()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('UPDATE experience_history SET generation=generation+1'); connection.commit()
        with self.assertRaises(StorageUnavailable): self.open(create=False)

    def test_path_guard_failure_is_sticky(self):
        allowed = [True]
        def guard():
            if not allowed[0]: raise OSError('synthetic path invalid')
            return self.path
        store = self.open(guard=guard); allowed[0] = False
        with self.assertRaises(StorageUnavailable): store.read_history()
        allowed[0] = True
        with self.assertRaises(StorageUnavailable): store.read_history()

    def test_delete_one_experience_preserves_other_and_renumbers_events(self):
        store = self.open(); self.append(store)
        other = self.library.put('other', '합성 별도 경험')
        self.append(store, other)
        confirmed = self.library.confirm('synthetic', self.snapshot.revision, user_confirmed=True)
        self.append(store, confirmed)
        store.delete_experience('synthetic', expected_generation=3, user_confirmed=True)
        history = store.read_history()
        self.assertEqual(len(history), 1); self.assertEqual(history[0].event_sequence, 1)
        self.assertEqual(history[0].snapshot.experience_id, 'other')
        store.close(); self.assertEqual(len(self.open(create=False).read_history()), 1)

    def test_clear_all_and_restart_empty(self):
        store = self.open(); self.append(store)
        store.clear(expected_generation=1, user_confirmed=True)
        self.assertEqual(store.read_history(), ()); store.close()
        self.assertEqual(self.open(create=False).read_history(), ())

    def test_parallel_expected_generation_allows_exactly_one_commit(self):
        store = self.open(); barrier = Barrier(3); results = []
        def write():
            barrier.wait()
            try: store.append(self.snapshot, expected_generation=0, user_confirmed=True); results.append('saved')
            except ExperienceHistoryDenied: results.append('denied')
        threads = [Thread(target=write) for _ in range(2)]
        for thread in threads: thread.start()
        barrier.wait()
        for thread in threads: thread.join(3); self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(results), ['denied', 'saved']); self.assertEqual(len(store.read_history()), 1)

    def test_delete_missing_and_clear_without_action_do_not_mutate(self):
        store = self.open()
        with self.assertRaises(ExperienceHistoryDenied): store.delete_experience('missing', expected_generation=0, user_confirmed=True)
        with self.assertRaises(ExperienceHistoryDenied): store.clear(expected_generation=0)
        self.assertEqual(store.generation, 0)


if __name__ == '__main__': unittest.main()
