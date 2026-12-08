import random,unittest
from vad_synthetic import wave
from backend.livecue.workers.local_vad import LocalVAD
from test_vad_raw_floor import run

def evaluate(levels,prefix=None,*,speech=False):
    v=LocalVAD();run(v,prefix or []);out=[];above=[];thresholds=[]
    for i,level in enumerate(levels):
        rms,s=v.feed(wave(level,speech and level>.003,index=i))
        above.append(rms>v.threshold);thresholds.append(v.threshold)
        if s:out.append(v.cursor/16000)
    return dict(segments=len(out),ends=out,above_before=sum(above[:600])/min(600,len(above)),
        above_after=sum(above[600:])/max(1,len(above)-600),threshold=thresholds[-1],thresholds=thresholds)

def voice(mode,amplitude=.02,count=1200):
    rng=random.Random(20261023)
    return [amplitude*(10**(rng.uniform(-10,10)/20) if mode=='db' else 1+rng.uniform(-.3,.3))
            *(.2 if mode=='syllables' and i%8>=4 else 1) for i in range(count)]

def abrupt_noise_probe(amplitude,jitter,*,after_voice=False):
    rng=random.Random(20261023);v=LocalVAD();run(v,[(.001,200)])
    if after_voice:run(v,[(.02,60)])
    start=v.cursor/16000;out=[];recovery=None
    count=1200 if after_voice else 1800
    for i in range(count):
        level=amplitude*(1+rng.uniform(-jitter,jitter))
        _,segment=v.feed(wave(level,False,index=i))
        if segment:out.append(v.cursor/16000-start)
        if recovery is None and v.threshold>amplitude*(1+jitter):recovery=(i+1)*.05
    threshold=v.threshold
    for level in voice('syllables',.05,200)+[0.]*30:
        _,segment=v.feed(wave(level,level>.003,index=v.cursor//800))
        if segment:out.append(v.cursor/16000-start)
    return dict(noise_ends=[t for t in out if t<=count*.05],
        speech_ends=[t for t in out if t>count*.05],recovery=recovery,threshold=threshold)

class LongNoiseTests(unittest.TestCase):
    def test_large_ambient_step_ends_by_lease_and_subsequent_speech_is_detected(self):
        for amplitude,after_voice in ((.01,False),(.03,False),(.015,True)):
            for jitter in (.15,.3):
                with self.subTest(amplitude=amplitude,after_voice=after_voice,jitter=jitter):
                    result=abrupt_noise_probe(amplitude,jitter,after_voice=after_voice)
                    self.assertIsNotNone(result['recovery'])
                    self.assertLessEqual(result['recovery'],31)
                    self.assertLessEqual(len(result['noise_ends']),1)
                    self.assertLessEqual(max(result['noise_ends'],default=0),31)
                    self.assertTrue(result['speech_ends'])

    def test_sixty_seconds_voice_preserves_post_lease_detection(self):
        for mode in ('syllables','db'):
            levels=voice(mode)
            result=evaluate(levels,[(.001,200)],speech=True)
            with self.subTest(mode=mode):
                self.assertGreaterEqual(result['segments'],5)
                self.assertGreater(result['ends'][-1],65)
                self.assertGreaterEqual(result['above_after'],result['above_before']-.1)

    def test_loud_startup_noise_recovers_within_three_seconds(self):
        for amplitude in (.005,.008):
            for jitter in (.15,.3):
                rng=random.Random(20261023)
                result=evaluate([amplitude*(1+rng.uniform(-jitter,jitter)) for _ in range(1200)])
                self.assertLessEqual(result['segments'],1)
                recovered=next(i for i,t in enumerate(result['thresholds']) if t>amplitude*(1+jitter))
                self.assertLessEqual((recovered+1)*.05,3)

    def test_ambient_rise_after_voice_and_periodic_bursts(self):
        rng=random.Random(20261023)
        levels=[.006*(1+rng.uniform(-.3,.3)) for _ in range(800)]
        result=evaluate(levels,[(.001,60),(.02,60)])
        self.assertLessEqual(result['segments'],1)
        self.assertLessEqual(next(i for i,t in enumerate(result['thresholds']) if t>.0078)*.05,3)
        for amplitude in (.005,.01,.02):
            periodic=[amplitude if i%20<4 else .001 for i in range(600)]
            self.assertLessEqual(evaluate(periodic,[(.001,40)])['segments'],1)
        self.assertEqual(evaluate([.02]*100+[.001]*8+[.02]*100+[.001]*30,[(.001,40)],speech=True)['segments'],1)

    def test_uncalibrated_syllabic_voice_still_forms_segments(self):
        for amplitude in (.005,.02):
            result=evaluate(voice('syllables',amplitude,400),speech=True)
            self.assertGreaterEqual(result['segments'],1)

    def test_quiet_remote_voice_with_fifty_percent_jitter_after_calibration(self):
        rng=random.Random(20261023)
        levels=[.005*(1+rng.uniform(-.5,.5)) for _ in range(400)]
        self.assertGreaterEqual(evaluate(levels+([.001]*30),[(.001,40)],speech=True)['segments'],1)
