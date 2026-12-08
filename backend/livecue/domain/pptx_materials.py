"""Atomic, memory-only PPTX asset imports with explicitly chosen text streams.

The parser runs before the library fence. Each retained origin contains only its
own stream's blocks; excluded notes are not retained in the material library.
No filenames, filesystem access, persistence or provider calls.
"""
from dataclasses import dataclass,field

from .engines import identifier
from .materials import MaterialDenied,MaterialSnapshot,TextFormat,_line_starts
from ..providers.contracts import Cancellation


@dataclass(frozen=True)
class PptxSourceSlide:
    number:int
    slide_id:str
    slide_part:str
    part:str
    hidden:bool
    warnings:tuple


@dataclass(frozen=True,repr=False)
class PptxStreamOrigin:
    asset_id:str
    stream:str
    input_sha256:str
    parser_version:str
    main_part:str
    presentation_namespace:str
    drawing_namespace:str
    blocks:tuple
    slides:tuple[PptxSourceSlide,...]
    warnings:tuple
    def __repr__(self):return 'PptxStreamOrigin(redacted)'


@dataclass(frozen=True)
class PptxAssetReceipt:
    asset_id:str
    import_revision:int
    input_sha256:str
    parser_version:str
    available_streams:tuple[str,...]
    included_streams:tuple[str,...]
    omitted_streams:tuple[str,...]
    documents:tuple # (stream, document_id, revision)
    warnings:tuple
    title:str|None=field(default=None,repr=False)


@dataclass(frozen=True)
class PptxLocation:
    document_id:str
    revision:int
    input_sha256:str
    content_sha256:str
    parser_version:str
    asset_id:str
    stream:str
    slide_number:int
    slide_id:str
    slide_part:str
    part:str
    shape_id:int
    kind:str
    element_path:str
    row:int|None
    column:int|None
    hidden_slide:bool
    hidden_shape:bool
    start:int
    end:int
    paragraph_start:int
    paragraph_end:int


def asset_identifier(value):
    # Suffix '.slide' / '.notes' stays inside the existing 64-character id bound.
    if not identifier(value,58):raise MaterialDenied('invalid_pptx_asset_id')


def validate_streams(streams):
    if (type(streams) is not tuple or any(type(s) is not str for s in streams)
            or streams not in (('slide',),('notes',),('slide','notes'))):
        raise MaterialDenied('explicit_pptx_streams_required')


def _revision(value):
    if value is not None and (type(value) is not int or value<1):
        raise MaterialDenied('invalid_expected_revision')


def _owned(library,receipt):
    result=[]
    if receipt is not None:
        for stream,doc,revision in receipt.documents:
            source=library.get(doc)
            if (source.revision!=revision or source.format is not TextFormat.PPTX
                    or source.pptx_origin.asset_id!=receipt.asset_id or source.pptx_origin.stream!=stream):
                raise MaterialDenied('pptx_asset_inconsistent')
            result.append(source)
    return tuple(result)


def import_pptx(library,asset_id,value,cancellation,*,streams,expected_import_revision=None,title=None):
    from ..ingestion.pptx import parse_pptx
    asset_identifier(asset_id);validate_streams(streams);_revision(expected_import_revision);library._title(title)
    if type(cancellation) is not Cancellation:raise MaterialDenied('invalid_material_cancellation')
    parsed=parse_pptx(value,cancellation)
    values={'slide':(parsed.text,parsed.content_sha256),'notes':(parsed.notes,parsed.notes_sha256)}
    available=tuple(s for s in ('slide','notes') if values[s][0].strip())
    included=tuple(s for s in streams if s in available)
    if not included:raise MaterialDenied('pptx_selected_streams_empty')
    staged=[]
    for stream in included:
        text,content_hash=values[stream]
        if len(text)>library.MAX_CHARACTERS:raise MaterialDenied('material_too_large')
        if '\x00' in text:raise MaterialDenied('binary_text_rejected')
        origin=PptxStreamOrigin(asset_id,stream,parsed.input_sha256,parsed.parser_version,parsed.main_part,
            parsed.presentation_namespace,parsed.drawing_namespace,
            tuple(b for b in parsed.blocks if b.stream==stream),
            tuple(PptxSourceSlide(s.number,s.slide_id,s.part,s.part if stream=='slide' else s.notes_part,
                s.hidden,s.warnings) for s in parsed.slides if stream=='slide' or s.notes_part is not None),parsed.warnings)
        staged.append((stream,asset_id+'.'+stream,text,content_hash,_line_starts(text),origin))
    with library._lock:
        library._active()
        if cancellation.cancelled:raise MaterialDenied('material_import_cancelled')
        old=library._pptx_assets.get(asset_id)
        if (old is None and expected_import_revision is not None
                or old is not None and expected_import_revision!=old.import_revision):
            raise MaterialDenied('pptx_asset_revision_conflict')
        owned=_owned(library,old);old_ids={s.document_id for s in owned}
        # Reserve both canonical ids, including an intentionally excluded stream.
        if any(asset_id+'.'+s in library._documents and asset_id+'.'+s not in old_ids for s in ('slide','notes')):
            raise MaterialDenied('pptx_document_id_conflict')
        if len(library._documents)-len(owned)+len(staged)>library.MAX_DOCUMENTS:
            raise MaterialDenied('material_count_limit')
        size=library._characters-sum(len(s.text) for s in owned)+sum(len(s[2]) for s in staged)
        if size>library.MAX_TOTAL_CHARACTERS:raise MaterialDenied('material_total_limit')
        revision=library._revision;snapshots=[];documents=[]
        for stream,doc,text,content_hash,starts,origin in staged:
            revision+=1
            snapshots.append(MaterialSnapshot(doc,revision,TextFormat.PPTX,content_hash,parsed.input_sha256,
                text,starts,parsed.parser_version,None,title,origin))
            documents.append((stream,doc,revision))
        receipt=PptxAssetReceipt(asset_id,revision+1,parsed.input_sha256,parsed.parser_version,available,
            included,tuple(s for s in available if s not in included),tuple(documents),parsed.warnings,title)
        # No mutation until parsing, ownership, both quotas and cancellation pass.
        if cancellation.cancelled:raise MaterialDenied('material_import_cancelled')
        updated=library._documents.copy()
        for doc in old_ids:del updated[doc]
        updated.update((s.document_id,s) for s in snapshots)
        library._documents=updated;library._pptx_assets[asset_id]=receipt
        library._characters=size;library._revision=receipt.import_revision
        return receipt


def delete_pptx(library,asset_id,*,expected_import_revision):
    asset_identifier(asset_id);_revision(expected_import_revision)
    with library._lock:
        receipt=library.get_pptx_asset(asset_id)
        if expected_import_revision!=receipt.import_revision:raise MaterialDenied('pptx_asset_revision_conflict')
        owned=_owned(library,receipt)
        for source in owned:del library._documents[source.document_id]
        del library._pptx_assets[asset_id]
        library._characters-=sum(len(s.text) for s in owned);library._revision+=1


def locate_pptx(library,citation):
    with library._lock:
        library.validate_citation(citation);source=library.get(citation.document_id);origin=source.pptx_origin
        if source.format is not TextFormat.PPTX or type(origin) is not PptxStreamOrigin:
            raise MaterialDenied('pptx_origin_required')
        slides={s.number:s for s in origin.slides}
        return tuple(PptxLocation(source.document_id,source.revision,source.input_sha256,source.content_sha256,
            source.parser_version,origin.asset_id,origin.stream,b.slide_number,b.slide_id,b.slide_part,b.part,
            b.shape_id,b.kind,b.element_path,b.row,b.column,slides[b.slide_number].hidden,b.hidden_shape,
            max(citation.start,b.start),min(citation.end,b.end),max(citation.start,b.start)-b.start,
            min(citation.end,b.end)-b.start) for b in origin.blocks
            if max(citation.start,b.start)<min(citation.end,b.end))
