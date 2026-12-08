"""Production app composition, fake PC source and fake credential-aware HTTP."""
import unittest
from unittest.mock import patch
import test_dictation_qt as fixture
from test_dictation_pc import until,TEXT
from apps.windows.livecue_desktop.provider_composition import compose

class ExternalQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):fixture.DictationQtTests.setUpClass()
    def test_user_start_transmit_stop_and_expiry_labels(self):
        f=fixture.DictationQtTests()
        try:
            # setUp starts global socket/subprocess guards; clean up even if setUp itself fails.
            with patch.object(fixture,'compose',side_effect=lambda **kw:compose(store=kw['store'],external_enabled=True)):
                f.setUp()
            credential_reads=[]
            def client_factory(**options):
                credential=options['credential'];post=f.http.post
                class Client:
                    def post(self,*args):
                        credential_reads.append(credential());return post(*args)
                    def close(self):f.http.close()
                return Client()
            for provider in (f.access.stt,f.access.llm):provider.transport.factory=client_factory
            self.assertIn('꺼짐',f.w.cloud_label.text());self.assertEqual(credential_reads,[])
            # 2026-11-05: a registered key alone does not enable transfer; the Start press does.
            f.ready();f.w.refresh();self.assertIn('꺼짐',f.w.cloud_label.text());self.assertEqual(credential_reads,[])
            f.w.start_button.click();until(lambda:f.source.status().state=='on',f.app)
            f.http.block=True;f.http.release.clear();f.feed();self.assertTrue(f.http.entered.wait(2))
            f.w.refresh();self.assertIn('전송 중',f.w.cloud_label.text());self.assertIn('전송 중',f.w.activity_label.text())
            self.assertEqual(len(credential_reads),1);f.http.release.set()
            # P4 (2026-11-05): the microphone path is the live session; its text is live_text.
            until(lambda:TEXT in f.w.live_text.toPlainText(),f.app)
            f.finish();self.assertTrue(f.w.live.wait_closed(3));f.w.refresh()
            self.assertNotIn('전송 중',f.w.cloud_label.text());self.assertEqual(f.access.view().tokens,0)
        finally:f.doCleanups()
