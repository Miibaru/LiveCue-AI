"""Pitch versus acoustic noise; deterministic fake signals, no devices/SDKs."""
import unittest
import math
import random
from backend.livecue.workers.local_vad import LocalVAD,periodicity
from vad_synthetic import wave
from test_vad_raw_floor import run
from test_vad_soft_continuation import continuation_probe


def pulse_probe(factory=LocalVAD,*,mode='gaussian',duty=4,first_click=False):
    v=factory()
    if not first_click:run(v,[(.001,40)])
    start=v.cursor/16000;out=[];recovery=None
    for i in range(1800):
        amplitude=.02 if i%8<duty else .005
        if first_click and i==0:amplitude=.1
        _,segment=v.feed(wave(amplitude,False,i,mode))
        if segment:out.append(v.cursor/16000-start)
        if recovery is None and v.threshold>.02:recovery=(i+1)*.05
    return recovery,out


class PeriodicityTests(unittest.TestCase):
    def test_stationary_mains_hum_recovers_and_changing_voice_still_starts(self):
        for seed in (7,19,37):
            v=LocalVAD();run(v,[(.001,40)]);rng=random.Random(seed);segments=[];recovery=None
            for i in range(1200):
                block=[rng.gauss(0,.004)+.002*math.sin(2*math.pi*120*(i*800+j)/16000)
                       +.002*math.sin(2*math.pi*240*(i*800+j)/16000) for j in range(800)]
                _,segment=v.feed(block)
                if segment:segments.append(segment)
                if recovery is None and v.threshold>.006:recovery=(i+1)*.05
            self.assertIsNotNone(recovery);self.assertLessEqual(recovery,60)
            self.assertLessEqual(len(segments),1)
            out=run(v,[(.02,60),(.001,40)])
            self.assertTrue(out)

    def test_pitch_and_noise_scores_and_clear(self):
        for pitch in (80,400):
            self.assertGreater(periodicity([.01*math.sin(2*math.pi*pitch*i/16000) for i in range(800)]),.65)
        for i in range(12):
            self.assertGreater(periodicity(wave(.005,index=i)),.65)
            for mode in ('gaussian','pink','fan'):
                self.assertLess(periodicity(wave(.02,False,i,mode)),.65)
        v=LocalVAD();v.feed(wave(.02));v.clear()
        self.assertEqual(v.last_periodicity,0);self.assertFalse(v._periodic)

    def test_pulse_noise_and_startup_click_rebase_in_three_seconds(self):
        for mode in ('gaussian','pink','fan'):
            for duty in (2,4):
                for click in (False,True):
                    with self.subTest(mode=mode,duty=duty,click=click):
                        recovery,out=pulse_probe(mode=mode,duty=duty,first_click=click)
                        self.assertIsNotNone(recovery);self.assertLessEqual(recovery,3)
                        self.assertLessEqual(len(out),1)
                        if out:self.assertLessEqual(out[-1],3)

    def test_shallow_loud_speech_and_three_soft_syllable_periods(self):
        for seed in (7,19,37,2026,20261023):
            for ratio in (.5,2/3):
                for period in (3,5,8):
                    with self.subTest(seed=seed,ratio=ratio,period=period):
                        r=continuation_probe(seed=seed,loud_ratio=ratio,period=period,modulation=.5,loud_jitter=.1)
                        self.assertTrue(r['held']);self.assertEqual(r['above'],r['expected_above'])
                        self.assertGreaterEqual(r['segments'][-1][1],r['end'])


if __name__=='__main__':unittest.main()
