"""Pure plain-text display mapping; never query backend or infer real activity.

The Qt adapter must use plain-text widgets. These strings and button hints do
not grant permission to dismiss, save or transmit a result.
"""
from dataclasses import dataclass,field

from backend.livecue.application.desktop_controller import DesktopControllerView,WorkerPhase
from backend.livecue.application.desktop_status import DesktopStatusView,SessionPhase,RuntimeActivity
from backend.livecue.application.engine_session import Snapshot
from backend.livecue.application.review_card_channel import LocalReviewCardView
from backend.livecue.application.presentation_cards import PresentationQuestionCard,TranscriptCardEvidence,ReferenceCardEvidence
from backend.livecue.application.interview_cards import InterviewDirectionCard,ExperienceDirectionCard,InterviewFactCard
from backend.livecue.domain.interview_metrics import NOTICE,UNIT_NAMES,valid_metric_units
from backend.livecue.domain.engines import STTEngine,LLMEngine,identifier,GROQ_LLM_MODELS
from backend.livecue.domain.experiences import STARSection
from backend.livecue.providers.contracts import Identity,bounded_text
from backend.livecue.application.docx_reference import validate_docx_origin,paragraph_label
from backend.livecue.application.pptx_reference import validate_pptx_origin,pptx_location_label
from backend.livecue.application.pdf_reference import validate_pdf_origin,pdf_location_label
from backend.livecue.domain.materials import MaterialLibrary


@dataclass(frozen=True)
class CardText:
    mode:str
    title:str
    body:str=field(repr=False)
    dismiss_enabled:bool=False
    dismiss_identity:Identity|None=field(default=None,repr=False)
    reference_options:tuple[str,...]=field(default=(),repr=False)


@dataclass(frozen=True)
class DesktopText:
    session_text:str
    worker_text:str
    stt_setting:str=field(repr=False)
    llm_setting:str=field(repr=False)
    activity_lines:tuple[str,...]
    cards:tuple[CardText,...]=field(default=(),repr=False)
    resume_enabled:bool=False
    pause_enabled:bool=False
    stop_enabled:bool=False
    error_text:str=''


WORKER_TEXT={WorkerPhase.NEW:'준비',WorkerPhase.STARTING:'시작 중',WorkerPhase.RUNNING:'작업 중',
    WorkerPhase.STOP_REQUESTED:'중지 요청됨',WorkerPhase.EXITED:'작업 종료',WorkerPhase.FAILED:'작업 오류'}
STAR_TEXT={STARSection.SITUATION:'상황',STARSection.TASK:'과제',STARSection.ACTION:'본인 행동',STARSection.RESULT:'결과'}
UNKNOWN_ACTIVITY=('마이크: 확인 불가','음성 저장: 확인 불가','외부 STT 전송: 확인 불가','외부 LLM 전송: 확인 불가')


def _string(value,limit):
    if not bounded_text(value,limit):raise ValueError('Invalid display text')
    return value


def _id(value):
    if not identifier(value,128):raise ValueError('Invalid source identifier')
    return value


def _llm_model(settings):
    if settings.provider is LLMEngine.GROQ:
        if settings.model not in GROQ_LLM_MODELS:raise ValueError('Invalid Groq model')
        return settings.model
    return _id(settings.model)


def _number(value):
    if type(value) is not int or not 0<=value<=2**63-1:raise ValueError('Invalid display position')
    return value


def _presentation(card):
    from backend.livecue.application.reference_conflicts import conflict_notices
    difficulty={'easy':'쉬움','medium':'보통','hard':'어려움'}[card.difficulty]
    if type(card.transcript_evidence) is not tuple or not 1<=len(card.transcript_evidence)<=4:raise ValueError('Missing speech evidence')
    if type(card.reference_evidence) is not tuple or len(card.reference_evidence)>4:raise ValueError('Reference limit')
    lines=[_string(card.text,600)]
    if 'possible_policy_conflict' in card.warnings:lines.append('발언과 자료의 내용이 다를 수 있습니다. 확인해 주세요.')
    lines.extend(conflict_notices(card.transcript_evidence,card.reference_evidence))
    lines.extend(('','발언 근거'))
    for evidence in card.transcript_evidence:
        if type(evidence) is not TranscriptCardEvidence or type(evidence.quote_position_ambiguous) is not bool:raise ValueError('Invalid speech evidence')
        if evidence.origin not in ('manual_confirmed','transcript','simulated_stt','local_stt','android_stt'):raise ValueError('Invalid speech origin')
        timing='직접 입력 · 사용자 확인 · 녹음 아님' if evidence.origin=='manual_confirmed' else '구간 시각 정보 없음'
        start=evidence.segment_start_sample;end=evidence.segment_end_sample
        if start is not None or end is not None:
            if not 0<=_number(start)<_number(end)<=16000*3600:raise ValueError('Invalid sample span')
            timing=f'구간 약 {start/16000:.2f}~{end/16000:.2f}초'
        if evidence.origin=='simulated_stt':timing='합성 STT · 실제 녹음 아님 · '+timing
        if evidence.origin=='local_stt':timing='로컬 STT(실제 마이크) · '+timing
        if evidence.origin=='android_stt':timing='Android 마이크 · PC 전사 · '+timing
        if evidence.quote_position_ambiguous:timing+=' · 인용 위치 모호'
        lines.extend((f'{_id(evidence.segment_id)} · {timing}',_string(evidence.quote,400)))
    lines.extend(('','자료 근거'))
    for evidence in card.reference_evidence:
        if type(evidence) is not ReferenceCardEvidence or not 1<=_number(evidence.line_start)<=_number(evidence.line_end):raise ValueError('Invalid reference evidence')
        MaterialLibrary._title(evidence.title);label=evidence.title or _id(evidence.document_id)
        if sum(x is not None for x in (evidence.docx_origin,evidence.pptx_origin,evidence.pdf_origin))>1:raise ValueError('Conflicting reference origin')
        if evidence.pdf_origin is not None:
            origin=validate_pdf_origin(evidence.pdf_origin,evidence.start_char,evidence.end_char,evidence.quote)
            lines.append(f'{label} · PDF 원문 페이지 · revision {evidence.revision}')
            lines.extend(pdf_location_label(loc) for loc in origin.locations)
            lines.append('PDF 텍스트 추출 · 이미지 OCR과 인쇄된 페이지 번호는 제공하지 않습니다.')
            if 'empty_pages_present' in origin.warnings:lines.append('텍스트가 추출되지 않은 페이지가 있습니다. 원래 페이지 번호를 유지합니다.')
            if 'parser_warnings_present' in origin.warnings:lines.append('일부 내용이 생략되거나 표시와 다를 수 있습니다.')
        elif evidence.pptx_origin is not None:
            if evidence.docx_origin is not None:raise ValueError('Conflicting reference origin')
            origin=validate_pptx_origin(evidence.pptx_origin,evidence.start_char,evidence.end_char,evidence.quote,evidence.document_id)
            lines.append(f'{label} · PPTX 원문 위치 · revision {evidence.revision}')
            lines.extend(pptx_location_label(loc,origin.stream) for loc in origin.locations)
            if origin.warnings:lines.append('PPTX 일부 내용은 생략되거나 표시가 다를 수 있습니다. 자료 미리보기의 추출 안내를 확인하세요.')
        elif evidence.docx_origin is None:
            lines.append(f'{label} · {evidence.line_start}~{evidence.line_end}행')
        else:
            origin=validate_docx_origin(evidence.docx_origin,evidence.start_char,evidence.end_char,evidence.quote)
            lines.append(f'{label} · DOCX 원문 문단/표 · revision {evidence.revision}')
            lines.extend(paragraph_label(loc.element_path) for loc in origin.locations)
            if origin.warnings:lines.append('DOCX 일부 내용은 생략되거나 표시가 다를 수 있습니다. 자료 미리보기의 추출 안내를 확인하세요.')
        lines.append(_string(evidence.quote,400))
    if not card.reference_evidence:lines.append('관련 자료 근거 없음')
    lines.extend(('',_string(card.review_notice,256)))
    return f'발표 질문 · {difficulty}','\n'.join(lines)


def _interview(card):
    if not valid_metric_units(card.unregistered_metric_units):raise ValueError('Invalid metric notice')
    if type(card.experiences) is not tuple or not 1<=len(card.experiences)<=4:raise ValueError('Experience limit')
    lines=['확인한 질문',_string(card.question_text,1000)]
    for experience in card.experiences:
        if type(experience) is not ExperienceDirectionCard or type(experience.facts) is not tuple or not 1<=len(experience.facts)<=8:raise ValueError('Invalid experience')
        lines.extend(('',f'등록 경험 {_id(experience.experience_id)}'))
        for fact in experience.facts:
            if type(fact) is not InterviewFactCard or type(fact.section) is not STARSection:raise ValueError('Invalid registered fact')
            lines.extend((STAR_TEXT[fact.section],_string(fact.text,400)))
        if type(experience.missing_sections) is not tuple or any(type(s) is not STARSection for s in experience.missing_sections):raise ValueError('Invalid missing section')
        if experience.missing_sections:lines.append('보완 필요: '+' · '.join(STAR_TEXT[s] for s in experience.missing_sections))
    lines.extend(('',_string(card.review_notice,256)))
    if card.unregistered_metric_units:
        lines.extend(('',NOTICE,'확인할 수치: '+' · '.join(UNIT_NAMES[u] for u in card.unregistered_metric_units)))
    return '면접 답변 방향','\n'.join(lines)


def _card(view,state,ready):
    if type(view) is not LocalReviewCardView or view.mode not in ('presentation','interview'):raise ValueError('Invalid card view')
    hidden=CardText(view.mode,'발표 질문' if view.mode=='presentation' else '면접 답변 방향','표시할 최신 검토 결과가 없습니다.')
    if not ready or view.fresh is not True or view.card is None:return hidden
    card=view.card;expected_type=PresentationQuestionCard if view.mode=='presentation' else InterviewDirectionCard
    if (type(card) is not expected_type or type(card.identity) is not Identity or card.review_required is not True
            or card.render_mode!='plain_text'):return hidden
    identity=card.identity
    if (identity.session_id,identity.config_revision,identity.context_revision,identity.epoch)!=\
            (state.session_id,state.config_revision,state.context_revision,state.epoch):return hidden
    title,body=_presentation(card) if view.mode=='presentation' else _interview(card)
    if len(body)>20000:raise ValueError('Display size exceeded')
    options=tuple(f'{index+1}. '+(e.title or e.document_id)+
        (' · PDF' if e.pdf_origin is not None else ' · '+('본문' if e.pptx_origin.stream=='slide' else '발표자 노트') if e.pptx_origin is not None else '')
        for index,e in enumerate(card.reference_evidence)) if view.mode=='presentation' else ()
    return CardText(view.mode,title,body,True,identity,options)


def build_desktop_text(view):
    """Bounded GUI mapping of a cached view, not a fresh backend authorization."""
    try:
        if type(view) is not DesktopControllerView or type(view.status) is not DesktopStatusView:raise ValueError('Invalid view')
        status=view.status
        if type(view.worker_phase) is not WorkerPhase or type(view.review_cards) is not tuple or len(view.review_cards)>2:raise ValueError('Invalid worker/card view')
        if len({c.mode for c in view.review_cards})!=len(view.review_cards):raise ValueError('Duplicate modes')
        ready=(view.worker_phase is WorkerPhase.RUNNING and view.worker_alive is True and view.error_code is None
            and status.fresh is True and status.phase is SessionPhase.RUNNING and not status.stop_requested
            and status.controls_enabled is True
            and type(status.expected) is Snapshot and not status.expected.paused and not status.expected.closed)
        controls=(view.worker_phase is WorkerPhase.RUNNING and view.worker_alive is True and view.error_code is None
            and status.fresh is True and status.controls_enabled is True and not status.stop_requested and type(status.expected) is Snapshot
            and not status.expected.closed and status.expected.paused==(status.phase is SessionPhase.PAUSED))
        cards=tuple(_card(c,status.expected,ready) for c in view.review_cards)
        stt={STTEngine.OPENVINO_WHISPER:'로컬 Whisper',STTEngine.GROQ:'Groq STT'}.get(status.configured_stt.provider,'Gemini STT')
        llm={LLMEngine.LLAMA_CPP_GEMMA:'로컬 Gemma',LLMEngine.GROQ:'Groq LLM'}.get(status.configured_llm.provider,'Gemini LLM')
        # RuntimeActivity currently has UNAVAILABLE only. Never infer OFF/ON
        # from the configured local/cloud engines or synthetic audio metadata.
        if any(v is not RuntimeActivity.UNAVAILABLE for v in (status.microphone,status.audio_storage,status.external_stt,status.external_llm)):
            raise ValueError('Unknown activity telemetry')
        error='작업 오류가 발생했습니다. 상태를 확인해 주세요.' if view.error_code is not None else ''
        if view.review_cleanup_confirmed is False or view.synthetic_audio_cleanup_confirmed is False:
            if view.worker_phase in (WorkerPhase.FAILED,WorkerPhase.EXITED):error='일부 작업의 종료 정리를 확인하지 못했습니다.'
        device={'CPU':'CPU','GPU.0':'GPU','Vulkan0':'GPU','cloud':'클라우드'}
        return DesktopText(status.status_text,WORKER_TEXT[view.worker_phase],f'STT 설정: {stt} · {_id(status.configured_stt.model)} · {device[status.configured_stt.device]}',
            f'LLM 설정: {llm} · {_llm_model(status.configured_llm)} · {device[status.configured_llm.device]}',UNKNOWN_ACTIVITY,cards,
            controls and status.phase is SessionPhase.PAUSED,controls and status.phase is SessionPhase.RUNNING,
            view.worker_alive is True and view.worker_phase in (WorkerPhase.STARTING,WorkerPhase.RUNNING) and view.error_code is None
                and not status.stop_requested,error)
    except (ValueError,TypeError,AttributeError,KeyError):
        return DesktopText('상태 확인 필요','확인 불가','STT 설정 확인 필요','LLM 설정 확인 필요',UNKNOWN_ACTIVITY,error_text='화면 정보를 확인할 수 없습니다.')
