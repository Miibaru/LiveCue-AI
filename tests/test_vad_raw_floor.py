import unittest
import random
from vad_synthetic import wave
from backend.livecue.workers.local_vad import LocalVAD

def signal(floor=.001):
    return [(floor,40),(.005,10),(floor,40),(.02,40),(floor,6),(.05,160),(floor,40)]

def run(vad,parts):
    out=[]
    for amplitude,count in parts:
        for i in range(count):
            # Deterministic alternating waveform; slight background variation.
            level=amplitude*(1+(i%3-1)*.02)
            _,s=vad.feed(wave(level,amplitude>.003,index=i))
            if s:out.append((s[0]/16000,(s[0]+len(s[1])//2)/16000))
    return out

RECOVERY_CASES=(
    ('speech_start',[(.02,60)],.001),
    ('loud_noise_start',[],.003),
    ('noise_rises_after_speech',[(.0003,200),(.02,60)],.002),
    ('noise_rises_without_speech',[(.001,200)],.002),
)

def recovery_probe(vad,prefix,noise):
    before=run(vad,prefix);noise_start=sum(count for _,count in prefix)*.05
    segments=list(before);recovered=None
    for i in range(600):
        level=noise*(1+(i%3-1)*.02)
        _,s=vad.feed(wave(level,False,index=i))
        if recovered is None and vad.threshold>noise*1.02:recovered=(i+1)*.05
        if s:segments.append((s[0]/16000,(s[0]+len(s[1])//2)/16000))
    return dict(segments=segments,noise_only=sum(start>=noise_start for start,end in segments),
                recovery_seconds=recovered,threshold=vad.threshold,held=vad._held)

def jitter_probe(vad,jitter,*,quiet_prefix=False,seed=20261023):
    rng=random.Random(seed);segments=[];noise=.002 if quiet_prefix else .001
    levels=([.0003*(1+rng.uniform(-jitter,jitter)) for _ in range(200)] if quiet_prefix else [])
    levels += [.02*(1+rng.uniform(-.3,.3)) for _ in range(60)]
    noise_start=len(levels);levels += [noise*(1+rng.uniform(-jitter,jitter)) for _ in range(800)]
    recovered=None
    for i,level in enumerate(levels):
        _,s=vad.feed(wave(level,i<noise_start and i>=noise_start-60,index=i))
        if s:segments.append((s[0]/16000,(s[0]+len(s[1])//2)/16000))
        if i>=noise_start and recovered is None and vad.threshold>noise*(1+jitter):recovered=(i-noise_start+1)*.05
    return dict(segments=segments,noise_only=sum(start>=noise_start*.05 for start,end in segments),
                recovery_seconds=recovered,threshold=vad.threshold,held=vad._held)

class RawFloorTests(unittest.TestCase):
    def test_variable_noise_recovers_within_three_seconds_without_noise_segments(self):
        for seed in (20261023,37,2026):
            for quiet in (False,True):
                for jitter in (.02,.15,.3):
                    with self.subTest(seed=seed,quiet_prefix=quiet,jitter=jitter):
                        result=jitter_probe(LocalVAD(),jitter,quiet_prefix=quiet,seed=seed)
                        self.assertEqual(result['noise_only'],0)
                        self.assertEqual(len(result['segments']),1)
                        self.assertIsNotNone(result['recovery_seconds'])
                        self.assertLessEqual(result['recovery_seconds'],3)
                        self.assertFalse(result['held'])

    def test_syllabic_long_voice_and_loud_to_soft_voice_are_not_noise(self):
        for modulated in (False,True):
            rng=random.Random(20261023);v=LocalVAD();run(v,[(.001,40)]);out=[]
            # Five seconds loud, fifteen soft; switch high/low every 0.2s.
            for i in range(400):
                level=(.05 if i<100 else .01)*(1+rng.uniform(-.3,.3))
                if modulated and i%8>=4:level*=.2
                _,s=v.feed(wave(level,index=i))
                if s:out.append((s[0]/16000,(s[0]+len(s[1])//2)/16000))
            self.assertTrue(v._held)
            out.extend(run(v,[(.001,40)]))
            self.assertEqual(len(out),2)
            self.assertLessEqual(out[1][0],out[0][1])
            self.assertAlmostEqual(out[-1][1],22.7 if modulated else 22.9,delta=.051)
            self.assertLess(v.threshold,.005)

    def test_hold_recovers_in_all_four_review_cases(self):
        for name,prefix,noise in RECOVERY_CASES:
            with self.subTest(case=name):
                result=recovery_probe(LocalVAD(),prefix,noise)
                self.assertLessEqual(result['noise_only'],1)
                self.assertIsNotNone(result['recovery_seconds'])
                self.assertLessEqual(result['recovery_seconds'],15)
                self.assertGreater(result['threshold'],noise*1.02)
                self.assertFalse(result['held'])

    def test_pitched_flat_speech_survives_the_finite_lease_limit(self):
        v=LocalVAD();run(v,[(.001,200)]);out=run(v,[(.02,1200)])
        self.assertEqual(len(out),5)
        self.assertLess(v.threshold,.02)
        self.assertEqual(len(run(v,[(.001,30)])),1)  # final real speech tail, previously lost
        self.assertLess(v.threshold,.02)

    def test_minimum_tested_voice_can_start_without_a_noise_prefix(self):
        v=LocalVAD();out=run(v,[(.001,40),(.005,400),(.001,40)])
        self.assertEqual(len(out),2)
        self.assertLessEqual(out[1][0],out[0][1])
        self.assertFalse(v._held)

    def test_raw_noise_warning_and_voice_recovery_use_actual_vad_threshold(self):
        from backend.livecue.workers.local_input_meter import InputMeter
        for noise in (.0003,.001):
            v=LocalVAD();meter=InputMeter('raw');segments=[]
            for i in range(200):
                level,s=v.feed(wave(noise*(1+(i%3-1)*.02),False,index=i))
                meter.observe((level,),level,level,v.threshold,s is not None,False)
                if s:segments.append(s)
            self.assertTrue(meter.snapshot()['silent_warning_active']);self.assertFalse(segments)
            for i in range(20):
                level,s=v.feed(wave(.02,index=i))
                meter.observe((level,),level,level,v.threshold,s is not None,False)
                self.assertFalse(meter.snapshot()['silent_warning_active'])
            self.assertEqual(len(run(v,[(noise,40)])),1)

    def test_raw_and_gated_segments_and_boundaries(self):
        for floor in (.001,.00001):
            out=run(LocalVAD(),signal(floor))
            self.assertEqual(len(out),2)
            for segment,expected in zip(out,((1.85,3.4),(4.35,15.7))):
                for actual,target in zip(segment,expected):self.assertAlmostEqual(actual,target,delta=.051)
    def test_noise_only_thirty_seconds_never_emits(self):
        v=LocalVAD();self.assertEqual(run(v,[(.001,600)]),[])
        self.assertGreater(v.threshold,.003)
    def test_twenty_second_speech_only_has_mandatory_max_length_split(self):
        for initial in ([(.001,40)],):
            v=LocalVAD();out=run(v,initial+[(.02,400),(.001 if initial else 0.,25)])
            self.assertEqual(len(out),2)
            self.assertLess(v.threshold,.005)
            self.assertAlmostEqual(out[-1][1],(sum(c for _,c in initial)+400)*.05+.9,delta=.051)
            self.assertLessEqual(out[1][0],out[0][1])
    def test_clear_resets_floor_and_calibration(self):
        v=LocalVAD();run(v,[(.001,30)]);v.clear()
        self.assertFalse(v.noise);self.assertEqual(v.threshold,.0002)
