from dataclasses import replace
import unittest
import test_material_presentation as fixtures
from backend.livecue.application.manual_speech import admit_manual_speech,ManualSpeechDenied


class ManualSpeechTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.MaterialPresentationTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
    def tearDown(self):self.fx.tearDown()
    def admit(self,**changes):
        values=dict(expected=self.fx.session.snapshot(),cancellation=self.fx.token(),segment_id='manual-1',
            revision=1,text='합성 직접 입력 발언',user_confirmed=True)
        values.update(changes);return admit_manual_speech(self.fx.flow,**values)
    def test_explicit_confirmation_required_no_mutation_without_it(self):
        before=self.fx.session.snapshot()
        with self.assertRaises(ManualSpeechDenied):self.admit(user_confirmed=False)
        self.assertEqual(self.fx.session.snapshot(),before);self.assertFalse(self.fx.flow._speech)
    def test_receipt_marks_manual_origin_and_never_starts_generation(self):
        receipt=self.admit();self.assertEqual(receipt.origin,'manual_confirmed')
        self.assertTrue(receipt.snapshot.paused);self.assertEqual(self.fx.provider.calls,0)
        self.assertNotIn('합성 직접 입력',repr(receipt))
    def test_stale_session_cancel_and_bad_revision_cannot_overwrite(self):
        receipt=self.admit();token=self.fx.token();token.cancel()
        for changes in ({'expected':replace(receipt.snapshot,epoch=receipt.snapshot.epoch-1)},
                {'cancellation':token},{'revision':True}):
            with self.assertRaises(ManualSpeechDenied):self.admit(revision=2,expected_revision=1,**changes) if 'revision' not in changes else self.admit(**changes)
        self.assertEqual(self.fx.flow._speech['manual-1'].revision,1)
    def test_explicit_revision_update_invalidates_old_context_without_extra_calls(self):
        first=self.admit();second=self.admit(revision=2,expected_revision=1,text='수정한 합성 발언')
        self.assertGreater(second.snapshot.context_revision,first.snapshot.context_revision)
        self.assertEqual(self.fx.flow._speech['manual-1'].text,'수정한 합성 발언')
        self.assertEqual(self.fx.provider.calls,0)


if __name__=='__main__':unittest.main()
