import unittest
from backend.livecue.workers.local_audio_clock import capture_positions
class AudioClockTests(unittest.TestCase):
    def test_output_samples_have_exact_16khz_times_across_blocks(self):
        for rate in (16000,24000,32000,44100,48000,96000):
            positions=capture_positions(rate);self.assertEqual(len(positions),800)
            for i,p in enumerate(positions):self.assertAlmostEqual(p/rate,i/16000,places=12)
            self.assertAlmostEqual((rate*.05-positions[-1])/rate,1/16000,places=12)
    def test_unsupported_rate_is_rejected(self):
        for value in (0,-1,8000,True,44100.0):
            with self.assertRaises(ValueError):capture_positions(value)
