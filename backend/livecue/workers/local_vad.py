"""Fixed 50ms/16kHz mono blocks; bounded adaptive VAD, no device or file IO."""
from array import array
from collections import deque,Counter
import math

def periodicity(samples, *, with_lag=False, with_low=False):
    """Primary 80..400Hz peaks plus low-frequency evidence down to 60Hz.

    Require a local peak, not the large short-lag correlation of a slow fan/DC.
    This is speech evidence, not a speech/music classifier.
    """
    x=[sum(samples[i:i+4])*.25 for i in range(0,len(samples),4)]
    mean=sum(x)/len(x);x=[v-mean for v in x]
    energy=[0.0]
    for v in x:energy.append(energy[-1]+v*v)
    if energy[-1]<1e-12:return (0.0,0,0.0,0) if with_low else (0.0,0) if with_lag else 0.0
    corr=[];n=len(x)
    # Include the next full period so 50..56Hz shoulders aren't mistaken for
    # a peak inside the supported speech range. Extra lags aren't voice cues.
    for lag in range(5,83):
        norm=math.sqrt(energy[n-lag]*(energy[n]-energy[lag]))
        corr.append(sum(x[i]*x[i+lag] for i in range(n-lag))/norm if norm>1e-12 else 0.)
    peaks=[(corr[i],i+5) for i in range(5,len(corr)-1)
           if corr[i]>corr[i-1] and corr[i]>=corr[i+1] and min(corr[:i])<0]
    score,lag=max((p for p in peaks if p[1]<=50),default=(0.,0))
    # Keep the established pitch modes for ordinary voice/hum. Only weak
    # evidence needs the lower-pitch fallback (e.g. 72Hz after a pause).
    low_score,low_lag=max(peaks,default=(0.,0)) if score<.35 else (score,lag)
    if with_low:return score,lag,low_score,low_lag
    return (score,lag) if with_lag else score

class LocalVAD:
    BLOCK=800
    PREROLL_BLOCKS=6  # 300ms baseline; 600ms trial regressed real recognition.
    MIN_VOICED_BLOCKS=8  # 400ms above threshold; reject brief clicks/rustles.
    def __init__(self):self.noise=deque(maxlen=200);self.threshold=2e-4;self.clear()
    def clear(self):
        self.pre=deque(maxlen=self.PREROLL_BLOCKS);self.active=[];self.voiced=0;self.active_voiced=0;self.quiet=0;self.cursor=0;self.last_voice_end=0;self.last_end_delay=0.0;self.noise.clear();self.threshold=2e-4;self._held=False;self._floor_quiet=0;self._held_blocks=0;self._voice_peak=0;self._recent=deque(maxlen=20);self._calibrated=False;self._noise_level=0;self._speech_modulated=False;self._continue_speech=False
        self._periodic=deque(maxlen=20);self.last_periodicity=0.0;self._pitch_absent=0;self._pitch_history=deque(maxlen=100);self._tonal=False;self._level_history=deque(maxlen=100)
        self._strong_voice=deque(maxlen=100)
        self._low_pitch_history=deque(maxlen=100)
        self._low_floor=None;self._low_restore=None;self._low_trial=None
    def feed(self,samples):
        if len(samples)!=self.BLOCK or any(not math.isfinite(float(x)) or abs(float(x))>3.4028234663852886e38 for x in samples):raise ValueError('invalid_audio_block')
        block=array('f',samples);level=math.sqrt(sum(x*x for x in block)/len(block));self.cursor+=len(block)
        self.last_periodicity,lag,low_score,low_lag=periodicity(block,with_low=True)
        low_voice=low_score>=.65 and 50<low_lag<=67  # 4kHz / 60Hz, rounded
        low_peak=low_score>=.65 and 50<low_lag<=70
        if low_peak and self._low_floor is None:
            self._low_floor=max(5e-5,self.threshold/4)
        # Retain a narrow guard band for hum stationarity even when a peak
        # jitters across the voice cutoff; it must not renew the voice lease.
        self._low_pitch_history.append(low_lag if self.last_periodicity<.35 and low_peak else 0)
        self._strong_voice.append(self.last_periodicity>=.9)
        self._pitch_history.append(lag if self.last_periodicity>=.35 else 0)
        self._level_history.append(level)
        pitches=sorted(p for p in self._pitch_history if p)
        levels=sorted(self._level_history)
        # Missing fundamentals can alternate between correlation peaks.
        # Admit two narrow modes only when both halves support
        # the same modes; a drifting contour must not look stationary.
        histogram=Counter(pitches)
        centers=[]
        for _ in range(2):
            if not histogram:break
            center=max(histogram,key=lambda c:sum(histogram.get(c+d,0) for d in range(-2,3)))
            centers.append(center)
            histogram={p:n for p,n in histogram.items() if abs(p-center)>2}
        def covered(values):
            values=[p for p in values if p]
            return len(values)>=40 and sum(any(abs(p-c)<=2 for c in centers) for p in values)>=len(values)*.9
        stable_modes=(len(self._pitch_history)==100 and covered(list(self._pitch_history)[:50])
                      and covered(list(self._pitch_history)[50:]))
        # Stationary pitch AND energy over five seconds resembles mains hum.
        # A changed pitch/level releases this classification immediately.
        self._tonal=(len(levels)==100 and len(pitches)>=80
                     and (pitches[int(len(pitches)*.9)]-pitches[int(len(pitches)*.1)]<=2 or stable_modes)
                     and levels[90]<=max(1e-9,levels[10])*1.25
                     and any(abs(lag-c)<=2 for c in centers)
                     and level<=levels[50]*1.5)
        # Apply the same five-second stationarity fence to fallback-only low
        # pitches. Short low speech keeps its onset; a stable low hum cannot
        # bypass the tonal detector simply because its primary lag is absent.
        low_pitches=sorted(p for p in self._low_pitch_history if p)
        low_tonal=(len(levels)==100 and len(low_pitches)>=70
                   and low_pitches[int(len(low_pitches)*.9)]-low_pitches[int(len(low_pitches)*.1)]<=4
                   and levels[90]<=max(1e-9,levels[10])*1.25
                   and abs(low_lag-low_pitches[len(low_pitches)//2])<=3
                   and level<=levels[50]*1.5)
        self._tonal=self._tonal or low_tonal
        if low_tonal and self._low_restore is None:self._low_restore=self._low_floor
        same_low_peak=bool(low_peak and low_pitches and
                           abs(low_lag-low_pitches[len(low_pitches)//2])<=3)
        changed_pitch=self.last_periodicity>=.5 and lag<=45
        if self._low_trial is not None:
            floor,threshold,noise,hum_lag,hum_level,remaining=self._low_trial
            if low_peak and abs(low_lag-hum_lag)<=3 and level<=hum_level*1.3:
                # A brief broadband knock hid the hum. Reject its provisional
                # floor change as soon as the same hum returns, before the
                # minimum voiced duration can admit a speech segment.
                self.noise.clear();self.noise.extend(noise);self.threshold=threshold
                self._recent.clear();self._periodic.clear();self._pitch_absent=0
                self._held=False;self._continue_speech=False;self._speech_modulated=False
                self._low_restore=floor;self._low_floor=floor;self._low_trial=None
            elif changed_pitch or remaining<=1:self._low_trial=None
            else:self._low_trial=(floor,threshold,noise,hum_lag,hum_level,remaining-1)
        # A low hum's suppression threshold isn't a measurement of broadband
        # noise. Energy alone is insufficient: the low peak must disappear.
        # Keep a bounded rollback for a short knock that masks that peak.
        if self._low_restore is not None and not self._tonal and (
                changed_pitch or level<self._low_restore
                or not same_low_peak and level>levels[len(levels)//2]*1.5):
            if not changed_pitch and level>=self._low_restore:
                self._low_trial=(self._low_restore,self.threshold,tuple(self.noise),
                                 low_pitches[len(low_pitches)//2] if low_pitches else 0,
                                 levels[len(levels)//2],20)
            self.noise.clear();self.noise.extend([self._low_restore]*200)
            self.threshold=max(2e-4,self._low_restore*4)
            self._recent.clear();self._periodic.clear();self._pitch_absent=0
            self._low_restore=None;self._low_floor=None
        elif not low_voice and not any(self._low_pitch_history) and self._low_restore is None:
            self._low_floor=None
        self._periodic.append((self.last_periodicity>=.35 or low_voice) and level>2e-4 and not self._tonal)
        self.noise.append(level)
        self._recent.append(level)
        ordered=sorted(self.noise);floor=ordered[max(0,int(len(ordered)*.05)-1)]
        # A quiet first block calibrates RAW immediately. Loud startup speech
        # must not calibrate itself away; keep the existing lower bound instead.
        candidate=max(2e-4,floor*4)
        if len(self.noise)<3 and floor>=.004:candidate=2e-4
        self._held_blocks=self._held_blocks+1 if self._held else 0
        median=sorted(self._recent)[len(self._recent)//2]
        startup=not self._calibrated and len(self._recent)==20
        speech_window=sum(self._periodic)>=3  # >=150ms voiced evidence in the last second
        self._pitch_absent=0 if speech_window else self._pitch_absent+1
        if speech_window:self._speech_modulated=True
        # Weaker pitch evidence tolerates noisy glottal speech. Require two
        # seconds without a supported voiced window before raising the floor;
        # an isolated noise correlation peak must not renew that waiting period.
        # Protect the current voiced block too, including a new speech onset.
        if len(self._recent)==20 and not speech_window and self._pitch_absent>=40 and not self._periodic[-1]:
            self.noise.clear();self.noise.extend(self._recent)
            floor=min(self.noise)
            # A syllabic unvoiced candidate must not raise its own threshold
            # with its peak. Only a sustained nonzero floor can establish noise.
            candidate=max(2e-4,floor*4)
            previous_peak=max(tuple(self._recent)[:-1])
            if floor>0 and previous_peak<=floor*8:candidate=max(candidate,previous_peak*1.1)
            self._held=False;self._held_blocks=0;self._voice_peak=0;self._speech_modulated=False
            self._continue_speech=False
        elif self._held_blocks>=600:
            # A flat-energy sound that escaped the pitch-mode detector cannot
            # renew forever. Syllabic voice retains its lease; stationary hum
            # gets one bounded recovery after 30 seconds.
            if (len(levels)==100 and levels[90]<=max(1e-9,levels[10])*1.25
                    and sum(self._strong_voice)<80):
                self.noise.clear();self.noise.extend(self._recent)
                candidate=max(2e-4,min(self._recent)*4,max(self._recent)*1.1)
                self._held=False;self._voice_peak=0;self._speech_modulated=False;self._continue_speech=False
            self._held_blocks=0
        if startup:self._calibrated=True
        if not self._held:self._noise_level=median
        threshold=min(self.threshold,candidate) if self._held else candidate
        self.threshold=threshold;talk=level>threshold
        if talk:self._held=True;self._floor_quiet=0;self._voice_peak=max(self._voice_peak,level)
        else:
            self._floor_quiet+=1
            if self._floor_quiet>=18:self._held=False;self._voice_peak=0;self._speech_modulated=False
        if talk:self.last_voice_end=self.cursor
        self.pre.append(block)
        if not self.active:
            self.voiced=self.voiced+1 if talk else 0
            # A forced split of established speech is not a new onset. Soft
            # syllables need not pass the three-consecutive-block gate again.
            if self.voiced>=3 or self._continue_speech:
                self.active=list(self.pre);self.active_voiced=max(int(talk),self.voiced);self.quiet=0 if talk else 1
            self._continue_speech=False
        else:
            self.active.append(block);self.active_voiced+=int(talk);self.quiet=0 if talk else self.quiet+1
            self.voiced=self.voiced+1 if talk else 0
        if self.active and (self.quiet>=18 or len(self.active)>=230):
            joined=array('f')
            for part in self.active:joined.extend(part)
            # A forced length split is not a new acoustic onset. Preserve up
            # to two preceding voiced blocks for the same three-block gate.
            continuation=min(2,self.voiced) if len(self.active)>=230 and self.quiet<18 else 0
            self._continue_speech=(len(self.active)>=230 and self.quiet<18
                                   and self._speech_modulated and self._held)
            start=self.cursor-len(joined);voiced=self.active_voiced;self.active=[];self.voiced=continuation;self.active_voiced=0;self.quiet=0
            self.last_end_delay=(self.cursor-self.last_voice_end)/16000
            if len(joined)<9600 or voiced<self.MIN_VOICED_BLOCKS or voiced/(len(joined)//self.BLOCK)<.25:return level,None
            peak=max(abs(x) for x in joined);gain=min(300,.5/peak) if peak>1e-6 else 1
            pcm=array('h',(max(-32768,min(32767,int(x*gain*32767))) for x in joined))
            import sys
            if sys.byteorder!='little':pcm.byteswap()
            return level,(start,pcm.tobytes())
        return level,None
