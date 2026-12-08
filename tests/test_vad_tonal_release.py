"""52: new synthetic tones/voices, no device, SDK, socket or stored audio."""
import math,random,unittest
from backend.livecue.workers import local_vad
from vad_synthetic import voice_stream


def case(module,frequency,seed,*,hum=False,level=.02):
    rng=random.Random(seed);v=module.LocalVAD()
    for _ in range(24):v.feed([rng.gauss(0,.0008) for _ in range(800)])
    length=220 if hum else 170
    segments=0;last=0
    for b in range(length):
        block=[]
        for j in range(800):
            t=(b*800+j)/16000
            if hum:x=.0045*math.sin(2*math.pi*frequency*t)*(1+.025*math.sin(2*math.pi*.37*t))+rng.gauss(0,.0027)
            else:x=.027*sum(math.sin(2*math.pi*frequency*h*t)/h for h in (1,2,3))
            block.append(x)
        _,s=v.feed(block)
        if s:segments+=1;last=(b+1)*.05
    if hum:sp,labels=voice_stream(5,rng,level)
    else:
        sp=[level*(.6+.4*math.sin(2*math.pi*2.7*i/16000))*sum(math.sin(2*math.pi*147*h*i/16000)/h for h in (1,2,3)) for i in range(80000)]
        labels=[1]*len(sp)
    covered=total=0
    for k in range(0,len(sp)-799,800):
        block=sp[k:k+800]
        if hum:
            block=[x+.0045*math.sin(2*math.pi*frequency*(length*800+k+j)/16000)+rng.gauss(0,.0027) for j,x in enumerate(block)]
        _,s=v.feed(block)
        if any(labels[k:k+800]):
            total+=1;covered+=bool(v.active or s)
    return covered/total,segments,last


def recovery(module,frequency,seed):
    rng=random.Random(seed);v=module.LocalVAD();count=0;last=0;recovered=None
    for _ in range(24):v.feed([rng.gauss(0,.0008) for _ in range(800)])
    for b in range(680):
        block=[.0045*math.sin(2*math.pi*frequency*(b*800+j)/16000)*(1+.025*math.sin(2*math.pi*.37*(b*800+j)/16000))+rng.gauss(0,.0027) for j in range(800)]
        _,s=v.feed(block)
        if s:count+=1;last=(b+1)*.05
        if recovered is None and v.threshold>.01:recovered=(b+1)*.05
    return count,last,recovered


def disturbed_hum(module,frequency,seed,*,factor=1.,knock=False,harmonics=False):
    rng=random.Random(seed);v=module.LocalVAD();extra=0
    for _ in range(24):v.feed([rng.gauss(0,.0008) for _ in range(800)])
    for b in range(640):  # 12s established hum, then 20s with no speech
        amplitude=.0042*(factor if b>=240 else 1.)
        block=[]
        for j in range(800):
            t=(b*800+j)/16000
            tone=math.sin(2*math.pi*frequency*t)
            if harmonics:tone+=.4*math.sin(4*math.pi*frequency*t)+.2*math.sin(6*math.pi*frequency*t)
            x=amplitude*tone+rng.gauss(0,.0025)
            if knock and 240<=b<243:x+=rng.gauss(0,.055)
            block.append(x)
        _,segment=v.feed(block)
        if b>=240 and segment:extra+=1
    return extra


class TonalReleaseTests(unittest.TestCase):
    def test_continuing_hum_level_increase_does_not_restore_speech(self):
        for seed in (31,53):
            for frequency in (62,69,73):
                for factor in (1.7,2.3):
                    for harmonics in (False,True):
                        with self.subTest(seed=seed,frequency=frequency,factor=factor,harmonics=harmonics):
                            self.assertEqual(disturbed_hum(local_vad,frequency,seed,factor=factor,harmonics=harmonics),0)

    def test_knock_inside_continuing_hum_does_not_restore_speech(self):
        for seed in (31,53):
            for frequency in (62,69,73):
                for harmonics in (False,True):
                    with self.subTest(seed=seed,frequency=frequency,harmonics=harmonics):
                        self.assertEqual(disturbed_hum(local_vad,frequency,seed,knock=True,harmonics=harmonics),0)

    def test_long_low_voice_does_not_poison_next_pitch(self):
        for seed in (29,47):
            for frequency in (67,77):
                with self.subTest(seed=seed,frequency=frequency):
                    self.assertGreaterEqual(case(local_vad,frequency,seed)[0],.9)

    def test_small_voice_over_previously_suppressed_hum(self):
        for seed in (29,47):
            for frequency in (63,69,74):
                for level in (.01,.02):
                    with self.subTest(seed=seed,frequency=frequency,level=level):
                        self.assertGreaterEqual(case(local_vad,frequency,seed,hum=True,level=level)[0],.85)

    def test_low_boundary_hum_recovers_without_thirty_second_lease(self):
        for seed in (29,47):
            for frequency in range(50,60):
                with self.subTest(seed=seed,frequency=frequency):
                    count,last,when=recovery(local_vad,frequency,seed)
                    self.assertLessEqual(count,1);self.assertLessEqual(last,10)
                    self.assertIsNotNone(when);self.assertLessEqual(when,10)


if __name__=='__main__':unittest.main()
