"""Bounded UTF-8 JSON lines for the local child. No SDK imports or persistence."""
import base64,json
MAX_LINE=1024*1024
MAX_PCM=12*16000*2
class LocalEngineError(ValueError):
    def __init__(self,code='engine_failed'):self.code=code;super().__init__(code)
def _pairs(items):
    out={}
    for k,v in items:
        if k in out:raise LocalEngineError('invalid_message')
        out[k]=v
    return out
def decode(raw):
    if type(raw) is not bytes or len(raw)>MAX_LINE or not raw.endswith(b'\n'):raise LocalEngineError('invalid_message')
    try:
        obj=json.loads(raw.decode('utf-8'),object_pairs_hook=_pairs,parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
        if type(obj) is not dict or type(obj.get('request_id')) is not str or not 1<=len(obj['request_id'])<=80:raise ValueError()
        for row in (obj,obj.get('diagnostics',{})):
            if type(row) is dict and 'capture_mode' in row and (type(row['capture_mode']) is not str or row['capture_mode'] not in ('raw','default')):raise ValueError()
        if 'transcript_diagnostics' in obj:
            from .local_transcript_filter import COUNTERS
            stats=obj['transcript_diagnostics']
            if type(stats) is not dict or set(stats)!=set(COUNTERS) or any(type(v) is not int or not 0<=v<=4096 for v in stats.values()):raise ValueError()
        return obj
    except Exception:raise LocalEngineError('invalid_message') from None
def encode(obj):
    try:raw=json.dumps(obj,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')+b'\n'
    except Exception:raise LocalEngineError('invalid_message') from None
    if len(raw)>MAX_LINE:raise LocalEngineError('message_too_large')
    return raw
def pcm_decode(text):
    try:
        if type(text) is not str or len(text)>((MAX_PCM+2)//3)*4:raise ValueError()
        pcm=base64.b64decode(text,validate=True)
        if not 0<len(pcm)<=MAX_PCM or len(pcm)%2:raise ValueError()
        return pcm
    except Exception:raise LocalEngineError('invalid_pcm') from None
