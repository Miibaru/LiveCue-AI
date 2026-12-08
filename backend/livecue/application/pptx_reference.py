"""Inert PPTX quotation provenance; never a file, export or source-truth permit."""
from dataclasses import dataclass,fields
import re

from ..domain.engines import identifier
from ..domain.materials import TextFormat
from ..domain.pptx_materials import PptxStreamOrigin

NAMESPACES=(('http://schemas.openxmlformats.org/presentationml/2006/main',
             'http://schemas.openxmlformats.org/drawingml/2006/main'),
            ('http://purl.oclc.org/ooxml/presentationml/main','http://purl.oclc.org/ooxml/drawingml/main'))
WARNINGS=frozenset(('xml_order_not_visual_reading_order','master_layout_content_omitted',
    'external_relationships_ignored','custom_shows_not_applied','extensions_omitted','hidden_slides_included',
    'hyperlinks_display_text_only','list_formatting_not_rendered','fields_cached_text_only',
    'unsupported_text_markup_omitted','merged_table_cells_physical_coordinates','merged_cell_continuations_omitted',
    'alternate_or_foreign_drawing_omitted','unsupported_drawing_content_omitted','hidden_shapes_included',
    'notes_non_body_placeholders_omitted','charts_diagrams_embedded_content_omitted','images_ocr_omitted',
    'embedded_controls_or_custom_data_omitted','animation_transition_not_applied','slide_without_text','notes_without_text'))
BASE=r'/p:(sld|notes)/p:cSld/p:spTree(?:/p:grpSp\[[1-9][0-9]{0,5}\])*'
SHAPE=re.compile(BASE+r'/p:sp\[[1-9][0-9]{0,5}\]/p:txBody\[1\]/a:p\[[1-9][0-9]{0,5}\]')
TABLE=re.compile(BASE+r'/p:graphicFrame\[[1-9][0-9]{0,5}\]/a:graphic\[1\]/a:graphicData\[1\]/a:tbl\[1\]/a:tr\[([1-9][0-9]{0,5})\]/a:tc\[([1-9][0-9]{0,5})\]/a:txBody\[1\]/a:p\[[1-9][0-9]{0,5}\]')


@dataclass(frozen=True,repr=False)
class PptxReferenceSpan:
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
    start_char:int
    end_char:int
    paragraph_start:int
    paragraph_end:int
    def __repr__(self):return 'PptxReferenceSpan(redacted)'


@dataclass(frozen=True,repr=False)
class PptxReferenceOrigin:
    asset_id:str
    stream:str
    input_sha256:str
    parser_version:str
    presentation_namespace:str
    drawing_namespace:str
    main_part:str
    locations:tuple[PptxReferenceSpan,...]
    warnings:tuple[str,...]
    source_format:str='pptx'
    def __repr__(self):return 'PptxReferenceOrigin(redacted)'


def validate_pptx_origin(origin,start,end,quote,document_id=None):
    def need(value):
        if not value:raise ValueError('invalid_pptx_reference_origin')
    def part(value):
        need(type(value) is str and 1<=len(value)<=1024 and not any(c in value for c in '\\:?#')
            and not any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in value)
            and all(p not in ('','.','..') for p in value.split('/')))
    need(type(origin) is PptxReferenceOrigin and origin.source_format=='pptx')
    need(identifier(origin.asset_id,58) and type(origin.stream) is str and origin.stream in ('slide','notes'))
    if document_id is not None:need(type(document_id) is str and document_id==origin.asset_id+'.'+origin.stream)
    need(origin.parser_version=='pptx-structural-v1' and
        (origin.presentation_namespace,origin.drawing_namespace) in NAMESPACES)
    need(type(origin.input_sha256) is str and re.fullmatch('[0-9a-f]{64}',origin.input_sha256) is not None)
    part(origin.main_part)
    need(type(start) is int and type(end) is int and 0<=start<end<=1000000 and
        type(quote) is str and end-start==len(quote)<=400)
    need(type(origin.warnings) is tuple and len(origin.warnings)<=len(WARNINGS) and
        all(type(w) is str and w in WARNINGS for w in origin.warnings) and tuple(sorted(set(origin.warnings)))==origin.warnings)
    need(type(origin.locations) is tuple and 1<=len(origin.locations)<=400)
    cursor=start;seen=set();slides={};shape_paths={};shape_ids={};last_slide=0
    for loc in origin.locations:
        need(type(loc) is PptxReferenceSpan)
        need(all(type(n) is int for n in (loc.slide_number,loc.shape_id,loc.start_char,loc.end_char,loc.paragraph_start,loc.paragraph_end)))
        need(last_slide<=loc.slide_number<=500 and loc.slide_number>=1 and 0<=loc.shape_id<=2**32-1)
        last_slide=loc.slide_number
        need(type(loc.slide_id) is str and re.fullmatch('[1-9][0-9]{0,9}',loc.slide_id) is not None and int(loc.slide_id)<=2**32-1)
        part(loc.slide_part);part(loc.part)
        need(type(loc.hidden_slide) is bool and type(loc.hidden_shape) is bool and type(loc.kind) is str)
        need((loc.part==loc.slide_part) if origin.stream=='slide' else (loc.part!=loc.slide_part))
        slide=(loc.slide_id,loc.slide_part,loc.part,loc.hidden_slide)
        need(loc.slide_number not in slides or slides[loc.slide_number]==slide);slides[loc.slide_number]=slide
        need(type(loc.element_path) is str and len(loc.element_path)<=2000 and
            loc.element_path.count('/')<=64 and all(int(n)<=200000 for n in re.findall(r'\[([0-9]+)\]',loc.element_path)))
        if loc.kind=='shape':
            match=SHAPE.fullmatch(loc.element_path);need(match is not None and loc.row is None and loc.column is None)
            shape_path=loc.element_path.split('/p:txBody')[0]
        else:
            need(loc.kind=='table_cell');match=TABLE.fullmatch(loc.element_path)
            need(match is not None and type(loc.row) is int and type(loc.column) is int and
                loc.row==int(match.group(2)) and loc.column==int(match.group(3)))
            shape_path=loc.element_path.split('/a:graphic[')[0]
        need(match.group(1)==('sld' if origin.stream=='slide' else 'notes'))
        key=(loc.part,loc.element_path);need(key not in seen);seen.add(key)
        shape_key=(loc.part,shape_path);shape_data=(loc.shape_id,loc.hidden_shape,loc.kind)
        need(shape_key not in shape_paths or shape_paths[shape_key]==shape_data);shape_paths[shape_key]=shape_data
        id_key=(loc.part,loc.shape_id);need(id_key not in shape_ids or shape_ids[id_key]==shape_path);shape_ids[id_key]=shape_path
        need(cursor<=loc.start_char<loc.end_char<=end and 0<=loc.paragraph_start<loc.paragraph_end<=1000000 and
            loc.end_char-loc.start_char==loc.paragraph_end-loc.paragraph_start)
        need(all(c=='\n' for c in quote[cursor-start:loc.start_char-start]));cursor=loc.end_char
    need(all(c=='\n' for c in quote[cursor-start:]));return origin


def current_pptx_origin(library,citation):
    library.validate_citation(citation);source=library.get(citation.document_id)
    if source.format is not TextFormat.PPTX:return None
    parsed=source.pptx_origin
    if type(parsed) is not PptxStreamOrigin:raise ValueError('pptx_origin_required')
    locations=tuple(PptxReferenceSpan(l.slide_number,l.slide_id,l.slide_part,l.part,l.shape_id,l.kind,l.element_path,
        l.row,l.column,l.hidden_slide,l.hidden_shape,l.start,l.end,l.paragraph_start,l.paragraph_end)
        for l in library.locate_pptx(citation))
    result=PptxReferenceOrigin(parsed.asset_id,parsed.stream,source.input_sha256,source.parser_version,
        parsed.presentation_namespace,parsed.drawing_namespace,parsed.main_part,locations,parsed.warnings)
    return validate_pptx_origin(result,citation.start,citation.end,citation.quote,citation.document_id)


def current_reference_origins(library,citation):
    from .docx_reference import current_docx_origin
    if library.get(citation.document_id).format is TextFormat.PDF:raise ValueError('pdf_typed_projection_pending')
    if library.get(citation.document_id).format is TextFormat.PPTX:return None,current_pptx_origin(library,citation)
    return current_docx_origin(library,citation),None


def pptx_origin_from_wire(row,start,end,quote,document_id=None):
    if type(row) is not dict or set(row)!={f.name for f in fields(PptxReferenceOrigin)}:
        raise ValueError('invalid_pptx_reference_origin')
    if type(row['locations']) is not list or not 1<=len(row['locations'])<=400 or type(row['warnings']) is not list:
        raise ValueError('invalid_pptx_reference_origin')
    names={f.name for f in fields(PptxReferenceSpan)}
    if any(type(p) is not dict or set(p)!=names for p in row['locations']):raise ValueError('invalid_pptx_reference_origin')
    result=PptxReferenceOrigin(**{**row,'locations':tuple(PptxReferenceSpan(**p) for p in row['locations']),
        'warnings':tuple(row['warnings'])})
    return validate_pptx_origin(result,start,end,quote,document_id)


def pptx_location_label(loc,stream):
    label=f'슬라이드 {loc.slide_number} · '+('본문' if stream=='slide' else '발표자 노트')+f' · 도형 {loc.shape_id}'
    if loc.kind=='table_cell':label+=f' · 표 {loc.row}행 {loc.column}셀'
    paragraph=re.search(r'/a:p\[([0-9]+)\]$',loc.element_path)
    if paragraph:label+=' · 문단 '+paragraph.group(1)
    if loc.hidden_slide or loc.hidden_shape:label+=' · 숨김 포함'
    return label
