from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.application.experience_interview import ExperienceInterview
from backend.livecue.application.experience_archive import ExperienceArchive, ExperienceArchiveDenied
from backend.livecue.domain.experiences import RegisteredFact, STARSection
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.storage.experience_store import ProtectedExperienceStore
from archive_protection_fake import fake_protection_type
from test_private_directory import FakeDirectorySecurity


class ExperienceArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix='livecue-experience-archive-'); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.api = FakeDirectorySecurity()
        patches = [patch('backend.livecue.security.private_directory.WindowsDirectorySecurity', return_value=self.api),
                   patch('backend.livecue.storage.experience_store.CurrentUserProtection', fake_protection_type())]
        for p in patches: p.start(); self.addCleanup(p.stop)
        self.flow, self.session = self.new_flow()
        self.archive = self.create(); self.addCleanup(self.archive.close)
        self.snapshot = self.flow.put_experience('synthetic', '합成 경험을 기록했다.', (RegisteredFact('action', STARSection.ACTION, 0, 11),))

    def new_flow(self):
        session = EngineSession('synthetic-session', SimulationRegistry())
        flow = ExperienceInterview(session, encoder=lambda _: None, validator=lambda *args: None)
        self.addCleanup(flow.close); return flow, session

    def create(self, flow=None, session=None, name='private'):
        return ExperienceArchive.create(flow or self.flow, session or self.session, self.root, name, user_confirmed=True)

    def token(self): return Cancellation(time.monotonic()+20, time.monotonic)
    def enable(self): self.archive.set_choice(True, user_confirmed=True)
    def save(self, snapshot=None, token=None):
        return self.archive.save(snapshot or self.snapshot, token or self.token(), user_confirmed=True)
    def read(self): return self.archive.read_saved(user_confirmed=True)

    def test_default_off_and_no_database_until_explicit_save(self):
        self.assertFalse(self.archive.choice)
        with self.assertRaises(ExperienceArchiveDenied): self.save()
        self.assertEqual(self.read(), ())
        self.assertFalse((self.archive._directory.path/'experiences.db').exists())
        self.enable(); self.assertFalse((self.archive._directory.path/'experiences.db').exists())

    def test_choice_save_read_delete_each_require_action(self):
        with self.assertRaises(ExperienceArchiveDenied): self.archive.set_choice(True)
        with self.assertRaises(ExperienceArchiveDenied): self.archive.set_choice(1, user_confirmed=True)
        self.enable()
        with self.assertRaises(ExperienceArchiveDenied): self.archive.save(self.snapshot, self.token())
        with self.assertRaises(ExperienceArchiveDenied): self.archive.read_saved()
        with self.assertRaises(ExperienceArchiveDenied): self.archive.delete_saved()
        self.assertEqual(self.save(), 1)

    def test_current_object_saved_while_inference_paused(self):
        self.enable(); self.assertTrue(self.session.snapshot().paused)
        self.save(); saved, = self.read()
        self.assertEqual(saved.snapshot.text, self.snapshot.text)
        self.assertTrue(self.session.snapshot().paused)

    def test_copied_and_foreign_equal_objects_are_not_storage_authority(self):
        self.enable(); other, _ = self.new_flow()
        foreign = other.put_experience('synthetic', self.snapshot.text, self.snapshot.facts)
        self.assertEqual(foreign, self.snapshot)
        for snapshot in [replace(self.snapshot), foreign]:
            with self.assertRaises(ExperienceArchiveDenied): self.save(snapshot)
        self.assertFalse((self.archive._directory.path/'experiences.db').exists())

    def test_same_id_wrong_session_rejected(self):
        _, other = self.new_flow()
        with self.assertRaises(ExperienceArchiveDenied): self.create(session=other, name='wrong')
        self.assertFalse((self.root/'wrong').exists())

    def test_confirmation_and_revoke_are_separate_historical_events(self):
        self.enable(); self.save()
        confirmed = self.flow.confirm_experience('synthetic', self.snapshot.revision, user_confirmed=True)
        self.save(confirmed)
        self.flow.revoke_experience('synthetic', self.snapshot.revision)
        self.save(self.flow.get_experience('synthetic'))
        history = self.read()
        self.assertEqual([h.historically_confirmed for h in history], [False, True, False])
        self.assertTrue(all(not h.snapshot.confirmed for h in history))

    def test_edit_revokes_old_object_save_and_preserves_committed_past(self):
        self.enable(); self.save()
        edited = self.flow.put_experience('synthetic', self.snapshot.text, self.snapshot.facts, expected_revision=self.snapshot.revision)
        with self.assertRaises(ExperienceArchiveDenied): self.save()
        self.save(edited)
        self.assertEqual([h.snapshot.revision for h in self.read()], [self.snapshot.revision, edited.revision])

    def test_off_blocks_new_save_but_does_not_delete_past(self):
        self.enable(); self.save(); self.archive.set_choice(False, user_confirmed=True)
        edited = self.flow.put_experience('synthetic', self.snapshot.text, self.snapshot.facts, expected_revision=self.snapshot.revision)
        with self.assertRaises(ExperienceArchiveDenied): self.save(edited)
        self.assertEqual(len(self.read()), 1)

    def test_attempt_is_not_retried_even_after_choice_cycle(self):
        self.enable(); self.save()
        self.archive.set_choice(False, user_confirmed=True); self.enable()
        with self.assertRaises(ExperienceArchiveDenied): self.save()
        self.assertEqual(len(self.read()), 1)

    def test_cancelled_or_expired_before_save_creates_no_db(self):
        self.enable(); cancelled = self.token(); cancelled.cancel()
        for token in [cancelled, Cancellation(time.monotonic()-1, time.monotonic)]:
            with self.assertRaises(ExperienceArchiveDenied): self.save(token=token)
        self.assertFalse((self.archive._directory.path/'experiences.db').exists())

    def test_cancel_after_protection_rolls_back_and_blocks_further_storage(self):
        self.enable(); self.save(); token = self.token()
        confirmed = self.flow.confirm_experience('synthetic', self.snapshot.revision, user_confirmed=True)
        original = self.archive._store._protect
        def protect(*args):
            result = original(*args); token.cancel(); return result
        with patch.object(self.archive._store, '_protect', side_effect=protect):
            with self.assertRaises(ExperienceArchiveDenied): self.save(confirmed, token)
        with self.assertRaises(ExperienceArchiveDenied): self.read()
        self.assertEqual(self.archive._store._generation, 1)

    def test_deleted_memory_object_not_saved_but_historical_data_remains(self):
        self.enable(); self.save(); self.flow.delete_experience('synthetic', expected_revision=self.snapshot.revision)
        with self.assertRaises(ExperienceArchiveDenied): self.save()
        self.assertEqual(len(self.read()), 1)

    def test_explicit_archive_delete_turns_saving_off(self):
        self.enable(); self.save()
        self.assertEqual(self.archive.delete_saved('synthetic', user_confirmed=True), 1)
        self.assertFalse(self.archive.choice); self.assertEqual(self.read(), ())
        with self.assertRaises(ExperienceArchiveDenied): self.save()

    def test_delete_before_any_save_creates_no_db(self):
        self.assertEqual(self.archive.delete_saved(user_confirmed=True), 0)
        self.assertFalse((self.archive._directory.path/'experiences.db').exists())

    def test_acl_failure_is_sticky_even_if_acl_later_restored(self):
        self.enable(); self.api.failed = True
        with self.assertRaises(ExperienceArchiveDenied): self.save()
        self.api.failed = False
        with self.assertRaises(ExperienceArchiveDenied): self.read()

    def test_stop_before_save_denies_without_creating_db(self):
        self.enable(); self.session.stop()
        with self.assertRaises(ExperienceArchiveDenied): self.save()
        self.assertFalse((self.archive._directory.path/'experiences.db').exists())

    def test_reentrant_edit_during_protection_cannot_commit_stale_snapshot(self):
        self.enable(); self.save()
        confirmed = self.flow.confirm_experience('synthetic', self.snapshot.revision, user_confirmed=True)
        original = self.archive._store._protect
        def protect(*args):
            result = original(*args)
            self.flow.put_experience('synthetic', self.snapshot.text, self.snapshot.facts, expected_revision=self.snapshot.revision)
            return result
        with patch.object(self.archive._store, '_protect', side_effect=protect):
            with self.assertRaises(ExperienceArchiveDenied): self.save(confirmed)
        self.assertEqual(self.archive._store._generation, 1)

    def test_stale_session_snapshot_does_not_enter_local_commit(self):
        old = self.session.snapshot(); self.session.resume(); calls = []
        self.assertFalse(self.session.commit_local_if_current(old, self.token(), lambda: calls.append(True)))
        self.assertEqual(calls, [])

    def race(self, mutation):
        self.enable(); self.save()
        confirmed = self.flow.confirm_experience('synthetic', self.snapshot.revision, user_confirmed=True)
        entered = Event(); release = Event(); started = Event(); changed = Event(); outcomes = []
        original = self.archive._store._commit
        def commit():
            entered.set()
            if not release.wait(3): raise RuntimeError('synthetic timeout')
            original()
        def save():
            try: self.save(confirmed); outcomes.append('saved')
            except Exception: outcomes.append('failed')
        def change():
            started.set()
            try: mutation()
            finally: changed.set()
        with patch.object(self.archive._store, '_commit', side_effect=commit):
            saver = Thread(target=save); saver.start()
            self.assertTrue(entered.wait(3)); changer = Thread(target=change); changer.start()
            self.assertTrue(started.wait(3)); self.assertFalse(changed.wait(.05))
            release.set(); saver.join(3); changer.join(3)
            self.assertFalse(saver.is_alive()); self.assertFalse(changer.is_alive())
        self.assertEqual(outcomes, ['saved']); self.assertTrue(changed.is_set())
        self.assertEqual(len(self.read()), 2)

    def test_real_thread_edit_serializes_after_committing_history(self):
        self.race(lambda: self.flow.put_experience('synthetic', self.snapshot.text, self.snapshot.facts, expected_revision=self.snapshot.revision))

    def test_real_thread_opt_out_serializes_after_committing_history(self):
        self.race(lambda: self.archive.set_choice(False, user_confirmed=True))
        self.assertFalse(self.archive.choice)

    def test_real_thread_stop_serializes_after_committing_history(self):
        self.race(self.session.stop); self.assertTrue(self.session.snapshot().closed)


if __name__ == '__main__': unittest.main()
