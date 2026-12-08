"""Worker-only bounded preview of a current owned reference; no file rereads."""
from dataclasses import dataclass,field

from .presentation_cards import PresentationCardProjector
from ..domain.engines import identifier
from ..domain.materials import TextFormat
from ..providers.contracts import Identity


@dataclass(frozen=True)
class MaterialReferenceQuery:
    identity:Identity=field(repr=False)
    reference_index:int


@dataclass(frozen=True)
class MaterialReferencePreview:
    identity:Identity=field(repr=False)
    reference_index:int
    document_id:str=field(repr=False)
    revision:int
    title:str=field(repr=False)
    format:TextFormat
    input_sha256:str=field(repr=False)
    content_sha256:str=field(repr=False)
    context_start:int
    quote_start:int
    quote_end:int
    text:str=field(repr=False)
    quote:str=field(repr=False)
    docx_origin:object=field(default=None,repr=False)
    pptx_origin:object=field(default=None,repr=False)
    pdf_origin:object=field(default=None,repr=False)


def validate_reference_query(query):
    if type(query) is not MaterialReferenceQuery or type(query.identity) is not Identity:
        raise ValueError('invalid_material_reference_query')
    i=query.identity
    if (type(query.reference_index) is not int or not 0<=query.reference_index<4
            or not identifier(i.session_id,64) or not identifier(i.request_id,64)
            or any(type(n) is not int or not 1<=n<=2**63-1 for n in (i.config_revision,i.context_revision,i.epoch))):
        raise ValueError('invalid_material_reference_query')


def lookup_reference(editor,query,expected,cancellation):
    """Reproject latest original draft under flow fence, then final session CAS."""
    validate_reference_query(query);flow=editor._workflow
    with flow._lock:
        editor._ready(expected,cancellation)
        if not flow._drafts or flow._drafts[-1].identity!=query.identity:
            raise ValueError('material_reference_not_latest')
        draft=flow._drafts[-1]
        def consume(ticket,owned):
            card=PresentationCardProjector(flow)._project(ticket,owned)
            if query.reference_index>=len(card.reference_evidence):raise ValueError('material_reference_missing')
            evidence=card.reference_evidence[query.reference_index]
            citation=owned.reference_spans[query.reference_index][1]
            source=flow._library.get(citation.document_id)
            start=max(0,citation.start-400);end=min(len(source.text),citation.end+400)
            preview=MaterialReferencePreview(card.identity,query.reference_index,source.document_id,source.revision,
                source.title or source.document_id,source.format,source.input_sha256,source.content_sha256,
                start,citation.start,citation.end,source.text[start:end],citation.quote,evidence.docx_origin,evidence.pptx_origin,evidence.pdf_origin)
            returned=[]
            editor._ready(expected,cancellation)
            if not flow._session.commit_if_current(card.identity,cancellation,lambda:returned.append(preview)):
                raise ValueError('material_reference_stale')
            return returned[0]
        return flow.with_current_review(draft,cancellation,consume)
