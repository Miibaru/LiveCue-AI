"""Inert PDF physical-page quote metadata. Never an IO/export authority."""
from dataclasses import dataclass, fields
import re
from ..domain.materials import TextFormat
from ..ingestion.pdf_contract import PARSER, MAX_PAGES, MAX_CHARACTERS, BASE_WARNINGS, WARNINGS


@dataclass(frozen=True,repr=False)
class PdfReferenceSpan:
    page_number:int
    start_char:int
    end_char:int
    page_start:int
    page_end:int
    def __repr__(self):return 'PdfReferenceSpan(redacted)'


@dataclass(frozen=True,repr=False)
class PdfReferenceOrigin:
    input_sha256:str
    parser_version:str
    total_pages:int
    locations:tuple[PdfReferenceSpan,...]
    warnings:tuple[str,...]
    source_format:str='pdf'
    def __repr__(self):return 'PdfReferenceOrigin(redacted)'


def validate_pdf_origin(origin,start,end,quote):
    def need(ok):
        if not ok:raise ValueError('invalid_pdf_reference_origin')
    need(type(origin) is PdfReferenceOrigin and origin.source_format=='pdf' and origin.parser_version==PARSER)
    need(type(origin.input_sha256) is str and re.fullmatch('[0-9a-f]{64}',origin.input_sha256) is not None)
    need(type(origin.total_pages) is int and 1<=origin.total_pages<=MAX_PAGES)
    need(type(start) is int and type(end) is int and 0<=start<end<=MAX_CHARACTERS
        and type(quote) is str and end-start==len(quote)<=400)
    need(type(origin.warnings) is tuple and len(origin.warnings)<=len(WARNINGS)
        and all(type(w) is str and w in WARNINGS for w in origin.warnings)
        and tuple(sorted(set(origin.warnings)))==origin.warnings and set(BASE_WARNINGS).issubset(origin.warnings))
    need(type(origin.locations) is tuple and 1<=len(origin.locations)<=MAX_PAGES)
    cursor=start;previous=0
    for loc in origin.locations:
        need(type(loc) is PdfReferenceSpan and all(type(getattr(loc,f.name)) is int for f in fields(PdfReferenceSpan)))
        need(previous<loc.page_number<=origin.total_pages and cursor<=loc.start_char<loc.end_char<=end
            and 0<=loc.page_start<loc.page_end<=MAX_CHARACTERS
            and loc.end_char-loc.start_char==loc.page_end-loc.page_start)
        base=loc.start_char-loc.page_start
        need(base>=2*(loc.page_number-1) and (loc.page_number!=1 or base==0))
        gap=loc.start_char-cursor
        if previous:need(gap==2*(loc.page_number-previous) and loc.page_start==0)
        else:need(gap<=2*(loc.page_number-1))
        need(all(c=='\n' for c in quote[cursor-start:loc.start_char-start]))
        cursor=loc.end_char;previous=loc.page_number
    need(end-cursor<=2*(origin.total_pages-previous) and all(c=='\n' for c in quote[cursor-start:]))
    return origin


def current_pdf_origin(library,citation):
    library.validate_citation(citation);source=library.get(citation.document_id)
    if source.format is not TextFormat.PDF:return None
    locations=library.locate_pdf(citation)
    library.validate_pdf_locations(citation,locations)
    result=PdfReferenceOrigin(source.input_sha256,source.parser_version,len(source.pdf_origin.pages),
        tuple(PdfReferenceSpan(p.page_number,p.start,p.end,p.page_start,p.page_end) for p in locations),source.pdf_origin.warnings)
    return validate_pdf_origin(result,citation.start,citation.end,citation.quote)


def current_material_origins(library,citation):
    if library.get(citation.document_id).format is TextFormat.PDF:return None,None,current_pdf_origin(library,citation)
    from .pptx_reference import current_reference_origins
    docx,pptx=current_reference_origins(library,citation)
    return docx,pptx,None


def pdf_origin_from_wire(row,start,end,quote):
    if (type(row) is not dict or set(row)!={f.name for f in fields(PdfReferenceOrigin)}
            or type(row['locations']) is not list or not 1<=len(row['locations'])<=MAX_PAGES
            or type(row['warnings']) is not list):raise ValueError('invalid_pdf_reference_origin')
    names={f.name for f in fields(PdfReferenceSpan)}
    if any(type(p) is not dict or set(p)!=names for p in row['locations']):raise ValueError('invalid_pdf_reference_origin')
    return validate_pdf_origin(PdfReferenceOrigin(**{**row,'locations':tuple(PdfReferenceSpan(**p) for p in row['locations']),
        'warnings':tuple(row['warnings'])}),start,end,quote)


def pdf_location_label(loc):return f'페이지 {loc.page_number} · 문자 {loc.page_start}~{loc.page_end}'
