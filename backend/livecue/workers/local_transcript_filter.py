"""Memory-only transcription cleanup. Counters contain no text."""
import re
COUNTERS=('hallucination_dropped','repetition_trimmed','runaway_dropped','context_used','context_reset')
HALLUCINATIONS=('시청해 주셔서 감사합니다','시청해주셔서 감사합니다','시청해주셔서감사합니다',
    '구독과 좋아요 부탁드립니다','구독과 좋아요를 눌러 주세요','구독과 좋아요를 눌러주세요',
    '지금까지 KBS 뉴스였습니다','지금까지 MBC 뉴스였습니다','지금까지 SBS 뉴스였습니다',
    '자막 제공','자막 제작','KBS 뉴스였습니다','MBC 뉴스였습니다','SBS 뉴스였습니다',
    '좋아요와 구독 부탁드립니다','Thank you for watching')
_TAIL=re.compile(r'(?:자막 제작\s*:\s*[^\n.!?。]{1,80}|'+ '|'.join(re.escape(s) for s in sorted(HALLUCINATIONS,key=len,reverse=True))+r')[\s.!?。…]*$',re.IGNORECASE)
_LOOP=re.compile(r'(?<!\w)([^\s,.!?]+(?:\s+[^\s,.!?]+){0,7}?)(?:[\s,.!?]+\1){3,}(?!\w)')

def filter_transcript(text,duration):
    counts=dict.fromkeys(COUNTERS,0);text=text.strip()
    while match:=_TAIL.search(text):
        # Only a complete sentence/phrase, never a suffix inside another word.
        if match.start() and text[match.start()-1] not in ' \n\t,.!?。…':break
        remaining=text[:match.start()].rstrip()
        if remaining and remaining[-1] not in ',.!?。…':break
        text=remaining;counts['hallucination_dropped']+=1
    original=len(text);repeated=0
    def trim(match):
        nonlocal repeated
        if len(match[1].split())>1:repeated+=len(match[0])
        counts['repetition_trimmed']+=1
        return match[1]
    text=_LOOP.sub(trim,text)
    if original and repeated/original>=.6:text=''
    if len(text)>max(20,12*duration):text='';counts['runaway_dropped']+=1
    return text.strip(),counts
