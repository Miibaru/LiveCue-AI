"""Unconfirmed final-transcript rule candidates, not semantic/speaker detection."""

from dataclasses import dataclass,field
import re

from .experience_interview import ExperienceInterview,InterviewDenied
from ..domain.engines import identifier
from ..providers.contracts import TranscriptEvent,bounded_text

RULE_VERSION='korean-question-rules-v5'
_ENDING=re.compile(r'(?:나요|입니까|습니까|까요|는지요|가요|인가요)[.!?？]?\s*$')
_REQUEST=re.compile(
    r'(?:설명|말씀|소개|공유|이야기|답변|알려|얘기|말해|언급|들려|가르쳐|보여|보내|정리|작성|검토|제출|확인)'
    r'\s*(?:해|하여|하)?\s*'
    r'(?:주세요|주십시오|주시겠어요|주시겠습니까|주실래요|주실\s*수\s*(?:있나요|있을까요|있습니까|있겠습니까|있겠어요)'
    r'|줄래요|줄\s*수\s*(?:있나요|있을까요|있습니까|있겠습니까|있겠어요)|줘|주시기\s*바랍니다|주시길\s*바랍니다'
    r'|주시면\s*(?:좋겠습니다|감사하겠습니다|감사합니다|좋을\s*것\s*같(?:아요|습니다)'
    r'|도움이\s*(?:되겠습니다|되겠네요|되겠지요|될\s*것\s*같습니다))'
    r'|부탁드립니다|부탁드려요|부탁합니다|부탁해요)'
    r'[.!?？]?\s*$')
# Final STT often drops punctuation or the question ending. These are grammatical
# continuation/question cues, not sentence-specific matches. Honorific/passive
# stems are used because interviewers address the candidate with honorifics,
# while applicant self-answers usually use plain past forms.
_BLURRED=re.compile(
    r'(?:'
    r'(?:하셨|하시|드셨|으셨|셨|두셨|사용하셨|이루어졌|되었|됐)(?:고|고요|는데|는데요)'
    r'|(?:하셨|하시|드셨|으셨|셨|두셨|사용하셨|이루어졌|되었|됐)다는\s*(?:거죠|거예요|거지요|거야|거예)'
    r'|(?:어떻게|어떤\s*식으로|어떤\s*방식으로|무엇으로|뭐로|왜|어디서|어디에|언제|누가|누구를|얼마나|몇|어느\s*정도|어떤|아니면|혹은|또는)'
    r'|(?:인지|는지|던지)'
    r')[.!?？]?\s*$')
# The applicant's own clarification/confirmation/tech-check questions are not
# interview content questions. Speaker identity is unavailable, so these are
# narrow lexical cues; a candidate still requires explicit user confirmation.
_CLARIFY=re.compile(
    r'(?:말씀드려|말씀드린|드려도|보여\s*드려|설명해\s*드려'
    r'|괜찮을까요|괜찮겠습니까|해도\s*될까요'
    r'|질문(?:의|을|이|은|에)'
    r'|답변(?:을|이|은|에)?\s*드(?:린|려)'
    r'|제대로\s*(?:파악|이해)'
    r'|마이크\s*(?:소리|음성|잘|끊|작|들리|테스트)'
    r'|(?:마이크|소리|목소리|잘|안|못|작게|끊).{0,16}들리'
    r'|화면(?:이|을|은)?\s*(?:잘\s*)?보이'
    r'|화면\s*공유(?:가|는|를|로)?\s*(?:잘\s*)?(?:보이|가능|괜찮|될까|드려|보여)'
    r')')

# Only the terminal clause supplies evidence. Earlier questions quoted before
# an answer must not turn that answer into a candidate. Keep the original span
# in the candidate; this view is for rule matching, not transcript rewriting.
_CLAUSE_BOUNDARY=re.compile(r'[.!?？]+\s*|(?:[가-힣]니다|했어요|거든요|네요)\s+')
_WH=re.compile(r'(?<![가-힣])(?:어떻게|어떤|어느|어디|언제|누가|누구|무엇|뭐|왜|얼마나|몇|어땠)')
_INDIRECT=re.compile(
    r'(?:인지|는지|을지|였는지|[그이저]런지)(?:가|를)?\s*'
    r'(?:(?:좀|조금|더|자세히|구체적으로|정확히)\s*)*'
    r'(?:궁금(?:합니다|해요|하네요|한데요|하지요|해졌어요)'
    r'|(?:여쭙고|여쭤보고|듣고|알고)\s*싶(?:어요|습니다|었습니다|네요|은데요)'
    r'|여쭤\s*봐도\s*될지\s*모르겠네요)'
    r'[.!?？]?\s*$')
_NOMINAL_QUESTION=re.compile(
    r'(?:던|신|한|된|온|인|는)\s*(?:건가(?:요)?|건지(?:요)?|거죠|거지(?:요)?|거겠죠|거였나(?:요)?)'
    r'[.!?？]?\s*$')
_REPORTED_TAIL=re.compile(r'(?:다는\s*말씀이고|(?:던|온)\s*거(?:였고|고))[.!?？]?\s*$')
_TOPIC_TAIL=re.compile(r'[가-힣]+(?:은|는)요[.!?？]?\s*$')
_COLLOQUIAL=re.compile(
    r'(?<![가-힣])(?:어떻게|어디[가-힣]*|언제|누가|누구[가-힣]*|무엇[가-힣]*|뭐[가-힣]*|왜|얼마나|어땠)'
    r'(?:\s+[가-힣]+){0,2}어요[.!?？]?\s*$')
_EMBEDDED=re.compile(r'(?:는지|인지|을지|[그이저]런지|다고|라고|냐고|다는|라는)\s')
_SELF_ANSWER=re.compile(r'(?:^|\s)(?:저는|제가|저희는|저희가|나는|내가|우리는|우리가|혼잣말)(?:요)?(?:\s|$)')
_ALONE=re.compile(r'(?:^|\s)혼자(?:요)?(?:\s|$)')
_ALONE_HONORIFIC=re.compile(r'(?:셨|시(?:는지|던지|나요|죠|지요|고요|는데요|겠어요))')
_INDEFINITE=re.compile(r'(?:든(?:지)?|이나|(?:에|서|에게|한테|에서)나)')
_INDEFINITE_TIME=re.compile(r'\s*한\s*번(?:만|쯤|도|씩|은|이라도){0,2}(?=\s|$)')
_SEYO_WH=re.compile(r'(?<![가-힣])(?:어떻게|어떤|어느|어디|언제|누가|누구|무엇|무슨|뭘|뭐|왜|얼마나|몇)')
_SEYO_DIRECT_WH=frozenset(('어떻게','왜','얼마나','몇','어떤','어느','무슨'))
_SEYO_CASE=re.compile(r'(?:에게|한테|에서|으로|이랑|부터|까지|께|서|로|와|과|랑|를|을|가|이|의|에)(?:는|도|만)?')
_SEYO_SOFTENER=re.compile(r'\s*(?:좀|한\s*번)(?:만|쯤|도|씩|은|이라도){0,2}(?=\s|$)')
_SUBORDINATE_END=re.compile(r'(?<=[가-힣])(?:면|거든|더라도|는데|니까|든지|든)(?=\s|[,，]|$)')
_TIME_CLAUSE=re.compile(r'([가-힣])\s+때(?:에|는|도|마다|부터|까지)?(?=\s|[,，]|$)')
_KOREAN_WORD=re.compile(r'[가-힣]+')
_SEYO_PREDICATE=re.compile(r'[가-힣]+세요')
_SEYO_NOMINAL=re.compile(r'[가-힣]+\s+이세요')
_HONORIFIC=re.compile(r'(?:셨|시는|신\s*거(?:죠|지요|였고)$)')
_NOMINAL_CONFIRMATION=re.compile(r'(?:거죠|거지요|거였고)$')
_DISCOURSE_TAIL=re.compile(r'(?:^|\s)(?:그때|지금|처음(?:에)?|나중(?:에)?|사실|원래|어차피|결국)(?:은|는)요$')
_CONTINUATION_START=re.compile(r'^\s*(?:그럼|그러면)(?=\s|[,，]|$)')
_NONQUESTION_END=re.compile(r'(?:그러니까요|기억이\s*안\s*나요)$')
_JYO=re.compile(r'(?:죠|지요)$')
_HONORIFIC_PAST_JYO=re.compile(r'셨(?:죠|지요)$')
_JYO_STATEMENT=re.compile(r'(?:그렇|맞|물론이|편이|이겠)(?:죠|지요)$')
_JYO_WH_BOUNDARY=re.compile(r'어요(?:\s+|[,，]\s*)')
_POLITE_BOUNDARY=re.compile(r'(?:요|죠)(?:\s+|[,，]\s*)')
_SEYO=re.compile(r'세요$')
_SEYO_PROHIBITION=re.compile(r'지\s*마세요$')
_ANY_SUGGESTION=re.compile(r'(?<![가-힣])아무(?:거나|\s*데나)')
_RESTATEMENT_END=re.compile(r'(?:다는|라는)\s*(?:거죠|말씀이(?:시)?죠)$')
_HONORIFIC_RESTATEMENT=re.compile(r'셨다는\s*(?:거죠|말씀이(?:시)?죠)$')
_OWN_SPEECH=re.compile(r'(?:^|\s)제\s*말(?:씀)?은')


def _has_wh(clause):
    for match in _WH.finditer(clause):
        if match.group()=='언제' and _INDEFINITE_TIME.match(clause,match.end()):continue
        tail=re.match(r'[가-힣]*',clause[match.end():]).group()
        if match.group() in ('누구','어디','언제') and tail.startswith('나'):continue
        if _INDEFINITE.search(tail):continue
        return True
    return False


def _has_seyo_wh(clause):
    # Only a WH after the final subordinate clause can justify this predicate.
    cutoff=0
    for match in _SUBORDINATE_END.finditer(clause):cutoff=match.end()
    for match in _TIME_CLAUSE.finditer(clause):
        if (ord(match[1])-0xAC00)%28==8:  # Hangul final consonant ㄹ, including 을.
            cutoff=max(cutoff,match.end())
    for match in _SEYO_WH.finditer(clause):
        if match.start()<cutoff:continue
        word=_KOREAN_WORD.match(clause,match.start())
        following=clause[word.end():]
        if _SEYO_SOFTENER.match(following):continue
        if match[0] in _SEYO_DIRECT_WH:return True
        suffix=clause[match.end():word.end()]
        if _SEYO_CASE.fullmatch(suffix) or word[0] in ('누가','뭘'):return True
        # Ambiguous bare WH must touch the last predicate, or a split copula.
        # No adverb/numeral vocabulary is needed; extra words simply do not fit.
        if not suffix and (_SEYO_PREDICATE.fullmatch(following.strip())
                or _SEYO_NOMINAL.fullmatch(following.strip())):return True
    return False


def _extended_reason(clause):
    # First-person answers/reflective thoughts are ambiguous without a speaker
    # signal. Prefer a miss over proposing them as interview questions.
    if _SELF_ANSWER.search(clause):return None
    if _ALONE.search(clause):
        last=_POLITE_BOUNDARY.split(clause)[-1]
        wh=_has_seyo_wh(last) if _SEYO.search(last) else _has_wh(last)
        # A plain indirect curiosity remains reflective speech, even with WH.
        if (not _ALONE_HONORIFIC.search(last) and
                (not wh or _INDIRECT.search(last) or _EMBEDDED.search(last))):return None
    if _HONORIFIC_RESTATEMENT.search(clause):return 'honorific_restatement'
    if _SEYO.search(clause):
        last=_POLITE_BOUNDARY.split(clause)[-1]
        if _has_seyo_wh(last) and not _EMBEDDED.search(last):return 'honorific_wh_question'
    if _INDIRECT.search(clause) and (_has_wh(clause) or re.search(r'(?:셨|시는|하신|계신)',clause)):
        return 'indirect_question'
    if _NOMINAL_QUESTION.search(clause) or _REPORTED_TAIL.search(clause):
        # Plain confirmation tails also occur in answers. Keep direct 건가/건지
        # questions and the other existing tails; narrow only these confirmations.
        if (not _NOMINAL_CONFIRMATION.search(clause)
                or _HONORIFIC.search(clause) or _has_wh(clause)):
            return 'nominal_question_ending'
    colloquial=_COLLOQUIAL.search(clause)
    if (_TOPIC_TAIL.search(clause)
            and (not _DISCOURSE_TAIL.search(clause) or _CONTINUATION_START.match(clause))
            or colloquial and _has_wh(colloquial.group()) and not _EMBEDDED.search(colloquial.group())):
        return 'followup_question'
    # A WH in an earlier ~어요/~겠어요 predicate cannot justify a plain ~죠.
    # This narrower view applies only here, not to the other question rules.
    if (_JYO.search(clause) and not _JYO_STATEMENT.search(clause)
            and not _EMBEDDED.search(clause)
            and (_has_wh(_JYO_WH_BOUNDARY.split(clause)[-1]) or _HONORIFIC_PAST_JYO.search(clause))):
        return 'confirmation_question'
    return None


@dataclass(frozen=True)
class QuestionCandidate:
    segment_id: str
    source_revision: int
    start: int
    end: int
    text: str = field(repr=False)
    reason: str
    confirmation_required: bool = True
    rule_version: str = RULE_VERSION


@dataclass(frozen=True)
class QuestionDetection:
    status: str
    code: str
    candidate: QuestionCandidate | None = field(default=None,repr=False)


def detect_final_question(event):
    if (type(event) is not TranscriptEvent or not identifier(event.segment_id,64)
            or type(event.revision) is not int or not 1<=event.revision<=2**31-1
            or type(event.is_final) is not bool or not bounded_text(event.text,2000)):
        return QuestionDetection('hold','invalid_transcript_candidate_input')
    if not event.is_final:return QuestionDetection('ignored','final_transcript_required')
    if len(event.text)>1000:return QuestionDetection('hold','question_candidate_too_long')
    text=event.text
    # Remove terminal punctuation only from the matching view, so it doesn't
    # produce an empty final clause. Question-mark evidence remains in text.
    clause=_CLAUSE_BOUNDARY.split(text.rstrip().rstrip('.!?？'))[-1].rstrip()
    if _CLARIFY.search(clause) or _NONQUESTION_END.search(clause):return QuestionDetection('not_detected','no_rule_match')
    if _RESTATEMENT_END.search(clause) and (not _HONORIFIC_RESTATEMENT.search(clause) or _OWN_SPEECH.search(clause)):
        return QuestionDetection('not_detected','no_rule_match')
    if _SEYO.search(clause):
        last=_POLITE_BOUNDARY.split(clause)[-1]
        # Keep existing explicit interview requests, but reject indefinite
        # invitations and prohibitions even when a request verb is present.
        if (_SEYO_PROHIBITION.search(last) or not _has_wh(last) and
                (_WH.search(last) or _ANY_SUGGESTION.search(last))):
            return QuestionDetection('not_detected','no_rule_match')
    reason=('terminal_question_mark' if re.search(r'[?？]\s*$',text) else
            'korean_question_ending' if _ENDING.search(text) else
            'explicit_request' if _REQUEST.search(text) else
            'blurred_question_ending' if _BLURRED.search(text) else _extended_reason(clause))
    if reason is None:return QuestionDetection('not_detected','no_rule_match')
    return QuestionDetection('candidate','user_confirmation_required',
        QuestionCandidate(event.segment_id,event.revision,0,len(text),text,reason))


def apply_question_candidate(flow,event,candidate,*,expected_revision=None):
    """Trusted caller proposes only. Never confirms, selects, resumes or calls AI.

    Caller must supply its current final event; no live transcript repository is
    implemented here. Event/quote equality is not source authentication.
    """
    if (type(flow) is not ExperienceInterview or type(candidate) is not QuestionCandidate
            or candidate.confirmation_required is not True or detect_final_question(event).candidate!=candidate):
        raise InterviewDenied('question_candidate_source_mismatch')
    return flow.set_question(candidate.text,expected_revision=expected_revision)
