"""Bytes-only synthetic OOXML packages; no real documents or new packages."""
from dataclasses import replace
import hashlib
import io
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch
import warnings
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
import zipfile

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
from backend.livecue.ingestion.docx import Cancellation, DocxDenied, DocxLimits, DOCX_MIME, OFFICE_REL, W, STRICT_W, REL, CT, parse_docx


def paragraph(text): return '<w:p><w:r><w:t xml:space="preserve">' + escape(text) + '</w:t></w:r></w:p>'


def package(body='', *, main='word/document.xml', namespace=W, raw_main=None, extra=(), relation_target=None, relation_mode='', main_type=DOCX_MIME, types=None, relations=None, compression=zipfile.ZIP_DEFLATED):
    relation_type = 'http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument' if namespace == STRICT_W else 'http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument'
    relationship = relations if relations is not None else f'<Relationships xmlns="{REL}"><Relationship Id="rId1" Type="{relation_type}" Target="{relation_target or main}" {relation_mode}/></Relationships>'
    content_types = types if types is not None else f'<Types xmlns="{CT}"><Override PartName="/{main}" ContentType="{main_type}"/></Types>'
    content = raw_main if raw_main is not None else f'<w:document xmlns:w="{namespace}"><w:body>{body}</w:body></w:document>'.encode()
    result = io.BytesIO()
    with zipfile.ZipFile(result, 'w', compression=compression) as archive:
        archive.writestr('_rels/.rels', relationship); archive.writestr('[Content_Types].xml', content_types); archive.writestr(main, content)
        for name, value in extra: archive.writestr(name, value)
    return result.getvalue()


def forge_size(value, member, size):
    data = bytearray(value)
    with zipfile.ZipFile(io.BytesIO(value)) as archive:
        info = archive.getinfo(member); pos = archive.start_dir
        struct.pack_into('<I', data, info.header_offset + 22, size)
        while data[pos:pos + 4] == b'PK\x01\x02':
            name_len, extra_len, comment_len = struct.unpack_from('<3H', data, pos + 28)
            if data[pos + 46:pos + 46 + name_len].decode() == member:
                struct.pack_into('<I', data, pos + 24, size); return bytes(data)
            pos += 46 + name_len + extra_len + comment_len
    raise AssertionError('fixture member not found')


class DocxTests(unittest.TestCase):
    def parse(self, value, **kwargs): return parse_docx(value, Cancellation(100, lambda: 0), **kwargs)
    def denied(self, value, code=None, **kwargs):
        with self.assertRaises(DocxDenied) as caught: self.parse(value, **kwargs)
        if code is not None: self.assertEqual(caught.exception.code, code)
        return caught.exception
    def test_korean_unicode_space_runs_and_offsets_preserved(self):
        body = '<w:p><w:r><w:t xml:space="preserve"> 한글😀 </w:t></w:r><w:r><w:t>é끝</w:t></w:r></w:p>' + paragraph('둘째')
        value = package(body); result = self.parse(value)
        self.assertEqual(result.text, ' 한글😀 é끝\n둘째'); self.assertEqual(result.input_sha256, hashlib.sha256(value).hexdigest())
        self.assertEqual(result.content_sha256, hashlib.sha256(result.text.encode()).hexdigest()); self.assertEqual(result.warnings, ())
        for block in result.blocks: self.assertEqual(result.text[block.start:block.end], block.text)
    def test_table_row_cell_and_nested_table_locators(self):
        body = paragraph('본문') + '<w:tbl><w:tr><w:tc>' + paragraph('셀1') + '<w:tbl><w:tr><w:tc>' + paragraph('중첩') + '</w:tc></w:tr></w:tbl>' + paragraph('셀1둘째') + '</w:tc><w:tc>' + paragraph('셀2') + '</w:tc></w:tr></w:tbl>'
        result = self.parse(package(body)); self.assertEqual(result.text, '본문\n셀1\n중첩\n셀1둘째\n셀2')
        self.assertTrue(result.blocks[2].element_path.endswith('/w:tbl[1]/w:tr[1]/w:tc[1]/w:tbl[1]/w:tr[1]/w:tc[1]/w:p[1]'))
        self.assertTrue(result.blocks[3].element_path.endswith('/w:tc[1]/w:p[2]')); self.assertTrue(result.blocks[4].element_path.endswith('/w:tc[2]/w:p[1]'))
    def test_locators_resolve_against_original_xml_and_do_not_invent_pages(self):
        value = package(paragraph('A') + '<w:tbl><w:tr><w:tc>' + paragraph('B') + '</w:tc></w:tr></w:tbl>'); result = self.parse(value)
        with zipfile.ZipFile(io.BytesIO(value)) as archive: tree = ET.fromstring(archive.read(result.main_part))
        for block in result.blocks:
            node = tree.find(block.element_path.removeprefix('/w:document/'), {'w': result.word_namespace})
            self.assertIsNotNone(node); self.assertEqual(''.join(t.text or '' for t in node.iter(f'{{{W}}}t')), block.text)
        self.assertFalse(hasattr(result, 'page_number'))
    def test_main_part_is_resolved_from_relationship_including_absolute_package_uri(self):
        result = self.parse(package(paragraph('다른 위치'), main='stories/main.xml', relation_target='/stories/main.xml'))
        self.assertEqual(result.main_part, 'stories/main.xml'); self.assertEqual(result.blocks[0].part, 'stories/main.xml')
    def test_strict_namespace_and_default_content_type(self):
        types = f'<Types xmlns="{CT}"><Default Extension="xml" ContentType="{DOCX_MIME}"/></Types>'
        result = self.parse(package(paragraph('Strict'), namespace=STRICT_W, types=types)); self.assertEqual(result.word_namespace, STRICT_W); self.assertEqual(result.text, 'Strict')
    def test_empty_paragraphs_preserve_structural_indexes(self):
        result = self.parse(package('<w:p/>' + paragraph('둘') + '<w:p/>'))
        self.assertEqual(result.text, '\n둘\n'); self.assertEqual(len(result.blocks), 3); self.assertTrue(result.blocks[1].element_path.endswith('/w:p[2]')); self.assertEqual(result.blocks[0].start, result.blocks[0].end)
    def test_line_break_tabs_and_hyphens(self):
        body = '<w:p><w:r><w:t>A</w:t><w:tab/><w:t>B</w:t><w:br w:type="page"/><w:t>C</w:t><w:noBreakHyphen/><w:softHyphen/></w:r></w:p>'
        self.assertEqual(self.parse(package(body)).text, 'A\tB\nC\u2011\u00ad')
    def test_tracked_deletions_omitted_insertions_reported(self):
        body = '<w:p><w:del><w:r><w:delText>삭제</w:delText></w:r></w:del><w:ins><w:r><w:t>추가</w:t></w:r></w:ins><w:moveFrom><w:r><w:t>과거</w:t></w:r></w:moveFrom></w:p>'
        result = self.parse(package(body)); self.assertEqual(result.text, '추가'); self.assertIn('tracked_deletions_omitted', result.warnings); self.assertIn('tracked_insertions_current_view', result.warnings)
    def test_field_instructions_not_executed_hyperlink_display_only(self):
        body = '<w:p><w:r><w:instrText>INCLUDETEXT file:///C:/private</w:instrText></w:r><w:fldSimple w:instr="DDE malicious"><w:r><w:t>표시값</w:t></w:r></w:fldSimple><w:hyperlink w:anchor="ignored"><w:r><w:t>링크</w:t></w:r></w:hyperlink></w:p>'
        value = package(body)
        with patch('builtins.open', side_effect=AssertionError('no files')), patch('socket.socket', side_effect=AssertionError('no sockets')), patch('subprocess.Popen', side_effect=AssertionError('no process')):
            result = self.parse(value)
        self.assertEqual(result.text, '표시값링크'); self.assertIn('fields_not_evaluated', result.warnings); self.assertIn('hyperlink_display_text_only', result.warnings)
    def test_ancillary_stories_drawing_and_math_are_not_silent_success(self):
        body = '<w:p><w:r><w:t>본문</w:t><w:drawing><w:txbxContent>' + paragraph('도형') + '</w:txbxContent></w:drawing></w:r><m:oMath xmlns:m="urn:synthetic-math"><m:t>수식</m:t></m:oMath></w:p>'
        result = self.parse(package(body, extra=(('word/header1.xml', b'unread synthetic header'), ('word/footnotes.xml', b'unread synthetic note'))))
        self.assertEqual(result.text, '본문'); self.assertIn('ancillary_stories_omitted', result.warnings); self.assertIn('non_body_or_embedded_content_omitted', result.warnings); self.assertIn('unsupported_inline_content_omitted', result.warnings)
    def test_alternate_content_never_duplicates_choice_and_fallback(self):
        body = paragraph('유지') + '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"><mc:Choice>' + paragraph('선택') + '</mc:Choice><mc:Fallback>' + paragraph('대체') + '</mc:Fallback></mc:AlternateContent>'
        result = self.parse(package(body)); self.assertEqual(result.text, '유지'); self.assertIn('alternate_content_omitted', result.warnings)
    def test_content_controls_keep_real_structural_paths(self):
        body = '<w:sdt><w:sdtPr/><w:sdtContent>' + paragraph('입력값') + '</w:sdtContent></w:sdt>'
        result = self.parse(package(body)); self.assertEqual(result.text, '입력값'); self.assertTrue(result.blocks[0].element_path.endswith('/w:sdt[1]/w:sdtContent[1]/w:p[1]'))
    def test_external_main_relationship_or_traversal_never_followed(self):
        self.denied(package(paragraph('x'), relation_target='https://example.invalid/doc.xml', relation_mode='TargetMode="External"'), 'docx_external_main_part')
        for target in ('../outside.xml', 'C:\\private.xml', 'https://example.invalid/x', 'a/../b.xml'):
            self.denied(package(paragraph('x'), relation_target=target), 'docx_unsafe_part_name')
    def test_macro_parts_and_macro_content_types_rejected(self):
        self.denied(package(paragraph('x'), extra=(('word/vbaProject.bin', b'synthetic inert bytes'),)), 'docx_macros_not_supported')
        self.denied(package(paragraph('x'), main_type='application/vnd.ms-word.document.macroEnabled.main+xml'), 'docx_macros_not_supported')
    def test_duplicate_parts_and_unsafe_package_names(self):
        with warnings.catch_warnings():
            warnings.simplefilter('ignore'); value = package(paragraph('x'), extra=(('word/document.xml', b'duplicate'),))
        self.denied(value, 'docx_duplicate_part')
        for name in ('../escape.xml', '/absolute.xml', 'folder\\bad.xml'):
            value = package(paragraph('x'), extra=((name, b'not read'),))
            if '\\' in name: value = value.replace(name.replace('\\', '/').encode(), name.encode())
            self.denied(value, 'docx_unsafe_part_name')
    def test_raw_nul_member_name_not_silently_truncated(self):
        value = package(paragraph('x'), extra=(('badXfile.xml', b'not read'),)); value = value.replace(b'badXfile.xml', b'bad\x00file.xml')
        self.denied(value, 'docx_unsafe_part_name')
    def test_encrypted_or_symlink_metadata_rejected(self):
        value = package(paragraph('x')); data = bytearray(value)
        with zipfile.ZipFile(io.BytesIO(value)) as archive: central = archive.start_dir
        struct.pack_into('<I', data, central + 38, 0o120777 << 16)
        self.denied(bytes(data), 'docx_encrypted_or_symlink')
        data = bytearray(value); struct.pack_into('<H', data, central + 8, 1)
        self.denied(bytes(data), 'docx_encrypted_or_symlink')
    def test_fake_small_declared_size_cannot_inflate_bomb(self):
        value = package(paragraph('x' * 10000)); value = forge_size(value, 'word/document.xml', 4)
        self.denied(value, 'docx_xml_actual_size')
    def test_crc_corruption_and_local_header_name_mismatch(self):
        value = package(paragraph('synthetic'), compression=zipfile.ZIP_STORED)
        with zipfile.ZipFile(io.BytesIO(value)) as archive: info = archive.getinfo('word/document.xml')
        data = bytearray(value); data[info.header_offset + 30 + len(info.filename)] ^= 1
        self.denied(bytes(data), 'docx_part_integrity')
        data = bytearray(value); data[info.header_offset + 30] = ord('X')
        self.denied(bytes(data), 'docx_local_header_mismatch')
    def test_dtd_and_entities_blocked_in_utf8_and_utf16(self):
        for encoding in ('utf-8', 'utf-16'):
            xml = '<!DOCTYPE document [<!ENTITY ext SYSTEM "file:///C:/private">]><w:document xmlns:w="' + W + '"><w:body>' + paragraph('x') + '</w:body></w:document>'
            self.denied(package(raw_main=xml.encode(encoding)), 'docx_xml_dtd_or_entity')
    def test_utf16_body_supported_and_invalid_encoding_rejected(self):
        xml = '<?xml version="1.0" encoding="UTF-16"?><w:document xmlns:w="' + W + '"><w:body>' + paragraph('한글') + '</w:body></w:document>'
        self.assertEqual(self.parse(package(raw_main=xml.encode('utf-16'))).text, '한글')
        self.denied(package(raw_main=b'\xff'), 'docx_xml_encoding')
    def test_xml_depth_and_node_budget(self):
        body = '<w:ins>' * 20 + paragraph('깊이') + '</w:ins>' * 20
        self.denied(package(body), 'docx_xml_complexity', limits=replace(DocxLimits(), xml_depth=8))
        self.denied(package(paragraph('x')), 'docx_xml_complexity', limits=replace(DocxLimits(), xml_nodes=4))
    def test_input_package_xml_and_extracted_text_limits(self):
        value = package(paragraph('한글내용') + paragraph('둘째'))
        cases = [('input_bytes', 1, 'docx_input_bytes_limit'), ('package_parts', 2, 'docx_zip_metadata_limit'), ('central_bytes', 10, 'docx_zip_metadata_limit'), ('declared_package_bytes', 1, 'docx_declared_package_limit'), ('xml_part_bytes', 16, 'docx_xml_part_limit'), ('xml_total_bytes', 100, 'docx_xml_total_limit'), ('paragraphs', 1, 'docx_paragraph_limit'), ('text_characters', 3, 'docx_text_limit')]
        for name, limit, code in cases:
            with self.subTest(name=name): self.denied(value, code, limits=replace(DocxLimits(), **{name: limit}))
        self.assertEqual(self.parse(package(paragraph('😀가')), limits=replace(DocxLimits(), text_characters=2)).text, '😀가')
    def test_empty_no_main_body_and_wrong_content_type_are_not_success(self):
        self.denied(package('<w:p/>'), 'docx_empty_extraction')
        self.denied(package('<w:p><w:r><w:drawing/></w:r></w:p>'), 'docx_empty_extraction')
        self.denied(package(raw_main=f'<w:document xmlns:w="{W}">'.encode() + b'</w:document>'), 'docx_single_body_required')
        self.denied(package(paragraph('x'), main_type='application/not-docx'), 'docx_main_content_type')
    def test_missing_parts_multiple_main_relationships_and_malformed_xml(self):
        self.denied(package(paragraph('x'), relation_target='missing.xml'), 'docx_main_content_type')
        relation = f'<Relationships xmlns="{REL}"><Relationship Id="a" Type="{sorted(OFFICE_REL)[0]}" Target="word/document.xml"/><Relationship Id="b" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>'
        self.denied(package(paragraph('x'), relations=relation), 'docx_single_main_part_required')
        self.denied(package(raw_main=b'<bad>'), 'docx_invalid_package_or_xml')
    def test_cancellation_is_mandatory_before_start_and_during_work(self):
        value = package(paragraph('x'))
        with self.assertRaises(DocxDenied): parse_docx(value, None)
        cancellation = Cancellation(1, lambda: 0); cancellation.cancel()
        with self.assertRaisesRegex(DocxDenied, 'docx_cancelled'): parse_docx(value, cancellation)
        counter = [0]
        def clock(): counter[0] += 1; return 2 if counter[0] >= 30 else 0
        with self.assertRaisesRegex(DocxDenied, 'docx_cancelled'): parse_docx(package(paragraph('x') * 100), Cancellation(1, clock))
    def test_paths_mutable_bytes_and_invalid_limits_not_opened(self):
        with patch('builtins.open', side_effect=AssertionError('no file access')):
            for value in ('C:\\private.docx', bytearray(b'zip'), Path('private.docx'), b''):
                self.denied(value, 'docx_input_bytes_limit')
        self.denied(package(paragraph('x')), 'docx_invalid_limits', limits=replace(DocxLimits(), input_bytes=True))
        self.denied(package(paragraph('x')), 'docx_invalid_limits', limits=replace(DocxLimits(), xml_depth=1000))
    def test_repr_and_errors_do_not_disclose_body(self):
        marker = 'synthetic-private-body-marker'; result = self.parse(package(paragraph(marker)))
        self.assertNotIn(marker, repr(result)); self.assertNotIn(marker, repr(result.blocks[0]))
        error = self.denied(package(paragraph(marker)), 'docx_text_limit', limits=replace(DocxLimits(), text_characters=1)); self.assertNotIn(marker, str(error))
    def test_repeated_parse_deterministic_and_input_not_mutated(self):
        value = package(paragraph('동일')); digest = hashlib.sha256(value).hexdigest()
        self.assertEqual(self.parse(value), self.parse(value)); self.assertEqual(hashlib.sha256(value).hexdigest(), digest)


if __name__ == '__main__': unittest.main()
