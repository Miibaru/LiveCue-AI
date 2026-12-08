"""User field report (2026-11-05): the first Start after launch needed ~4 clicks on a green button.

The stored key is only loaded on the first Start press. `GroqSession.load_key()` used to revoke
unconditionally, which pauses the session (new epoch), so the same click's resume request went
out with a stale snapshot and was dropped. One click must be enough.
"""
import unittest
import test_dictation_qt as fixture
from test_dictation_pc import until
from backend.livecue.security.credentials import Secret
from test_groq_session import SYNTHETIC_KEY


class FirstStartClickTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):fixture.DictationQtTests.setUpClass();cls.app=fixture.DictationQtTests.app

    def setUp(self):
        self.f=fixture.DictationQtTests();self.f.app=self.app
        self.addCleanup(lambda:self.assertTrue(self.f.doCleanups(),'first-click cleanup'))
        self.f.setUp();self.w=self.f.w

    def test_stored_key_not_yet_loaded_starts_on_a_single_click(self):
        # A key saved in an earlier run: present in the store, not loaded into memory.
        self.f.access.store.save(Secret(SYNTHETIC_KEY))
        self.assertFalse(self.f.access.has_key())
        until(lambda:self.w.start_button.isEnabled(),self.app)
        self.w.start_button.click()
        until(lambda:self.f.source.status().state=='on',self.app)
        self.assertTrue(self.f.access.has_key())
        self.assertTrue(self.f.access.view().ready)
        self.f.finish()

    def test_loading_a_key_without_a_grant_keeps_the_session_epoch(self):
        self.f.access.store.save(Secret(SYNTHETIC_KEY))
        before=self.f.access.session.snapshot()
        self.f.access.load_key()
        self.assertEqual(self.f.access.session.snapshot().epoch,before.epoch)

    def test_replacing_a_key_while_granted_still_revokes(self):
        self.f.access.register_key(SYNTHETIC_KEY)
        self.f.access.start_by_user(user_started=True)
        self.assertTrue(self.f.access.view().ready)
        self.f.access.register_key(SYNTHETIC_KEY+'X')
        self.assertFalse(self.f.access.view().ready)


if __name__=='__main__':unittest.main()
