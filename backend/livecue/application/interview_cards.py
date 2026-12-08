"""Local registered-fact cards only; no invented answer text or export permit."""
from dataclasses import dataclass,field
import json

from .experience_interview import ExperienceInterview
from ..domain.experiences import STARSection
from ..domain.interview_metrics import unregistered_metric_units
from ..providers.contracts import Cancellation,Identity,bounded_text
from ..security.device_json import _depth,_pairs,_integer,_forbidden


class InterviewCardDenied(ValueError):
    def __init__(self):super().__init__('interview_card_unavailable')


@dataclass(frozen=True)
class InterviewFactCard:
    fact_id:str=field(repr=False)
    section:STARSection
    text:str=field(repr=False)
    start_char:int
    end_char:int
    tags:tuple[str,...]=field(repr=False)
    offset_unit:str='unicode_codepoint'


@dataclass(frozen=True)
class ExperienceDirectionCard:
    experience_id:str=field(repr=False)
    revision:int
    content_sha256:str=field(repr=False)
    facts:tuple[InterviewFactCard,...]=field(repr=False)
    missing_sections:tuple[STARSection,...]


@dataclass(frozen=True)
class InterviewDirectionCard:
    identity:Identity=field(repr=False)
    question_text:str=field(repr=False)
    question_revision:int
    experiences:tuple[ExperienceDirectionCard,...]=field(repr=False)
    review_required:bool=True
    review_notice:str='등록한 사실의 관련성을 검토하고, 비어 있는 STAR 항목은 확인해 주세요.'
    render_mode:str='plain_text'
    unregistered_metric_units:tuple[str,...]=()


class InterviewCardProjector:
    def __init__(self,workflow):
        if type(workflow) is not ExperienceInterview:raise InterviewCardDenied()
        self._workflow=workflow

    @staticmethod
    def _body(draft):
        if not bounded_text(draft.body,16384) or len(draft.body.encode('utf-8'))>65536 or draft.review_required is not True:
            raise InterviewCardDenied()
        _depth(draft.body)
        body=json.loads(draft.body,object_pairs_hook=_pairs,parse_int=_integer,parse_float=_forbidden,parse_constant=_forbidden)
        keys={'contract_version','request_id','session_id','config_revision','context_revision','mode','experiences','review_required','review_reason'}
        identity=draft.identity
        if (type(body) is not dict or set(body)!=keys or type(body['contract_version']) is not int or body['contract_version']!=2
                or type(body['config_revision']) is not int or type(body['context_revision']) is not int
                or (body['request_id'],body['session_id'],body['config_revision'],body['context_revision'])!=
                    (identity.request_id,identity.session_id,identity.config_revision,identity.context_revision)
                or body['mode']!='interview' or body['review_required'] is not True or not bounded_text(body['review_reason'],256)
                or type(body['experiences']) is not list or not 1<=len(body['experiences'])<=4):raise InterviewCardDenied()
        return body

    def _project(self,ticket,draft):
        body=self._body(draft);catalog={source.experience_id:source for source in ticket.selection.experiences}
        uses={(use.experience_id,use.fact_id):use for use in draft.facts};seen_groups=set();seen_facts=set();groups=[]
        order={section:index for index,section in enumerate(STARSection)}
        if (ticket.question.confirmed is not True or not bounded_text(ticket.question.text,1000)
                or type(ticket.question.revision) is not int or not 1<=ticket.question.revision<=2**63-1):raise InterviewCardDenied()
        for group in body['experiences']:
            if (type(group) is not dict or set(group)!={'experience_id','items','missing_sections'}
                    or type(group['experience_id']) is not str or group['experience_id'] not in catalog
                    or group['experience_id'] in seen_groups or type(group['items']) is not list or not 1<=len(group['items'])<=8
                    or type(group['missing_sections']) is not list):raise InterviewCardDenied()
            source=catalog[group['experience_id']];seen_groups.add(source.experience_id)
            registered={fact.fact_id:fact for fact in source.facts};facts=[];sections=set();tags=set()
            for row in group['items']:
                keys={'section','text','source_id','revision','fact_id','locator','start','end','offset_unit'}
                if (type(row) is not dict or set(row)!=keys or type(row['fact_id']) is not str
                        or type(row['revision']) is not int or type(row['start']) is not int or type(row['end']) is not int
                        or type(row['text']) is not str or type(row['section']) is not str):raise InterviewCardDenied()
                key=(source.experience_id,row['fact_id']);fact=registered.get(row['fact_id']);use=uses.get(key)
                if fact is None or use is None or key in seen_facts:raise InterviewCardDenied()
                expected=(source.experience_id,source.revision,fact.section.value,fact.start,fact.end,source.text[fact.start:fact.end])
                if ((row['source_id'],row['revision'],row['section'],row['start'],row['end'],row['text'])!=expected
                        or row['locator']!=f'experience:{source.experience_id};sha256:{source.content_sha256}'
                        or row['offset_unit']!='unicode_codepoint' or use.quote!=row['text']):raise InterviewCardDenied()
                seen_facts.add(key);sections.add(fact.section);tags.update(fact.tags)
                facts.append(InterviewFactCard(fact.fact_id,fact.section,row['text'],fact.start,fact.end,fact.tags))
            registered_sections={fact.section for fact in source.facts} if ticket.local_fact_order else sections
            missing=tuple(section for section in STARSection if section not in registered_sections)
            if (group['missing_sections']!=sorted(section.value for section in missing) or STARSection.ACTION not in sections
                    or not set(ticket.required_tags)<=tags):raise InterviewCardDenied()
            if not ticket.local_fact_order:facts.sort(key=lambda fact:(order[fact.section],fact.start_char,fact.fact_id))
            groups.append(ExperienceDirectionCard(source.experience_id,source.revision,source.content_sha256,tuple(facts),missing))
        if (not seen_groups or not seen_groups<=set(catalog) or not ticket.local_fact_order and seen_groups!=set(catalog)
                or seen_facts!=set(uses)):raise InterviewCardDenied()
        return InterviewDirectionCard(draft.identity,ticket.question.text,ticket.question.revision,tuple(groups),
            unregistered_metric_units=unregistered_metric_units(ticket.question.text,
                (fact.text for group in groups for fact in group.facts)))

    def project(self,draft,cancellation):
        if type(cancellation) is not Cancellation:raise InterviewCardDenied()
        try:
            def consume(ticket,owned):
                card=self._project(ticket,owned);returned=[]
                if not self._workflow._session.commit_if_current(owned.identity,cancellation,lambda:returned.append(card)):
                    raise InterviewCardDenied()
                return returned[0]
            return self._workflow.with_current_review(draft,cancellation,consume)
        except Exception:raise InterviewCardDenied() from None
