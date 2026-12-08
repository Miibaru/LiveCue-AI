"""Conservative unit coverage notice over visible registered facts, no inference."""
import re
from .numbers import numeric_measurements
from .numbers import NATIVE_PATTERN
from .number_guard import MAX_TEXT,UNIT_CLASS,MEASUREMENT_CLASSES,measurements,_tail_ok

UNIT_NAMES=dict(percent='퍼센트',times='배',ms='밀리초',second='초',minute='분',hour='시간',
    day='일',month='개월',year='년',kb='킬로바이트',mb='메가바이트',gb='기가바이트',
    count='개수',person='명',currency='금액',number='숫자',tb='테라바이트',byte='바이트',
    bit='비트',week='주',km='킬로미터',m='미터',cm='센티미터',mm='밀리미터',
    kg='킬로그램',g='그램',l='리터',watt='와트',db='데시벨',ghz='기가헤르츠',
    mhz='메가헤르츠',hz='헤르츠')
# Notice codes preserve the existing coarser groupings (pp/percent, currencies).
_CLASS_CODES={unit_class:unit_class for unit_class in MEASUREMENT_CLASSES}
_CLASS_CODES.update(pp='percent',s='second',min='minute',h='hour',krw='currency',
    usd='currency',month_of_year='month')
UNIT_CODES={alias:_CLASS_CODES[unit_class] for alias,unit_class in UNIT_CLASS.items()
            if unit_class in _CLASS_CODES}
UNIT_CODES.update({alias:code for code,aliases in (
    ('day','일간'),('count','건 개 회 번 차례 단계 가지 회차 대 장 곳 권 층'),
    ('person','명 인')) for alias in aliases.split()})
_CLASS_CODES.update({UNIT_CLASS[alias]:code for alias,code in UNIT_CODES.items() if alias in UNIT_CLASS})
_UNIT=re.compile('|'.join(re.escape(u) for u in sorted(UNIT_CODES,key=len,reverse=True)))
_NUMBER_WORD=re.compile(r'(?<![가-힣])숫자(?=$|[^가-힣]|(?:으로|로|를|는|가|의|에|도|만큼|만|와|은|이|을|과|에서|부터|까지|인가요|입니다|이라도|요)+(?=$|[^가-힣]))')
_BARE_HOW_MANY=re.compile(r'(?<!몇)몇(?!몇)\s*(?:이었나요|이었습니까|입니까|인가요|일까요|이죠|입니다)(?=$|[^가-힣])')
_KOREAN_NUMBER_END=re.compile(r'(?<![가-힣])(?:[영공일이삼사오육칠팔구십백천만억조]+|'+NATIVE_PATTERN+r')$')

def _notice_tail(text,end):
    return _tail_ok(text,end) and not (end<len(text) and text[end].isascii() and text[end].isalpha())

def _fact_unit_codes(text):
    """Advisory unit presence, independent of numeric/date ambiguity."""
    for match in _UNIT.finditer(text):
        start=match.start();surface=match[0]
        if not _notice_tail(text,match.end()):continue
        if surface in ('m','g','l'):
            if start==0 or not text[start-1].isdecimal():continue
        elif start and text[start-1].isalpha():
            if text[start-1].isascii() or not _KOREAN_NUMBER_END.search(text[:start]):continue
        yield UNIT_CODES[surface]
NOTICE='질문이 묻는 수치 중 등록한 경험에 없는 것이 있을 수 있습니다. 모르는 수치는 지어내지 말고 확인 후 답하세요.'


def valid_metric_units(units):
    return (type(units) is tuple and len(units)<=8 and all(type(u) is str and u in UNIT_NAMES for u in units)
            and units==tuple(sorted(set(units))))


def unregistered_metric_units(question,fact_texts):
    """Bounded advisory coverage, independent of the stricter question guard.

    Any numeric fact satisfies `number`, regardless of its unit. Malformed or
    unreadable fact text contributes no coverage; it must never break a card.
    """
    question=question[:MAX_TEXT] if type(question) is str else ''
    wanted=set()
    for match in re.finditer(r'(?<!몇)몇(?!몇)\s*',question):
        unit=_UNIT.match(question,match.end())
        if unit is not None and _notice_tail(question,unit.end()):wanted.add(UNIT_CODES[unit[0]])
    if re.search(r'얼마나|얼마|수치',question) or _NUMBER_WORD.search(question) or _BARE_HOW_MANY.search(question):wanted.add('number')
    available=set()
    try:facts=iter(fact_texts)
    except TypeError:return tuple(sorted(wanted))[:8]
    for text in facts:
        if type(text) is not str:continue
        text=text[:MAX_TEXT]
        available.update(_fact_unit_codes(text))
        try:
            old_values=numeric_measurements(text,temporal_units=True)[0]
            values,ambiguous=measurements(text,'source')
        except (ValueError,ArithmeticError):
            continue
        for value,unit in old_values:
            available.add('number')
            if unit in UNIT_CODES:available.add(UNIT_CODES[unit])
        if not ambiguous:
            for value,unit_class in values:
                available.add('number')
                code=_CLASS_CODES.get(unit_class)
                if code is not None:available.add(code)
    return tuple(sorted(wanted-available))[:8]
