"""PDF text-layer extraction ONLY in the owned resource-limited child.

Never call this in a UI thread, ASGI event loop, or an unrestricted parser process.
No file paths, passwords, OCR, images/actions/attachments or network operations.
"""
import hashlib
from io import BytesIO
import json
import logging

from .pdf_contract import (PARSER, MAX_INPUT, MAX_PAGES, MAX_CHARACTERS, MAX_PAGE_DECODED,
    MAX_TOTAL_DECODED, MAX_REPLY, PdfDenied, BASE_WARNINGS)


def extract_pdf_reply(value):
    """Return a bounded status packet; only the fixed child host calls this."""
    try:
        if type(value) is not bytes or not 1 <= len(value) <= MAX_INPUT: raise PdfDenied()
        result = _extract(value)
        raw = json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if len(raw) > MAX_REPLY: raise PdfDenied('pdf_resource_limit')
        return raw
    except PdfDenied as exc: code = exc.code
    except (MemoryError, RecursionError): code = 'pdf_resource_limit'
    except Exception: code = 'pdf_invalid'
    return json.dumps(dict(v=1, status='error', code=code), separators=(',', ':')).encode('ascii')


def _extract(value):
    import pypdf
    from pypdf import PdfReader, Configuration, apply_configuration
    from pypdf.errors import LimitReachedError, DependencyError
    from pypdf.generic import DictionaryObject, ArrayObject, StreamObject, IndirectObject
    if pypdf.__version__ != '6.21.1': raise PdfDenied('pdf_unsupported_runtime')
    # Fail at discovery, before pypdf's default empty-password verification.
    # This private hook is deliberately pinned/tested only for 6.21.1.
    class RejectEncryptedReader(PdfReader):
        def _handle_encryption(self, password): raise PdfDenied('pdf_encrypted')
    config = Configuration(jbig2dec_binary=None, disable_legacy_handling=True,
        maximum_declared_stream_length=MAX_PAGE_DECODED,
        array_based_stream_maximum_output_length=MAX_PAGE_DECODED,
        zlib_maximum_output_length=MAX_PAGE_DECODED,
        lzw_maximum_output_length=MAX_PAGE_DECODED, run_length_maximum_output_length=MAX_PAGE_DECODED,
        brotli_maximum_output_length=MAX_PAGE_DECODED, jbig2_maximum_output_length=MAX_PAGE_DECODED,
        image_maximum_buffer_size=MAX_PAGE_DECODED, stream_decoding_work_maximum_length=32*1024*1024,
        array_maximum_element_count=10000, dictionary_maximum_element_count=4096,
        stream_filters_maximum_length=8, stream_parsing_work_maximum_count=500000,
        page_tree_maximum_entries=4096, page_tree_maximum_depth=64,
        xform_maximum_invocations_per_extraction=128)
    class DropPrivateWarnings(logging.Handler):
        seen = False
        def emit(self, record): self.seen = True
    log = logging.getLogger('pypdf'); handler = DropPrivateWarnings()
    handlers, propagate, level = log.handlers[:], log.propagate, log.level
    log.handlers = [handler]; log.propagate = False; log.setLevel(logging.WARNING)
    stream = BytesIO(value); reader = None
    try:
        with apply_configuration(config):
            reader = RejectEncryptedReader(stream, strict=True, root_object_recovery_limit=1000)
            if reader.is_encrypted: raise PdfDenied('pdf_encrypted')
            count = len(reader.pages)
            if not 1 <= count <= MAX_PAGES: raise PdfDenied('pdf_page_limit')
            decoded = {}; total = 0; nodes = set(); blocks = []; texts = []; position = 0
            for number, page in enumerate(reader.pages, 1):
                visited = set(); page_bytes = 0
                def visit(obj, depth=0):
                    nonlocal total, page_bytes
                    if depth > 64: raise PdfDenied('pdf_resource_limit')
                    if isinstance(obj, IndirectObject): obj = obj.get_object()
                    identity = id(obj)
                    if identity in visited: return
                    visited.add(identity)
                    nodes.add(identity)
                    if len(nodes) > 20000: raise PdfDenied('pdf_resource_limit')
                    if isinstance(obj, StreamObject):
                        if obj.get('/Subtype') == '/Image' or obj.get('/Type') in ('/EmbeddedFile','/Metadata'): return
                        if identity not in decoded:
                            raw = obj.get_data()
                            if len(raw) > MAX_PAGE_DECODED: raise PdfDenied('pdf_decoded_limit')
                            total += len(raw)
                            # Keep the object reference to prevent id reuse.
                            decoded[identity] = (obj, len(raw))
                            if total > MAX_TOTAL_DECODED: raise PdfDenied('pdf_decoded_limit')
                        page_bytes += decoded[identity][1]
                        if page_bytes > MAX_PAGE_DECODED: raise PdfDenied('pdf_decoded_limit')
                    if isinstance(obj, DictionaryObject):
                        for key, item in obj.items():
                            if key not in ('/Parent','/P','/Annots','/A','/AA','/OpenAction','/Metadata','/EmbeddedFiles','/AP'):
                                visit(item, depth+1)
                    elif isinstance(obj, ArrayObject):
                        for item in obj: visit(item, depth+1)
                for key in ('/Contents','/Resources'):
                    if key in page: visit(page.raw_get(key))
                fragments = 0
                def visitor(text, *args):
                    nonlocal fragments
                    fragments += len(text)
                    if fragments+position > MAX_CHARACTERS: raise PdfDenied('pdf_text_limit')
                text = page.extract_text(extraction_mode='plain', visitor_text=visitor)
                text = text.replace('\r\n','\n').replace('\r','\n')
                if not text.strip(): text = ''
                if number > 1: position += 2
                end = position+len(text)
                if end > MAX_CHARACTERS: raise PdfDenied('pdf_text_limit')
                if any((ord(c)<32 and c not in '\n\t') or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in text):
                    raise PdfDenied()
                blocks.append(dict(number=number, start=position, end=end, decoded_bytes=page_bytes))
                texts.append(text); position = end
            text = '\n\n'.join(texts)
            if not text.strip(): raise PdfDenied('pdf_no_text')
            warning = set(BASE_WARNINGS)
            if any(not x for x in texts): warning.add('empty_pages_present')
            if handler.seen: warning.add('parser_warnings_present')
            if '\ufffd' in text: warning.add('replacement_characters_present')
            return dict(v=1, status='ok', parser_version=PARSER, input_sha256=hashlib.sha256(value).hexdigest(),
                content_sha256=hashlib.sha256(text.encode('utf-8')).hexdigest(), text=text, pages=blocks,
                warnings=sorted(warning), decoded_total_bytes=total)
    except LimitReachedError: raise PdfDenied('pdf_resource_limit') from None
    except DependencyError: raise PdfDenied('pdf_unsupported_filter') from None
    finally:
        if reader is not None: reader.close()
        stream.close()
        log.handlers = handlers; log.propagate = propagate; log.setLevel(level)
