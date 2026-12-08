"""Bytes-only bounded PPTX text shapes/tables and separately located notes.

No rendering, paths, Office automation, links, OCR or embedded-content execution.
Consumers must keep slide/notes stream identity when registering/citing results.
"""
from dataclasses import dataclass,field,fields
import hashlib
import re
import struct
import xml.etree.ElementTree as ET
from urllib.parse import unquote_to_bytes,urlsplit
import zipfile
import zlib

from ..providers.contracts import Cancellation
from .opc import OpcDenied,check_cancelled,part_name,index_package,PackageParts

P='http://schemas.openxmlformats.org/presentationml/2006/main'
A='http://schemas.openxmlformats.org/drawingml/2006/main'
R='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
STRICT_P='http://purl.oclc.org/ooxml/presentationml/main'
STRICT_A='http://purl.oclc.org/ooxml/drawingml/main'
STRICT_R='http://purl.oclc.org/ooxml/officeDocument/relationships'
REL='http://schemas.openxmlformats.org/package/2006/relationships'
CT='http://schemas.openxmlformats.org/package/2006/content-types'
MAIN_MIME='application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml'
SLIDE_MIME='application/vnd.openxmlformats-officedocument.presentationml.slide+xml'
NOTES_MIME='application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml'
REL_BASES=(R,STRICT_R)


class PptxDenied(ValueError):
    def __init__(self,code):self.code=code;super().__init__(code)


@dataclass(frozen=True)
class PptxLimits:
    input_bytes:int=20*1024*1024
    package_parts:int=4096
    central_bytes:int=2*1024*1024
    declared_package_bytes:int=100*1024*1024
    xml_part_bytes:int=8*1024*1024
    xml_total_bytes:int=32*1024*1024
    xml_nodes:int=200000
    xml_depth:int=64
    slides:int=500
    shapes:int=10000
    paragraphs:int=10000
    text_characters:int=1000000


@dataclass(frozen=True)
class PptxBlock:
    slide_number:int
    slide_id:str
    slide_part:str
    part:str
    stream:str
    kind:str
    shape_id:int
    element_path:str
    start:int
    end:int
    text:str=field(repr=False)
    row:int|None=None
    column:int|None=None
    hidden_shape:bool=False


@dataclass(frozen=True)
class PptxSlide:
    number:int
    slide_id:str
    part:str
    notes_part:str|None
    hidden:bool
    text_start:int
    text_end:int
    notes_start:int
    notes_end:int
    warnings:tuple[str,...]


@dataclass(frozen=True)
class PptxText:
    input_sha256:str
    content_sha256:str
    notes_sha256:str
    main_part:str
    presentation_namespace:str
    drawing_namespace:str
    text:str=field(repr=False)
    notes:str=field(repr=False)
    blocks:tuple[PptxBlock,...]=field(repr=False)
    slides:tuple[PptxSlide,...]=field(repr=False)
    warnings:tuple[str,...]
    parser_version:str='pptx-structural-v1'


def _required(ok,code):
    if not ok:raise PptxDenied('pptx_'+code)


def _uint(value,*,positive=False):
    _required(type(value) is str and re.fullmatch('[0-9]{1,10}',value) is not None,'invalid_identifier')
    number=int(value);_required(int(positive)<=number<=2**32-1,'invalid_identifier');return number


def _boolean(value,default=False):
    if value is None:return default
    _required(value in ('0','1','false','true'),'invalid_boolean');return value in ('1','true')


def _one(parent,tag,*,required=False):
    found=[child for child in parent if child.tag==tag]
    _required(len(found)<=1 and (not required or bool(found)),'required_or_duplicate_structure')
    return found[0] if found else None


def _target(source,target):
    _required(type(target) is str and 0<len(target)<=4096,'unsafe_relationship_target')
    _required(target==target.strip() and not any(ord(c)<32 for c in target),'unsafe_relationship_target')
    uri=urlsplit(target)
    _required(not uri.scheme and not uri.netloc and not uri.query and not uri.fragment,'unsafe_relationship_target')
    _required(not re.search(r'%(?![0-9a-fA-F]{2})|%(?:2f|5c|3a|00|3f|23)',target,re.I),'unsafe_relationship_target')
    decoded=unquote_to_bytes(uri.path).decode('utf-8',errors='strict')
    _required(not any(c in decoded for c in '\\:\x00?#') and not any(ord(c)<32 for c in decoded),'unsafe_relationship_target')
    stack=[] if decoded.startswith('/') or not source else source.split('/')[:-1]
    segments=decoded[1:].split('/') if decoded.startswith('/') else decoded.split('/')
    for segment in segments:
        if segment=='..':
            _required(bool(stack),'relationship_escapes_package');stack.pop()
        elif segment=='.':continue
        else:_required(bool(segment),'unsafe_relationship_target');stack.append(segment)
    return part_name('/'.join(stack))


def _relationships(parts,entries,source,cancellation,*,required=False):
    if source:
        prefix,_,name=source.rpartition('/');name=(prefix+'/' if prefix else '')+'_rels/'+name+'.rels'
    else:name='_rels/.rels'
    if name not in entries:
        _required(not required,'required_relationships_missing');return {}
    root=parts.xml(name);_required(root.tag==f'{{{REL}}}Relationships','relationship_schema');result={}
    for child in root:
        check_cancelled(cancellation);rid=child.get('Id');kind=child.get('Type');target=child.get('Target');mode=child.get('TargetMode','Internal')
        _required(child.tag==f'{{{REL}}}Relationship' and type(rid) is str and 0<len(rid)<=256 and rid not in result
            and type(kind) is str and 0<len(kind)<=1024 and mode in ('Internal','External') and target is not None,'relationship_schema')
        result[rid]=(kind,target,mode)
    return result


def _resolve(source,relation,role):
    _required(relation is not None and relation[0] in {base+'/'+role for base in REL_BASES},'required_relationship_type')
    _required(relation[2]=='Internal','external_required_part');return _target(source,relation[1])


class _Extractor:
    def __init__(self,limits,cancellation,p,a):
        self.limits=limits;self.cancellation=cancellation;self.p=p;self.a=a;self.blocks=[]
        self.chunks={'slide':[],'notes':[]};self.lengths={'slide':0,'notes':0};self.counts={'slide':0,'notes':0};self.shapes=0
    def children(self,parent,prefix):
        counts={}
        for child in parent:
            check_cancelled(self.cancellation);counts[child.tag]=counts.get(child.tag,0)+1
            ns,name=(child.tag[1:].split('}',1) if child.tag.startswith('{') else ('',child.tag))
            label='p' if ns==self.p else 'a' if ns==self.a else None
            yield child,prefix+f'/{label}:{name}[{counts[child.tag]}]' if label else None
    def inline(self,element,output,warnings):
        check_cancelled(self.cancellation);tag=element.tag
        if tag==f'{{{self.a}}}t':output.append(element.text or '');return
        if tag==f'{{{self.a}}}br':output.append('\n');return
        if tag in (f'{{{self.a}}}pPr',f'{{{self.a}}}rPr',f'{{{self.a}}}endParaRPr'):
            for style in element.iter():
                check_cancelled(self.cancellation)
                if style.tag in (f'{{{self.a}}}hlinkClick',f'{{{self.a}}}hlinkMouseOver'):warnings.add('hyperlinks_display_text_only')
                if style.tag in (f'{{{self.a}}}buChar',f'{{{self.a}}}buAutoNum',f'{{{self.a}}}buBlip'):warnings.add('list_formatting_not_rendered')
            return
        if tag==f'{{{self.a}}}fld':warnings.add('fields_cached_text_only')
        if tag in (f'{{{self.a}}}p',f'{{{self.a}}}r',f'{{{self.a}}}fld'):
            for child in element:self.inline(child,output,warnings)
        else:warnings.add('unsupported_text_markup_omitted')
    def body(self,body,path,context,shape_id,kind,warnings,*,row=None,column=None,hidden=False):
        for paragraph,locator in self.children(body,path):
            if paragraph.tag!=f'{{{self.a}}}p':
                if paragraph.tag not in (f'{{{self.a}}}bodyPr',f'{{{self.a}}}lstStyle'):warnings.add('unsupported_text_markup_omitted')
                continue
            _required(len(self.blocks)<self.limits.paragraphs,'paragraph_limit');output=[];self.inline(paragraph,output,warnings);text=''.join(output)
            stream=context['stream']
            if self.counts[stream]:self.chunks[stream].append('\n');self.lengths[stream]+=1
            start=self.lengths[stream];self.lengths[stream]+=len(text)
            _required(sum(self.lengths.values())<=self.limits.text_characters,'text_limit')
            self.chunks[stream].append(text);self.counts[stream]+=1
            self.blocks.append(PptxBlock(context['number'],context['id'],context['slide'],context['part'],stream,kind,
                shape_id,locator,start,self.lengths[stream],text,row,column,hidden))
    def table(self,table,path,context,shape_id,warnings,hidden):
        row_index=0
        for row,row_path in self.children(table,path):
            if row.tag!=f'{{{self.a}}}tr':continue
            row_index+=1;column=0
            for cell,cell_path in self.children(row,row_path):
                if cell.tag!=f'{{{self.a}}}tc':continue
                column+=1
                for attr in ('gridSpan','rowSpan'):
                    if cell.get(attr) is not None:
                        size=_uint(cell.get(attr),positive=True);_required(size<=10000,'table_span_limit')
                        if size>1:warnings.add('merged_table_cells_physical_coordinates')
                hmerge=_boolean(cell.get('hMerge'));vmerge=_boolean(cell.get('vMerge'))
                if hmerge or vmerge:
                    warnings.add('merged_cell_continuations_omitted');continue
                body=_one(cell,f'{{{self.a}}}txBody',required=True)
                self.body(body,cell_path+'/a:txBody[1]',context,shape_id,'table_cell',warnings,row=row_index,column=column,hidden=hidden)
    def tree(self,tree,path,context,warnings,seen,*,hidden=False):
        metadata={'nvGrpSpPr','grpSpPr','extLst'}
        nonvisual={'sp':'nvSpPr','grpSp':'nvGrpSpPr','graphicFrame':'nvGraphicFramePr','pic':'nvPicPr','cxnSp':'nvCxnSpPr'}
        for shape,locator in self.children(tree,path):
            tag=shape.tag
            if tag.startswith('{'+self.p+'}'):
                name=tag[len(self.p)+2:]
            else:warnings.add('alternate_or_foreign_drawing_omitted');continue
            if name in metadata:
                if name=='extLst':warnings.add('extensions_omitted')
                continue
            if name not in nonvisual:warnings.add('unsupported_drawing_content_omitted');continue
            self.shapes+=1;_required(self.shapes<=self.limits.shapes,'shape_limit')
            nv=_one(shape,f'{{{self.p}}}'+nonvisual[name],required=True)
            props=_one(nv,f'{{{self.p}}}cNvPr',required=True);shape_id=_uint(props.get('id'))
            _required(shape_id not in seen,'duplicate_shape_id');seen.add(shape_id)
            own_hidden=_boolean(props.get('hidden'));shape_hidden=hidden or own_hidden
            if shape_hidden:warnings.add('hidden_shapes_included')
            if name=='grpSp':self.tree(shape,locator,context,warnings,seen,hidden=shape_hidden);continue
            if name=='sp':
                ph=nv.find(f'{{{self.p}}}nvPr/{{{self.p}}}ph')
                if context['stream']=='notes' and ph is not None and ph.get('type','obj') not in ('body','obj'):
                    warnings.add('notes_non_body_placeholders_omitted');continue
                body=_one(shape,f'{{{self.p}}}txBody')
                if body is not None:self.body(body,locator+'/p:txBody[1]',context,shape_id,'shape',warnings,hidden=shape_hidden)
            elif name=='graphicFrame':
                graphic=_one(shape,f'{{{self.a}}}graphic');data=_one(graphic,f'{{{self.a}}}graphicData') if graphic is not None else None
                tables=[(e,p) for e,p in self.children(data,locator+'/a:graphic[1]/a:graphicData[1]') if e.tag==f'{{{self.a}}}tbl'] if data is not None else []
                _required(len(tables)<=1,'duplicate_table_structure')
                if tables:self.table(tables[0][0],tables[0][1],context,shape_id,warnings,shape_hidden)
                else:warnings.add('charts_diagrams_embedded_content_omitted')
                if data is not None and any(e.tag!=f'{{{self.a}}}tbl' for e in data):warnings.add('charts_diagrams_embedded_content_omitted')
            elif name=='pic':warnings.add('images_ocr_omitted')
            else:warnings.add('unsupported_drawing_content_omitted')
    def part(self,root,context):
        role='sld' if context['stream']=='slide' else 'notes'
        _required(root.tag==f'{{{self.p}}}'+role,'slide_or_notes_schema');warnings=set()
        common=_one(root,f'{{{self.p}}}cSld',required=True);tree=_one(common,f'{{{self.p}}}spTree',required=True)
        if root.find(f'{{{self.p}}}extLst') is not None or common.find(f'{{{self.p}}}extLst') is not None:warnings.add('extensions_omitted')
        if common.find(f'{{{self.p}}}controls') is not None or common.find(f'{{{self.p}}}custDataLst') is not None:warnings.add('embedded_controls_or_custom_data_omitted')
        if root.find(f'{{{self.p}}}timing') is not None or root.find(f'{{{self.p}}}transition') is not None:warnings.add('animation_transition_not_applied')
        nv=_one(tree,f'{{{self.p}}}nvGrpSpPr');seen=set()
        if nv is not None:
            prop=_one(nv,f'{{{self.p}}}cNvPr')
            if prop is not None:seen.add(_uint(prop.get('id')))
        start=len(self.blocks);self.tree(tree,f'/p:{role}/p:cSld/p:spTree',context,warnings,seen)
        blocks=self.blocks[start:];stream=context['stream'];span=(blocks[0].start,blocks[-1].end) if blocks else (self.lengths[stream],)*2
        if not any(b.text.strip() for b in blocks):warnings.add('slide_without_text' if stream=='slide' else 'notes_without_text')
        return span,warnings


def _parse(value,cancellation,limits):
    archive,entries=index_package(value,limits,cancellation)
    with archive:
        parts=PackageParts(value,archive,entries,limits,cancellation)
        rootrels=_relationships(parts,entries,None,cancellation,required=True)
        mainrels=[r for r in rootrels.values() if r[0] in {base+'/officeDocument' for base in REL_BASES}]
        _required(len(mainrels)==1,'single_main_part_required');main=_resolve(None,mainrels[0],'officeDocument')
        types=parts.xml('[Content_Types].xml');_required(types.tag==f'{{{CT}}}Types','content_type_schema');overrides={};defaults={}
        for item in types:
            check_cancelled(cancellation);kind=item.get('ContentType','')
            _required(bool(kind),'content_type_schema')
            _required('macroenabled' not in kind.lower() and 'vbaproject' not in kind.lower(),'macros_not_supported')
            if item.tag==f'{{{CT}}}Override':
                name=part_name(item.get('PartName'),absolute=True);_required(name not in overrides,'duplicate_content_type');overrides[name]=kind
            elif item.tag==f'{{{CT}}}Default':
                ext=item.get('Extension','').lower();_required(bool(ext) and ext not in defaults,'duplicate_content_type');defaults[ext]=kind
            else:raise PptxDenied('pptx_content_type_schema')
        def content(name,mime):_required(overrides.get(name,defaults.get(name.rsplit('.',1)[-1].lower()))==mime,'required_part_content_type')
        content(main,MAIN_MIME);root=parts.xml(main)
        p=root.tag[1:].split('}',1)[0] if root.tag.startswith('{') else ''
        _required(p in (P,STRICT_P) and root.tag==f'{{{p}}}presentation','presentation_schema')
        a,r=(A,R) if p==P else (STRICT_A,STRICT_R)
        listing=_one(root,f'{{{p}}}sldIdLst',required=True);_required(0<len(listing)<=limits.slides,'slide_count_limit')
        rels=_relationships(parts,entries,main,cancellation,required=True);extractor=_Extractor(limits,cancellation,p,a)
        warnings={'xml_order_not_visual_reading_order','master_layout_content_omitted'};slides=[];ids=set();used=set();notes_used=set()
        if any(x[2]=='External' for x in (*rootrels.values(),*rels.values())):warnings.add('external_relationships_ignored')
        if root.find(f'{{{p}}}custShowLst') is not None:warnings.add('custom_shows_not_applied')
        if root.find(f'{{{p}}}extLst') is not None:warnings.add('extensions_omitted')
        for number,item in enumerate(listing,1):
            check_cancelled(cancellation);_required(item.tag==f'{{{p}}}sldId','slide_list_schema');sid=str(_uint(item.get('id'),positive=True))
            _required(sid not in ids,'duplicate_slide_id');ids.add(sid);rid=item.get(f'{{{r}}}id')
            slide=_resolve(main,rels.get(rid),'slide');_required(slide not in used,'duplicate_slide_part');used.add(slide);content(slide,SLIDE_MIME)
            slide_root=parts.xml(slide);hidden=not _boolean(slide_root.get('show'),True)
            context={'number':number,'id':sid,'slide':slide,'part':slide,'stream':'slide'}
            span,local=extractor.part(slide_root,context)
            if hidden:local.add('hidden_slides_included')
            slide_rels=_relationships(parts,entries,slide,cancellation)
            if any(rel[2]=='External' for rel in slide_rels.values()):local.add('external_relationships_ignored')
            note_rel=[rel for rel in slide_rels.values() if rel[0] in {base+'/notesSlide' for base in REL_BASES}]
            _required(len(note_rel)<=1,'single_notes_part_required');notes=None;note_span=(extractor.lengths['notes'],)*2
            if note_rel:
                notes=_resolve(slide,note_rel[0],'notesSlide');_required(notes not in notes_used,'duplicate_notes_part');notes_used.add(notes);content(notes,NOTES_MIME)
                note_context={**context,'part':notes,'stream':'notes'};note_span,note_warnings=extractor.part(parts.xml(notes),note_context);local.update(note_warnings)
            warnings.update(local);slides.append(PptxSlide(number,sid,slide,notes,hidden,*span,*note_span,tuple(sorted(local))))
        text=''.join(extractor.chunks['slide']);notes=''.join(extractor.chunks['notes'])
        _required(bool(text.strip() or notes.strip()),'empty_extraction');check_cancelled(cancellation)
        return PptxText(hashlib.sha256(value).hexdigest(),hashlib.sha256(text.encode()).hexdigest(),hashlib.sha256(notes.encode()).hexdigest(),
            main,p,a,text,notes,tuple(extractor.blocks),tuple(slides),tuple(sorted(warnings)))


def parse_pptx(value,cancellation,*,limits=PptxLimits()):
    """Parse selected bytes on a bounded worker, with distinct slide/notes streams."""
    if type(cancellation) is not Cancellation:raise PptxDenied('pptx_cancellation_required')
    if type(limits) is not PptxLimits:raise PptxDenied('pptx_invalid_limits')
    maximum=PptxLimits()
    if any(type(getattr(limits,f.name)) is not int or not 0<getattr(limits,f.name)<=getattr(maximum,f.name) for f in fields(maximum)):
        raise PptxDenied('pptx_invalid_limits')
    if type(value) is not bytes or not 0<len(value)<=limits.input_bytes:raise PptxDenied('pptx_input_bytes_limit')
    try:check_cancelled(cancellation);return _parse(value,cancellation,limits)
    except PptxDenied:raise
    except OpcDenied as error:raise PptxDenied('pptx_'+error.code.removeprefix('opc_')) from None
    except (zipfile.BadZipFile,zlib.error,ET.ParseError,UnicodeError,struct.error,KeyError,OverflowError,RuntimeError,ValueError):
        raise PptxDenied('pptx_invalid_package_or_xml') from None
