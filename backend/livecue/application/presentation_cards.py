"""Worker-only local card projection; inert plain text, never export authority."""
from dataclasses import dataclass,field
import json

from .material_presentation import MaterialPresentation,transcript_source_id,reference_locator
from ..providers.contracts import Cancellation,Identity,bounded_text
from ..security.device_json import _depth,_pairs,_integer,_forbidden
from .docx_reference import DocxReferenceOrigin
from .pptx_reference import PptxReferenceOrigin,current_reference_origins
from .pdf_reference import PdfReferenceOrigin,current_material_origins


class PresentationCardDenied(ValueError):
    def __init__(self):super().__init__('presentation_card_unavailable')


@dataclass(frozen=True)
class TranscriptCardEvidence:
    source_id:str=field(repr=False)
    segment_id:str=field(repr=False)
    revision:int
    quote:str=field(repr=False)
    start_char:int|None
    end_char:int|None
    segment_start_sample:int|None
    segment_end_sample:int|None
    quote_position_ambiguous:bool
    offset_unit:str='unicode_codepoint'
    origin:str='transcript'


@dataclass(frozen=True)
class ReferenceCardEvidence:
    source_id:str=field(repr=False)
    document_id:str=field(repr=False)
    revision:int
    quote:str=field(repr=False)
    start_char:int
    end_char:int
    line_start:int
    line_end:int
    content_sha256:str=field(repr=False)
    offset_unit:str='unicode_codepoint'
    docx_origin:DocxReferenceOrigin|None=field(default=None,repr=False)
    title:str|None=field(default=None,repr=False)
    pptx_origin:PptxReferenceOrigin|None=field(default=None,repr=False)
    pdf_origin:PdfReferenceOrigin|None=field(default=None,repr=False)


@dataclass(frozen=True)
class PresentationQuestionCard:
    identity:Identity=field(repr=False)
    text:str=field(repr=False)
    difficulty:str
    transcript_evidence:tuple[TranscriptCardEvidence,...]=field(repr=False)
    reference_evidence:tuple[ReferenceCardEvidence,...]=field(repr=False)
    limitations:tuple[str,...]
    warnings:tuple[str,...]
    review_required:bool=True
    review_notice:str='질문 내용과 난이도는 사용자가 검토해야 합니다.'
    render_mode:str='plain_text'


class PresentationCardProjector:
    def __init__(self,workflow):
        if type(workflow) is not MaterialPresentation:raise PresentationCardDenied()
        self._workflow=workflow

    @staticmethod
    def _body(ticket,draft):
        if not bounded_text(draft.body,16384) or len(draft.body.encode('utf-8'))>65536 or draft.review_required is not True:
            raise PresentationCardDenied()
        _depth(draft.body)
        body=json.loads(draft.body,object_pairs_hook=_pairs,parse_int=_integer,parse_float=_forbidden,parse_constant=_forbidden)
        keys={'contract_version','request_id','session_id','config_revision','context_revision','mode','text','difficulty',
            'transcript_evidence','reference_evidence','limitations','review_required','review_reason'}
        i=draft.identity
        conflict=type(body) is dict and type(body.get('contract_version')) is int and body['contract_version']==3
        if conflict:keys.add('possible_policy_conflict')
        if (type(body) is not dict or set(body)!=keys or type(body['contract_version']) is not int or body['contract_version'] not in (2,3)
                or conflict and body['possible_policy_conflict'] is not True
                or type(body['config_revision']) is not int or type(body['context_revision']) is not int
                or (body['request_id'],body['session_id'],body['config_revision'],body['context_revision'])!=
                    (i.request_id,i.session_id,i.config_revision,i.context_revision)
                or body['mode']!='presentation' or type(body['difficulty']) is not str or body['difficulty']!=ticket.difficulty
                or body['difficulty'] not in ('easy','medium','hard') or not bounded_text(body['text'],600)
                or body['review_required'] is not True or not bounded_text(body['review_reason'],256)
                or type(body['transcript_evidence']) is not list or not 1<=len(body['transcript_evidence'])<=4
                or type(body['reference_evidence']) is not list or len(body['reference_evidence'])>4
                or type(body['limitations']) is not list):raise PresentationCardDenied()
        expected_limits=[] if body['reference_evidence'] else ['related_reference_missing']
        if body['limitations']!=expected_limits:raise PresentationCardDenied()
        return body

    @staticmethod
    def _row(row):
        if (type(row) is not dict or set(row)!={'source_id','revision','locator','quote'}
                or type(row['source_id']) is not str or type(row['revision']) is not int
                or not bounded_text(row['locator'],200) or not bounded_text(row['quote'],400)):
            raise PresentationCardDenied()

    def _project(self,ticket,draft):
        body=self._body(ticket,draft);speech={transcript_source_id(event.segment_id):event for event in ticket.transcripts}
        origins={(segment,revision):origin for segment,revision,origin in ticket.transcript_origins}
        if len(origins)!=len(ticket.transcripts):raise PresentationCardDenied()
        transcripts=[];seen=set();warnings=[]
        for row in body['transcript_evidence']:
            self._row(row);event=speech.get(row['source_id'])
            if event is None or event.revision!=row['revision'] or row['quote'] not in event.text:raise PresentationCardDenied()
            timing=f'samples:{event.start_sample}-{event.end_sample}' if event.start_sample is not None else 'time:unavailable'
            if row['locator']!=f'segment:{event.segment_id};{timing}':raise PresentationCardDenied()
            key=(row['source_id'],row['quote'])
            if key in seen:raise PresentationCardDenied()
            seen.add(key);start=event.text.find(row['quote']);ambiguous=event.text.find(row['quote'],start+1)>=0
            if ambiguous:warnings.append('transcript_quote_position_ambiguous')
            transcripts.append(TranscriptCardEvidence(row['source_id'],event.segment_id,event.revision,row['quote'],
                None if ambiguous else start,None if ambiguous else start+len(row['quote']),event.start_sample,event.end_sample,ambiguous,origin=origins[(event.segment_id,event.revision)]))
            if origins[(event.segment_id,event.revision)]!=self._workflow.transcript_origin(event):raise PresentationCardDenied()
        if tuple(dict.fromkeys(row.source_id for row in transcripts))!=draft.transcript_ids:raise PresentationCardDenied()
        refs={ref.source_id:ref for ref in ticket.references};references=[]
        if len(body['reference_evidence'])!=len(draft.reference_spans):raise PresentationCardDenied()
        for row,(source_id,citation) in zip(body['reference_evidence'],draft.reference_spans):
            self._row(row);reference=refs.get(source_id);bound=reference.citation if reference is not None else None
            if (bound is None or source_id!=row['source_id'] or row['revision']!=citation.revision
                    or row['quote']!=citation.quote):raise PresentationCardDenied()
            locator=reference_locator(reference)
            if row['locator']!=locator:raise PresentationCardDenied()
            docx,pptx,pdf=current_material_origins(self._workflow._library,citation)
            references.append(ReferenceCardEvidence(source_id,citation.document_id,citation.revision,citation.quote,citation.start,citation.end,
                citation.line_start,citation.line_end,citation.content_sha256,
                docx_origin=docx,title=self._workflow._library.get(citation.document_id).title,pptx_origin=pptx,pdf_origin=pdf))
        if body.get('possible_policy_conflict') is True:warnings.append('possible_policy_conflict')
        return PresentationQuestionCard(draft.identity,body['text'],body['difficulty'],tuple(transcripts),tuple(references),
            tuple(body['limitations']),tuple(dict.fromkeys(warnings)))

    def project(self,draft,cancellation):
        if type(cancellation) is not Cancellation:raise PresentationCardDenied()
        try:
            def consume(ticket,owned):
                card=self._project(ticket,owned);returned=[]
                if not self._workflow._session.commit_if_current(owned.identity,cancellation,lambda:returned.append(card)):
                    raise PresentationCardDenied()
                return returned[0]
            return self._workflow.with_current_review(draft,cancellation,consume)
        except Exception:raise PresentationCardDenied() from None
