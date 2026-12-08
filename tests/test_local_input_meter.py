import unittest
from backend.livecue.workers.local_input_meter import InputMeter,validated_metrics

class InputMeterTests(unittest.TestCase):
    def test_cancellation_and_low_signal_are_measurable_without_audio_storage(self):
        meter=InputMeter()
        meter.observe((.01,.01),0,0,.0002,False,False)
        row=meter.snapshot()
        self.assertEqual(row['max_channel_rms'],.01)
        self.assertEqual(row['max_mixed_rms'],0)
        self.assertEqual(row['above_threshold_blocks'],0)
        self.assertEqual(row['blocks'],1)
        self.assertTrue(all(type(v) in (int,float) for v in row.values()))
    def test_overflows_segments_and_finite_values(self):
        meter=InputMeter();meter.observe((.02,),.02,.9,.0002,True,True)
        row=meter.snapshot();self.assertEqual(row['overflows'],1);self.assertEqual(row['segments'],1)
        self.assertEqual(row['above_threshold_blocks'],1)
        self.assertEqual(validated_metrics(dict(row,transcript='private')),row)
        self.assertEqual(validated_metrics(dict(row,max_mixed_rms=float('nan'))),{})
        self.assertEqual(validated_metrics(None),{})
