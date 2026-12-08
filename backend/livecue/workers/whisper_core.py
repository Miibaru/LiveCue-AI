"""Whisper PCM/call/result core. No SDK import, loader, path, device or capture.

The trusted owner supplies a ready pipeline and cancellation checker inside its
owned worker. This core is not UI admission, runtime attestation or a hard deadline.
"""
from array import array
from dataclasses import dataclass,field
import struct
from types import MappingProxyType

MAX_PCM=12*16000*2
MAX_TEXT=2000
_GENERATION=MappingProxyType(dict(language='<|ko|>',task='transcribe',num_beams=1,
    do_sample=False,max_new_tokens=128,return_timestamps=False))


class WhisperCoreDenied(ValueError):
    def __init__(self,code):
        allowed={'invalid_pcm','invalid_layout','invalid_cancellation','cancelled',
                 'invalid_pipeline','pipeline_failed','invalid_result'}
        self.code=code if type(code) is str and code in allowed else 'invalid_result'
        super().__init__('whisper_core_'+self.code)


@dataclass(frozen=True)
class WhisperText:
    status:str
    text:str=field(repr=False)

    def __post_init__(self):
        if (type(self.status) is not str or self.status not in ('completed','no_speech')
                or type(self.text) is not str or len(self.text)>MAX_TEXT
                or any(0xD800<=ord(c)<=0xDFFF or ord(c)<32 and c not in '\r\n\t' for c in self.text)
                or self.status=='completed' and not self.text.strip()
                or self.status=='no_speech' and self.text!=''):
            raise WhisperCoreDenied('invalid_result')


def generation_kwargs():
    """Fresh fixed options; a caller or SDK cannot mutate future defaults."""
    return dict(_GENERATION)


def _check(cancelled):
    if not callable(cancelled):raise WhisperCoreDenied('invalid_cancellation')
    try:value=cancelled()
    except Exception:raise WhisperCoreDenied('invalid_cancellation') from None
    if type(value) is not bool:raise WhisperCoreDenied('invalid_cancellation')
    if value:raise WhisperCoreDenied('cancelled')


def _pcm(pcm16):
    if type(pcm16) is not bytes or not 0<len(pcm16)<=MAX_PCM or len(pcm16)%2:
        raise WhisperCoreDenied('invalid_pcm')


def pcm16le_float32(pcm16,*,cancelled):
    _check(cancelled)
    _pcm(pcm16)
    samples=array('f')
    if samples.itemsize!=4:raise WhisperCoreDenied('invalid_layout')
    for index,(sample,) in enumerate(struct.iter_unpack('<h',pcm16)):
        if index%4096==0:_check(cancelled)
        samples.append(sample/32768.0)
    _check(cancelled)
    return samples


def _result(value):
    try:texts=value.texts
    except Exception:raise WhisperCoreDenied('invalid_result') from None
    if type(texts) is not list or len(texts)>1:raise WhisperCoreDenied('invalid_result')
    if not texts:return WhisperText('no_speech','')
    text=texts[0]
    if (type(text) is not str or len(text)>MAX_TEXT
            or any(0xD800<=ord(c)<=0xDFFF or ord(c)<32 and c not in '\r\n\t' for c in text)):
        raise WhisperCoreDenied('invalid_result')
    text=text.strip()
    return WhisperText('completed',text) if text else WhisperText('no_speech','')


def generate_whisper(pipeline,pcm16,*,cancelled):
    _check(cancelled)
    _pcm(pcm16)
    try:generate=pipeline.generate
    except Exception:raise WhisperCoreDenied('invalid_pipeline') from None
    if not callable(generate):raise WhisperCoreDenied('invalid_pipeline')
    samples=pcm16le_float32(pcm16,cancelled=cancelled)
    _check(cancelled)
    try:value=generate(samples,**generation_kwargs())
    except Exception:
        _check(cancelled)
        raise WhisperCoreDenied('pipeline_failed') from None
    _check(cancelled)
    result=_result(value)
    _check(cancelled)
    return result
