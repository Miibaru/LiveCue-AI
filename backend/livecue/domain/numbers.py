"""Bounded Decimal normalization shared by display comparisons and question guard."""
from decimal import Decimal
import re

DIGITS={c:i for i,c in enumerate('영일이삼사오육칠팔구')};DIGITS['공']=0
SCALE={'십':10,'백':100,'천':1000,'만':10000}
ARABIC=r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:\s*[십백천만])?'
KOREAN=r'[영공일이삼사오육칠팔구십백천만]+(?:\s*점\s*[영공일이삼사오육칠팔구]+)?'
VALUE_PATTERN=r'(?<![가-힣0-9.,])(?:'+ARABIC+'|'+KOREAN+r')'
NATIVE=dict(zip(('한','하나','두','둘','세','셋','네','넷','다섯','여섯','일곱','여덟','아홉','열'),(1,1,2,2,3,3,4,4,5,6,7,8,9,10)))
TENS={'열':10,'스물':20,'스무':20,'서른':30,'마흔':40,'쉰':50,'예순':60,'일흔':70,'여든':80,'아흔':90}
NATIVE_PATTERN=r'(?:(?:'+'|'.join(TENS)+r')(?:\s*(?:'+'|'.join(k for k in NATIVE if k!='열')+r'))?|'+'|'.join(NATIVE)+r')'
UNITS=r'(?:퍼센트포인트|밀리초|퍼센트|킬로바이트|메가바이트|기가바이트|바이트|프로|시간|차례|가지|단계|개월|달러|회차|인분|%|ms|GB|MB|KB|TB|초|분|건|명|개|배|번|회|원|종|주|일|할|푼|층|대|중|인|차|위|등|호|장|권|쌍|겹|기)'
_ARABIC=re.compile(r'(?<![0-9.,])[+-]?'+ARABIC+r'(?![0-9.,십백천만억조])')
# Guard-only grammar: do not broaden the conflict detector's VALUE_PATTERN.
_SINO=r'[영공일이삼사오육칠팔구십백천만]+(?:\s+[영공일이삼사오육칠팔구십백천만]+)*'
_SINO_DECIMAL=r'(?:\s*점\s*[영공일이삼사오육칠팔구]+(?:\s*[십백천만])?)?'
_KOREAN=re.compile(r'(?<![가-힣0-9.,])('+_SINO+_SINO_DECIMAL+r'|'+NATIVE_PATTERN+r')')
_MIXED=re.compile(r'(?<![0-9.,])[+-]?(?:\d+(?:\.\d+)?\s*[십백천만]\s*){2,}(?![0-9.,])')
_UNIT=re.compile(UNITS)
_ENDINGS=('이','가','을','를','은','는','의','에','로','으로','도','만','씩','째','동안','간',
          '부터','까지','정도','가량','쯤','이상','이하','미만','초과','인','입','였','일','당')
_TWO_UNITS={'퍼센트','%','밀리초','ms','초','시간','GB','MB'}
_ATTACHED_TWO_UNITS={'배','할','푼','층','대','중','인','차','위','등','호','장','권','쌍','겹','단계','기','회차','인분'}
# These lexical readings must never supply evidence values (e.g. 구분을 -> 9).
_WORDS=re.compile(r'(?:이번|이건|구분|구조|구체|일조|사조|공조|수조|일주일|일일|만일|공공|일이|사건|사회|사례|공개|만회|공백|사용|회사|개선|분석|배포|회의|번역|명확|일반|일부|일정|일치|일단|이유|이상|이하|이전|이후|이름|이런|이미지|이미|공유|서버|한계|한번|오류|영향|네트워크|오늘|삼성|구성|구현|오픈소스|칠판|육성|이중화|사이드|팔로업|사전|팔레트|사업|사항|사고|사내|사양|사이트|오해|오프라인|오전|오후|오차|구매|구간|구독|구글|일관|일괄|일상|이용|이슈|이벤트|이동|이력|삼각|육아|칠레|팔로워|팔로우)')
_ORDINAL=r'(?<![가-힣])(?:첫|\d+|'+_SINO+r'|'+NATIVE_PATTERN+r')\s*번째|둘째|셋째|넷째'
_DATE=re.compile(r'\d{2,4}[-/.]\d{1,2}[-/.]\d{1,2}|\d+\s*[년월일]|(?<![가-힣])'+_SINO+r'\s*[년월일](?![가-힣])')
_OPAQUE=re.compile(_DATE.pattern+r'|'+_ORDINAL+r'|[+-]?\d+(?:\.\d+)?[eE][+-]?\d+|\d+\s*/\s*\d+|(?<![가-힣])수[십백천만]+\s*'+UNITS)
_AMBIGUOUS=re.compile(r'마이너스|플러스|(?<![가-힣])(?:두세|서너|너덧|대여섯|예닐곱)|(?<![가-힣])[수영공일이삼사오육칠팔구십백천만]+[억조](?![가-힣])')
_COMMON_WORDS=re.compile(r'(?:만약|만일|천천히|백업|십자|하나요)(?=$|[^가-힣]|'+'|'.join(_ENDINGS)+r')')
_VERB_READINGS=re.compile(r'(?:열(?:\s+때|고|면)|세\s+보면)(?![가-힣])')


def _ordinary_reading(text,match):
    # Unknown Korean suffixes remain ambiguous; only explicit lexical readings
    # may bypass numeric parsing. A word must not hide an attached count suffix.
    word=_COMMON_WORDS.match(text,match.start()) or _VERB_READINGS.match(text,match.start())
    return word is not None and not _count_suffix(text[word.end():])


def _count_suffix(tail):
    # Predicative endings are not the newly supported count unit 인.
    if re.match(r'(?:인가요|입니다|인지)(?=$|[^가-힣])',tail):return False
    return re.match(r'(?:[영공일이삼사오육칠팔구십백천만]+)?'+UNITS,tail) is not None


def _lexical_word(text,start):
    word=_WORDS.match(text,start)
    if word is None:return False
    # A lexical prefix cannot hide a following numeric suffix (사조원, 일이삼건).
    tail=text[word.end():]
    if word[0]=='일이' and tail and (tail[0] in DIGITS or tail[0] in SCALE):return False
    if word[0] in ('구조','일조','사조','공조','수조') and _UNIT.match(tail.lstrip()):return False
    return not _count_suffix(tail)


def _guard_number(raw):
    """Reject unparseable Sino scale chains without authorizing their suffixes."""
    whole=re.sub(r'\s+','',raw).split('점')[0]
    if re.fullmatch(r'[영공일이삼사오육칠팔구십백천만]+',whole) and any(c in SCALE for c in whole):
        previous=10000;man=False;digit=False
        for char in whole:
            if char in DIGITS:
                if digit:raise ValueError('ambiguous_digit_chain')
                digit=True;continue
            scale=SCALE[char]
            if scale==10000:
                if man:raise ValueError('repeated_man_scale')
                man=True;previous=10000
            else:
                if scale>=previous:raise ValueError('unordered_number_scales')
                previous=scale
            digit=False
    return normalize_number(raw)


def normalize_number(value):
    compact=re.sub(r'\s+','',value)
    if compact in NATIVE:return Decimal(NATIVE[compact])
    for word,number in TENS.items():
        if compact==word:return Decimal(number)
        if compact.startswith(word) and compact[len(word):] in NATIVE:
            return Decimal(number+NATIVE[compact[len(word):]])
    terms=re.findall(r'\d+(?:\.\d+)?[십백천만]',compact.lstrip('+-'))
    if len(terms)>1 and ''.join(terms)==compact.lstrip('+-'):
        scales=[SCALE[t[-1]] for t in terms]
        if any(a<=b for a,b in zip(scales,scales[1:])):raise ValueError('unordered_number_scales')
        return sum((Decimal(t[:-1])*SCALE[t[-1]] for t in terms),Decimal(0))*(-1 if compact.startswith('-') else 1)
    if '점' in compact and compact[-1] in SCALE:
        return normalize_number(compact[:-1])*SCALE[compact[-1]]
    if re.fullmatch(r'[+-]?'+ARABIC,compact):
        compact=compact.replace(',','')
        return Decimal(compact[:-1])*SCALE[compact[-1]] if compact[-1] in SCALE else Decimal(compact)
    if not re.fullmatch(KOREAN,compact):raise ValueError('unsupported_number')
    parts=compact.split('점');total=0;digit=0
    if all(c in DIGITS for c in parts[0]):
        whole=''.join(str(DIGITS[c]) for c in parts[0])
        return Decimal(whole+('.'+''.join(str(DIGITS[c]) for c in parts[1]) if len(parts)==2 else ''))
    for c in parts[0]:
        if c in DIGITS:digit=DIGITS[c]
        else:
            scale=SCALE[c]
            if scale==10000:total=(total+digit or 1)*scale
            else:total+=(digit or 1)*scale
            digit=0
    result=str(total+digit)
    if len(parts)==2:result+='.'+''.join(str(DIGITS[c]) for c in parts[1])
    return Decimal(result)


_TEMPORAL_UNITS=re.compile(UNITS[:-1]+r'|년|달)')
_DURATION=re.compile(r'(?:'+ARABIC+r'|'+KOREAN+r'|'+NATIVE_PATTERN+r')\s*(?:년|일)')


def numeric_unit_at(text,start,*,temporal_units=False):
    """Known measurement unit at an exact offset, with the existing ending fence."""
    match=(_TEMPORAL_UNITS if temporal_units else _UNIT).match(text,start)
    if match is None:return None
    tail=text[match.end():]
    if tail and '가'<=tail[0]<='힣' and not tail.startswith(_ENDINGS):return None
    return match[0]


def numeric_measurements(text,*,temporal_units=False):
    """Return known values and ambiguity. Dates/ordinals never authorize values.

    Bare Arabic values are numeric. Korean counts need an explicit unit; bare
    Korean numerals and unsupported magnitudes fail closed in a question.
    """
    if type(text) is not str or len(text)>4096:raise ValueError('bounded_numeric_text_required')
    opaque=[m.span() for m in _OPAQUE.finditer(text) if not _lexical_word(text,m.start())
            and not (temporal_units and _DURATION.fullmatch(m[0]))]
    covered=set();values=set();ambiguous=bool(opaque)
    for pattern in (_MIXED,_ARABIC,_KOREAN):
        for match in pattern.finditer(text):
            end=match.end();raw=match[0];unit=None
            if pattern is _KOREAN:
                if _lexical_word(text,match.start()) or _ordinary_reading(text,match):continue
                unit_start=end+len(text[end:])-len(text[end:].lstrip())
                unit=(_TEMPORAL_UNITS if temporal_units else _UNIT).match(text,unit_start)
                if raw=='이' and (unit is None or not (unit[0] in _TWO_UNITS
                        or unit_start==end and unit[0] in _ATTACHED_TWO_UNITS)):
                    word=_WORDS.match(text,match.start())
                    if word and _count_suffix(text[word.end():]):ambiguous=True
                    continue
                if unit is not None:
                    tail=text[unit.end():]
                    if tail and '가'<=tail[0]<='힣' and not tail.startswith(_ENDINGS):
                        ambiguous=True;continue
                    end=unit.end()
                else:
                    ambiguous=True
                    # Consume the entire unparsed count: no suffix can authorize a value.
                    covered.update(range(match.start(),end));continue
            span=set(range(match.start(),end))
            if covered & span:continue
            covered.update(span)
            if any(match.start()<stop and start<end for start,stop in opaque):continue
            unit_start=end+len(text[end:])-len(text[end:].lstrip())
            try:values.add((_guard_number(raw),unit[0] if unit is not None else numeric_unit_at(text,unit_start,temporal_units=temporal_units)))
            except ValueError:ambiguous=True
    if any(c.isdecimal() and i not in covered for i,c in enumerate(text)):ambiguous=True
    if any(not _lexical_word(text,m.start()) and not set(range(m.start(),m.end()))<=covered
           for m in _AMBIGUOUS.finditer(text)):ambiguous=True
    return frozenset(values),ambiguous


def numeric_values(text):
    measurements,ambiguous=numeric_measurements(text)
    return frozenset(value for value,unit in measurements),ambiguous


def numbers_grounded(question,sources):
    wanted,ambiguous=numeric_values(question)
    available=set()
    for source in sources:available.update(numeric_values(source)[0])
    return not ambiguous and wanted<=available
