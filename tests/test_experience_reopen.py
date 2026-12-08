from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.application.experience_interview import ExperienceInterview, InterviewDenied
from backend.livecue.application.experience_archive import ExperienceArchive, ExperienceArchiveDenied
from backend.livecue.domain.experiences import ExperienceDenied, RegisteredFact, STARSection
from backend.livecue.providers.contracts import Cancellation
from backend.livecue.security.private_directory import PrivateDirectory, PrivateDirectoryUnavailable
from archive_protection_fake import fake_protection_type
from test_private_directory import FakeDirectorySecurity


class ExperienceReopenTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix='livecue-experience-reopen-'); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve(); self.api = FakeDirectorySecurity()
        for p in [patch('backend.livecue.security.private_directory.WindowsDirectorySecurity', return_value=self.api),
                  patch('backend.livecue.storage.experience_store.CurrentUserProtection', fake_protection_type())]:
            p.start(); self.addCleanup(p.stop)
        self.flow, self.session = self.new_flow()
        archive = ExperienceArchive.create(self.flow, self.session, self.root, 'private', user_confirmed=True)
        self.addCleanup(archive.close)
        s = self.flow.put_experience('synthetic', '합성 과거 경험.', (RegisteredFact('action', STARSection.ACTION, 0, 8),))
        s = self.flow.confirm_experience(s.experience_id, s.revision, user_confirmed=True)
        archive.set_choice(True, user_confirmed=True)
        archive.save(s, Cancellation(time.monotonic()+20, time.monotonic), user_confirmed=True)
        archive.close(); self.path = self.root/'private'/'experiences.db'

    def new_flow(self):
        session = EngineSession('synthetic-session', SimulationRegistry())
        flow = ExperienceInterview(session, encoder=lambda _: None, validator=lambda *args: None)
        self.addCleanup(flow.close); return flow, session

    def reopen(self, *, name='private', confirmed=True):
        flow, session = self.new_flow()
        archive = ExperienceArchive.open_existing(flow, session, self.root, name, user_confirmed=confirmed)
        self.addCleanup(archive.close); return archive, flow, session

    def test_reopen_is_off_and_does_not_activate_past_experience(self):
        archive, flow, session = self.reopen()
        self.assertFalse(archive.choice)
        history = archive.read_saved(user_confirmed=True)
        self.assertTrue(history[0].historically_confirmed); self.assertFalse(history[0].snapshot.confirmed)
        with self.assertRaises(ExperienceDenied): flow.get_experience('synthetic')
        session.resume()
        with self.assertRaises(InterviewDenied): flow.prepare('synthetic-request')

    def test_history_reopen_cannot_enable_new_saves_before_restore_policy(self):
        archive, _, _ = self.reopen()
        with self.assertRaises(ExperienceArchiveDenied): archive.set_choice(True, user_confirmed=True)
        archive.set_choice(False, user_confirmed=True); self.assertFalse(archive.choice)

    def test_explicit_reopen_action_is_required(self):
        before = self.path.read_bytes()
        with self.assertRaises(ExperienceArchiveDenied): self.reopen(confirmed=False)
        self.assertEqual(self.path.read_bytes(), before)

    def test_existing_private_root_is_verified_without_create_or_repair(self):
        count = len(self.api.created)
        directory = PrivateDirectory.open_existing(self.root, 'private', user_confirmed=True, _api=self.api)
        self.addCleanup(directory.close)
        self.assertEqual(len(self.api.created), count)
        self.assertEqual(directory.path, self.path.parent)

    def test_missing_root_and_missing_db_never_create_content(self):
        with self.assertRaises(ExperienceArchiveDenied): self.reopen(name='missing')
        self.assertFalse((self.root/'missing').exists())
        directory = PrivateDirectory.create(self.root, 'empty', user_confirmed=True, _api=self.api); directory.close()
        with self.assertRaises(ExperienceArchiveDenied): self.reopen(name='empty')
        self.assertEqual(list((self.root/'empty').iterdir()), [])

    def test_bad_acl_reopen_denied_without_repair(self):
        self.api.failed = True; before = self.path.read_bytes(); created = len(self.api.created)
        with self.assertRaises(ExperienceArchiveDenied): self.reopen()
        self.assertEqual(self.path.read_bytes(), before); self.assertEqual(len(self.api.created), created)

    def test_bad_acl_after_reopen_is_sticky(self):
        archive, _, _ = self.reopen(); self.api.failed = True
        with self.assertRaises(ExperienceArchiveDenied): archive.read_saved(user_confirmed=True)
        self.api.failed = False
        with self.assertRaises(ExperienceArchiveDenied): archive.read_saved(user_confirmed=True)

    def test_foreign_database_not_reinitialized(self):
        self.path.unlink()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('CREATE TABLE unrelated(value TEXT)'); connection.commit()
        with self.assertRaises(ExperienceArchiveDenied): self.reopen()
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [('unrelated',)])

    def test_corrupt_payload_is_denied_without_empty_history_fallback(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('UPDATE experience_history SET payload=?', (b'synthetic-invalid',)); connection.commit()
        with self.assertRaises(ExperienceArchiveDenied): self.reopen()

    def test_second_reopen_owner_denied_and_first_stays_valid(self):
        first, _, _ = self.reopen()
        with self.assertRaises(ExperienceArchiveDenied): self.reopen()
        self.assertEqual(len(first.read_saved(user_confirmed=True)), 1)

    def test_reopen_can_explicitly_delete_history_without_activating_saving(self):
        archive, _, _ = self.reopen()
        self.assertEqual(archive.delete_saved('synthetic', user_confirmed=True), 1)
        self.assertFalse(archive.choice); self.assertEqual(archive.read_saved(user_confirmed=True), ())
        archive.close(); fresh, _, _ = self.reopen()
        self.assertEqual(fresh.read_saved(user_confirmed=True), ()); self.assertFalse(fresh.choice)

    def test_private_open_invalid_component_or_file_instead_of_directory(self):
        for name in ['../private', 'CON', 'missing']:
            with self.assertRaises(PrivateDirectoryUnavailable): PrivateDirectory.open_existing(self.root, name, user_confirmed=True, _api=self.api)
        (self.root/'file').write_bytes(b'synthetic')
        with self.assertRaises(PrivateDirectoryUnavailable): PrivateDirectory.open_existing(self.root, 'file', user_confirmed=True, _api=self.api)

    def test_false_root_audit_closes_handle(self):
        before = len(self.api.closed)
        with patch.object(self.api, 'inspect', return_value={'verified':False, 'unexpected_allow_rules':1}):
            with self.assertRaises(PrivateDirectoryUnavailable): PrivateDirectory.open_existing(self.root, 'private', user_confirmed=True, _api=self.api)
        self.assertEqual(len(self.api.closed), before+1)


if __name__ == '__main__': unittest.main()
