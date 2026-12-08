"""Memory-only DOCX main-story paragraphs/tables with exact XML locators.

No paths, network, Office automation, macro execution, or material registration.
Call only on a bounded worker; cancellation is mandatory.
"""
from dataclasses import dataclass, field, fields
import hashlib
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib

from ..providers.contracts import Cancellation
from .opc import OpcDenied,check_cancelled,part_name as _part_name,index_package as _zip_index,PackageParts as _Parts

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
STRICT_W = 'http://purl.oclc.org/ooxml/wordprocessingml/main'
REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
CT = 'http://schemas.openxmlformats.org/package/2006/content-types'
OFFICE_REL = {'http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument', 'http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument'}
DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml'


class DocxDenied(ValueError):
    def __init__(self, code): self.code = code; super().__init__(code)


@dataclass(frozen=True)
class DocxLimits:
    input_bytes: int = 20 * 1024 * 1024
    package_parts: int = 4096
    central_bytes: int = 2 * 1024 * 1024
    declared_package_bytes: int = 100 * 1024 * 1024
    xml_part_bytes: int = 8 * 1024 * 1024
    xml_total_bytes: int = 10 * 1024 * 1024
    xml_nodes: int = 100000
    xml_depth: int = 64
    paragraphs: int = 10000
    text_characters: int = 1000000


@dataclass(frozen=True)
class DocxBlock:
    part: str
    element_path: str
    start: int
    end: int
    text: str = field(repr=False)


@dataclass(frozen=True)
class DocxText:
    input_sha256: str
    content_sha256: str
    main_part: str
    word_namespace: str
    text: str = field(repr=False)
    blocks: tuple[DocxBlock, ...] = field(repr=False)
    warnings: tuple[str, ...] = ()
    parser_version: str = 'docx-main-story-v1'


def _check(cancellation):
    try: check_cancelled(cancellation)
    except OpcDenied as error: raise DocxDenied('docx_'+error.code.removeprefix('opc_')) from None


def _parse(value, cancellation, limits):
    archive, entries = _zip_index(value, limits, cancellation)
    with archive:
        parts = _Parts(value, archive, entries, limits, cancellation); warnings = set()
        relationships = parts.xml('_rels/.rels')
        if relationships.tag != f'{{{REL}}}Relationships': raise DocxDenied('docx_relationship_schema')
        main = []; ids = set()
        for relation in relationships:
            _check(cancellation)
            if relation.tag != f'{{{REL}}}Relationship': raise DocxDenied('docx_relationship_schema')
            if not relation.get('Id') or relation.get('Id') in ids: raise DocxDenied('docx_relationship_id')
            ids.add(relation.get('Id'))
            if relation.get('Type') in OFFICE_REL:
                if relation.get('TargetMode', 'Internal') != 'Internal': raise DocxDenied('docx_external_main_part')
                main.append(_part_name(relation.get('Target'), absolute=True))
            elif relation.get('TargetMode') == 'External': warnings.add('external_package_relationship_ignored')
        if len(main) != 1: raise DocxDenied('docx_single_main_part_required')
        main = main[0]; types = parts.xml('[Content_Types].xml')
        if types.tag != f'{{{CT}}}Types': raise DocxDenied('docx_content_type_schema')
        overrides = {}; defaults = {}
        for item in types:
            kind = item.get('ContentType', '')
            if 'macroenabled' in kind.lower() or 'vbaproject' in kind.lower(): raise DocxDenied('docx_macros_not_supported')
            if item.tag == f'{{{CT}}}Override':
                name = _part_name(item.get('PartName'), absolute=True)
                if name in overrides: raise DocxDenied('docx_duplicate_content_type')
                overrides[name] = kind
            elif item.tag == f'{{{CT}}}Default':
                ext = item.get('Extension', '')
                if not ext or ext in defaults: raise DocxDenied('docx_duplicate_content_type')
                defaults[ext] = kind
            else: raise DocxDenied('docx_content_type_schema')
        if overrides.get(main, defaults.get(main.rsplit('.', 1)[-1])) != DOCX_MIME: raise DocxDenied('docx_main_content_type')
        root = parts.xml(main); ns = root.tag[1:].split('}', 1)[0] if root.tag.startswith('{') else ''
        if ns not in (W, STRICT_W) or root.tag != f'{{{ns}}}document': raise DocxDenied('docx_document_schema')
        bodies = [x for x in root if x.tag == f'{{{ns}}}body']
        if len(bodies) != 1: raise DocxDenied('docx_single_body_required')
        if any(re.search(r'/(?:header\d*|footer\d*|footnotes|endnotes|comments)\.xml$', n, re.I) for n in entries): warnings.add('ancillary_stories_omitted')
        blocks = []; texts = []; characters = 0
        def local(element): return element.tag[len(ns) + 2:] if element.tag.startswith('{' + ns + '}') else ''
        omitted = {'drawing', 'pict', 'object', 'txbxContent', 'altChunk', 'subDoc'}
        def inline(element, output):
            _check(cancellation); name = local(element)
            if name in ('del', 'moveFrom', 'delText'):
                warnings.add('tracked_deletions_omitted'); return
            if name in omitted:
                warnings.add('non_body_or_embedded_content_omitted'); return
            if element.tag.endswith('}AlternateContent'):
                warnings.add('alternate_content_omitted'); return
            if not name or name == 'sym':
                warnings.add('unsupported_inline_content_omitted'); return
            if name == 't': output.append(element.text or ''); return
            if name in ('tab', 'ptab'): output.append('\t'); return
            if name in ('br', 'cr'): output.append('\n'); return
            if name == 'noBreakHyphen': output.append('\u2011'); return
            if name == 'softHyphen': output.append('\u00ad'); return
            if name in ('instrText', 'fldChar', 'fldSimple'): warnings.add('fields_not_evaluated')
            if name == 'instrText': return
            if name in ('ins', 'moveTo'): warnings.add('tracked_insertions_current_view')
            if name == 'hyperlink': warnings.add('hyperlink_display_text_only')
            if name in ('vanish', 'webHidden'): warnings.add('visibility_not_rendered')
            for child in element: inline(child, output)
        def walk(parent, prefix):
            nonlocal characters
            counts = {}
            for element in parent:
                _check(cancellation); name = local(element)
                if not name:
                    if element.tag.endswith('}AlternateContent'): warnings.add('alternate_content_omitted')
                    else: warnings.add('unsupported_body_container_omitted')
                    continue
                counts[name] = counts.get(name, 0) + 1; locator = prefix + f'/w:{name}[{counts[name]}]'
                if name == 'p':
                    if len(blocks) >= limits.paragraphs: raise DocxDenied('docx_paragraph_limit')
                    output = []; inline(element, output); text = ''.join(output)
                    if blocks: texts.append('\n'); characters += 1
                    start = characters; characters += len(text)
                    if characters > limits.text_characters: raise DocxDenied('docx_text_limit')
                    blocks.append(DocxBlock(main, locator, start, characters, text)); texts.append(text)
                elif name in ('tbl', 'tr', 'tc', 'sdt', 'sdtContent', 'customXml', 'ins', 'moveTo'):
                    if name in ('ins', 'moveTo'): warnings.add('tracked_insertions_current_view')
                    walk(element, locator)
                elif name in ('del', 'moveFrom'): warnings.add('tracked_deletions_omitted')
                elif name in omitted: warnings.add('non_body_or_embedded_content_omitted')
                elif name not in ('sectPr', 'tblPr', 'tblGrid', 'trPr', 'tcPr', 'sdtPr', 'sdtEndPr', 'bookmarkStart', 'bookmarkEnd', 'proofErr', 'permStart', 'permEnd'):
                    warnings.add('unsupported_body_container_omitted')
        walk(bodies[0], '/w:document/w:body'); text = ''.join(texts)
        if not text.strip(): raise DocxDenied('docx_empty_extraction')
        _check(cancellation)
        return DocxText(hashlib.sha256(value).hexdigest(), hashlib.sha256(text.encode('utf-8')).hexdigest(), main, ns, text, tuple(blocks), tuple(sorted(warnings)))


def parse_docx(value, cancellation, *, limits=DocxLimits()):
    """Extract bytes already selected by a caller; no registration or UI IO.

    XML paragraph/cell paths identify this exact input hash, not rendered pages.
    The eventual importer must bind them to the material's current revision.
    """
    if type(cancellation) is not Cancellation: raise DocxDenied('docx_cancellation_required')
    _check(cancellation)
    if type(limits) is not DocxLimits: raise DocxDenied('docx_invalid_limits')
    maximum = DocxLimits()
    if any(type(getattr(limits, f.name)) is not int or not 0 < getattr(limits, f.name) <= getattr(maximum, f.name) for f in fields(maximum)): raise DocxDenied('docx_invalid_limits')
    if type(value) is not bytes or not 0 < len(value) <= limits.input_bytes: raise DocxDenied('docx_input_bytes_limit')
    try: return _parse(value, cancellation, limits)
    except DocxDenied: raise
    except OpcDenied as error: raise DocxDenied('docx_'+error.code.removeprefix('opc_')) from None
    except (zipfile.BadZipFile, zlib.error, ET.ParseError, UnicodeError, struct.error, KeyError, OverflowError, RuntimeError):
        raise DocxDenied('docx_invalid_package_or_xml') from None
