"""Inert review-card payload codec. NEVER an export permit or source-truth proof.

A future publisher must reproject the original owned draft under current workflow,
RESULTS/local body policy/cancellation fences. Do not accept a wire-decoded card
as an owned workflow result. Text remains untrusted plain text, not instructions.
"""
from dataclasses import fields
import json
import re
from .presentation_cards import PresentationQuestionCard,TranscriptCardEvidence,ReferenceCardEvidence
from .interview_cards import InterviewDirectionCard,ExperienceDirectionCard,InterviewFactCard
from ..providers.contracts import Identity,bounded_text
from ..domain.engines import identifier
from ..domain.experiences import STARSection
from ..domain.interview_metrics import valid_metric_units
from .docx_reference import DocxReferenceOrigin,DocxReferenceSpan,origin_from_wire
from .pptx_reference import PptxReferenceOrigin,PptxReferenceSpan,pptx_origin_from_wire
from .pdf_reference import PdfReferenceOrigin,PdfReferenceSpan,pdf_origin_from_wire

MAX_BYTES=65536
MAX_DEPTH=8
MAX_NODES=2048
MAX_DOCX_NODES=16384
TYPES=(Identity,PresentationQuestionCard,TranscriptCardEvidence,ReferenceCardEvidence,
       InterviewDirectionCard,ExperienceDirectionCard,InterviewFactCard,DocxReferenceOrigin,DocxReferenceSpan,
       PptxReferenceOrigin,PptxReferenceSpan,PdfReferenceOrigin,PdfReferenceSpan)

class ReviewWireDenied(ValueError):
    def __init__(self):super().__init__('invalid_review_card_wire')

def _need(value):
    if not value:raise ReviewWireDenied()
def _keys(row,names):_need(type(row) is dict and set(row)==set(names))
def _integer(value,minimum=0):_need(type(value) is int and minimum<=value<=2**63-1)
def _text(value,limit):_need(bounded_text(value,limit))
def _id(value,limit=128):_need(identifier(value,limit))
def _digest(value):_need(type(value) is str and re.fullmatch('[0-9a-f]{64}',value) is not None)
def _rows(value,minimum,maximum):_need(type(value) is list and minimum<=len(value)<=maximum)
def _span(row,text_key='quote'):
    _need(row['offset_unit']=='unicode_codepoint');_integer(row['start_char']);_integer(row['end_char'],1)
    _need(row['end_char']-row['start_char']==len(row[text_key]))
def _tree(value,counter,depth=0,encoding=False,extended=False):
    counter[0]+=1;_need(counter[0]<=(MAX_DOCX_NODES if extended else MAX_NODES) and depth<=MAX_DEPTH)
    if type(value) is STARSection:return value.value
    if type(value) in (str,int,bool) or value is None:
        if type(value) is str:_need(len(value)<=2000);value.encode('utf-8')
        if type(value) is int:_need(-2**63<=value<=2**63-1)
        return value
    if encoding and type(value) in TYPES:
        return {f.name:_tree(getattr(value,f.name),counter,depth+1,True,extended) for f in fields(value)
            if not (type(value) is ReferenceCardEvidence and f.name in ('docx_origin','title','pptx_origin','pdf_origin') and getattr(value,f.name) is None)
            and not (type(value) is InterviewDirectionCard and f.name=='unregistered_metric_units' and not getattr(value,f.name))}
    if type(value) is dict and not encoding:
        _need(len(value)<=32)
        for k,v in value.items():_tree(k,counter,depth+1,extended=extended);_tree(v,counter,depth+1,extended=extended)
        return value
    if type(value) is list and not encoding or type(value) is tuple and encoding:
        _need(len(value)<=(400 if extended else 32));return [_tree(v,counter,depth+1,encoding,extended) for v in value]
    raise ReviewWireDenied()

def _presentation(card,version=1):
    _keys(card,('text','difficulty','transcript_evidence','reference_evidence','limitations','warnings','review_required','review_notice','render_mode'))
    _text(card['text'],600);_need(card['difficulty'] in ('easy','medium','hard'))
    _rows(card['transcript_evidence'],1,4);_rows(card['reference_evidence'],0,4)
    seen=set();ambiguous=False
    for row in card['transcript_evidence']:
        _keys(row,('source_id','segment_id','revision','quote','start_char','end_char','segment_start_sample','segment_end_sample',
                   'quote_position_ambiguous','offset_unit','origin'))
        _id(row['source_id']);_id(row['segment_id']);_integer(row['revision'],1);_text(row['quote'],400)
        _need(type(row['quote_position_ambiguous']) is bool and row['offset_unit']=='unicode_codepoint'
              and row['origin'] in (('manual_confirmed','transcript','simulated_stt','android_stt','local_stt') if version in (8,10) else
                  ('manual_confirmed','transcript','simulated_stt','android_stt') if version==7 else
                  ('manual_confirmed','transcript','simulated_stt') if version==6 else ('manual_confirmed','transcript')))
        key=(row['source_id'],row['quote']);_need(key not in seen);seen.add(key)
        if row['quote_position_ambiguous']:
            _need(row['start_char'] is None and row['end_char'] is None);ambiguous=True
        else:_span(row)
        start,end=row['segment_start_sample'],row['segment_end_sample']
        if start is None or end is None:_need(start is None and end is None)
        else:_integer(start);_integer(end,1);_need(end>start)
    refs=set();docx=False;named=False;pptx=False;pdf=False
    for row in card['reference_evidence']:
        names=('source_id','document_id','revision','quote','start_char','end_char','line_start','line_end','content_sha256','offset_unit')
        has_origin=type(row) is dict and 'docx_origin' in row
        has_title=type(row) is dict and 'title' in row
        has_pptx=type(row) is dict and 'pptx_origin' in row
        has_pdf=type(row) is dict and 'pdf_origin' in row
        _keys(row,(*names,*(('docx_origin',) if has_origin and version>=2 else ()),
            *(('title',) if has_title and version>=3 else ()),
            *(('pptx_origin',) if has_pptx and version>=4 else ()),
            *(('pdf_origin',) if has_pdf and version>=5 else ())))
        _need(sum((has_origin,has_pptx,has_pdf))<=1)
        _id(row['source_id']);_id(row['document_id']);_integer(row['revision'],1);_text(row['quote'],400);_span(row)
        _integer(row['line_start'],1);_integer(row['line_end'],1);_need(row['line_end']>=row['line_start']);_digest(row['content_sha256'])
        key=(row['source_id'],row['start_char'],row['end_char']);_need(key not in refs);refs.add(key)
        if has_origin:
            origin_from_wire(row['docx_origin'],row['start_char'],row['end_char'],row['quote']);docx=True
        if has_pptx:
            pptx_origin_from_wire(row['pptx_origin'],row['start_char'],row['end_char'],row['quote'],row['document_id']);pptx=True
        if has_pdf:
            pdf_origin_from_wire(row['pdf_origin'],row['start_char'],row['end_char'],row['quote']);pdf=True
        if has_title:
            from ..domain.materials import MaterialLibrary
            MaterialLibrary._title(row['title']);_need(row['title'] is not None);named=True
    _need((version==1 and not docx and not named and not pptx and not pdf) or (version==2 and docx and not named and not pptx and not pdf)
        or (version==3 and named and not pptx and not pdf) or (version==4 and pptx and not pdf) or (version==5 and pdf)
        or (version==6 and any(row['origin']=='simulated_stt' for row in card['transcript_evidence']))
        or (version==7 and any(row['origin']=='android_stt' for row in card['transcript_evidence']))
        or (version==8 and any(row['origin']=='local_stt' for row in card['transcript_evidence'])) or version==10)
    _need(card['limitations']==([] if refs else ['related_reference_missing']))
    _need(card['warnings']==(['transcript_quote_position_ambiguous'] if ambiguous else [])+
        (['possible_policy_conflict'] if version==10 else []))
    _need(card['review_notice']==PresentationQuestionCard.__dataclass_fields__['review_notice'].default)

def _interview(card,version=1):
    _keys(card,('question_text','question_revision','experiences','review_required','review_notice','render_mode',
        *(('unregistered_metric_units',) if version==9 else ())))
    if version==9:
        units=card['unregistered_metric_units']
        _need(type(units) is list and bool(units) and valid_metric_units(tuple(units)))
    _text(card['question_text'],1000);_integer(card['question_revision'],1);_rows(card['experiences'],1,4)
    seen=set();sections={s.value for s in STARSection}
    for group in card['experiences']:
        _keys(group,('experience_id','revision','content_sha256','facts','missing_sections'))
        _id(group['experience_id']);_need(group['experience_id'] not in seen);seen.add(group['experience_id'])
        _integer(group['revision'],1);_digest(group['content_sha256']);_rows(group['facts'],1,8)
        used=set();present=set()
        for row in group['facts']:
            _keys(row,('fact_id','section','text','start_char','end_char','tags','offset_unit'))
            _id(row['fact_id']);_need(row['fact_id'] not in used);used.add(row['fact_id'])
            _need(type(row['section']) is str and row['section'] in sections);present.add(row['section'])
            _text(row['text'],400);_span(row,'text');_rows(row['tags'],0,8)
            _need(all(type(tag) is str and re.fullmatch('[a-z][a-z0-9_:-]{0,63}',tag) is not None for tag in row['tags'])
                  and len(set(row['tags']))==len(row['tags']))
        _need('action' in present and type(group['missing_sections']) is list
              and all(type(section) is str for section in group['missing_sections'])
              and len(set(group['missing_sections']))==len(group['missing_sections']) and set(group['missing_sections'])<=sections-present)
    _need(card['review_notice']==InterviewDirectionCard.__dataclass_fields__['review_notice'].default)

def _validate(row):
    _keys(row,('protocol_version','type','mode','identity','card'))
    _need(type(row['protocol_version']) is int and row['protocol_version'] in (1,2,3,4,5,6,7,8,9,10) and row['type']=='review.card')
    i=row['identity'];_keys(i,('session_id','request_id','config_revision','context_revision','epoch'))
    _id(i['session_id'],64);_id(i['request_id'],64)
    for key in ('config_revision','context_revision','epoch'):_integer(i[key],1)
    card=row['card'];_need(type(card) is dict and card.get('review_required') is True and card.get('render_mode')=='plain_text')
    if row['mode']=='presentation':_presentation(card,row['protocol_version'])
    elif row['mode']=='interview':_need(row['protocol_version'] in (1,9));_interview(card,row['protocol_version'])
    else:raise ReviewWireDenied()
    return row

def _pairs(pairs):
    row={}
    for k,v in pairs:_need(k not in row);row[k]=v
    return row
def _number(value):
    _need(len(value)<=20);result=int(value);_need(-2**63<=result<=2**63-1);return result
def _forbidden(value):raise ReviewWireDenied()
def _depth(text):
    depth=0;quoted=False;escape=False
    for c in text:
        if quoted:
            if escape:escape=False
            elif c=='\\':escape=True
            elif c=='"':quoted=False
        elif c=='"':quoted=True
        elif c in '[{':depth+=1;_need(depth<=MAX_DEPTH)
        elif c in ']}':depth-=1;_need(depth>=0)

def encode_review_card(card):
    try:
        _need(type(card) in (PresentationQuestionCard,InterviewDirectionCard))
        if type(card) is InterviewDirectionCard:_need(valid_metric_units(card.unregistered_metric_units))
        version=(10 if type(card) is PresentationQuestionCard and 'possible_policy_conflict' in card.warnings else
            9 if type(card) is InterviewDirectionCard and card.unregistered_metric_units else
            8 if type(card) is PresentationQuestionCard and any(e.origin=='local_stt' for e in card.transcript_evidence) else
            7 if type(card) is PresentationQuestionCard and any(e.origin=='android_stt' for e in card.transcript_evidence) else
            6 if type(card) is PresentationQuestionCard and any(e.origin=='simulated_stt' for e in card.transcript_evidence) else
            5 if type(card) is PresentationQuestionCard and any(r.pdf_origin is not None for r in card.reference_evidence) else
            4 if type(card) is PresentationQuestionCard and any(r.pptx_origin is not None for r in card.reference_evidence) else
            3 if type(card) is PresentationQuestionCard and any(r.title is not None for r in card.reference_evidence) else
            2 if type(card) is PresentationQuestionCard and any(r.docx_origin is not None for r in card.reference_evidence) else 1)
        plain=_tree(card,[0],encoding=True,extended=version>=2);identity=plain.pop('identity')
        row=dict(protocol_version=version,type='review.card',mode='presentation' if type(card) is PresentationQuestionCard else 'interview',
                 identity=identity,card=plain)
        _validate(row);wire=json.dumps(row,separators=(',',':'),sort_keys=True,ensure_ascii=False,allow_nan=False).encode('utf-8')
        _need(len(wire)<=MAX_BYTES);decode_review_card(wire);return wire
    except Exception:raise ReviewWireDenied() from None

def decode_review_card(wire):
    try:
        _need(type(wire) is bytes and 0<len(wire)<=MAX_BYTES);text=wire.decode('utf-8');_depth(text)
        row=json.loads(text,object_pairs_hook=_pairs,parse_int=_number,parse_float=_forbidden,parse_constant=_forbidden)
        _tree(row,[0],extended=type(row) is dict and type(row.get('protocol_version')) is int and row['protocol_version'] in (2,3,4,5,6,7,8,9,10));return _validate(row)
    except Exception:raise ReviewWireDenied() from None
