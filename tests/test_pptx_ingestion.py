"""Synthetic OOXML packages only; actual part/locator/stream and hostile bounds."""
from dataclasses import replace
import hashlib
import io
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch
import warnings
from xml.sax.saxutils import escape
import xml.etree.ElementTree as ET
import zipfile

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from backend.livecue.ingestion.pptx import (P,A,R,STRICT_P,STRICT_A,STRICT_R,REL,CT,
    MAIN_MIME,SLIDE_MIME,NOTES_MIME,PptxDenied,PptxLimits,parse_pptx)
from backend.livecue.ingestion.opc import PackageParts
from backend.livecue.providers.contracts import Cancellation
from test_docx_ingestion import forge_size


def paragraph(text):return '<a:p><a:r><a:t xml:space="preserve">'+escape(text)+'</a:t></a:r></a:p>'


def shape(number,text='',*,body=None,placeholder=None,hidden=False):
    ph='' if placeholder is None else f'<p:ph type="{placeholder}"/>'
    return f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="synthetic" hidden="{int(hidden)}"/><p:cNvSpPr/><p:nvPr>{ph}</p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>'+(body if body is not None else paragraph(text))+'</p:txBody></p:sp>'


def group(number,body):return f'<p:grpSp><p:nvGrpSpPr><p:cNvPr id="{number}" name="synthetic group"/></p:nvGrpSpPr><p:grpSpPr/>'+body+'</p:grpSp>'


def table(number,rows):
    cells=''.join('<a:tr h="1">'+''.join('<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>'+paragraph(t)+'</a:txBody><a:tcPr/></a:tc>' for t in row)+'</a:tr>' for row in rows)
    return f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{number}" name="synthetic table"/></p:nvGraphicFramePr><p:xfrm/><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table"><a:tbl><a:tblPr/><a:tblGrid><a:gridCol w="1"/></a:tblGrid>'+cells+'</a:tbl></a:graphicData></a:graphic></p:graphicFrame>'


def relpath(part):
    prefix,_,name=part.rpartition('/');return (prefix+'/' if prefix else '')+'_rels/'+name+'.rels'


def relationships(rows):return f'<Relationships xmlns="{REL}">'+''.join(f'<Relationship Id="{rid}" Type="{kind}" Target="{target}" TargetMode="{mode}"/>' for rid,kind,target,mode in rows)+'</Relationships>'


def package(bodies=None,*,notes=None,names=None,main='ppt/presentation.xml',order=None,strict=False,hidden=(),overrides=None,extra=(),compression=zipfile.ZIP_DEFLATED):
    bodies=[shape(2,'합성 본문')] if bodies is None else bodies;notes=notes or {};overrides=overrides or {}
    p,a,r=(STRICT_P,STRICT_A,STRICT_R) if strict else (P,A,R)
    names=names or [f'ppt/slides/slide{i+1}.xml' for i in range(len(bodies))];order=list(range(len(bodies))) if order is None else order
    types=[(main,MAIN_MIME)]+[(name,SLIDE_MIME) for name in names]
    values={'_rels/.rels':relationships([('main',r+'/officeDocument','/'+main,'Internal')]),
        main:f'<p:presentation xmlns:p="{p}" xmlns:r="{r}"><p:sldIdLst>'+''.join(f'<p:sldId id="{256+i}" r:id="slide{i}"/>' for i in order)+'</p:sldIdLst></p:presentation>',
        relpath(main):relationships([(f'slide{i}',r+'/slide','/'+name,'Internal') for i,name in enumerate(names)])}
    def content(kind,body,index):return f'<p:{kind} xmlns:p="{p}" xmlns:a="{a}" xmlns:r="{r}"'+(' show="0"' if kind=='sld' and index in hidden else '')+'><p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name="synthetic tree"/></p:nvGrpSpPr><p:grpSpPr/>'+body+f'</p:spTree></p:cSld></p:{kind}>'
    for i,(name,body) in enumerate(zip(names,bodies)):
        values[name]=content('sld',body,i)
        if i in notes:
            note=f'ppt/notesSlides/notesSlide{i+1}.xml';types.append((note,NOTES_MIME));values[note]=content('notes',notes[i],i)
            values[relpath(name)]=relationships([('note',r+'/notesSlide','/'+note,'Internal')])
    values['[Content_Types].xml']=f'<Types xmlns="{CT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'+''.join(f'<Override PartName="/{name}" ContentType="{mime}"/>' for name,mime in types)+'</Types>'
    values.update(overrides);out=io.BytesIO()
    with zipfile.ZipFile(out,'w',compression=compression) as z:
        for name,value in [*values.items(),*extra]:z.writestr(name,value)
    return out.getvalue()


class PptxTests(unittest.TestCase):
    def parse(self,value,**kw):return parse_pptx(value,Cancellation(100,lambda:0),**kw)
    def denied(self,value,code=None,**kw):
        with self.assertRaises(PptxDenied) as caught:self.parse(value,**kw)
        if code is not None:self.assertEqual(caught.exception.code,code)
        return caught.exception
    def test_shape_text_unicode_hashes_and_immutable_inert_result(self):
        raw=package([shape(2,' 한글😀é ')]);result=self.parse(raw)
        self.assertEqual(result.text,' 한글😀é ');self.assertEqual(result.notes,'');self.assertEqual(result.input_sha256,hashlib.sha256(raw).hexdigest())
        self.assertEqual(result.content_sha256,hashlib.sha256(result.text.encode()).hexdigest());self.assertEqual(result.notes_sha256,hashlib.sha256(b'').hexdigest())
        self.assertEqual(result.blocks[0].text,result.text);self.assertEqual(result.blocks[0].shape_id,2)
        self.assertEqual(result.blocks[0].element_path,'/p:sld/p:cSld/p:spTree/p:sp[1]/p:txBody[1]/a:p[1]')
        self.assertNotIn(result.text,repr(result));self.assertNotIn(result.text,repr(result.blocks[0]))
    def test_order_comes_from_main_relationship_list_not_filename_or_zip_order(self):
        result=self.parse(package([shape(2,'뒤 파일'),shape(2,'먼저 파일')],names=['ppt/slides/slide1.xml','ppt/slides/slide99.xml'],order=[1,0]))
        self.assertEqual(result.text,'먼저 파일\n뒤 파일');self.assertEqual([s.slide_id for s in result.slides],['257','256'])
        self.assertEqual([b.slide_number for b in result.blocks],[1,2]);self.assertEqual(result.slides[0].part,'ppt/slides/slide99.xml')
    def test_nonstandard_main_and_relative_slide_targets(self):
        main='content/deck.xml';relation=relationships([('slide0',R+'/slide','../ppt/slides/slide1.xml','Internal')])
        result=self.parse(package(main=main,overrides={relpath(main):relation}));self.assertEqual(result.main_part,main);self.assertEqual(result.text,'합성 본문')
    def test_uri_escaped_space_targets_are_resolved_once_inside_package(self):
        name='ppt/slides/slide space.xml';rels=relationships([('slide0',R+'/slide','slides/slide%20space.xml','Internal')])
        result=self.parse(package(names=[name],overrides={relpath('ppt/presentation.xml'):rels}));self.assertEqual(result.slides[0].part,name)
    def test_strict_namespaces_and_notes_preserved(self):
        result=self.parse(package([shape(2,'Strict 본문')],notes={0:shape(3,'Strict 노트',placeholder='body')},strict=True))
        self.assertEqual((result.presentation_namespace,result.drawing_namespace),(STRICT_P,STRICT_A));self.assertEqual(result.notes,'Strict 노트')
    def test_nested_groups_keep_physical_paths_and_ids(self):
        result=self.parse(package([group(2,shape(8,'첫 도형')+group(3,shape(4,'중첩')))+shape(5,'다음')]))
        self.assertEqual(result.text,'첫 도형\n중첩\n다음');self.assertEqual([b.shape_id for b in result.blocks],[8,4,5])
        self.assertIn('/p:grpSp[1]/p:grpSp[1]/p:sp[1]',result.blocks[1].element_path)
    def test_table_rows_cells_and_paragraphs_preserve_coordinates(self):
        result=self.parse(package([shape(2,'제목')+table(3,[['가','나'],['다','라']])]))
        self.assertEqual(result.text,'제목\n가\n나\n다\n라');self.assertEqual([(b.row,b.column) for b in result.blocks[1:]],[(1,1),(1,2),(2,1),(2,2)])
        self.assertTrue(result.blocks[-1].element_path.endswith('/a:tbl[1]/a:tr[2]/a:tc[2]/a:txBody[1]/a:p[1]'))
    def test_every_locator_resolves_to_original_xml_paragraph(self):
        raw=package([shape(2,'원문')+table(3,[['셀']])],notes={0:shape(3,'노트',placeholder='body')});result=self.parse(raw)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            for block in result.blocks:
                root=ET.fromstring(z.read(block.part));path=block.element_path.split('/')[2:];current=root
                for step in path:
                    prefix,tail=step.split(':');name,index=tail[:-1].split('[') if '[' in tail else (tail,'1');tag=f'{{{P if prefix=="p" else A}}}'+name
                    current=[c for c in current if c.tag==tag][int(index)-1]
                expected=''.join(t.text or '' for t in current.iter(f'{{{A}}}t'))
                self.assertEqual(block.text,expected);stream=result.text if block.stream=='slide' else result.notes
                self.assertEqual(stream[block.start:block.end],block.text)
    def test_notes_are_separate_streams_with_exact_slide_association(self):
        result=self.parse(package([shape(2,'슬라이드1'),shape(2,'슬라이드2')],notes={1:shape(3,'발표자 노트',placeholder='body')}))
        self.assertEqual(result.text,'슬라이드1\n슬라이드2');self.assertEqual(result.notes,'발표자 노트')
        note=[b for b in result.blocks if b.stream=='notes'][0];self.assertEqual((note.slide_number,note.slide_id),(2,'257'))
        self.assertIsNone(result.slides[0].notes_part);self.assertEqual(result.slides[1].notes_part,note.part)
    def test_notes_body_and_custom_text_include_but_page_header_slide_image_omit(self):
        note=shape(2,'실제 노트',placeholder='body')+shape(3,'기본 사용자 메모')
        note+=''.join(shape(i+4,'제외'+kind,placeholder=kind) for i,kind in enumerate(['sldImg','sldNum','dt','hdr','ftr']))
        result=self.parse(package(notes={0:note}));self.assertEqual(result.notes,'실제 노트\n기본 사용자 메모')
        self.assertIn('notes_non_body_placeholders_omitted',result.warnings)
    def test_empty_slide_with_notes_is_partial_text_not_silent_blank_failure(self):
        result=self.parse(package([''],notes={0:shape(2,'노트만 있음',placeholder='body')}));self.assertEqual(result.text,'');self.assertEqual(result.notes,'노트만 있음')
        self.assertIn('slide_without_text',result.slides[0].warnings)
    def test_hidden_slide_and_shape_are_explicitly_flagged(self):
        result=self.parse(package([shape(2,'숨김',hidden=True)],hidden=(0,)));self.assertTrue(result.slides[0].hidden)
        self.assertTrue(result.blocks[0].hidden_shape);self.assertIn('hidden_slides_included',result.warnings);self.assertIn('hidden_shapes_included',result.warnings)
    def test_empty_paragraph_retains_physical_index_and_stream_offset(self):
        result=self.parse(package([shape(2,body='<a:p/>'+paragraph('두번째')+'<a:p/>')]))
        self.assertEqual(result.text,'\n두번째\n');self.assertEqual(result.blocks[0].start,result.blocks[0].end)
        self.assertTrue(result.blocks[1].element_path.endswith('a:p[2]'))
    def test_runs_breaks_tabs_cached_fields_hyperlinks_and_lists(self):
        body='<a:p><a:pPr><a:buChar char="•"/></a:pPr><a:r><a:rPr><a:hlinkClick r:id="external"/></a:rPr><a:t>A\tB</a:t></a:r><a:br/><a:fld id="synthetic" type="datetime"><a:t>캐시</a:t></a:fld></a:p>'
        result=self.parse(package([shape(2,body=body)]));self.assertEqual(result.text,'A\tB\n캐시')
        for warning in ['hyperlinks_display_text_only','list_formatting_not_rendered','fields_cached_text_only']:self.assertIn(warning,result.warnings)
    def test_merged_table_uses_physical_coordinates_and_omits_continuations(self):
        raw=table(2,[['병합','가려진 값']]).replace('<a:tc>','<a:tc gridSpan="2">',1)
        position=raw.index('<a:tc>',raw.index('병합'));raw=raw[:position]+raw[position:].replace('<a:tc>','<a:tc hMerge="1">',1)
        result=self.parse(package([raw]));self.assertEqual(result.text,'병합');self.assertIn('merged_cell_continuations_omitted',result.warnings)
        self.assertIn('merged_table_cells_physical_coordinates',result.warnings)
    def test_images_chart_foreign_and_alternate_content_omit_with_warning(self):
        picture='<p:pic><p:nvPicPr><p:cNvPr id="3" name="image"/></p:nvPicPr></p:pic>'
        chart='<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="4" name="chart"/></p:nvGraphicFramePr><a:graphic><a:graphicData><c:chart xmlns:c="urn:synthetic-chart"><c:t>가짜</c:t></c:chart></a:graphicData></a:graphic></p:graphicFrame>'
        alternate='<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"><mc:Choice>'+shape(5,'선택')+'</mc:Choice><mc:Fallback>'+shape(6,'대체')+'</mc:Fallback></mc:AlternateContent>'
        result=self.parse(package([shape(2,'유지')+picture+chart+alternate]));self.assertEqual(result.text,'유지')
        for code in ['images_ocr_omitted','charts_diagrams_embedded_content_omitted','alternate_or_foreign_drawing_omitted']:self.assertIn(code,result.warnings)
    def test_external_links_never_follow_and_only_selected_xml_is_inflated(self):
        link=relationships([('x',R+'/hyperlink','https://example.invalid/private','External')]);raw=package(overrides={relpath('ppt/slides/slide1.xml'):link},extra=(('ppt/media/image.bin',b'unread image'),('ppt/embeddings/nested.zip',b'not a zip'),('ppt/slideMasters/unread.xml',b'<broken')))
        observed=[];xml=PackageParts.xml
        def checked(reader,name):observed.append(name);return xml(reader,name)
        with patch.object(PackageParts,'xml',checked),patch.object(zipfile.ZipFile,'open',side_effect=AssertionError('No member open')),patch('builtins.open',side_effect=AssertionError('No files')),patch('socket.socket',side_effect=AssertionError('No network')),patch('subprocess.Popen',side_effect=AssertionError('No execution')):
            result=self.parse(raw)
        self.assertIn('external_relationships_ignored',result.warnings);self.assertTrue(all(name.endswith(('.xml','.rels')) for name in observed))
        self.assertNotIn('ppt/slideMasters/unread.xml',observed);self.assertEqual(result.text,'합성 본문')
    def test_required_external_main_slide_or_notes_relationship_is_denied(self):
        overrides={'_rels/.rels':relationships([('main',R+'/officeDocument','https://example.invalid/deck','External')])}
        self.denied(package(overrides=overrides),'pptx_external_required_part')
        overrides={relpath('ppt/presentation.xml'):relationships([('slide0',R+'/slide','https://example.invalid/slide','External')])}
        self.denied(package(overrides=overrides),'pptx_external_required_part')
        overrides={relpath('ppt/slides/slide1.xml'):relationships([('note',R+'/notesSlide','https://example.invalid/note','External')])}
        self.denied(package(overrides=overrides),'pptx_external_required_part')
    def test_relationship_escape_scheme_fragment_encoded_separator_denied(self):
        for target in ['../../../outside.xml','C:/private.xml','//host/path','slides/a.xml#fragment','slides/%2fprivate.xml','slides/%5cprivate.xml']:
            rels=relationships([('slide0',R+'/slide',target,'Internal')])
            self.denied(package(overrides={relpath('ppt/presentation.xml'):rels}))
    def test_duplicate_ids_targets_and_required_relationship_types_denied(self):
        raw=package([shape(2,'a'),shape(2,'b')],order=[0,0]);self.denied(raw,'pptx_duplicate_slide_id')
        rels=relationships([('slide0',R+'/slide','/ppt/slides/slide1.xml','Internal'),('slide1',R+'/slide','/ppt/slides/slide1.xml','Internal')])
        self.denied(package([shape(2,'a'),shape(2,'b')],overrides={relpath('ppt/presentation.xml'):rels}),'pptx_duplicate_slide_part')
        self.denied(package([shape(2,'a')+shape(2,'b')]),'pptx_duplicate_shape_id')
        bad=relationships([('slide0',R+'/image','/ppt/slides/slide1.xml','Internal')]);self.denied(package(overrides={relpath('ppt/presentation.xml'):bad}),'pptx_required_relationship_type')
    def test_wrong_content_types_and_missing_relationships_are_errors(self):
        raw=package();data=raw
        self.denied(package(overrides={'[Content_Types].xml':f'<Types xmlns="{CT}"><Override PartName="/ppt/presentation.xml" ContentType="not-pptx"/></Types>'}),'pptx_required_part_content_type')
        self.denied(package(overrides={relpath('ppt/presentation.xml'):relationships([])}),'pptx_required_relationship_type')
        self.denied(package(overrides={'ppt/slides/slide1.xml':f'<p:notes xmlns:p="{P}"/>'}),'pptx_slide_or_notes_schema')
    def test_macro_content_and_parts_rejected_before_any_execution(self):
        self.denied(package(extra=(('ppt/vbaProject.bin',b'inert synthetic bytes'),)),'pptx_macros_not_supported')
        types=f'<Types xmlns="{CT}"><Override PartName="/ppt/presentation.xml" ContentType="application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml"/></Types>'
        self.denied(package(overrides={'[Content_Types].xml':types}),'pptx_macros_not_supported')
    def test_dtd_entity_malformed_xml_and_encoding_rejected(self):
        self.denied(package(overrides={'ppt/slides/slide1.xml':'<!DOCTYPE x [<!ENTITY a "synthetic">]><x>&a;</x>'}),'pptx_xml_dtd_or_entity')
        self.denied(package(overrides={'ppt/slides/slide1.xml':b'\xff'}),'pptx_xml_encoding')
        self.denied(package(overrides={'ppt/slides/slide1.xml':b'<broken'}),'pptx_invalid_package_or_xml')
    def test_utf16_selected_slide_supported(self):
        with zipfile.ZipFile(io.BytesIO(package())) as z:xml=z.read('ppt/slides/slide1.xml').decode()
        raw=('<?xml version="1.0" encoding="UTF-16"?>'+xml).encode('utf-16');self.assertEqual(self.parse(package(overrides={'ppt/slides/slide1.xml':raw})).text,'합성 본문')
    def test_unsafe_zip_names_duplicates_encryption_and_symlinks_denied(self):
        for name in ['../outside.xml','/absolute.xml','bad\\name.xml']:
            raw=package(extra=((name,b'inert'),))
            if '\\' in name:raw=raw.replace(name.replace('\\','/').encode(),name.encode())
            self.denied(raw,'pptx_unsafe_part_name')
        raw=package(extra=(('badXname.xml',b'inert'),)).replace(b'badXname.xml',b'bad\x00name.xml');self.denied(raw,'pptx_unsafe_part_name')
        with warnings.catch_warnings():
            warnings.simplefilter('ignore');self.denied(package(extra=(('ppt/presentation.xml',b'duplicate'),)),'pptx_duplicate_part')
        for symlink in (True,False):
            raw=package();data=bytearray(raw)
            with zipfile.ZipFile(io.BytesIO(raw)) as z:pos=z.start_dir
            if symlink:struct.pack_into('<I',data,pos+38,0o120777<<16)
            else:struct.pack_into('<H',data,pos+8,1)
            self.denied(bytes(data),'pptx_encrypted_or_symlink')
    def test_fake_small_size_and_crc_corruption_do_not_release_text(self):
        raw=package([shape(2,'x'*10000)]);self.denied(forge_size(raw,'ppt/slides/slide1.xml',4),'pptx_xml_actual_size')
        raw=package([shape(2,'unique synthetic text')],compression=zipfile.ZIP_STORED);self.denied(raw.replace(b'unique synthetic text',b'unique synthetic texX'),'pptx_part_integrity')
    def test_package_xml_and_output_limits_apply_across_slides_and_notes(self):
        raw=package([shape(2,'slide1'),shape(2,'slide2')],notes={0:shape(2,'notes')})
        cases=[('input_bytes',1,'pptx_input_bytes_limit'),('package_parts',2,'pptx_zip_metadata_limit'),('central_bytes',10,'pptx_zip_metadata_limit'),('declared_package_bytes',1,'pptx_declared_package_limit'),('xml_part_bytes',10,'pptx_xml_part_limit'),('xml_total_bytes',500,'pptx_xml_total_limit'),('xml_nodes',4,'pptx_xml_complexity'),('slides',1,'pptx_slide_count_limit'),('shapes',1,'pptx_shape_limit'),('paragraphs',1,'pptx_paragraph_limit'),('text_characters',5,'pptx_text_limit')]
        for name,limit,code in cases:
            with self.subTest(name=name):self.denied(raw,code,limits=replace(PptxLimits(),**{name:limit}))
        self.assertEqual(self.parse(package([shape(2,'😀가')]),limits=replace(PptxLimits(),text_characters=2)).text,'😀가')
    def test_depth_limit_applies_to_group_xml_before_recursion(self):
        body=shape(50,'deep')
        for i in range(2,20):body=group(i,body)
        self.denied(package([body]),'pptx_xml_complexity',limits=replace(PptxLimits(),xml_depth=12))
    def test_empty_package_empty_content_and_notes_metadata_only_not_success(self):
        self.denied(package([]),'pptx_slide_count_limit');self.denied(package(['']),'pptx_empty_extraction')
        self.denied(package([''],notes={0:shape(2,'1',placeholder='sldNum')}),'pptx_empty_extraction')
    def test_missing_shape_id_bad_booleans_and_table_attributes_reject(self):
        self.denied(package([shape(2,'x').replace('id="2"','id="bad"')]),'pptx_invalid_identifier')
        self.denied(package([shape(2,'x').replace('hidden="0"','hidden="bad"')]),'pptx_invalid_boolean')
        self.denied(package([table(2,[['x']]).replace('<a:tc>','<a:tc hMerge="1" vMerge="bad">')]),'pptx_invalid_boolean')
    def test_paths_mutable_buffers_invalid_limits_and_cancellation_are_rejected(self):
        raw=package()
        with patch('builtins.open',side_effect=AssertionError('No files')):
            for value in [Path('private.pptx'),'C:\\private.pptx',bytearray(raw),b'']:
                self.denied(value,'pptx_input_bytes_limit')
        for limits in [replace(PptxLimits(),slides=True),replace(PptxLimits(),xml_depth=65)]:self.denied(raw,'pptx_invalid_limits',limits=limits)
        with self.assertRaises(PptxDenied):parse_pptx(raw,None)
        token=Cancellation(1,lambda:0);token.cancel()
        with self.assertRaisesRegex(PptxDenied,'pptx_cancelled'):parse_pptx(raw,token)
        count=[0]
        def clock():count[0]+=1;return 2 if count[0]>40 else 0
        with self.assertRaisesRegex(PptxDenied,'pptx_cancelled'):parse_pptx(package([shape(2,body=paragraph('x')*100)]),Cancellation(1,clock))
    def test_repeated_parse_is_deterministic_and_failure_has_no_text(self):
        raw=package();before=hashlib.sha256(raw).hexdigest();self.assertEqual(self.parse(raw),self.parse(raw));self.assertEqual(hashlib.sha256(raw).hexdigest(),before)
        error=self.denied(package([shape(2,'synthetic private marker')]),'pptx_text_limit',limits=replace(PptxLimits(),text_characters=1));self.assertNotIn('synthetic private marker',str(error))

if __name__=='__main__':unittest.main()
