"""Actual-shaped synthetic glottal voice mixed with noise; no recorded speech."""
from types import SimpleNamespace
import unittest
from backend.livecue.workers.local_vad import LocalVAD
from vad_synthetic import realistic_capture


class NoisyVoiceTests(unittest.TestCase):
    def test_capture_stays_within_three_points_of_chapter_43_in_all_snr_conditions(self):
        # Four-seed means from the authorized probe's chapter-43 baseline,
        # rounded to two decimals; no model, text or real user audio involved.
        baselines={'gauss':(.99,.94,.63,.00),'pink':(.99,.95,.67,.44)}
        for kind,baseline in baselines.items():
            for snr,reference in zip((20,15,12,10),baseline):
                with self.subTest(kind=kind,snr=snr):
                    values=[realistic_capture(SimpleNamespace(LocalVAD=LocalVAD),snr,seed,kind)[0]
                            for seed in range(1,5)]
                    self.assertGreaterEqual(sum(values)/4,reference-.03)


if __name__=='__main__':unittest.main()
