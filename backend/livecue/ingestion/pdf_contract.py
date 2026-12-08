"""Bounded PDF extraction value/schema; importing this module never imports pypdf."""
from dataclasses import dataclass, field
import hashlib
import json
import re

PARSER = 'pypdf-6.21.1-plain-v1'
MAX_INPUT = 20*1024*1024
MAX_PAGES = 128
MAX_CHARACTERS = 500000
MAX_PAGE_DECODED = 8*1024*1024
MAX_TOTAL_DECODED = 64*1024*1024
MAX_REPLY = 3*1024*1024
ERRORS = frozenset(('pdf_invalid', 'pdf_encrypted', 'pdf_page_limit', 'pdf_decoded_limit',
    'pdf_text_limit', 'pdf_no_text', 'pdf_resource_limit', 'pdf_unsupported_runtime', 'pdf_unsupported_filter'))
BASE_WARNINGS = ('annotations_actions_ignored', 'no_ocr', 'text_order_not_visual')
WARNINGS = frozenset(BASE_WARNINGS+('empty_pages_present', 'parser_warnings_present', 'replacement_characters_present'))


class PdfDenied(ValueError):
    def __init__(self, code='pdf_invalid'):
        self.code = code if code in ERRORS else 'pdf_invalid'
        super().__init__(self.code)


@dataclass(frozen=True)
class PdfPage:
    number: int
    start: int
    end: int
    decoded_bytes: int


@dataclass(frozen=True)
class PdfText:
    input_sha256: str
    content_sha256: str
    text: str = field(repr=False)
    pages: tuple[PdfPage, ...] = field(repr=False)
    warnings: tuple[str, ...]
    decoded_total_bytes: int
    parser_version: str = PARSER


@dataclass(frozen=True)
class PdfFailure:
    code: str


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _text(value):
    return (type(value) is str and len(value) <= MAX_CHARACTERS
        and all((ord(c) >= 32 or c in '\n\t') and not 0xD800 <= ord(c) <= 0xDFFF and ord(c) != 127 for c in value))


def _pairs(items):
    result = {}
    for k, v in items:
        if k in result: raise PdfDenied()
        result[k] = v
    return result


def _number(raw):
    if len(raw) > 10: raise PdfDenied()
    return int(raw)


def _invalid(raw): raise PdfDenied()


def decode_pdf_reply(raw, *, expected_sha256):
    """Validate a complete untrusted child reply. Error packets contain only codes."""
    if (type(raw) is not bytes or not 1 <= len(raw) <= MAX_REPLY
            or type(expected_sha256) is not str or re.fullmatch('[0-9a-f]{64}', expected_sha256) is None):
        raise PdfDenied()
    try:
        text = raw.decode('utf-8', 'strict')
        depth = 0; quoted = escaped = False
        for c in text:
            if quoted:
                if escaped: escaped = False
                elif c == '\\': escaped = True
                elif c == '"': quoted = False
            elif c == '"': quoted = True
            elif c in '[{':
                depth += 1
                if depth > 4: raise PdfDenied()
            elif c in ']}': depth -= 1
        row = json.loads(text, object_pairs_hook=_pairs, parse_int=_number, parse_float=_invalid, parse_constant=_invalid)
        if type(row) is not dict or type(row.get('v')) is not int or row['v'] != 1:
            raise PdfDenied()
        if row.get('status') == 'error':
            if set(row) != {'v','status','code'} or type(row['code']) is not str or row['code'] not in ERRORS:
                raise PdfDenied()
            return PdfFailure(row['code'])
        if (set(row) != {'v','status','parser_version','input_sha256','content_sha256','text','pages','warnings','decoded_total_bytes'}
                or row['status'] != 'ok' or row['parser_version'] != PARSER
                or row['input_sha256'] != expected_sha256 or not _text(row['text']) or not row['text'].strip()
                or row['content_sha256'] != hashlib.sha256(row['text'].encode('utf-8')).hexdigest()
                or type(row['pages']) is not list or not 1 <= len(row['pages']) <= MAX_PAGES
                or type(row['warnings']) is not list or any(type(x) is not str or x not in WARNINGS for x in row['warnings'])
                or row['warnings'] != sorted(set(row['warnings'])) or not set(BASE_WARNINGS).issubset(row['warnings'])
                or not _integer(row['decoded_total_bytes'], 0, MAX_TOTAL_DECODED)):
            raise PdfDenied()
        pages = []; prior_end = -2; empty = False
        for number, p in enumerate(row['pages'], 1):
            if (type(p) is not dict or set(p) != {'number','start','end','decoded_bytes'}
                    or not _integer(p['number'], number, number)
                    or not _integer(p['start'], prior_end+2, prior_end+2)
                    or not _integer(p['end'], p['start'], len(row['text']))
                    or not _integer(p['decoded_bytes'], 0, MAX_PAGE_DECODED)):
                raise PdfDenied()
            if number > 1 and row['text'][prior_end:p['start']] != '\n\n': raise PdfDenied()
            fragment = row['text'][p['start']:p['end']]
            if fragment and not fragment.strip(): raise PdfDenied()
            empty = empty or not fragment
            pages.append(PdfPage(**p)); prior_end = p['end']
        if (prior_end != len(row['text']) or empty != ('empty_pages_present' in row['warnings'])
                or ('\ufffd' in row['text']) != ('replacement_characters_present' in row['warnings'])
                or row['decoded_total_bytes'] > sum(p.decoded_bytes for p in pages)):
            raise PdfDenied()
        return PdfText(expected_sha256, row['content_sha256'], row['text'], tuple(pages),
            tuple(row['warnings']), row['decoded_total_bytes'])
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        raise PdfDenied() from None
