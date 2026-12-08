"""Tiny stdlib PDF fixtures, never derived from user documents or network."""
import zlib


def pdf(pages, *, compress=False, image=False, form=None, unicode_font=False, encrypted=False, filter_name=None):
    """Each page is a bytes content program or None; no PDF is parsed here."""
    count = len(pages)
    extra_start = 4+2*count
    font = b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>'
    extras = []
    xobject = b''
    if image:
        image_obj = extra_start
        extras.append(b'<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8 /Length 1 >>\nstream\n\xff\nendstream')
        xobject = b'/XObject << /Im0 '+str(image_obj).encode()+b' 0 R >>'
    if form is not None:
        form_obj = extra_start
        extras.append(b'<< /Type /XObject /Subtype /Form /BBox [0 0 200 100] /Resources << /Font << /F1 3 0 R >> >> /Length '
            +str(len(form)).encode()+b' >>\nstream\n'+form+b'\nendstream')
        xobject = b'/XObject << /Fm0 '+str(form_obj).encode()+b' 0 R >>'
    if unicode_font:
        cid, cmap = extra_start, extra_start+1
        font = b'<< /Type /Font /Subtype /Type0 /BaseFont /Synthetic /Encoding /Identity-H /DescendantFonts ['+str(cid).encode()+b' 0 R] /ToUnicode '+str(cmap).encode()+b' 0 R >>'
        extras.append(b'<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Synthetic /CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> /DW 1000 >>')
        data = b'/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def /CMapName /Synthetic def /CMapType 2 def 1 begincodespacerange <0000> <FFFF> endcodespacerange 3 beginbfchar <0001> <D55C> <0002> <AE00> <0003> <D83DDE00> endbfchar endcmap CMapName currentdict /CMap defineresource pop end end'
        extras.append(b'<< /Length '+str(len(data)).encode()+b' >>\nstream\n'+data+b'\nendstream')
    encrypt_obj = extra_start+len(extras)
    if encrypted:
        extras.append(b'<< /Filter /Standard /V 1 /R 2 /Length 40 /O <'+b'00'*32+b'> /U <'+b'00'*32+b'> /P -4 >>')
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Count '+str(count).encode()+b' /Kids ['+b' '.join(str(4+2*i).encode()+b' 0 R' for i in range(count))+b'] >>', font]
    for i, content in enumerate(pages):
        reference = b'' if content is None else b'/Contents '+str(5+2*i).encode()+b' 0 R'
        objects.append(b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 3 0 R >> '+xobject+b' >> '+reference+b' >>')
        content = b'' if content is None else content
        data = zlib.compress(content) if compress else content
        kind = b'/Filter /FlateDecode ' if compress else b''
        if filter_name is not None: kind = b'/Filter /'+filter_name.encode('ascii')+b' '
        objects.append(b'<< '+kind+b'/Length '+str(len(data)).encode()+b' >>\nstream\n'+data+b'\nendstream')
    objects.extend(extras)
    out = bytearray(b'%PDF-1.7\n%\xe2\xe3\xcf\xd3\n'); offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out)); out.extend(str(number).encode()+b' 0 obj\n'+obj+b'\nendobj\n')
    xref = len(out)
    out.extend(b'xref\n0 '+str(len(objects)+1).encode()+b'\n0000000000 65535 f \n')
    for offset in offsets[1:]: out.extend(f'{offset:010d} 00000 n \n'.encode())
    encrypt = b' /Encrypt '+str(encrypt_obj).encode()+b' 0 R' if encrypted else b''
    out.extend(b'trailer\n<< /Size '+str(len(objects)+1).encode()+b' /Root 1 0 R'+encrypt+b' >>\nstartxref\n'+str(xref).encode()+b'\n%%EOF\n')
    return bytes(out)


def text(value):
    raw = value.encode('ascii').replace(b'\\',b'\\\\').replace(b'(',b'\\(').replace(b')',b'\\)')
    return b'BT /F1 12 Tf 10 100 Td ('+raw+b') Tj ET'
