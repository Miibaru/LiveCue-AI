"""Bounded bytes-only OOXML ZIP/XML reader shared by document parsers.

No filesystem extraction, links, nested archives or execution. Call on a worker.
"""
import binascii
import io
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib


class OpcDenied(ValueError):
    def __init__(self,code):self.code=code;super().__init__(code)


def check_cancelled(cancellation):
    if cancellation.cancelled: raise OpcDenied('opc_cancelled')


def part_name(name, *, absolute=False):
    if not isinstance(name, str) or not name or len(name) > 1024 or any(c in name for c in '\\:\x00?#'):
        raise OpcDenied('opc_unsafe_part_name')
    if absolute and name.startswith('/'): name = name[1:]
    if name.startswith('/') or any(p in ('', '.', '..') for p in name.split('/')):
        raise OpcDenied('opc_unsafe_part_name')
    return name


def index_package(value, limits, cancellation):
    tail = value[-65557:]; index = tail.rfind(b'PK\x05\x06')
    if index < 0 or len(tail) - index < 22: raise OpcDenied('opc_not_zip')
    _, disk, start_disk, disk_count, count, size, offset, comment = struct.unpack('<4s4H2LH', tail[index:index + 22])
    end = len(value) - len(tail) + index
    if disk or start_disk or disk_count != count or count == 65535 or size == 0xffffffff or offset == 0xffffffff: raise OpcDenied('opc_zip_layout_unsupported')
    if count > limits.package_parts or size > limits.central_bytes or offset + size != end or end + 22 + comment != len(value): raise OpcDenied('opc_zip_metadata_limit')
    archive = zipfile.ZipFile(io.BytesIO(value)); entries = archive.infolist(); result = {}; declared = 0
    if len(entries) != count: archive.close(); raise OpcDenied('opc_zip_invalid')
    try:
        for info in entries:
            check_cancelled(cancellation)
            # ZipInfo normalizes Windows separators and truncates NUL names.
            # Validate original central-directory text before that normalization.
            if info.orig_filename != info.filename: raise OpcDenied('opc_unsafe_part_name')
            name = part_name(info.filename[:-1] if info.is_dir() else info.filename)
            if name in result: raise OpcDenied('opc_duplicate_part')
            if info.flag_bits & (1 | 32 | 64 | 8192) or (info.external_attr >> 16) & 0o170000 == 0o120000: raise OpcDenied('opc_encrypted_or_symlink')
            if info.file_size < 0 or info.compress_size < 0: raise OpcDenied('opc_zip_invalid')
            declared += info.file_size
            if declared > limits.declared_package_bytes: raise OpcDenied('opc_declared_package_limit')
            if name.casefold().endswith(('vbaproject.bin', '.vba')): raise OpcDenied('opc_macros_not_supported')
            result[name] = info
        return archive, result
    except BaseException:
        archive.close(); raise


class PackageParts:
    def __init__(self, value, archive, entries, limits, cancellation):
        self.value = value; self.archive = archive; self.entries = entries; self.limits = limits; self.cancellation = cancellation; self.total = 0; self.nodes = 0
    def xml(self, name):
        check_cancelled(self.cancellation)
        info = self.entries.get(name)
        if info is None or info.is_dir(): raise OpcDenied('opc_required_part_missing')
        if info.compress_type not in (0, 8) or info.file_size > self.limits.xml_part_bytes: raise OpcDenied('opc_xml_part_limit')
        if self.total + info.file_size > self.limits.xml_total_bytes: raise OpcDenied('opc_xml_total_limit')
        pos = info.header_offset
        if not 0 <= pos <= len(self.value) - 30: raise OpcDenied('opc_zip_invalid')
        sig, version, flags, method, mt, md, crc, cs, us, nl, el = struct.unpack_from('<4s5H3I2H', self.value, pos)
        expected = name.encode('utf-8' if flags & 0x800 else 'cp437'); start = pos + 30 + nl + el
        next_pos = min([x.header_offset for x in self.entries.values() if x.header_offset > pos] + [self.archive.start_dir])
        if sig != b'PK\x03\x04' or flags != info.flag_bits or method != info.compress_type or nl != len(expected) or self.value[pos + 30:pos + 30 + nl] != expected:
            raise OpcDenied('opc_local_header_mismatch')
        if not flags & 8 and (crc, cs, us) != (info.CRC, info.compress_size, info.file_size): raise OpcDenied('opc_local_size_mismatch')
        if start + info.compress_size > next_pos or method == 0 and info.compress_size != info.file_size: raise OpcDenied('opc_member_overlap_or_size')
        raw = bytearray(); dec = zlib.decompressobj(-15) if method == 8 else None
        for offset in range(0, info.compress_size, 4096):
            check_cancelled(self.cancellation); block = self.value[start + offset:start + min(offset + 4096, info.compress_size)]
            if method == 0:
                if len(raw) + len(block) > self.limits.xml_part_bytes: raise OpcDenied('opc_xml_actual_limit')
                raw.extend(block)
            else:
                pending = block
                while pending:
                    check_cancelled(self.cancellation); allowance = min(self.limits.xml_part_bytes - len(raw), max(1, info.file_size - len(raw)))
                    if allowance <= 0: raise OpcDenied('opc_xml_actual_limit')
                    out = dec.decompress(pending, allowance); raw.extend(out)
                    if len(raw) > info.file_size: raise OpcDenied('opc_xml_actual_size')
                    if dec.unused_data or dec.eof and offset + len(block) < info.compress_size: raise OpcDenied('opc_compressed_trailing_data')
                    if not out and dec.unconsumed_tail == pending and not dec.eof: raise OpcDenied('opc_invalid_deflate')
                    pending = dec.unconsumed_tail
        if method == 8 and not dec.eof or len(raw) != info.file_size or (binascii.crc32(raw) & 0xffffffff) != info.CRC: raise OpcDenied('opc_part_integrity')
        self.total += len(raw)
        try:
            utf16 = raw[:2] in (b'\xff\xfe', b'\xfe\xff'); text = bytes(raw).decode('utf-16' if utf16 else 'utf-8-sig', errors='strict')
        except UnicodeError: raise OpcDenied('opc_xml_encoding') from None
        if '\x00' in text or re.search(r'<!\s*(?:DOCTYPE|ENTITY)', text, re.I): raise OpcDenied('opc_xml_dtd_or_entity')
        declaration = re.match(r'^<\?xml\s+[^?]*encoding=[\x22\x27]([^\x22\x27]+)', text)
        if declaration and declaration.group(1).lower().replace('-', '') not in (('utf16', 'utf16le', 'utf16be') if utf16 else ('utf8',)):
            raise OpcDenied('opc_xml_encoding')
        parser = ET.XMLPullParser(events=('start', 'end')); depth = 0; root = None
        for offset in range(0, len(text), 4096):
            check_cancelled(self.cancellation); parser.feed(text[offset:offset + 4096])
            for event, element in parser.read_events():
                if event == 'start':
                    depth += 1; self.nodes += 1
                    if root is None: root = element
                    if depth > self.limits.xml_depth or self.nodes > self.limits.xml_nodes: raise OpcDenied('opc_xml_complexity')
                else: depth -= 1
        parser.close()
        if root is None or depth: raise OpcDenied('opc_xml_invalid')
        return root


