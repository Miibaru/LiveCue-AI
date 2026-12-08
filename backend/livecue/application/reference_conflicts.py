"""Conservative display-only numeric comparison of already selected evidence."""
from decimal import InvalidOperation
import re
from ..domain.numbers import VALUE_PATTERN,normalize_number

_VALUE=VALUE_PATTERN
_MEASURE=re.compile(r'('+_VALUE+r')\s*(밀리초|퍼센트|%|초|분|시간|ms|GB|MB|건|명)(?![A-Za-z])')
_PARTICLES=('에서는','에서','으로','은','는','이','가','을','를','의')
_GENERAL={'약','최대','최소','자료','발언','슬라이드','특히','기존','전년','이전','목표','현재','평균','대비','기준','대비해'}


_number=normalize_number  # compatibility for existing diagnostic callers


def _measurements(text):
    result={}
    for match in _MEASURE.finditer(text[:400]):
        if (match.start()>0 and text[match.start()-1] in '~∼–-'
                or re.match(r'\s*(?:[~∼–-]|이상|이하|미만|초과|내외)',text[match.end():])
                or re.search(r'(?:약|대략|최소|최대)\s*$',text[:match.start()])):continue
        prefix=re.split(r'[\n;:,.!?]',text[:match.start()])[-1]
        words=re.findall(r'[A-Za-z][A-Za-z0-9]*|[가-힣]+',prefix)[-4:]
        for i,word in enumerate(words):
            for particle in _PARTICLES:
                if len(word)>len(particle)+1 and word.endswith(particle):words[i]=word[:-len(particle)];break
        words=[w for w in words if w not in _GENERAL]
        target=' '.join(words[-2:])
        if not target or len(target)>40:continue
        unit={'퍼센트':'%','밀리초':'ms'}.get(match[2],match[2])
        try:value=_number(match[1])
        except (ValueError,InvalidOperation):continue
        result.setdefault((target,unit),set()).add(value)
    return result


def conflict_notices(transcripts,references):
    """Same target + unit + one unambiguous value per side; never correct either."""
    speech={};materials={}
    for rows,target in ((transcripts,speech),(references,materials)):
        for row in rows[:4]:
            for key,values in _measurements(row.quote).items():target.setdefault(key,set()).update(values)
    notices=[]
    for (target,unit),ref in materials.items():
        spoken=speech.get((target,unit),set())
        if len(ref)!=1 or len(spoken)!=1 or ref==spoken:continue
        def render(value):return format(value,'f').rstrip('0').rstrip('.') if '.' in format(value,'f') else format(value,'f')
        notices.append('자료와 발언이 다를 수 있음: '+target+' · 자료 '+render(next(iter(ref)))+unit+' / 발언 '+render(next(iter(spoken)))+unit)
        if len(notices)==4:break
    return tuple(notices)
