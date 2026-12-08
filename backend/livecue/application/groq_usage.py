"""Conservative, bounded in-memory audio budgets. No credentials or IO."""
from collections import deque
from dataclasses import dataclass,field
from datetime import datetime,timezone
from email.utils import parsedate_to_datetime
import math,re,time
from threading import RLock


# ASCII decimal/scientific notation, with an optional sign and outer whitespace.
# Unlike float(), this deliberately excludes underscores and Unicode digits.
_HEADER_NUMBER=re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')


def header_number(value):
    if type(value) is not str or len(value)>128:return None
    value=value.strip()
    if _HEADER_NUMBER.fullmatch(value) is None:return None
    number=float(value)
    return number if math.isfinite(number) and number>=0 else None


def duration(value):
    """Header durations in seconds, or Groq-style 1h2m3.5s/100ms."""
    if type(value) is not str or len(value)>128:return None
    value=value.strip()
    number=header_number(value)
    if number is not None and number<=86400:return number
    parts=re.findall(r'([0-9]+(?:\.[0-9]+)?)(ms|h|m|s)',value)
    if not parts or ''.join(n+u for n,u in parts)!=value:return None
    number=sum(float(n)*{'ms':.001,'h':3600,'m':60,'s':1}[u] for n,u in parts)
    return number if math.isfinite(number) and 0<=number<=86400 else None


def retry_seconds(value,now):
    parsed=duration(value)
    if parsed is not None:return parsed
    try:
        date=parsedate_to_datetime(value)
        if date.tzinfo is None:return None
        result=date.timestamp()-now
        return max(0.,result) if math.isfinite(result) and result<=86400 else None
    except (TypeError,ValueError,OverflowError):return None


class UsageLimitReached(ValueError):
    def __init__(self,code,reset_at):
        super().__init__(code);self.code=code;self.reset_at=reset_at


@dataclass(frozen=True)
class AudioLimits:
    rpm:int=20
    rpd:int=2000
    ash:float=7200
    asd:float=28800
    def __post_init__(self):
        if (any(type(n) is not int or not 1<=n<=10000 for n in (self.rpm,self.rpd))
                or any(type(n) not in (int,float) or not math.isfinite(n) or not 10<=n<=864000
                       for n in (self.ash,self.asd))):raise ValueError('invalid_groq_limits')


@dataclass(frozen=True)
class TokenLimits:
    rpm:int=30
    rpd:int=1000
    tpm:int=8000
    tpd:int=200000
    def __post_init__(self):
        if (any(type(n) is not int or not 1<=n<=10000 for n in (self.rpm,self.rpd))
                or any(type(n) is not int or not 1<=n<=10**9 for n in (self.tpm,self.tpd))):
            raise ValueError('invalid_groq_token_limits')


@dataclass(frozen=True,eq=False)
class TokenReservation:
    model:str
    day:int
    record:list=field(repr=False)


class GroqUsage:
    MIN_AUDIO_SECONDS=10.
    def __init__(self,limits=None,*,clock=time.time,day_offset_seconds=0):
        self.limits=limits or {name:AudioLimits() for name in ('whisper-large-v3','whisper-large-v3-turbo')}
        if (type(self.limits) is not dict or not 1<=len(self.limits)<=8
                or any(type(k) is not str or not k or len(k)>128 or type(v) not in (AudioLimits,TokenLimits) for k,v in self.limits.items())
                or type(day_offset_seconds) is not int or not 0<=day_offset_seconds<86400):raise ValueError('invalid_groq_usage')
        self.limits=dict(self.limits);self.clock=clock;self.offset=day_offset_seconds
        self._lock=RLock();self._last=0.;self._rows={}

    def _current(self,model):
        if model not in self.limits:raise ValueError('unknown_groq_model')
        now=self.clock()
        if type(now) not in (float,int) or not math.isfinite(now) or now<self._last:raise ValueError('invalid_usage_clock')
        self._last=now;day=int((now-self.offset)//86400);end=(day+1)*86400+self.offset
        row=self._rows.setdefault(model,dict(day=day,requests=0,audio=0.,hour=deque(),remote={},blocked=0.,
                                           tokens=0,token_window=deque(),pending={}))
        if row['day']!=day:row.update(day=day,requests=0,audio=0.,tokens=0)
        while row['hour'] and row['hour'][0][0]<=now-3600:row['hour'].popleft()
        while row['token_window'] and row['token_window'][0][0]<=now-60:row['token_window'].popleft()
        row['remote']={k:v for k,v in row['remote'].items() if v[1]>now}
        return now,end,row,self.limits[model]

    def reserve(self,model,audio_seconds):return self._admit(model,audio_seconds,True)
    def reserve_file(self,model,audio_seconds):return self._admit(model,audio_seconds,True,maximum=360)

    def check(self,model,audio_seconds=10.):return self._admit(model,audio_seconds,False)

    def _admit(self,model,audio_seconds,commit,*,maximum=30):
        if type(audio_seconds) not in (float,int) or not math.isfinite(audio_seconds) or not 0<audio_seconds<=maximum:
            raise ValueError('invalid_audio_duration')
        charge=max(self.MIN_AUDIO_SECONDS,audio_seconds)
        with self._lock:
            now,end,row,limit=self._current(model)
            if type(limit) is not AudioLimits:raise ValueError('audio_model_required')
            checks=[('rpd',row['requests']>=limit.rpd,end),('asd',row['audio']+charge>limit.asd,end),
                    ('retry_after',now<row['blocked'],row['blocked'])]
            recent=[t for t,a in row['hour'] if t>now-60]
            checks.extend((('rpm',len(recent)>=limit.rpm,recent[0]+60 if recent else now+60),
                           ('ash',sum(a for t,a in row['hour'])+charge>limit.ash,
                            row['hour'][0][0]+3600 if row['hour'] else now+3600)))
            for kind,(remaining,reset) in row['remote'].items():
                checks.append(('remote_'+kind,remaining<(charge if kind=='audio' else 1),reset))
            denied=[(code,reset) for code,blocked,reset in checks if blocked]
            if denied:
                code,reset=max(denied,key=lambda item:item[1]);raise UsageLimitReached(code,reset)
            if not commit:return charge
            # At most two calendar days can overlap the rolling hour.
            if len(row['hour'])>=2*limit.rpd:raise UsageLimitReached('records',end)
            row['hour'].append((now,charge));row['requests']+=1;row['audio']+=charge
            for kind,(remaining,reset) in tuple(row['remote'].items()):
                row['remote'][kind]=(remaining-(charge if kind=='audio' else 1),reset)
            return charge

    def reserve_tokens(self,model,input_tokens,max_output_tokens):
        if any(type(n) is not int or not 0<=n<=10**9 for n in (input_tokens,max_output_tokens)):
            raise ValueError('invalid_token_estimate')
        charge=input_tokens+max_output_tokens
        if charge<1:raise ValueError('invalid_token_estimate')
        with self._lock:
            now,end,row,limit=self._current(model)
            if type(limit) is not TokenLimits:raise ValueError('token_model_required')
            recent=[t for t,a in row['hour'] if t>now-60]
            checks=[('rpd',row['requests']>=limit.rpd,end),('tpd',row['tokens']+charge>limit.tpd,end),
                    ('rpm',len(recent)>=limit.rpm,recent[0]+60 if recent else now+60),
                    ('tpm',sum(r[1] for r in row['token_window'])+charge>limit.tpm,
                     row['token_window'][0][0]+60 if row['token_window'] else now+60),
                    ('retry_after',row['blocked']>now,row['blocked']),
                    ('records',len(row['hour'])>=2*limit.rpd or len(row['pending'])>=2*limit.rpd,end)]
            for kind,(remaining,reset) in row['remote'].items():
                checks.append(('remote_'+kind,remaining<(charge if kind=='tokens' else 1),reset))
            denied=[(code,reset) for code,blocked,reset in checks if blocked]
            if denied:
                code,reset=max(denied,key=lambda item:item[1]);raise UsageLimitReached(code,reset)
            record=[now,charge];ticket=TokenReservation(model,row['day'],record)
            row['pending'][ticket]=ticket;row['token_window'].append(record)
            row['tokens']+=charge;row['requests']+=1;row['hour'].append((now,0))
            for kind,(remaining,reset) in tuple(row['remote'].items()):
                row['remote'][kind]=(remaining-(charge if kind=='tokens' else 1),reset)
            return ticket

    def settle_tokens(self,ticket,actual_tokens):
        if type(ticket) is not TokenReservation or type(actual_tokens) is not int or not 0<=actual_tokens<=10**9:
            raise ValueError('invalid_token_usage')
        with self._lock:
            now,end,row,limit=self._current(ticket.model)
            if row['pending'].pop(ticket,None) is not ticket:raise ValueError('invalid_token_reservation')
            previous=ticket.record[1]
            row['tokens']+=actual_tokens-previous if row['day']==ticket.day else actual_tokens
            if ticket.record[0]>now-60:ticket.record[1]=actual_tokens
            else:row['token_window'].append([now,actual_tokens])
            if 'tokens' in row['remote'] and actual_tokens>previous:
                remaining,reset=row['remote']['tokens'];row['remote']['tokens']=(remaining-(actual_tokens-previous),reset)

    def finish_tokens(self,ticket):
        """Unknown usage retains its entire reservation; never guess a refund."""
        if type(ticket) is not TokenReservation:raise ValueError('invalid_token_reservation')
        with self._lock:
            self._rows[ticket.model]['pending'].pop(ticket,None)

    def observe(self,model,headers,status):
        if type(headers) is not dict or len(headers)>100:raise ValueError('invalid_rate_headers')
        headers={k.lower():v for k,v in headers.items() if type(k) is str and type(v) is str}
        with self._lock:
            now,end,row,limit=self._current(model)
            metrics=(('requests','requests'),('tokens','tokens')) if type(limit) is TokenLimits else (('requests','requests'),('audio-seconds','audio'))
            for suffix,kind in metrics:
                value=headers.get('x-ratelimit-remaining-'+suffix)
                ceiling=headers.get('x-ratelimit-limit-'+suffix)
                if value is None and ceiling is None:continue
                try:
                    remaining=header_number(value) if value is not None else float('inf')
                    if remaining is None:continue
                    if ceiling is not None:
                        cap=header_number(ceiling)
                        if cap is None:continue
                        # Groq's token header is TPM; the day total belongs only
                        # to the independent TPD check in reserve_tokens().
                        used=sum(r[1] for r in row['token_window']) if kind=='tokens' else row['requests' if kind=='requests' else kind]
                        remaining=min(remaining,max(0.,cap-used))
                except ValueError:continue
                if not math.isfinite(remaining) or remaining<0:continue
                delay=duration(headers.get('x-ratelimit-reset-'+suffix,''))
                reset=now+delay if delay is not None else end
                old=row['remote'].get(kind)
                if old is not None:remaining=min(remaining,old[0]);reset=max(reset,old[1])
                row['remote'][kind]=(remaining,reset)
            if status==429:
                delay=retry_seconds(headers.get('retry-after'),now)
                row['blocked']=max(row['blocked'],now+delay if delay is not None else end)

    def snapshot(self,model):
        with self._lock:
            now,end,row,limit=self._current(model)
            result=dict(model=model,requests_day=row['requests'],audio_seconds_day=row['audio'],
                        requests_minute=sum(t>now-60 for t,a in row['hour']),
                        audio_seconds_hour=sum(a for t,a in row['hour']),reset_at=end)
            if type(limit) is TokenLimits:result.update(tokens_day=row['tokens'],tokens_minute=sum(r[1] for r in row['token_window']))
            return result

    @staticmethod
    def notice(error):
        reset=datetime.fromtimestamp(error.reset_at,timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        prefix='오늘 무료 한도 소진' if error.code in ('rpd','asd','tpd') else '무료 요청 한도 소진'
        return f'{prefix}({reset}에 갱신)'
