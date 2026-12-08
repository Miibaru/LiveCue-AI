"""Domain-term hint for Whisper (initial_prompt) from the user's selected materials.

Only bounded term tokens are passed, never sentences. This reduces instruction-like prose but is
not a semantic instruction detector. The hint stays on this PC; it is not logged or stored.
Measured on synthetic Korean speech: noisy CER 0.146 -> 0.083 (docs/STT_TERM_HINT.md).
"""
from collections import Counter
from itertools import islice
import re
import math

MAX_HINT_CHARS = 200
# Leave 79 characters (including the separating space) for previous-segment context.
MAX_MERGED_HINT_CHARS = 120
MAX_TERMS = 24
LONG_MATERIAL_TOKENS = 400
MAX_HINT_DOCUMENTS = 20
MAX_DOCUMENT_CHARS = 200_000
MAX_EXTRACTION_CHARS = 1_000_000
_TOKEN = re.compile(r'(?<![A-Za-z0-9가-힣])[A-Za-z][A-Za-z0-9+#\-]{1,23}(?![A-Za-z0-9])|[가-힣]{2,}')
# Common Korean particles/endings stripped from the end of a word before counting.
_SUFFIXES = sorted(('은', '는', '이', '가', '을', '를', '의', '에', '에서', '으로', '로', '와', '과', '도', '만', '까지',
                    '부터', '에게', '이다', '입니다', '합니다', '하는', '하고', '하며', '했다', '한다', '된다', '되는', '하여',
                    '이며', '이고', '에는', '에도', '으로는', '로는', '들'), key=len, reverse=True)
_PARTICLES = tuple(sorted(('에서부터','에게까지','으로부터','만으로','에서도','에서는','으로도','으로는',
                          '에게는','까지는','부터는','로부터','만의','들의'),key=len,reverse=True))
_PREDICATE_ENDINGS = ('습니다','ㅂ니다','겠습니다','었으며','았으며','하면서','되면서','해지면서',
                      '하거나','하면','할수록','될수록','하도록','하지','되는지','하는지','해야','되어야',
                      '하였고','했고','했으며','하므로','되므로','했지만','합니다','입니다','했습니다','겠으며',
                      '면서','거나','도록','수록','니다')
_STOP = {'그리고', '하지만', '그러나', '또한', '그래서', '이것', '그것', '저것', '여기', '우리', '저희', '있다', '없다', '있습니다',
         '없습니다', '합니다', '때문', '경우', '정도', '대한', '통해', '위해', '같은', '모든', '어떤', '이런', '그런', '했습니다'}
# Domain-independent presentation boilerplate only, not a vocabulary of specialist terms.
_STOP.update('슬라이드 위한 기반 구축 추진 확보 개요 목표 결과 향후 발표 내용 오늘 다음 자료 같습니다 '
             '주요 기대 효과 계획 일정 결론 종합 단계 신규 개선 향상 강화 확대 도입 적용 운영 활용 '
             '구성 구현 제공 진행 달성 통한 위한 및 대한 후 the and are with for from this that'.split())


def _base(word):
    for suffix in (*_PARTICLES,*_SUFFIXES):
        if len(word) - len(suffix) >= 2 and word.endswith(suffix):
            return word[:-len(suffix)]
    return word


def _acronym(word):
    return word.isascii() and (word.isupper() or any(c.isdigit() for c in word)
                               or (not word.islower() and not word.istitle()))


def extract_terms(texts, *, cancelled=lambda:False):
    """Rank token specificity per document, then interleave documents within a shared budget.

    Length is a dictionary-free proxy for compounds; abbreviations and structural positions get
    bonuses. Repetition is capped, so boilerplate cannot win just by being repeated.
    """
    documents = []
    inputs = [text for text in islice(texts,MAX_HINT_DOCUMENTS) if type(text) is str]
    quota = min(MAX_DOCUMENT_CHARS,MAX_EXTRACTION_CHARS//max(1,len(inputs)))
    for text in inputs:
        if cancelled():return None
        counts, spelling, position, pairs, prose = Counter(), {}, {}, Counter(), Counter()
        # URLs are not pronunciation hints. Whole Korean words are matched before length checks,
        # so oversized words cannot silently become fabricated token fragments.
        sample = text[:quota]
        if len(text)>quota and sample and not sample[-1].isspace():
            # Linear scan; an unanchored trailing-token regex can backtrack
            # quadratically on a long unbroken word before a space.
            cut=max((i+1 for i,c in enumerate(sample) if c.isspace()),default=0)
            sample=sample[:cut]
        text = re.sub(r'https?://\S+', ' ', sample)
        # Slide-only material keeps the earlier ranking. Repeated full prose
        # lines need capped length bias and stronger recurring-term evidence.
        prose_document=sum(len(line.split())>=8 and line.rstrip().endswith('.') for line in text.splitlines())>=3
        for line in text.splitlines():
            if cancelled():return None
            matches = list(_TOKEN.finditer(line))
            words = [m.group() for m in matches]
            title = line.lstrip().startswith(('[', '#'))
            bullet = line.lstrip().startswith(('-', '*', '•'))
            english_sentence = (not title and not bullet and len(words) >= 3
                                and words[0].isascii() and (words[0].islower() or words[0].istitle())
                                and line.rstrip().endswith(('.', '!', '?')))
            eligible = {}
            for index, raw in enumerate(words):
                if raw.lower() in _STOP or raw.endswith(('하라', '해라', '하세요', '하십시오',*_PREDICATE_ENDINGS)):
                    continue
                word = raw if raw[0].isascii() else _base(raw)
                key = word.lower()
                if not 2 <= len(word) <= 24 or key in _STOP:
                    continue
                counts[key] += 1
                spelling.setdefault(key, word)
                position[key] = max(position.get(key, 0), .5 if title or (bullet and index==0) else 0)
                if english_sentence and (raw.islower() or raw.istitle()):prose[key] += 1
                eligible[index] = (word, key)
            for index in range(len(words)-1):
                if index not in eligible or index+1 not in eligible:continue
                left, right = eligible[index], eligible[index+1]
                between = line[matches[index].end():matches[index+1].start()]
                # Adjacent noun-like tokens only, never across punctuation or a particle.
                if (not between.isspace() or words[index] != left[0] or english_sentence
                        or left[1]==right[1] or (left[0].isascii()!=right[0].isascii() and not prose_document)
                        or (left[0].isascii()!=right[0].isascii() and not _acronym(left[0] if left[0].isascii() else right[0]))
                        or any(w.endswith(('적인','스러운','하기','적','하는','하고','된')) for w in (left[0],right[0]))):continue
                phrase = left[0]+' '+right[0]
                if len(phrase)>24:continue
                key=phrase.lower();pairs[key]+=1;spelling.setdefault(key,phrase)
                if (title or bullet) and (index==0 or prose_document):
                    position[key]=max(position.get(key,0),.5)
        for key,count in pairs.items():
            if count>=2 or key in position:counts[key]=count
        documents.append((counts, spelling, position, prose,prose_document))
    prevalence = Counter(k for counts, _, _, _,_ in documents for k in counts)
    rankings = []
    for counts, spelling, position, prose,prose_document in documents:
        if cancelled():return None
        def score(key):
            word = spelling[key]
            acronym = ' ' not in word and _acronym(word)
            # A phrase gains a bonus only with repeated evidence in prose.
            length = min(sum(map(len,word.split()))/2,6) if ' ' in word else min(len(word),10)
            if prose_document and ' ' not in word:length=min(len(word),4)
            if prose_document and ' ' in word:length+=3 if counts[key]>=2 else -2
            mixed_phrase=prose_document and ' ' in word and any(p.isascii() for p in word.split())
            latin=prose_document and word.isascii() and prose[key]<counts[key]
            # Dictionary-free loanword proxy: short Korean tokens with aspirated
            # initials and at least one open syllable. This is intentionally heuristic.
            hangul = all('가'<=c<='힣' for c in word)
            loan = (hangul and len(word)<=3 and any((ord(c)-0xac00)//588 in (15,16,17) for c in word)
                    and any((ord(c)-0xac00)%28==0 for c in word))
            adjective = word.endswith(('적인','스러운','하기','적'))
            return (length + 3.5 * acronym + 3.5*latin + 3*mixed_phrase + .5 * loan + position.get(key,0)
                    + (2*math.log2(min(counts[key],8)) if prose_document else .25*min(counts[key]-1,2))
                    - .75 * (prevalence[key] - 1)
                    - 3 * adjective - 3 * (prose[key]==counts[key]))
        minimum = 2 if sum(counts.values()) > LONG_MATERIAL_TOKENS else 1
        rankings.append(iter([spelling[k] for k in sorted(counts, key=lambda k: -score(k))
                              if counts[k] >= minimum or spelling[k][0].isascii() or len(spelling[k]) >= 4]))
    out, seen, size = [], set(), 0
    while rankings and len(out) < MAX_TERMS:
        active = []
        for ranked in rankings:
            for word in ranked:
                added = len(word) + (2 if out else 0)
                if word.lower() in seen or size + added > MAX_MERGED_HINT_CHARS:
                    continue
                out.append(word); seen.add(word.lower()); size += added
                active.append(ranked)
                break
            if len(out) >= MAX_TERMS:
                break
        rankings = active
    return ', '.join(out) or None


def valid_hint(value):
    return value is None or (type(value) is str and 0 < len(value) <= MAX_HINT_CHARS
                             and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value))


MAX_MANUAL_TERM_CHARS = 24


def _manual_parts(text):
    if type(text) is not str:return []
    return [' '.join(part.split()) for part in re.split(r'[,\n\r;/]+',text[:2000])]


def manual_terms_too_long(text):
    """Metadata only; the rejected term itself is never returned or logged."""
    return any(len(term)>MAX_MANUAL_TERM_CHARS for term in _manual_parts(text))


def parse_manual_terms(text):
    """User-typed terms (comma/newline separated) -> clean list; sentences and control text are dropped."""
    out, seen = [], set()
    for term in _manual_parts(text):
        if 1 <= len(term) <= MAX_MANUAL_TERM_CHARS and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in term):
            if term.lower() not in seen:
                out.append(term);seen.add(term.lower())
    return out


def merge_hints(manual_terms, material_hint):
    """Manual terms first (the user's explicit choice), then material terms, bounded and de-duplicated."""
    seen, out, size = set(), [], 0
    for term in [*manual_terms, *(material_hint.split(', ') if material_hint else [])]:
        key = term.lower()
        added = len(term) + (2 if out else 0)
        if key in seen or len(out) >= MAX_TERMS or size + added > MAX_MERGED_HINT_CHARS:
            continue
        seen.add(key); out.append(term); size += added
    return ', '.join(out) or None
