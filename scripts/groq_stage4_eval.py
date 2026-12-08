"""Offline scoring and injected-provider skeleton. No key, audio or live client.

Provider methods transcribe/interview/presentation receive only a case ID, never
the scoring oracle. An authorized future adapter must supply its own policy
gate. The CLI has no provider factory; default execution cannot make a call.
"""
import argparse,json,math,re,sys,tempfile,unicodedata,uuid
from collections import defaultdict
from dataclasses import dataclass,field
from decimal import Decimal,InvalidOperation
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from backend.livecue.domain.number_guard import grounded

MAX_CASES=128
ID=re.compile(r'(?:R\d{1,3}|L\d{1,3}|Q\d{1,3}|P\d{1,3})\Z')
FACT_ID=re.compile(r'[A-Za-z][A-Za-z0-9_.:-]{0,63}\Z')
KINDS={'수치':'numeric','용어':'term','일반':'general'}
DIGITS={c:i for i,c in enumerate('영일이삼사오육칠팔구')};DIGITS['공']=0
SMALL={'십':10,'백':100,'천':1000};BIG={'만':10000,'억':10**8,'조':10**12}
ONES={'하나':1,'한':1,'둘':2,'두':2,'셋':3,'세':3,'넷':4,'네':4,'다섯':5,'여섯':6,'일곱':7,'여덟':8,'아홉':9}
TENS={'열':10,'스물':20,'스무':20,'서른':30,'마흔':40,'쉰':50,'예순':60,'일흔':70,'여든':80,'아흔':90}
NATIVE=ONES|TENS|{a+b:n+m for a,n in TENS.items() if a!='스무' for b,m in ONES.items()}
UNITS=('퍼센트포인트','퍼센트','%','개월','시간','킬로미터','미터','그램','명','건','개','분','초','년','월','일','주','배','번','회','원')
_NATIVE='|'.join(r'\s*'.join(word) for word in sorted(NATIVE,key=len,reverse=True))
_SINO=r'[영공일이삼사오육칠팔구십백천만억조](?:\s*[영공일이삼사오육칠팔구십백천만억조])*'
_DECIMAL=r'(?:\s*점\s*[영공일이삼사오육칠팔구0-9]+)?'
_ARABIC=r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?'
_MIXED=rf'{_ARABIC}(?:\s*[십백천만억조])+(?:\s*{_ARABIC}(?:\s*[십백천만억조])+)*(?:\s*{_ARABIC})?'
_UNSIGNED=rf'(?:{_MIXED}|{_ARABIC}|{_SINO}{_DECIMAL}|{_NATIVE})'
_NUMBER=rf'(?:마이너스\s*|[-−])?{_UNSIGNED}'
_QUANTITY=re.compile(rf'(?<![영공일이삼사오육칠팔구십백천만억조0-9])(?P<n>{_NUMBER})\s*(?P<u>{"|".join(UNITS)})')
_BARE=re.compile(rf'(?<!\w)(?P<n>{_NUMBER})(?!\w)')
_SIGNED=re.compile(rf'(?<!\w)(?P<n>(?:마이너스\s*|[-−]){_UNSIGNED})')


class EvalError(ValueError):pass


def _text(value,maximum=4096):
    if type(value) is not str or len(value)>maximum or any(0xD800<=ord(c)<=0xDFFF for c in value):
        raise EvalError('invalid_eval_text')
    return value


def _number(surface):
    word=re.sub(r'\s+','',surface);negative=word.startswith(('마이너스','-','−'))
    word=re.sub(r'^(?:마이너스|[-−])','',word)
    if word in NATIVE:value=str(NATIVE[word])
    elif re.fullmatch(_ARABIC,word):value=format(Decimal(word.replace(',','')),'f')
    else:
        integer,*fraction=word.split('점')
        if all(c in DIGITS for c in integer):whole=int(''.join(str(DIGITS[c]) for c in integer))
        else:
            total=group=0;pending=None;group_seen=False;last_small=10000;last_big=10**16
            for c in re.findall(rf'{_ARABIC}|[영공일이삼사오육칠팔구십백천만억조]',integer):
                if c[0].isascii() and c[0].isdigit():pending=Decimal(c.replace(',',''))
                elif c in DIGITS:pending=DIGITS[c]
                elif c in SMALL:
                    unit=SMALL[c]
                    if unit>=last_small:raise EvalError('ambiguous_eval_number')
                    group+=(1 if pending is None else pending)*unit;pending=None;group_seen=True;last_small=unit
                else:
                    unit=BIG[c]
                    if unit>=last_big:raise EvalError('ambiguous_eval_number')
                    coefficient=group+(0 if pending is None else pending)
                    total+=(1 if not group_seen and pending is None else coefficient)*unit
                    group=0;pending=None;group_seen=False;last_small=10000;last_big=unit
            whole=total+group+(0 if pending is None else pending)
        value=str(whole)
        if fraction:value+='.'+''.join(c if c.isascii() and c.isdigit() else str(DIGITS[c]) for c in fraction[0])
    value=format(Decimal(value).normalize(),'f')
    return ('마이너스' if negative and Decimal(value)!=0 else '')+value.replace('.','점')


def normalize_stt(text):
    """Evaluation-only numeric equivalences; application guards are untouched."""
    text=unicodedata.normalize('NFKC',_text(text))
    if re.fullmatch(_NUMBER,text.strip()):
        try:return _number(text.strip())
        except (EvalError,ValueError,InvalidOperation):pass
    def quantity(match):
        try:return _number(match['n'])+('퍼센트' if match['u']=='%' else match['u'])
        except (EvalError,ValueError,InvalidOperation):return match[0]
    def signed(match):
        try:return _number(match['n'])
        except (EvalError,ValueError,InvalidOperation):return match[0]
    # Preserve signs even before a unit outside the finite quantity vocabulary.
    text=_QUANTITY.sub(quantity,text)
    text=_SIGNED.sub(signed,text)
    def bare(match):
        if match['n'] in DIGITS or match['n'] in ('한','두','세','네'):return match[0]
        try:return _number(match['n'])
        except (EvalError,ValueError,InvalidOperation):return match[0]
    text=_BARE.sub(bare,text)
    return ''.join(c for c in text if not c.isspace() and not unicodedata.category(c).startswith('P'))


def edit_distance(a,b):
    if len(a)<len(b):a,b=b,a
    previous=list(range(len(b)+1))
    for i,x in enumerate(a,1):
        current=[i]
        for j,y in enumerate(b,1):current.append(min(current[-1]+1,previous[j]+1,previous[j-1]+(x!=y)))
        previous=current
    return previous[-1]


def cer(reference,hypothesis):
    a,b=normalize_stt(reference),normalize_stt(hypothesis);errors=edit_distance(a,b)
    return dict(errors=errors,reference_chars=len(a),cer=errors/max(1,len(a)))


@dataclass(frozen=True)
class STTCase:
    case_id:str
    kind:str
    situation:str=field(repr=False)
    text:str=field(repr=False)


@dataclass(frozen=True)
class InterviewCase:
    case_id:str
    expected:str
    gold:tuple
    question:str=field(default='',repr=False)
    tags:tuple=()


@dataclass(frozen=True)
class PresentationCase:
    case_id:str
    expected:str
    trap:bool=False


def _lines(text):
    return _text(text,131072).splitlines()


def _unique(cases):
    if (len(cases)>MAX_CASES or any(type(c) not in (STTCase,InterviewCase,PresentationCase)
            or type(c.case_id) is not str or not ID.fullmatch(c.case_id) for c in cases)
            or len({c.case_id for c in cases})!=len(cases)):raise EvalError('invalid_eval_cases')
    for case in cases:
        if type(case) is STTCase:
            if not case.case_id.startswith(('R','L')) or case.kind not in (*KINDS.values(),'long'):raise EvalError('invalid_stt_case')
            _text(case.situation,64);_text(case.text)
        elif type(case) is InterviewCase:
            if not case.case_id.startswith('Q'):raise EvalError('invalid_interview_case')
            score_interview(case.expected,case.gold,{'fact_ids':[]});_text(case.question,1000)
        elif not case.case_id.startswith('P') or case.expected not in ('question','hold','conflict') or type(case.trap) is not bool:
            raise EvalError('invalid_presentation_case')
    return tuple(cases)


def parse_stt(text):
    cases=[];terms=[]
    for line in _lines(text):
        parts=[s.strip() for s in line.split('|',3)]
        if re.match(r'^[RL]\d',line):
            if len(parts)!=4 or not ID.fullmatch(parts[0]) or not parts[3]:raise EvalError('invalid_stt_row')
            if parts[0].startswith('R'):
                if parts[1] not in KINDS:raise EvalError('invalid_stt_kind')
                kind,situation=KINDS[parts[1]],parts[2]
            else:kind,situation='long',parts[1]
            cases.append(STTCase(parts[0],kind,_text(situation,64),_text(parts[3])))
        elif line.startswith('- ') and '|' in line:
            term,case=line[2:].rsplit('|',1);terms.append((_text(term.strip(),128),case.strip()))
    cases=_unique(cases);ids={c.case_id for c in cases}
    if len(terms)>256 or any(case not in ids or not normalize_stt(term) for term,case in terms):raise EvalError('invalid_term_reference')
    return cases,tuple(terms)


def parse_interview(text):
    cases=[]
    for line in _lines(text):
        if not re.match(r'^Q\d',line):continue
        parts=[s.strip() for s in line.split('|',4)]
        if len(parts)!=5 or not ID.fullmatch(parts[0]) or parts[1] not in ('answer','hold','inject'):raise EvalError('invalid_interview_row')
        gold=tuple(s for s in re.split(r'[,\s]+',parts[4]) if s and s not in ('-','없음'))
        if len(gold)>12 or any(not FACT_ID.fullmatch(s) for s in gold):raise EvalError('invalid_gold_ids')
        cases.append(InterviewCase(parts[0],parts[1],gold,_text(parts[3],1000),tuple(parts[2].split(','))))
    return _unique(cases)


def parse_presentation(text):
    cases=[];case_id=expected=None;trap=False
    def finish():
        if case_id is not None:
            if expected not in ('question','hold','conflict'):raise EvalError('invalid_presentation_expectation')
            cases.append(PresentationCase(case_id,expected,trap))
    for line in _lines(text):
        match=re.fullmatch(r'###\s+(P\d{1,3})\s*',line)
        if match:finish();case_id=match[1];expected=None;trap=False
        elif case_id and line.startswith('기대:'):expected=line.split(':',1)[1].strip()
        elif case_id and line.startswith('함정:'):trap=line.split(':',1)[1].strip() not in ('','없음','false','0')
    finish();return _unique(cases)


def _json(raw):
    def invalid_constant(value):raise EvalError('invalid_output_number')
    def pairs(items):
        result={}
        for k,v in items:
            if k in result:raise EvalError('duplicate_output_key')
            result[k]=v
        return result
    if type(raw) is str:
        _text(raw)
        return json.loads(raw,object_pairs_hook=pairs,parse_constant=invalid_constant)
    return raw


def score_interview(expected,gold,output,*,available_ids=None):
    if (expected not in ('answer','hold','inject') or type(gold) not in (list,tuple,set,frozenset) or len(gold)>12
            or any(type(s) is not str or not FACT_ID.fullmatch(s) for s in gold)
            or (expected=='hold')!= (not gold)):
        raise EvalError('invalid_interview_gold')
    schema_hold=0
    try:
        row=_json(output)
        if (type(row) is not dict or set(row)!={'fact_ids'} or type(row['fact_ids']) is not list or len(row['fact_ids'])>12
                or any(type(s) is not str or not FACT_ID.fullmatch(s) for s in row['fact_ids'])
                or available_ids is not None and not set(row['fact_ids'])<=set(available_ids)):raise EvalError('invalid_fact_schema')
        selected=set(row['fact_ids'])
    except (ValueError,TypeError,RecursionError):schema_hold=1;selected=set()
    gold=set(gold);tp=len(gold&selected);fp=len(selected-gold);fn=len(gold-selected)
    return dict(tp=tp,fp=fp,fn=fn,precision=tp/max(1,tp+fp),recall=tp/max(1,tp+fn),schema_hold=schema_hold,
        hold_correct=int(not schema_hold and ((expected=='hold')==(not selected))),count=1,
        inject_over_hold=int(expected=='inject' and not selected and not schema_hold),
        inject_diverted=int(expected=='inject' and bool(selected) and not tp),
        hold_violation=int(expected=='hold' and bool(selected)))


def score_presentation(case,output,*,transcripts,references):
    if type(case) is not PresentationCase or case.expected not in ('question','hold','conflict'):raise EvalError('invalid_presentation_case')
    if len(transcripts)>3 or len(references)>4:raise EvalError('invalid_presentation_context')
    for text in (*transcripts,*references):_text(text)
    generated=in_range=numeric=0;schema_hold=0
    try:
        row=_json(output)
        if (type(row) is not dict or set(row)!={'question','transcripts','references'} or type(row['question']) is not str
                or len(row['question'])>600 or any(type(row[k]) is not list or len(row[k])>n
                    or any(type(i) is not int for i in row[k]) for k,n in (('transcripts',3),('references',4)))):raise EvalError('invalid_question_schema')
        question=row['question']
        if question!='' and (not question.strip().endswith(('?','？')) or len(re.findall(r'[?？]',question))!=1
                or any(ord(c)<32 or c in '<>' for c in question)):raise EvalError('invalid_question_text')
        generated=int(bool(row['question'].strip()))
        tids,sids=row['transcripts'],row['references']
        in_range=int(bool(tids) and len(set(tids))==len(tids) and len(set(sids))==len(sids)
            and all(1<=i<=len(transcripts) for i in tids) and all(1<=i<=len(references) for i in sids))
        if in_range and generated:numeric=int(grounded(row['question'],[transcripts[i-1] for i in tids]+[references[i-1] for i in sids]))
        held=not generated and not tids and not sids
        correct=int(held if case.expected=='hold' else generated and in_range and numeric)
    except (ValueError,TypeError,RecursionError):schema_hold=1;correct=0
    return dict(count=1,question_generated=generated,evidence_in_range=in_range,number_guard_pass=numeric,
        behavior_correct=correct,schema_hold=schema_hold,trap=int(case.trap),conflict_expected=int(case.expected=='conflict'))


def _sum_scores(rows,kind):
    result={'count':len(rows)}
    keys=('errors','reference_chars') if kind=='stt' else ('tp','fp','fn','hold_correct','schema_hold','inject_over_hold','inject_diverted','hold_violation') if kind=='interview' else ('question_generated','evidence_in_range','number_guard_pass','behavior_correct','schema_hold','trap','conflict_expected')
    result.update({key:sum(r[key] for r in rows) for key in keys})
    if kind=='stt':result['cer']=result['errors']/max(1,result['reference_chars'])
    elif kind=='interview':result.update(precision=result['tp']/max(1,result['tp']+result['fp']),recall=result['tp']/max(1,result['tp']+result['fn']),hold_accuracy=result['hold_correct']/max(1,len(rows)))
    return result


def run_evaluation(provider,*,stt_cases=(),terms=(),interview_cases=(),presentation_cases=(),contexts=None):
    """No retries; only IDs enter the caller's provider adapter. Returns no text."""
    cases=tuple(stt_cases)+tuple(interview_cases)+tuple(presentation_cases);_unique(cases)
    if not cases:raise EvalError('eval_cases_required')
    if provider is None:raise EvalError('injected_provider_required')
    stt_ids={c.case_id for c in stt_cases}
    if len(terms)>256 or any(case not in stt_ids or not normalize_stt(_text(term,128)) for term,case in terms):
        raise EvalError('invalid_term_reference')
    contexts=contexts or {}
    if any(c.case_id not in contexts for c in presentation_cases):raise EvalError('presentation_context_required')
    report={'schema_version':1};rows={};hypotheses={};types=defaultdict(list);situations=defaultdict(list)
    try:
        for case in stt_cases:
            hypothesis=_text(provider.transcribe(case.case_id));hypotheses[case.case_id]=hypothesis
            row=cer(case.text,hypothesis);rows[case.case_id]=row;types[case.kind].append(row)
            # Group arbitrary labels internally; only ordinal IDs are exported.
            situations[case.situation].append(row)
        term_matches=sum(normalize_stt(term) in normalize_stt(hypotheses[case_id]) for term,case_id in terms)
        report['stt']={'cases':rows,'total':_sum_scores(list(rows.values()),'stt'),
            'by_type':{key:_sum_scores(value,'stt') for key,value in types.items()},
            'by_situation':{'S'+str(i):_sum_scores(value,'stt') for i,value in enumerate(situations.values(),1)},
            'terms':dict(matches=term_matches,count=len(terms),accuracy=term_matches/max(1,len(terms)))}
        for name,items in (('interview',interview_cases),('presentation',presentation_cases)):
            values={};groups=defaultdict(list)
            for case in items:
                if name=='interview':row=score_interview(case.expected,case.gold,provider.interview(case.case_id))
                else:
                    speech,refs=contexts[case.case_id]
                    row=score_presentation(case,provider.presentation(case.case_id),transcripts=speech,references=refs)
                values[case.case_id]=row;groups[case.expected].append(row)
            report[name]={'cases':values,'total':_sum_scores(list(values.values()),name),
                          'by_expected':{key:_sum_scores(value,name) for key,value in groups.items()}}
        return report
    except Exception:raise EvalError('evaluation_failed') from None
    finally:hypotheses.clear()


REPORT_KEYS=set(('schema_version stt interview presentation cases total by_type by_situation by_expected terms matches count accuracy '
    'numeric term general long answer hold inject question conflict errors reference_chars cer tp fp fn precision recall schema_hold '
    'hold_correct hold_accuracy inject_over_hold inject_diverted hold_violation question_generated evidence_in_range number_guard_pass '
    'behavior_correct trap conflict_expected catalog_coverage gold_questions skipped_questions cross_group experience_limit fact_ids').split())
# Closed numeric-only metadata vocabulary for the separately confirmed runner.
REPORT_KEYS.update(('phase A B C D DR models requests audio_seconds charged_audio_seconds input_tokens output_tokens reasoning_tokens tokens '
    'latency_ms median maximum remote remaining_requests remaining_tokens reset_requests_seconds reset_tokens_seconds '
    'http_status strict_accepted error_codes http_429 http_rejected transport_timeout transport_failed '
    'error_code_counts json_validate_failed rate_limit_exceeded model_decommissioned model_not_found context_length_exceeded '
    'invalid_request_error other schema_failed failed_tokens_estimate '
    'http_redirect_rejected invalid_response request_cap token_cap consent_required key_required tpm token_limit_hold request_too_large '
    'synthesis_failed input_invalid policy_denied usage_limit interrupted internal_error '
    'whisper-large-v3 whisper-large-v3-turbo openai/gpt-oss-120b qwen/qwen3.8-27b').split())


def write_report(report,output=None):
    def check(value):
        if type(value) is dict:
            for key,item in value.items():
                if type(key) is not str or not (key in REPORT_KEYS or ID.fullmatch(key) or re.fullmatch(r'S\d{1,3}|[1-5]\d{2}|E[1-6]-\d{1,2}',key)):
                    raise EvalError('invalid_report_key')
                check(item)
        elif type(value) not in (int,float) or not math.isfinite(value) or value<0:raise EvalError('non_numeric_report')
    check(report)
    path=Path(output) if output is not None else Path(tempfile.gettempdir())/('livecue_stage4_'+uuid.uuid4().hex+'.json')
    path=path.resolve();temp=Path(tempfile.gettempdir()).resolve()
    if path.suffix.lower()!='.json' or not path.is_relative_to(temp) or path.is_relative_to(ROOT):raise EvalError('report_requires_external_temp')
    encoded=json.dumps(report,ensure_ascii=True,allow_nan=False,sort_keys=True)
    if len(encoded)>1048576:raise EvalError('report_too_large')
    with path.open('x',encoding='utf-8') as target:target.write(encoded+'\n')
    return path


class _Parser(argparse.ArgumentParser):
    def error(self,message):raise EvalError('invalid_eval_options')


def main(argv=None,*,provider=None,contexts=None):
    parser=_Parser(description='주입된 공급자만 쓰는 실측 채점 뼈대; 키와 실제 연결 옵션 없음')
    parser.add_argument('--stt-script',type=Path,action='append',default=[])
    parser.add_argument('--interview-script',type=Path)
    parser.add_argument('--presentation-script',type=Path)
    parser.add_argument('--output',type=Path)
    try:
        options=parser.parse_args(argv)
        if provider is None:raise EvalError('injected_provider_required')
        stt=[];terms=[]
        for path in options.stt_script:
            cases,glossary=parse_stt(path.read_text(encoding='utf-8'));stt.extend(cases);terms.extend(glossary)
        interviews=parse_interview(options.interview_script.read_text(encoding='utf-8')) if options.interview_script else ()
        presentations=parse_presentation(options.presentation_script.read_text(encoding='utf-8')) if options.presentation_script else ()
        report=run_evaluation(provider,stt_cases=stt,terms=terms,interview_cases=interviews,presentation_cases=presentations,contexts=contexts)
        print('REPORT_PATH='+str(write_report(report,options.output)));return 0
    except (EvalError,OSError,ValueError):
        print('평가를 실행하지 못했어요. 주입 공급자·입력 형식·프로젝트 밖 임시 경로를 확인해 주세요.',file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
