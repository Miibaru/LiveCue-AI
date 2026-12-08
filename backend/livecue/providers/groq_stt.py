"""Groq STT wire adapter, offline loopback only until chapter 58 policy wiring."""
import asyncio,io,json,math,threading,time,wave
from uuid import uuid4

from .contracts import (AudioSegment,FileAudioSegment,Cancellation,Identity,ProviderInfo,STTCapabilities,
                        STTNoSpeech,STTReply,TranscriptEvent,bounded_text)
from .groq_http import GroqError,GroqHTTP
from ..application.groq_audio import GroqAudioBatch
from ..application.groq_usage import GroqUsage,retry_seconds
from ..domain.engines import STTEngine,STTSettings,identifier

GROQ_STT=STTSettings(STTEngine.GROQ,'whisper-large-v3','groq-stt-v1','cloud')
NO_SPEECH_THRESHOLD=.6
MIN_AVG_LOGPROB=-1.
MAX_PROMPT_BYTES=224  # A conservative byte upper bound without a tokenizer SDK.
MAX_TEXT=2000
MAX_FILE_TEXT=32000
MAX_SEGMENTS=128
MAX_FILE_SEGMENTS=512
MAX_RETRY_SECONDS=5.


def prompt_prefix(value):
    if value is None or value=='':return ''
    if not bounded_text(value,2000):raise GroqError('invalid_term_hint')
    return value.encode('utf-8')[:MAX_PROMPT_BYTES].decode('utf-8',errors='ignore')


def wait_retry(delay,cancellation):
    deadline=time.monotonic()+delay
    while time.monotonic()<deadline:
        if cancellation.cancelled:raise GroqError('cancelled')
        time.sleep(min(.025,max(0.,deadline-time.monotonic())))


def multipart(pcm,model,hint):
    output=io.BytesIO()
    with wave.open(output,'wb') as audio:
        audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(16000);audio.writeframes(pcm)
    boundary='livecue_'+uuid4().hex;parts=[]
    for key,value in (('model',model),('language','ko'),('response_format','verbose_json'),('temperature','0'),('prompt',hint)):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode('utf-8'))
    parts.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="segment.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode(),
                  output.getvalue(),f'\r\n--{boundary}--\r\n'.encode()))
    return b''.join(parts),'multipart/form-data; boundary='+boundary


def transcript(body,*,maximum=MAX_TEXT,max_segments=MAX_SEGMENTS):
    def reject_constant(value):raise ValueError()
    def unique(items):
        result={}
        for key,value in items:
            if key in result:raise ValueError()
            result[key]=value
        return result
    try:row=json.loads(body.decode('utf-8'),parse_constant=reject_constant,object_pairs_hook=unique)
    except (ValueError,UnicodeError,RecursionError):raise GroqError('invalid_stt_json') from None
    if (type(row) is not dict or type(row.get('text')) is not str or len(row['text'])>maximum
            or type(row.get('segments')) is not list or len(row['segments'])>max_segments):raise GroqError('invalid_stt_response')
    accepted=[]
    for segment in row['segments']:
        if type(segment) is not dict:raise GroqError('invalid_stt_segment')
        text=segment.get('text');prob=segment.get('no_speech_prob');score=segment.get('avg_logprob')
        if (type(text) is not str or len(text)>maximum or text.strip() and not bounded_text(text,maximum)
                or type(prob) not in (float,int) or not math.isfinite(prob) or not 0<=prob<=1
                or type(score) not in (float,int) or not math.isfinite(score) or not -100<=score<=0):
            raise GroqError('invalid_stt_segment')
        if text.strip() and prob<NO_SPEECH_THRESHOLD and score>MIN_AVG_LOGPROB:accepted.append(text.strip())
    text=' '.join(accepted)
    if text and not bounded_text(text,maximum):raise GroqError('invalid_stt_text')
    return text


class GroqSTTProvider:
    engine=STTEngine.GROQ
    simulated=True  # This stage's only transport is a synthetic loopback server.
    capabilities=STTCapabilities()
    def __init__(self,*,settings=GROQ_STT,transport=None,usage=None,wait=wait_retry):
        if type(settings) is not STTSettings or settings.provider is not self.engine:raise GroqError('invalid_groq_settings')
        self.settings=settings;self.transport=transport or GroqHTTP();self.usage=usage or GroqUsage()
        if settings.model not in self.usage.limits:raise GroqError('unknown_groq_model')
        self.term_hint=None;self._wait=wait;self._call=threading.Lock();self._active_lock=threading.Lock();self._active=None
        self.calls=0;self.retries=0
        self.file_rate_limited=False

    @staticmethod
    def _worker():
        if threading.current_thread() is threading.main_thread():raise GroqError('worker_required')
        try:asyncio.get_running_loop()
        except RuntimeError:return
        raise GroqError('worker_required')

    def transcribe(self,settings,identity,segment,cancellation):
        self._worker()
        if (type(settings) is not STTSettings or settings!=self.settings or type(identity) is not Identity
                or not identifier(identity.session_id,64) or not identifier(identity.request_id,64)
                or any(type(n) is not int or not 1<=n<=2**63-1 for n in (identity.config_revision,identity.context_revision,identity.epoch))
                or type(segment) not in (AudioSegment,GroqAudioBatch,FileAudioSegment) or type(cancellation) is not Cancellation
                or cancellation.cancelled):raise GroqError('invalid_stt_call')
        if not self._call.acquire(False):raise GroqError('stt_busy')
        try:
            with self._active_lock:self._active=cancellation
            self.file_rate_limited=False
            hint=segment.prompt if type(segment) is FileAudioSegment else prompt_prefix(self.term_hint)
            pcm=segment.pcm16;body,content_type=multipart(pcm,settings.model,hint)
            for attempt in range(2):
                if cancellation.cancelled:raise GroqError('cancelled')
                reserve=self.usage.reserve_file if type(segment) is FileAudioSegment else self.usage.reserve
                reserve(settings.model,len(pcm)/32000)
                if attempt:self.retries+=1
                self.calls+=1
                try:
                    file_post=getattr(self.transport,'post_file',None)
                    reply=(file_post(body,content_type,cancellation,seconds=len(pcm)/32000)
                        if type(segment) is FileAudioSegment and callable(file_post) else
                        self.transport.post('/openai/v1/audio/transcriptions',body,content_type,cancellation))
                except GroqError as error:
                    if str(error)!='timeout' or attempt:raise
                    delay=0.
                else:
                    if cancellation.cancelled:raise GroqError('cancelled')
                    self.usage.observe(settings.model,reply.headers,reply.status)
                    if reply.status==429:self.file_rate_limited=True
                    if reply.status==200:
                        text=transcript(reply.body,maximum=MAX_FILE_TEXT if type(segment) is FileAudioSegment else MAX_TEXT,
                            max_segments=MAX_FILE_SEGMENTS if type(segment) is FileAudioSegment else MAX_SEGMENTS)
                        if cancellation.cancelled:raise GroqError('cancelled')
                        info=ProviderInfo(settings.provider,settings.model,settings.revision,settings.device)
                        return STTReply(info,(TranscriptEvent(segment.segment_id,1,text),)) if text else STTNoSpeech(info,segment.segment_id)
                    if reply.status==413:raise GroqError('stt_request_too_large')
                    if reply.status not in (408,429) and not 500<=reply.status<=599:raise GroqError('stt_http_rejected')
                    delay=retry_seconds({k.lower():v for k,v in reply.headers.items()}.get('retry-after'),self.usage.clock())
                    if delay is None:delay=.05 if reply.status!=429 else MAX_RETRY_SECONDS+1
                    if attempt or delay>MAX_RETRY_SECONDS:
                        if reply.status==429:self.usage.check(settings.model)
                        raise GroqError('stt_retry_exhausted')
                if attempt:raise GroqError('stt_retry_exhausted')
                self._wait(delay,cancellation)
            raise GroqError('stt_retry_exhausted')
        finally:
            with self._active_lock:self._active=None
            self._call.release()

    def close(self):
        with self._active_lock:
            if self._active is not None:self._active.cancel()
        self.transport.close()
        self.term_hint=None
