"""Stationary low-frequency hum versus short low voice; synthetic only."""
import unittest
from test_vad_post_pause import hum_case,capture

CASES=(((60,1),),((70,1),),((70,1),(140,.5)),((75,1),))

class LowHumTests(unittest.TestCase):
    def test_four_stationary_low_hums_recover_with_one_segment(self):
        for parts in CASES:
            with self.subTest(parts=parts):
                count,last,recovery=hum_case(parts,seed=13,depth=0 if parts==CASES[-1] else .02)
                self.assertLessEqual(count,1)
                self.assertIsNotNone(recovery);self.assertLessEqual(recovery,9.1)
                if last is not None:self.assertLessEqual(last,9.1)

    def test_short_low_voice_and_whisper_after_pause_are_preserved(self):
        for kind in ('68','72','76','160','whisper'):
            for level in (.01,.02):
                with self.subTest(kind=kind,level=level):self.assertGreaterEqual(capture(kind,level,13),.9)
