"""Missing-fundamental hum, synthetic samples only."""
from types import SimpleNamespace
import unittest
from backend.livecue.workers.local_vad import LocalVAD
from vad_synthetic import harmonic_hum_case

class HarmonicHumTests(unittest.TestCase):
    def test_two_correlation_modes_stop_within_one_segment_for_two_seeds(self):
        for seed in (3,41):
            with self.subTest(seed=seed):
                class TrackedVAD(LocalVAD):
                    recovery=None
                    def feed(self,samples):
                        result=super().feed(samples)
                        if self.recovery is None and self.cursor>16000 and self.threshold>.008:
                            self.recovery=self.cursor/16000-1
                        return result
                vad=TrackedVAD()
                count,last,capture=harmonic_hum_case(SimpleNamespace(LocalVAD=lambda:vad),[(180,1),(300,.5)],seed)
                self.assertLessEqual(count,1)
                if last is not None:self.assertLessEqual(last,30)
                self.assertIsNotNone(vad.recovery);self.assertLessEqual(vad.recovery,30)

if __name__=='__main__':unittest.main()
