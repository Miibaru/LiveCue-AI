"""Synthetic RMS-normalized speech/noise templates. No devices or file IO."""
import math
import random
from functools import lru_cache

@lru_cache(maxsize=256)
def unit(mode,index):
    rng=random.Random(4500+index)
    if mode=='voice':
        pitch=(120,180,220)[index%3]
        x=[math.sin(2*math.pi*pitch*i/16000)+.35*math.sin(4*math.pi*pitch*i/16000)
           +.08*rng.gauss(0,1) for i in range(800)]
    elif mode=='fan':x=[math.sin(2*math.pi*20*i/16000)+.3*rng.gauss(0,1) for i in range(800)]
    elif mode=='pink':
        x=[];state=0
        for _ in range(800):state=.85*state+rng.gauss(0,1);x.append(state)
    else:x=[rng.gauss(0,1) for _ in range(800)]
    rms=math.sqrt(sum(v*v for v in x)/800)
    return tuple(v/rms for v in x)

def wave(level,voice=True,index=0,mode='gaussian'):
    return [level*x for x in unit('voice' if voice else mode,index%64)]


# Actual-shaped synthetic voice and capture metric from Claude vad_snr_probe.py.
def voice_stream(sec,rng,level):
    """Syllables 120-250ms voiced, 40-80ms unvoiced (fricative noise), pauses 150-400ms every few syllables."""
    out=[];phase=0;f0=rng.uniform(100,220);lp=0;lp2=0;hp=0
    labels=[]
    while len(out)<sec*16000:
        kind=rng.random()
        if kind<.15:n=int(rng.uniform(.15,.4)*16000);out+= [0.0]*n;labels+=[0]*n;continue
        n=int(rng.uniform(.04,.08)*16000);out+=[rng.gauss(0,.35) for _ in range(n)];labels+=[1]*n
        n=int(rng.uniform(.12,.25)*16000);amp=rng.uniform(.5,1.0)
        for i in range(n):
            f=f0*(1+.03*math.sin(2*math.pi*5*len(out)/16000))*(1+.01*rng.gauss(0,1))
            phase+=f/16000
            pulse=1.0 if phase>=1 else 0.0
            if phase>=1:phase-=1
            lp=.75*lp+pulse;lp2=.6*lp2+.4*lp;hp=.995*hp+.005*lp2  # glottal smoothing + DC/high-pass
            env=math.sin(math.pi*i/n)
            out.append(amp*env*(lp2-hp)+.05*rng.gauss(0,1));labels.append(1)
        f0=min(260,max(90,f0*rng.uniform(.9,1.1)))
    rms=math.sqrt(sum(v*v for v in out)/len(out));return [level*v/rms for v in out],labels
def realistic_capture(m,snr_db,seed,noise_kind='gauss',speech_level=.01,lead=3,sec=20):
    rng=random.Random(seed);sp,lab=voice_stream(sec,rng,speech_level)
    nl=speech_level/10**(snr_db/20);lead_n=lead*16000
    def noise(n):
        if noise_kind=='gauss':return [rng.gauss(0,nl) for _ in range(n)]
        s=0;o=[]
        for i in range(n):s=.9*s+rng.gauss(0,1);o.append(s)
        r=math.sqrt(sum(v*v for v in o)/n);return [nl*v/r for v in o]
    sig=noise(lead_n)+[a+b for a,b in zip(sp,noise(len(sp)))]+noise(2*16000)
    v=m.LocalVAD();emitted=0;segs=0;covered=set()
    for k in range(0,len(sig)-799,800):
        _,s=v.feed(sig[k:k+800])
        if v.active or s:covered.add(k//800)
        if s:segs+=1;emitted+=len(s[1])//2
    sb=[b for b in range(lead_n//800,(lead_n+len(sp))//800) if any(lab[(b*800-lead_n):(b*800-lead_n)+800])]
    return sum(b in covered for b in sb)/len(sb),segs


def hum(n,t0,freqs,amp,rng,g):
    return [sum(a*math.sin(2*math.pi*f*(t0+i)/16000+ph) for f,a,ph in freqs)*amp*(1+.02*math.sin(2*math.pi*.3*(t0+i)/16000))+rng.gauss(0,g) for i in range(n)]
def harmonic_hum_case(m,freqs,seed,amp=.004,g=.003):
    rng=random.Random(seed);fr=[(f,a,rng.uniform(0,6.28)) for f,a in freqs]
    pre=[rng.gauss(0,.001) for _ in range(16000)];h=hum(60*16000,0,fr,amp,rng,g)
    sp,lab=voice_stream(8,rng,.02);tail=hum(len(sp),60*16000,fr,amp,rng,g)
    sig=pre+h+[a+b for a,b in zip(sp,tail)];start=(16000+60*16000)//800
    v=m.LocalVAD();segs=0;cov=set();last=None
    for k in range(0,len(sig)-799,800):
        _,s=v.feed(sig[k:k+800]);b=k//800
        if s and b<start:segs+=1;last=round(b*.05,2)
        if v.active or s:cov.add(b)
    sb=[start+b for b in range(len(sp)//800) if any(lab[b*800:b*800+800])]
    return segs,last,round(sum(b in cov for b in sb)/len(sb),2)
