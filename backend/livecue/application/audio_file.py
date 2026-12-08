"""Bounded WAV inspection and non-overlapping memory-only file chunks."""
from dataclasses import dataclass,field
from pathlib import Path
from array import array
import re,uuid,wave,threading
from ..providers.contracts import FileAudioSegment
from .audio_source import AudioSourceStatus

class AudioFileDenied(ValueError):pass

class Wav16:
    """Resample installed PCM WAV support in one-second memory blocks."""
    def __init__(self,path):
        self.audio=wave.open(str(path),'rb');self.position=0
        self.rate=self.audio.getframerate();self.channels=self.audio.getnchannels()
        if self.audio.getsampwidth()!=2 or self.channels not in (1,2) or self.rate not in (16000,24000,32000,44100,48000,96000) or self.audio.getcomptype()!='NONE':
            self.audio.close();raise AudioFileDenied('wav_format_pending')
        self.native_frames=self.audio.getnframes();self.frames=self.native_frames*16000//self.rate
    def __enter__(self):return self
    def __exit__(self,*args):self.close()
    def close(self):self.audio.close()
    def setpos(self,value):self.position=value
    def readframes(self,count):
        import numpy as np
        pieces=[];remaining=min(count,self.frames-self.position)
        while remaining:
            amount=min(16000,remaining);start=self.position*self.rate/16000;first=int(start)
            positions=start-first+np.arange(amount)*self.rate/16000
            needed=int(positions[-1])+2;self.audio.setpos(first);raw=self.audio.readframes(needed)
            if len(raw)!=min(needed,self.native_frames-first)*self.channels*2:raise AudioFileDenied('invalid_audio_file')
            values=np.frombuffer(raw,dtype='<i2')
            if not len(values) or len(values)%self.channels:raise AudioFileDenied('invalid_audio_file')
            mono=values.reshape(-1,self.channels).mean(axis=1)
            output=np.rint(np.interp(positions,np.arange(len(mono)),mono)).astype('<i2').tobytes()
            pieces.append(output);self.position+=amount;remaining-=amount
        return b''.join(pieces)

@dataclass(frozen=True)
class FilePlan:
    path:Path=field(repr=False)
    fingerprint:tuple
    frames:int
    spans:tuple
    @property
    def seconds(self):return self.frames/16000
    @property
    def requests(self):return len(self.spans)

def fingerprint(path):
    s=path.stat();return s.st_size,s.st_mtime_ns,s.st_dev,s.st_ino

def silence_cut(pcm):
    """Midpoint of longest >=300ms silence in the 4..6 minute window."""
    samples=array('h');samples.frombytes(pcm[240*32000:])
    best=(0,0);run=None
    for index in range(0,len(samples),320):
        block=samples[index:index+320];quiet=bool(block) and sum(x*x for x in block)/len(block)<=164**2
        if quiet and run is None:run=index
        end=index+len(block)
        if run is not None and (not quiet or end==len(samples)):
            stop=index if not quiet else end
            if stop-run>best[1]-best[0]:best=run,stop
            run=None
    return 240*16000+(best[0]+best[1])//2 if best[1]-best[0]>=4800 else 360*16000

def inspect_file(path,*,cancelled=lambda:False):
    try:
        path=Path(path).resolve(strict=True)
        if path.suffix.lower()!='.wav':raise AudioFileDenied('format_pending')
        pin=fingerprint(path);spans=[];start=0
        with Wav16(path) as audio:
            frames=audio.frames
            if not 0<frames<=7200*16000:raise AudioFileDenied('wav_format_pending')
            while start<frames:
                if cancelled():raise AudioFileDenied('cancelled')
                count=min(frames-start,360*16000);audio.setpos(start);pcm=audio.readframes(count)
                if len(pcm)!=count*2:raise AudioFileDenied('invalid_audio_file')
                cut=silence_cut(pcm) if frames-start>360*16000 else count
                spans.append((start,start+cut));start+=cut
        if fingerprint(path)!=pin:raise AudioFileDenied('file_changed')
        return FilePlan(path,pin,frames,tuple(spans))
    except AudioFileDenied:raise
    except Exception:pass
    raise AudioFileDenied('invalid_audio_file')

def context_prompt(hint,previous):
    hint=(hint or '').encode('utf-8')[:224].decode('utf-8','ignore')
    sentences=[x for x in re.split(r'(?<=[.!?。])\s*',previous.strip()) if x]
    sentence=sentences[-1] if sentences else ''
    if not sentence:return hint
    room=224-len(hint.encode('utf-8'))
    return hint+(' '+sentence).encode('utf-8')[:room].decode('utf-8','ignore') if hint else sentence.encode('utf-8')[:224].decode('utf-8','ignore')

class FileAudioSource:
    source_kind='audio_file'
    def __init__(self,plan,*,hint=''):
        self.plan=plan;self.hint=hint;self.previous='';self.index=0;self.finished=False;self.audio=None
    def start(self,*,user_started=False):
        if user_started is not True or fingerprint(self.plan.path)!=self.plan.fingerprint:raise AudioFileDenied('file_changed_or_unconfirmed')
        self.audio=Wav16(self.plan.path);self.prefix='file-'+uuid.uuid4().hex
    def read(self,timeout=.05):
        if self.index>=len(self.plan.spans):self.finished=True;return None
        if fingerprint(self.plan.path)!=self.plan.fingerprint:raise AudioFileDenied('file_changed')
        start,end=self.plan.spans[self.index];self.audio.setpos(start);pcm=self.audio.readframes(end-start)
        if len(pcm)!=(end-start)*2 or fingerprint(self.plan.path)!=self.plan.fingerprint:raise AudioFileDenied('invalid_audio_file')
        self.index+=1
        return FileAudioSegment(self.prefix+'-'+str(self.index),start,pcm,context_prompt(self.hint,self.previous))
    def confirmed(self,text):self.previous=text
    def stop(self):
        if self.audio is not None:self.audio.close();self.audio=None
        self.previous=''
    def status(self):return AudioSourceStatus(self.source_kind,'on' if self.audio is not None else 'off',0.)

class FilePreparation:
    def __init__(self):self.thread=None;self.cancel=threading.Event();self.plan=None;self.notice='';self.lock=threading.Lock()
    def begin(self,path):
        if self.thread is not None and self.thread.is_alive():raise AudioFileDenied('preparation_busy')
        self.cancel.clear();self.plan=None;self.notice='파일을 확인하고 있어요.'
        def work():
            try:
                plan=inspect_file(path,cancelled=self.cancel.is_set)
                with self.lock:
                    if not self.cancel.is_set():self.plan=plan;self.notice=f'오디오 {plan.seconds:.1f}초 · 예상 요청 {plan.requests}회 · 최대 조각 6분'
            except Exception:
                with self.lock:
                    if not self.cancel.is_set():self.notice='지원 준비 중 · 현재는 PCM16 WAV(모노·스테레오)만 읽을 수 있어요.'
        self.thread=threading.Thread(target=work,name='LiveCueFileInspect',daemon=True);self.thread.start()
    def close(self):
        self.cancel.set()
        with self.lock:self.plan=None;self.notice=''
    def finished(self):return self.thread is None or not self.thread.is_alive()
