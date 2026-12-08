"""50: synthetic post-pause speech, stationary hum and numeric boundaries."""
import math,random,unittest
from backend.livecue.workers.local_vad import LocalVAD
from vad_synthetic import voice_stream

def speech(kind,level=.02,seed=5,seconds=2.5):
    rng=random.Random(seed)
    if kind=='real':return voice_stream(seconds,rng,level)[0]
    out=[]
    for i in range(int(seconds*16000)):
        t=i/16000
        if kind=='whisper':v=level*2.2*max(0.,math.sin(2*math.pi*2.5*t))**2*rng.gauss(0,1)
        else:v=level*(.6+.4*math.sin(2*math.pi*3*t))*1.6*sum(math.sin(2*math.pi*int(kind)*h*t)/h for h in (1,2,3))
        out.append(v)
    return out

def capture(kind,level=.02,seed=5):
    rng=random.Random(seed);sp=speech(kind,level,seed)
    signal=[rng.gauss(0,.0005) for _ in range(48000)]+sp+[0.]*16000
    v=LocalVAD();covered=0;total=0
    for k in range(0,len(signal)-799,800):
        _,segment=v.feed(signal[k:k+800])
        if 48000<=k<48000+len(sp):total+=1;covered+=bool(v.active or segment)
    return covered/total

def hum_case(parts,seed=7,depth=.02):
    rng=random.Random(seed);phases=[rng.uniform(0,6.28) for _ in parts];v=LocalVAD()
    for _ in range(20):v.feed([rng.gauss(0,.001) for _ in range(800)])
    count=0;last=None;recovery=None
    for b in range(1200):
        block=[]
        for j in range(800):
            t=(b*800+j)/16000
            block.append(.004*sum(a*math.sin(2*math.pi*f*t+p) for (f,a),p in zip(parts,phases))
                *(1+depth*math.sin(2*math.pi*.3*t))+rng.gauss(0,.003))
        _,segment=v.feed(block)
        if segment:count+=1;last=(b+1)*.05
        if recovery is None and v.threshold>.01:recovery=(b+1)*.05
    return count,last,recovery

class PostPauseTests(unittest.TestCase):
    def test_whisper_and_low_voice_after_three_seconds(self):
        for kind in ('whisper','72','130'):
            for seed,level in ((5,.015),(8,.03)):
                with self.subTest(kind=kind,seed=seed):self.assertGreaterEqual(capture(kind,level,seed),.9)

    def test_realistic_fricative_onset_preserves_claude_baseline(self):
        for seed,minimum in ((21,.72),(22,.81)):
            with self.subTest(seed=seed):self.assertGreaterEqual(capture('real',seed=seed),minimum)

    def test_two_tone_hum_recovers_within_31_seconds(self):
        for parts in (((100,1),(150,1)),((120,1),(180,1)),((140,1),(210,1))):
            with self.subTest(parts=parts):
                count,last,recovery=hum_case(parts)
                self.assertIsNotNone(recovery);self.assertLessEqual(recovery,31)
                self.assertLessEqual(count,3)

    def test_am_hum_behavior_is_explicit(self):
        # Deep AM remains a known speech-preserving limitation (QV45-02).
        self.assertEqual(hum_case(((100,1),(200,.6),(300,.3)),3,.3),(5,56.35,None))

    def test_extreme_finite_input_is_rejected_without_state_mutation(self):
        for value in (1e39,-1e39,1e308,-1e308):
            v=LocalVAD();v.feed([.001]*800);cursor=v.cursor
            with self.assertRaisesRegex(ValueError,'^invalid_audio_block$'):v.feed([value]*800)
            self.assertEqual(v.cursor,cursor)
            v.feed([0.]*800);self.assertTrue(math.isfinite(v.threshold))
