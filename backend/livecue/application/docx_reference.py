"""Inert exact DOCX quote provenance. Metadata never authorizes IO or export."""
from dataclasses import dataclass
import re

from ..domain.materials import TextFormat

NAMESPACES=('http://schemas.openxmlformats.org/wordprocessingml/2006/main',
            'http://purl.oclc.org/ooxml/wordprocessingml/main')
WARNINGS=frozenset(('external_package_relationship_ignored','ancillary_stories_omitted',
    'tracked_deletions_omitted','non_body_or_embedded_content_omitted','alternate_content_omitted',
    'unsupported_inline_content_omitted','fields_not_evaluated','tracked_insertions_current_view',
    'hyperlink_display_text_only','visibility_not_rendered','unsupported_body_container_omitted'))
PATH=re.compile(r'/w:document/w:body(?:/w:(?:tbl|tr|tc|sdt|sdtContent|customXml|ins|moveTo)\[[1-9][0-9]{0,5}\])*/w:p\[[1-9][0-9]{0,5}\]')


@dataclass(frozen=True,repr=False)
class DocxReferenceSpan:
    part:str
    element_path:str
    start_char:int
    end_char:int
    paragraph_start:int
    paragraph_end:int
    def __repr__(self):return 'DocxReferenceSpan(redacted)'


@dataclass(frozen=True,repr=False)
class DocxReferenceOrigin:
    input_sha256:str
    parser_version:str
    word_namespace:str
    main_part:str
    locations:tuple[DocxReferenceSpan,...]
    warnings:tuple[str,...]
    source_format:str='docx'
    def __repr__(self):return 'DocxReferenceOrigin(redacted)'


def validate_docx_origin(origin,start,end,quote):
    def need(value):
        if not value:raise ValueError('invalid_docx_reference_origin')
    need(type(origin) is DocxReferenceOrigin and origin.source_format=='docx')
    need(type(origin.input_sha256) is str and re.fullmatch('[0-9a-f]{64}',origin.input_sha256) is not None)
    need(origin.parser_version=='docx-main-story-v1' and origin.word_namespace in NAMESPACES)
    part=origin.main_part
    need(type(part) is str and 1<=len(part)<=1024 and not any(c in part for c in '\\:\x00?#')
         and all(p not in ('','.','..') for p in part.split('/')))
    need(type(start) is int and type(end) is int and 0<=start<end<=1000000
         and type(quote) is str and end-start==len(quote)<=400)
    need(type(origin.warnings) is tuple and len(origin.warnings)<=len(WARNINGS)
         and all(type(w) is str and w in WARNINGS for w in origin.warnings)
         and tuple(sorted(set(origin.warnings)))==origin.warnings)
    need(type(origin.locations) is tuple and 1<=len(origin.locations)<=400)
    seen=set();cursor=start
    for loc in origin.locations:
        need(type(loc) is DocxReferenceSpan and loc.part==part and type(loc.element_path) is str
             and len(loc.element_path)<=2000 and PATH.fullmatch(loc.element_path) is not None
             and loc.element_path.count('/w:')<=64
             and all(int(n)<=100000 for n in re.findall(r'\[([0-9]+)\]',loc.element_path)))
        need(loc.element_path not in seen);seen.add(loc.element_path)
        need(all(type(n) is int for n in (loc.start_char,loc.end_char,loc.paragraph_start,loc.paragraph_end)))
        need(cursor<=loc.start_char<loc.end_char<=end and 0<=loc.paragraph_start<loc.paragraph_end<=1000000
             and loc.end_char-loc.start_char==loc.paragraph_end-loc.paragraph_start)
        need(all(c=='\n' for c in quote[cursor-start:loc.start_char-start]));cursor=loc.end_char
    need(all(c=='\n' for c in quote[cursor-start:]));return origin


def current_docx_origin(library,citation):
    """Caller holds workflow fence; library rechecks current source/citation."""
    library.validate_citation(citation);source=library.get(citation.document_id)
    # DOCX-only helper: the shared dispatcher must route PPTX to its typed origin.
    if source.format is TextFormat.PPTX:raise ValueError('pptx_requires_typed_origin')
    if source.format is TextFormat.PDF:raise ValueError('pdf_typed_projection_pending')
    if source.format is not TextFormat.DOCX:return None
    parsed=source.docx_origin
    locations=tuple(DocxReferenceSpan(l.part,l.element_path,l.start,l.end,l.paragraph_start,l.paragraph_end)
        for l in library.locate_docx(citation))
    result=DocxReferenceOrigin(source.input_sha256,source.parser_version,parsed.word_namespace,
        parsed.main_part,locations,parsed.warnings)
    return validate_docx_origin(result,citation.start,citation.end,citation.quote)


def origin_from_wire(row,start,end,quote):
    if type(row) is not dict or set(row)!={'input_sha256','parser_version','word_namespace','main_part','locations','warnings','source_format'}:
        raise ValueError('invalid_docx_reference_origin')
    if type(row['locations']) is not list or not 1<=len(row['locations'])<=400 or type(row['warnings']) is not list:
        raise ValueError('invalid_docx_reference_origin')
    names={'part','element_path','start_char','end_char','paragraph_start','paragraph_end'}
    if any(type(p) is not dict or set(p)!=names for p in row['locations']):raise ValueError('invalid_docx_reference_origin')
    result=DocxReferenceOrigin(row['input_sha256'],row['parser_version'],row['word_namespace'],row['main_part'],
        tuple(DocxReferenceSpan(**p) for p in row['locations']),tuple(row['warnings']),row['source_format'])
    return validate_docx_origin(result,start,end,quote)


def paragraph_label(path):
    """Human location for validated metadata only; no page/line invention."""
    labels={'body':'본문','tbl':'표','tr':'행','tc':'셀','p':'문단','sdt':'내용 컨트롤',
            'sdtContent':'내용','customXml':'사용자 구조','ins':'삽입','moveTo':'이동'}
    return ' › '.join(labels[k]+(' '+i if i else '') for k,i in
        re.findall(r'/w:(body|tbl|tr|tc|p|sdt|sdtContent|customXml|ins|moveTo)(?:\[([0-9]+)\])?(?=/|$)',path))
