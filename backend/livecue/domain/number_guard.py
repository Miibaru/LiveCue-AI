"""Question numeric guard v2 (chapter 30): unit-aware, asymmetric extraction.

A generated question passes only if every number it states also occurs, with the
same unit class, in the cited evidence. The two sides are read differently:

- question: never under-read. Anything that looks like a number is either a value
  or ambiguous (hold); nothing numeric is silently skipped.
- evidence: never over-read. Only confident values count; lexical words, partial
  compound numbers and doubly-readable forms contribute nothing.

`numbers.py` (display conflicts, v1 guard) is intentionally left unchanged.
"""
from decimal import Decimal
import re

from .numbers import NATIVE, TENS

MAX_TEXT = 4096
DIGIT = {c: i for i, c in enumerate('영일이삼사오육칠팔구')}
SMALL = {'십': 10, '백': 100, '천': 1000}
BIG = {'만': 10 ** 4, '억': 10 ** 8, '조': 10 ** 12}
SINO = set(DIGIT) | set(SMALL) | set(BIG)

# surface -> unit class. Classes compare exactly; there is no unit conversion.
UNIT_CLASS = {
    '퍼센트포인트': 'pp', '%포인트': 'pp', '%p': 'pp',
    '퍼센트': 'percent', '%': 'percent', '프로': 'percent',
    '밀리초': 'ms', 'ms': 'ms', '초': 's', '분': 'min', '시간': 'h',
    '일': 'day', '주': 'week', '개월': 'month', '달': 'month', '년': 'year', '월': 'month_of_year',
    '킬로바이트': 'kb', 'KB': 'kb', '메가바이트': 'mb', 'MB': 'mb', '기가바이트': 'gb', 'GB': 'gb',
    '테라바이트': 'tb', 'TB': 'tb', '바이트': 'byte',
    '원': 'krw', '달러': 'usd', '배': 'times',
    '번': 'occurrence', '회': 'occurrence', '차례': 'occurrence',
    '명': 'person', '인': 'person_in', '건': 'case', '개': 'item', '가지': 'kind', '종': 'kind_jong',
    '대': 'machine', '층': 'floor', '단계': 'step', '회차': 'round', '인분': 'portion',
    '할': 'tenth', '푼': 'hundredth', '중': 'fold_jung', '겹': 'fold', '차': 'cha', '위': 'rank',
    '등': 'grade', '호': 'number_ho', '장': 'sheet', '권': 'volume', '쌍': 'pair',
    '곳': 'place', '군데': 'place', '쪽': 'page', '페이지': 'page', '줄': 'line',
    '비트': 'bit', '와트': 'watt', '데시벨': 'db', 'GHz': 'ghz', 'MHz': 'mhz', 'Hz': 'hz',
    '킬로미터': 'km', 'km': 'km', '미터': 'm', 'cm': 'cm', 'mm': 'mm',
    '킬로그램': 'kg', 'kg': 'kg', '그램': 'g', '리터': 'l',
    '센티미터': 'cm', '밀리미터': 'mm', '기가헤르츠': 'ghz', '메가헤르츠': 'mhz', '헤르츠': 'hz',
    'm': 'm', 'g': 'g', 'l': 'l', 'dB': 'db',
}
_UNIT = re.compile('|'.join(re.escape(u) for u in sorted(UNIT_CLASS, key=len, reverse=True)))
# Particles/endings that may follow a unit. '인' only as a predicate (원인 is a word).
_ENDINGS = ('이', '가', '을', '를', '은', '는', '의', '에', '로', '으로', '도', '만', '씩', '째', '동안', '간',
            '부터', '까지', '정도', '가량', '쯤', '이상', '이하', '미만', '초과', '입', '였', '일', '당',
            '짜리', '마다', '이내', '내', '후', '전', '뒤', '와', '과', '보다', '처럼', '밖에', '뿐', '이나', '나',
            '이라', '라', '대비', '별', '남짓', '안팎', '내외', '이며', '이고', '이면', '면', '고', '며', '이었', '이에요', '예요')
_PREDICATE_IN = re.compile(r'인(?:가|지|데|$|[^가-힣])')
_COPULA = re.compile(r'인(?:가|지|데)')
_DAY_DURATION = re.compile(r'\s*(?:동안|간|째|이내|만에|씩|치)')
_NATIVE = re.compile('(?:' + '|'.join(sorted(TENS, key=len, reverse=True)) + r')(?:' +
                     '|'.join(sorted((k for k in NATIVE if k != '열'), key=len, reverse=True)) + r')?|' +
                     '|'.join(sorted(NATIVE, key=len, reverse=True)))
_ORDINAL = re.compile(r'(?:\d+|첫|[영공일이삼사오육칠팔구십백천만]+|' + _NATIVE.pattern + r')\s*번째|'
                      r'(?:첫|둘|셋|넷|다섯|여섯|일곱|여덟|아홉|열)째')
_OPAQUE = re.compile(r'\d{2,4}[-/.]\d{1,2}[-/.]\d{1,2}|[+-]?\d+(?:\.\d+)?[eE][+-]?\d+|\d+\s*/\s*\d+')
_APPROX = re.compile(r'두세|서너|너덧|대여섯|예닐곱|±|플러스\s*마이너스')
_ARABIC = re.compile(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?(?![\d,])|\d+(?:\.\d+)?')
_ARABIC_SCALE = re.compile(r'[십백천]?[만억조]|[십백천]')

# Lexical words that contain numeral syllables. They never yield a value; a word
# cannot hide an attached numeral or unit (사조원, 일이삼건).
WORDS = tuple(sorted(set('''
이번 이건 구분 구조 구체 일조 사조 공조 수조 일주일 일일 만일 공공 일이 사건 사회 사례 공개 만회 공백 사용 회사
개선 분석 배포 회의 번역 명확 일반 일부 일정 일치 일단 이유 이상 이하 이전 이후 이름 이런 이미지 이미 공유 서버
한계 한번 오류 영향 네트워크 오늘 삼성 구성 구현 오픈소스 칠판 육성 이중화 사이드 팔로업 사전 팔레트 사업 사항
사고 사내 사양 사이트 오해 오프라인 오프 오전 오후 오차 구매 구간 구독 구글 일관 일괄 일상 이용 이슈 이벤트 이동
이력 삼각 육아 칠레 팔로워 팔로우 만약 천천히 백업 십자 하나요 사원 일원 일종 사번 일명 오명 사명 일개 이점 오점
공통 공간 만료 백엔드 구입 일간 오가는 사이 세션 세대 세부 한국어 열린 하나씩 일회성 일원화 이사 이분
일대일 사장 사기 이해 오인 구인 오는 사는 일등 일류 일환 일체 일시 일용 사후 구할 일할 백오프 만족 만큼 천재 백화점 공정 공급 공식 공장 공사
천만에 만장일치 천장 백조 영구 영구적 생육 백로그 백도어 오라클
'''.split()) | {'열 때', '세 보면', '둘 다', '둘 중'}, key=len, reverse=True))
SOURCE_ONLY_WORDS = ('십분',)  # "십분 활용"; in a question 십분 is read as 10 minutes
# 이 + unit read as the demonstrative "this", not 2.
DEMONSTRATIVE_UNITS = {'단계', '장', '분', '주', '회차', '차'}
_BARE_ENDINGS = set(_ENDINGS) - {'도'} | {'에서', '에게', '에게서', '으로는', '로는',
    '인가요', '인지', '인데', '입니다', '이다', '이라고', '이라는', '이었습니다', '이었다'}
_HONORIFIC = re.compile(r'(?:입니다|이세요|이에요|이었|이(?!상|하|내)|께서|께|을|은|들)')
# Counting nouns are deliberately excluded from the attached-word exception.
MEASUREMENT_CLASSES = frozenset(('percent', 'pp', 'ms', 's', 'min', 'h', 'day', 'week', 'month',
    'year', 'month_of_year', 'kb', 'mb', 'gb', 'tb', 'byte', 'krw', 'usd', 'times',
    'bit', 'watt', 'db', 'ghz', 'mhz', 'hz', 'km', 'm', 'cm', 'mm', 'kg', 'g', 'l'))
_CUT_EXPRESSION = re.compile(r'(?P<value>[+-]?[\d,.영공일이삼사오육칠팔구십백천만억조점]+(?: +[\d,.영공일이삼사오육칠팔구십백천만억조점]+)*|'
    + _NATIVE.pattern + r')(?: ?(?P<unit>' + _UNIT.pattern + r'))?')
_ATTACHED_COUNT_NOUN = re.compile(r'(?:모듈|팀|부서|그룹|서버)')
_QUESTION_COPULA = re.compile(r'(?:인가요|이었나요|였나요|입니다)')
_OBJECT_ARM = re.compile(r'(?<![가-힣])(?:로봇|기계|지게|크레인|의수) +팔(?=$|[^가-힣])')
QUANTITY_MODIFIERS=('최대','최소','평균','누적','합계','총')
_QUANTITY_PREFIX=re.compile(r'(?<![가-힣])(?:'+'|'.join(QUANTITY_MODIFIERS)+r')$')


def _bare_tail_ok(text, at):
    if at >= len(text) or not '가' <= text[at] <= '힣':
        return True
    word = re.match(r'[가-힣]+', text[at:])[0]
    return word in _BARE_ENDINGS


def bounded_quote(text, limit):
    """Strip and bound a quote without retaining a torn numeral or its unit."""
    if limit <= 0:return ''
    text = text.strip()
    quote = text[:limit]
    if len(text) > limit:
        for match in _CUT_EXPRESSION.finditer(text):
            if match.start() >= limit:break
            value_end=match.end('value')
            # A cut at the value/unit boundary would leave a unitless value that any unit matches.
            if match.start() < limit < value_end or value_end <= limit < match.end() and match.end() > value_end:
                return text[:match.start()]
    return quote


def _tail_ok(text, at):
    """A unit must end at a word boundary or before a particle/ending."""
    if at >= len(text) or not '가' <= text[at] <= '힣':
        return True
    if text.startswith('인', at):
        return _PREDICATE_IN.match(text, at) is not None
    return text.startswith(_ENDINGS, at)


def _unit_at(text, at, *, spaced=True, need_tail=True):
    """Unit starting at `at` (after optional spaces): (surface, class, end, attached)."""
    start = at
    while spaced and start < len(text) and text[start] == ' ':
        start += 1
    if start - at > 1:
        return None
    match = _UNIT.match(text, start)
    if match is None or (need_tail and not _tail_ok(text, match.end())):
        return None
    if match[0] in ('m','g','l') and (start!=at or start==0 or not text[start-1].isdecimal()):return None
    if match[0].isascii() and match.end()<len(text) and text[match.end()].isascii() and text[match.end()].isalpha():return None
    if match[0] == '인' and _COPULA.match(text, start):
        return None
    return match[0], UNIT_CLASS[match[0]], match.end(), start == at


def _number_word(word):
    try:
        return parse_sino(word) > 0  # 사조, 만일: words that also read as a number
    except (KeyError, ValueError):
        return False


def parse_sino(raw):
    """Strict Sino-Korean integer: 삼만 이천 -> 32000; digit chains (일이삼) are rejected."""
    total = 0
    section = 0
    digit = None
    last_small = 10 ** 9
    last_big = 10 ** 13
    for char in raw.replace(' ', ''):
        if char in DIGIT:
            if digit is not None:
                raise ValueError('digit_chain')
            digit = DIGIT[char]
        elif char in SMALL:
            scale = SMALL[char]
            if scale >= last_small:
                raise ValueError('unordered_scale')
            section += (1 if digit is None else digit) * scale
            digit = None
            last_small = scale
        else:
            scale = BIG[char]
            if scale >= last_big:
                raise ValueError('unordered_scale')
            part = section + (digit or 0)
            total += (part if part or digit is not None else 1) * scale
            section = 0
            digit = None
            last_small = 10 ** 9
            last_big = scale
    return Decimal(total + section + (digit or 0))


def _native_value(raw):
    compact = raw.replace(' ', '')
    if compact in NATIVE:
        return Decimal(NATIVE[compact])
    for word, number in TENS.items():
        if compact == word:
            return Decimal(number)
        if compact.startswith(word) and compact[len(word):] in NATIVE:
            return Decimal(number + NATIVE[compact[len(word):]])
    raise ValueError('unsupported_native')


class _Reader:
    def __init__(self, text, role):
        if type(text) is not str or len(text) > MAX_TEXT:
            raise ValueError('bounded_numeric_text_required')
        self.text = text
        self.role = role
        self.values = set()
        self.ambiguous = False
        self.masked = self._mask()

    def _mask(self):
        text = self.text
        words = WORDS + (SOURCE_ONLY_WORDS if self.role == 'source' else ())
        masked = {}
        arms={m.end()-1:m.end() for m in _OBJECT_ARM.finditer(text)
              if _unit_at(text,m.end()) is None}
        index = 0
        while index < len(text):
            if index in arms:
                masked[index]=arms[index];index=arms[index];continue
            if index and (text[index - 1] in SINO or text[index - 1].isdigit()):
                index += 1
                continue
            word = next((w for w in words if text.startswith(w, index)), None)
            if word is None:
                index += 1
                continue
            end = index + len(word)
            tail = text[end:]
            if self.role=='question' and word in ('사명','오명','사건','이건') and _QUESTION_COPULA.match(tail):
                self.ambiguous=True
            run = re.match(r'[영공일이삼사오육칠팔구십백천만]*', tail)[0]
            hidden = (tail[:1].isdigit() or _unit_at(text, end + len(run), spaced=False, need_tail=False) is not None
                      and (run or _number_word(word) and _unit_at(text, end, spaced=False) is not None)
                      or _number_word(word) and _unit_at(text, end) is not None)  # 사조 원
            if hidden:
                self.ambiguous = True  # 사조원, 사업층: a word cannot hide a numeral or unit
                index += 1
                continue
            masked[index] = end
            index = end
        return masked

    def _unit(self, at, **options):
        unit = _unit_at(self.text, at, **options)
        if unit is not None and unit[2] - len(unit[0]) in self.masked:
            return None  # the "unit" begins a dictionary word (이 개선, 이 회의)
        return unit

    def hold(self):
        self.ambiguous = True

    def add(self, value, unit_class):
        if unit_class in ('year', 'month_of_year'):
            self.hold()  # years and months are dates; they never authorize a value
            return
        self.values.add((value, unit_class))

    def read(self):
        text = self.text
        index = 0
        while index < len(text):
            if index in self.masked:
                index = self.masked[index]
                continue
            for pattern in (_OPAQUE, _APPROX, _ORDINAL):
                match = pattern.match(text, index)
                if match is not None and (pattern is not _ORDINAL or self._left_ok(index) or match[0][0].isdigit()):
                    self.hold()
                    index = self._skip_unit(match.end())
                    break
            else:
                char = text[index]
                if char.isdigit() or char in '+-' and index + 1 < len(text) and text[index + 1].isdigit():
                    index = self._arabic(index)
                elif text.startswith(('마이너스', '플러스', '영하'), index) and self._signed_follows(index):
                    index = self._arabic(index)
                elif re.match(r'(?:마이너스|플러스|영하)\s?[영공일이삼사오육칠팔구십백천만억조]', text[index:index + 7]):
                    self.hold()  # 마이너스 구 퍼센트: signed spoken numerals are not supported
                    index = self._skip_number(index + (4 if text.startswith('마이너스', index) else 2 if text.startswith('영하', index) else 3))
                elif char == '수' and index + 1 < len(text) and text[index + 1] in '십백천만':
                    self.hold()
                    index = self._skip_number(index + 1)
                elif char in SINO:
                    index = self._sino(index)
                elif self._left_ok(index) and _NATIVE.match(text, index):
                    index = self._native(index)
                else:
                    index += 1
        return frozenset(self.values), self.ambiguous

    def _left_ok(self, index):
        return index == 0 or not '가' <= self.text[index - 1] <= '힣'

    def _unknown_noun_after(self, index):
        """Only spaced nouns, never an attached word or a following particle."""
        if self.text[index:index + 1] != ' ':
            return False
        while index < len(self.text) and self.text[index] == ' ':
            index += 1
        return (index < len(self.text) and '가' <= self.text[index] <= '힣'
                and not self.text.startswith(_ENDINGS, index)
                and _PREDICATE_IN.match(self.text, index) is None)

    def _signed_follows(self, index):
        rest = self.text[index:]
        return re.match(r'(?:마이너스|플러스|영하)\s?\d', rest) is not None

    def _skip_unit(self, index):
        unit = self._unit(index, need_tail=False)
        return unit[2] if unit else index

    def _skip_number(self, index):
        while index < len(self.text) and (self.text[index] in SINO or self.text[index] == ' '
                                          and index + 1 < len(self.text) and self.text[index + 1] in SINO):
            index += 1
        if self.text.startswith('여', index):
            index += 1
        return self._skip_unit(index)

    # Arabic numerals, signs and Arabic+scale compounds (1만 500, 1억 5,000만).
    def _arabic(self, index):
        text = self.text
        sign = 1
        if text.startswith(('마이너스', '영하'), index) or text[index] == '-':
            sign = -1
        if text.startswith(('마이너스', '플러스', '영하'), index):
            index += 4 if text.startswith('마이너스', index) else 2 if text.startswith('영하', index) else 3
            if text[index] == ' ':
                index += 1
        elif text[index] in '+-':
            previous = text[index - 1] if index else ' '
            if previous.isalnum() and not '가' <= previous <= '힣':
                sign = 1  # a range or identifier dash (3-5, v-2), not a sign
            index += 1
        total = Decimal(0)
        last_scale = None
        invalid = False
        start = index
        while True:
            match = _ARABIC.match(text, index)
            if match is None:
                break
            raw = match[0]
            if re.fullmatch(r'\d+,\d.*', raw) and not re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?', raw):
                self.hold()
                return match.end()
            value = Decimal(raw.replace(',', ''))
            end = match.end()
            scale = _ARABIC_SCALE.match(text, end)
            multiplier = None
            if scale is not None and not (scale.end() < len(text) and '가' <= text[scale.end()] <= '힣'
                                          and self._unit(scale.end(), spaced=False) is None
                                          and not _tail_ok(text, scale.end())):
                multiplier = 1
                for char in scale[0]:
                    multiplier *= SMALL.get(char, 1) * BIG.get(char, 1)
                value *= multiplier
                end = scale.end()
            if last_scale is not None and (value >= last_scale or multiplier is not None and multiplier >= last_scale):
                invalid = True
            total += value
            index = end
            if multiplier is None:
                break
            last_scale = multiplier
            following = re.match(r' *(?=\d)', text[index:])
            if following is None:
                break
            index += following.end()
        if text[index:index + 1] == ',' and text[index + 1:index + 2].isdigit():
            self.hold()  # malformed thousands grouping such as 1,00건
            return index + 2
        if invalid:
            self.hold()
            return self._skip_unit(index)
        approx = text.startswith('여', index)
        unit = self._unit(index + approx)
        if unit is not None and unit[1] == 'day':
            self._day(sign * total, unit[2])
            return unit[2]
        unit_class = unit[1] if unit else None if _bare_tail_ok(text, index + approx) else 'unknown'
        if self.role == 'question' and unit_class == 'unknown':
            self.hold()
        else:
            self.add(sign * total, unit_class)
        if unit_class == 'unknown':
            # Unknown attached units cannot expose numeral syllables in their suffix.
            while index < len(text) and '가' <= text[index] <= '힣':
                index += 1
        return unit[2] if unit else max(index, start)

    def _day(self, value, end):
        if _DAY_DURATION.match(self.text, end):
            self.add(value, 'day')
        else:
            self.hold()  # N일 without a duration word is a date

    def _run(self, index):
        end = index
        while end < len(self.text) and self.text[end] in SINO and end not in self.masked:
            end += 1
        return end

    def _sino(self, index):
        text = self.text
        end = self._run(index)
        if text[index] in '억조':
            return end  # 조회, 조사, 억제: 억/조 without a leading digit is a word
        if end - index == 1 and not self._left_ok(index) and self._unit(end) is None:
            return end  # a particle or word tail (기간이, 연구원, 위조를, 하천의), not a numeral
        pieces = [(index, end)]
        # Join space-separated numeral pieces (삼만 이천) when the next piece stands alone.
        cursor = end
        while cursor + 1 < len(text) and text[cursor] == ' ' and text[cursor + 1] in SINO and cursor + 1 not in self.masked:
            nxt = self._run(cursor + 1)
            after = text[nxt] if nxt < len(text) else ' '
            if '가' <= after <= '힣' and self._unit(nxt, spaced=False) is None:
                break
            if text[cursor - 1] not in SMALL and text[cursor - 1] not in BIG \
                    and text[cursor + 1] not in SMALL and text[cursor + 1] not in BIG:
                break  # 구 삼: two separate digits never join
            pieces.append((cursor + 1, nxt))
            cursor = nxt
        raw = ' '.join(text[a:b] for a, b in pieces)
        stop = pieces[-1][1]
        compact = raw.replace(' ', '')
        digits_only = all(c in DIGIT for c in compact)
        if len(pieces) > 1 and len(text[index:end]) == 1 and text[index] in '이일':
            self.hold()  # 이 백 건: "this 100" or 200
            return self._skip_unit(stop)
        decimal = re.match(r'점([영공일이삼사오육칠팔구]+)([만억조]?)', text[stop:])
        if decimal is not None:
            stop += decimal.end()
        approx = text.startswith('여', stop)
        unit = self._unit(stop + approx)
        if unit is None and self._unit(stop + approx, spaced=False, need_tail=False) is not None:
            # A unit glued to a longer word (오등급, 삼호기); known words are in the dictionary.
            self.hold()
            return self._unit(stop + approx, spaced=False, need_tail=False)[2]
        single = len(compact) == 1 and not decimal
        if digits_only and len(compact) > 1 and not decimal:
            if unit is not None:
                self.hold()  # 이삼 일: a range, not 23
                return unit[2]
            if self.role == 'question' and not compact.endswith('이') and self._unknown_noun_after(stop):
                self.add(Decimal(''.join(str(DIGIT[c]) for c in compact)), None)
            return stop  # A trailing 이 can be the subject particle in 로봇 팔이.
        if unit is None:
            nxt = text[stop] if stop < len(text) else ''
            if '가' <= nxt <= '힣':
                particle = text.startswith(_ENDINGS, stop) or _PREDICATE_IN.match(text, stop) is not None
                if single and not particle:
                    if self.role=='question' and _ATTACHED_COUNT_NOUN.match(text,stop):self.hold()
                    return stop  # 사과, 만들, 세션: words
                if single:
                    if text[index] in '이일':
                        return stop  # 이를, 일을: demonstrative or "work"
                    self.hold()  # 삼을, 오가
                    return stop
                if particle:
                    return self._value(raw, decimal, None, stop)  # 삼십을
                if self.role == 'question':
                    self.hold()  # An unsupported compound stays ambiguous, never a partial value.
                return stop
            if single:
                if text[index] in '이일' or nxt == ' ' and stop + 1 < len(text) and '가' <= text[stop + 1] <= '힣':
                    if self.role == 'question' and text[index] in '삼사오육칠팔' and self._unknown_noun_after(stop):
                        self.add(parse_sino(raw), None)
                    return stop  # 이 방식, 구 버전, 일 처리
                self.hold()
                return stop
            return self._value(raw, decimal, None, stop)
        surface, unit_class, unit_end, attached = unit
        if single and not self._left_ok(index) and unit_class not in MEASUREMENT_CLASSES and not _QUANTITY_PREFIX.search(text[:index]):
            return unit_end  # A word tail before a counting noun, not a number.
        if single and not attached:
            if text[index] == '이' and surface in DEMONSTRATIVE_UNITS:
                return unit_end
        if self.role == 'source' and not _bare_tail_ok(text, unit_end):
            return unit_end  # A Sino count followed by a longer word authorizes nothing.
        if unit_class == 'day':
            try:
                value = self._parse(raw, decimal)
            except ValueError:
                self.hold()
                return unit_end
            self._day(value, unit_end)
            return unit_end
        return self._value(raw, decimal, unit_class, unit_end)

    def _parse(self, raw, decimal):
        value = parse_sino(raw)
        if decimal is not None:
            value = Decimal(str(value) + '.' + ''.join(str(DIGIT[c]) for c in decimal[1]))
            if decimal[2]:
                if any(c in BIG for c in raw):
                    raise ValueError('decimal_scale_order')
                value *= BIG[decimal[2]]
        return value

    def _value(self, raw, decimal, unit_class, end):
        try:
            self.add(self._parse(raw, decimal), unit_class)
        except ValueError:
            self.hold()
        return end

    def _native(self, index):
        text = self.text
        match = _NATIVE.match(text, index)
        end = match.end()
        nxt = text[end] if end < len(text) else ''
        unit = self._unit(end)
        if unit is None:
            honorific = self._unit(end, need_tail=False)
            if honorific is not None and honorific[0] == '분' and _HONORIFIC.match(text, honorific[2]):
                unit = honorific
        if '가' <= nxt <= '힣' and (unit is None or not unit[3]):
            if self.role=='question' and _ATTACHED_COUNT_NOUN.match(text,end):self.hold()
            return end  # 세션, 한국어, 하나씩, 열차: glued to a word
        following = _NATIVE.match(text, end + 1) if nxt == ' ' else None
        if following is not None:
            after = text[following.end()] if following.end() < len(text) else ' '
            if not '가' <= after <= '힣' or self._unit(following.end(), spaced=False) is not None:
                self.hold()  # 두 세 배
                return self._skip_unit(following.end())
        if unit is None:
            if nxt == ' ' and end + 1 < len(text) and '가' <= text[end + 1] <= '힣' and match[0] != '열':
                if self.role == 'question':
                    self.add(_native_value(match[0]), None)  # 두 방식: a bare count needs a 2 in evidence
            return end
        value = _native_value(match[0])
        if unit[0] == '분' and _HONORIFIC.match(text, unit[2]):
            self.add(value, 'person')
            return unit[2]
        if unit[1] == 'day':
            self._day(value, unit[2])
        else:
            self.add(value, unit[1])
        return unit[2]


def measurements(text, role='question'):
    """Return ({(Decimal, unit_class|None)}, ambiguous) for one text."""
    if role not in ('question', 'source'):
        raise ValueError('numeric_role')
    return _Reader(text, role).read()


def grounded(question, sources):
    """True only if every stated question number occurs in the evidence with the same unit."""
    try:
        wanted, ambiguous = measurements(question, 'question')
    except ValueError:
        return False
    if ambiguous:
        return False
    available = set()
    for source in sources:
        try:
            values, source_ambiguous = measurements(source, 'source')
            if not source_ambiguous:
                available.update(values)
        except ValueError:
            continue  # unreadable evidence authorizes nothing
    plain = {value for value, _ in available}
    bare = {value for value, unit in available if unit is None}  # table cells: unit lives in a header
    return all(value in plain if unit is None else (value, unit) in available or value in bare
               for value, unit in wanted)
