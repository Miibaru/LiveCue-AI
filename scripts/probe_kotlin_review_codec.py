"""Existing local Kotlin/JBR, original memory-ASGI bodies and malformed vectors."""
import argparse,base64,copy,hashlib,json,os,subprocess,sys,tempfile,time,unittest,zipfile
from datetime import datetime,timezone
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'tests'))
JAVA=Path(r'C:\Program Files\Android\Android Studio\jbr\bin\java.exe')
KOTLIN=Path(r'C:\Program Files\Android\Android Studio\plugins\Kotlin\kotlinc')
LIBRARIES=('kotlin-compiler.jar','kotlin-stdlib.jar','kotlin-reflect.jar','kotlin-script-runtime.jar','kotlinx-coroutines-core-jvm.jar','annotations-13.0.jar')

def metric_v9_vectors(interview_delivery):
    """v9 metric notice vectors shared by Python (Codex 29) and Kotlin (OpenCode 18)."""
    base=copy.deepcopy(interview_delivery);base['payload']['protocol_version']=9
    base['payload']['card']['unregistered_metric_units']=['percent']
    rows=[('metric_v9_valid',base,True)]
    row=copy.deepcopy(base);row['payload']['card']['unregistered_metric_units']=['gb','ms'];rows.append(('metric_v9_two_sorted',row,True))
    row=copy.deepcopy(base);row['payload']['card']['unregistered_metric_units']=['count','currency','day','gb','hour','kb','mb','minute']
    rows.append(('metric_v9_eight',row,True))
    row=copy.deepcopy(base);row['payload']['card']['unregistered_metric_units']=['percent',1];rows.append(('metric_v9_non_string',row,False))
    row=copy.deepcopy(interview_delivery);row['payload']['card']['unregistered_metric_units']=['percent'];rows.append(('metric_v1_with_key',row,False))
    for name,units in (('empty',[]),('unsorted',['ms','gb']),('duplicate',['ms','ms']),
                       ('unknown',['unknown']),('nine',['count','currency','day','gb','hour','kb','mb','minute','ms'])):
        row=copy.deepcopy(base);row['payload']['card']['unregistered_metric_units']=units
        rows.append(('metric_v9_'+name,row,False))
    row=copy.deepcopy(base);row['payload']['card'].pop('unregistered_metric_units')
    rows.append(('metric_v9_missing',row,False))
    return rows

def metric_v9_expansion_vectors(interview_delivery):
    """Pending OpenCode 22: expanded notice codes are not native denials."""
    codes=sorted('tb byte bit week km m cm mm kg g l watt db ghz mhz hz'.split())
    groups=[(code,[code],True) for code in codes]
    groups.extend((('eight_a',codes[:8],True),('eight_b',codes[8:],True),
        ('unsorted',['week','byte'],False),('duplicate',['tb','tb'],False),
        ('unknown',['byte','unknown'],False),('nine',codes[:9],False)))
    rows=[]
    for name,units,accepted in groups:
        row=copy.deepcopy(interview_delivery);row['payload']['protocol_version']=9
        row['payload']['card']['unregistered_metric_units']=units
        rows.append(('metric_v9_expansion_'+name,row,accepted))
    return rows

def policy_v10_vectors(presentation,interview):
    """Pending OpenCode 20: do not count unsupported native v10 as expected denial."""
    base=copy.deepcopy(presentation);base['payload']['protocol_version']=10
    base['payload']['card']['warnings']=['possible_policy_conflict']
    rows=[('policy_v10_warning',base,True)]
    ambiguous=copy.deepcopy(base);speech=ambiguous['payload']['card']['transcript_evidence'][0]
    speech.update(start_char=None,end_char=None,quote_position_ambiguous=True)
    ambiguous['payload']['card']['warnings']=['transcript_quote_position_ambiguous','possible_policy_conflict']
    rows.append(('policy_v10_ambiguous',ambiguous,True))
    pptx=copy.deepcopy(base);pptx['payload']['card']['transcript_evidence'][0]['origin']='local_stt'
    ref=pptx['payload']['card']['reference_evidence'][0]
    for key in ('docx_origin','pdf_origin'):ref.pop(key,None)
    ref['document_id']='policy.slide'
    ref['pptx_origin']=dict(asset_id='policy',stream='slide',source_format='pptx',input_sha256='a'*64,
        parser_version='pptx-structural-v1',presentation_namespace='http://schemas.openxmlformats.org/presentationml/2006/main',
        drawing_namespace='http://schemas.openxmlformats.org/drawingml/2006/main',main_part='ppt/presentation.xml',warnings=[],
        locations=[dict(slide_number=1,slide_id='256',slide_part='ppt/slides/slide1.xml',part='ppt/slides/slide1.xml',
            shape_id=1,kind='shape',element_path='/p:sld/p:cSld/p:spTree/p:sp[1]/p:txBody[1]/a:p[1]',row=None,column=None,
            hidden_slide=False,hidden_shape=False,start_char=ref['start_char'],end_char=ref['end_char'],
            paragraph_start=0,paragraph_end=len(ref['quote']))])
    rows.append(('policy_v10_local_pptx',pptx,True))
    for name,version,warnings in (('v8_warning',8,['possible_policy_conflict']),('missing',10,[]),
            ('order',10,['possible_policy_conflict','transcript_quote_position_ambiguous'])):
        row=copy.deepcopy(ambiguous if name=='order' else base)
        row['payload']['protocol_version']=version;row['payload']['card']['warnings']=warnings
        rows.append(('policy_'+name,row,False))
    row=copy.deepcopy(interview);row['payload']['protocol_version']=10
    rows.append(('policy_interview_v10',row,False))
    return rows

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    if args.output.exists():raise FileExistsError('Existing evidence')
    paths=sorted((ROOT/'apps/android/control-core/src').rglob('*.kt'))
    hashes={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in [JAVA,KOTLIN/'build.txt',JAVA.parents[1]/'release',*(KOTLIN/'lib'/n for n in LIBRARIES),*paths,Path(__file__)]}
    attempts=[];launches=[];checks=[];groups={};diagnostics=[];samples=[];pending_v10=[];pending_metric_v9=[];failure=None;started=time.monotonic();max_size=0
    def audit(event,values):
        if event=='subprocess.Popen' and values[0]==str(JAVA):launches.append('fixed_local_java');return
        if event.startswith('socket.') or event in ('subprocess.Popen','os.system','os.startfile'):
            attempts.append(event);raise RuntimeError('kotlin_review_probe_access_denied')
    sys.addaudithook(audit)
    def check(name,value):
        if not value:raise AssertionError(name)
        checks.append(name)
    try:
        with tempfile.TemporaryDirectory(prefix='kotlin-review-',dir=ROOT/'.work') as tmp:
            check('temporary_target_inside_workspace',Path(tmp).resolve().is_relative_to((ROOT/'.work').resolve()))
            jar=Path(tmp)/'checks.jar';env={'SystemRoot':os.environ.get('SystemRoot',r'C:\Windows'),'PATH':str(JAVA.parent),'TMP':tmp,'TEMP':tmp}
            def java(arguments,raw=None):
                return subprocess.run([str(JAVA),'-XX:-UsePerfData','-Djava.io.tmpdir='+tmp,*arguments],
                    cwd=ROOT,env=env,executable=str(JAVA),shell=False,close_fds=True,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0,input=raw,
                    stdin=subprocess.DEVNULL if raw is None else None,capture_output=True,timeout=45)
            compiled=java(['-cp',os.pathsep.join(str(KOTLIN/'lib'/n) for n in LIBRARIES),'org.jetbrains.kotlin.cli.jvm.K2JVMCompiler',
                '-kotlin-home',str(KOTLIN),'-no-stdlib','-no-reflect','-classpath',str(KOTLIN/'lib/kotlin-stdlib.jar'),'-jvm-target','17','-d',str(jar),*(str(p) for p in paths)])
            diagnostics.append({'phase':'compile','exit':compiled.returncode,'stderr':compiled.stderr.decode('utf-8','replace')[:10000]})
            check('existing_compiler_exit_zero',compiled.returncode==0)
            with zipfile.ZipFile(jar) as archive:major=int.from_bytes(archive.read('livecue/control/ReviewDeliveryCodec.class')[6:8],'big')
            check('jvm17_class_major61',major==61)
            runtime=['-cp',os.pathsep.join((str(jar),str(KOTLIN/'lib/kotlin-stdlib.jar')))]
            for group,count in [('ControlChecks',19),('ReplyChecks',17),('StateChecks',18),('ReviewChecks',21)]:
                result=java([*runtime,'livecue.control.'+group+'Kt']);diagnostics.append({'phase':group,'exit':result.returncode,'stderr':result.stderr.decode('utf-8','replace')[:6000]})
                check(group+'_exit_zero',result.returncode==0);groups[group]=json.loads(result.stdout);check(group+'_expected_checks',groups[group]['passed']==count)
            import memory_asgi as memory
            from review_api_fixture import ReviewAPIFixture
            from backend.livecue.api.control_app import create_control_app
            from backend.livecue.security.device_json import ResultTopic as T
            from backend.livecue.application.review_card_wire import decode_review_card,ReviewWireDenied
            class Fixture(ReviewAPIFixture,unittest.TestCase):pass
            class Channel:
                def __init__(self,app,scope):
                    self.input=__import__('asyncio').Queue(maxsize=2);self.output=__import__('asyncio').Queue(maxsize=4)
                    self.task=__import__('asyncio').create_task(app(scope,self.input.get,self.output.put))
                async def put(self,row):await __import__('asyncio').wait_for(self.input.put(row),2)
                async def get(self):return await __import__('asyncio').wait_for(self.output.get(),4)
                async def finished(self):return await __import__('asyncio').wait_for(self.task,4)
            originals=[]
            for mode in ('presentation','interview'):
                fx=Fixture();fx.setUp()
                try:
                    if mode=='interview':fx.interview()
                    fx.pub.allow_bodies(frozenset({T.QUESTION,T.INTERVIEW}),user_confirmed=True);stopwire=fx.control_wire()
                    async def scenario():
                        app=create_control_app(fx.worker,enabled=True,user_confirmed=True)
                        life=Channel(app,{'type':'lifespan','asgi':{'version':'3.0'},'state':{}});await life.put({'type':'lifespan.startup'});check(mode+'_startup',(await life.get())['type']=='lifespan.startup.complete')
                        try:
                            ch=Channel(app,memory.websocket_scope(fx.worker.capability));await ch.put({'type':'websocket.connect'});check(mode+'_authenticated_logical_accept',(await ch.get())['type']=='websocket.accept')
                            await ch.put({'type':'websocket.receive','bytes':fx.wire(topic='question.result' if mode=='presentation' else 'interview.suggestion')})
                            frames=[await ch.get() for _ in range(3)];rows=[json.loads(f.get('text') or f['bytes']) for f in frames]
                            check(mode+'_actual_asgi_payload',{r['type'] for r in rows}=={'control.queued','control.outcome','review.delivery'})
                            originals.append(next(f['bytes'] for f in frames if 'bytes' in f))
                            await ch.put({'type':'websocket.receive','bytes':stopwire});last=None
                            for _ in range(5):
                                last=await ch.get()
                                if last['type']=='websocket.close':break
                            check(mode+'_actual_stop_close',last.get('code')==1000);await ch.finished()
                        finally:
                            await life.put({'type':'lifespan.shutdown'});check(mode+'_shutdown',(await life.get())['type']=='lifespan.shutdown.complete');await life.finished()
                    memory.run(scenario());check(mode+'_actual_worker_exit',fx.worker.metadata()['exited'] and fx.worker.metadata()['cleanup_confirmed'])
                finally:fx.doCleanups()
            vectors=[]
            def add(name,wire,accepted,python_reject=False):
                if type(wire) is dict:wire=json.dumps(wire,ensure_ascii=False,separators=(',',':')).encode()
                vectors.append((name,wire,accepted))
                if python_reject:
                    try:decode_review_card(json.dumps(json.loads(wire)['payload'],ensure_ascii=True).encode())
                    except ReviewWireDenied:check(name+'_python_payload_rejected',True)
                    else:raise AssertionError(name+'_python_payload_accepted')
            p=json.loads(originals[0]);i=json.loads(originals[1]);add('original_presentation',originals[0],True);add('original_interview',originals[1],True)
            for name,row,accepted in policy_v10_vectors(p,i):
                try:decode_review_card(json.dumps(row['payload'],ensure_ascii=False).encode('utf-8'));actual=True
                except ReviewWireDenied:actual=False
                check(name+'_python_disposition',actual==accepted)
                add(name,row,accepted)
            for name,row,accepted in metric_v9_vectors(i):
                try:decode_review_card(json.dumps(row['payload'],ensure_ascii=False).encode('utf-8'));actual=True
                except ReviewWireDenied:actual=False
                check(name+'_python_disposition',actual==accepted)
                add(name,row,accepted)
            for name,row,accepted in metric_v9_expansion_vectors(i):
                try:decode_review_card(json.dumps(row['payload'],ensure_ascii=False).encode('utf-8'));actual=True
                except ReviewWireDenied:actual=False
                check(name+'_python_disposition',actual==accepted)
                add(name,row,accepted)
            altered=copy.deepcopy(p);altered['payload']['protocol_version']=9;altered['payload']['card']['unregistered_metric_units']=['percent']
            add('metric_v9_presentation',altered,False,True)
            add('escaped_scalar_unicode',json.dumps(p,ensure_ascii=True).encode(),True)
            padded=originals[0]+b' '*(65536-len(originals[0]));add('byte_limit_exact',padded,True);add('byte_limit_exceeded',padded+b' ',False)
            altered=copy.deepcopy(p);altered['payload']['card']['text']='😀'*600;add('600_codepoint_question',altered,True)
            altered=copy.deepcopy(p);altered['payload']['card']['text']='😀'*601;add('601_codepoint_question',altered,False,True)
            altered=copy.deepcopy(p);altered['payload']['card']['text']='<b>synthetic</b> **합성**';add('inert_markup',altered,True)
            altered=copy.deepcopy(p)
            for k in ('request_sequence','publication_sequence','policy_revision'):altered[k]=2**63-1
            for k in ('config_revision','context_revision','epoch'):altered['payload']['identity'][k]=2**63-1
            add('signed64_maximum',altered,True)
            altered=copy.deepcopy(p);altered.update(request_sequence=17,publication_sequence=23,policy_revision=31)
            altered['payload']['identity'].update(config_revision=37,context_revision=41,epoch=43)
            add('distinct_correlation_revision_fields',altered,True)
            altered=copy.deepcopy(p);altered['payload']['card']['reference_evidence']=[];altered['payload']['card']['limitations']=['related_reference_missing'];add('missing_reference_explicit',altered,True)
            altered=copy.deepcopy(p);speech=altered['payload']['card']['transcript_evidence'][0];speech.update(start_char=None,end_char=None,quote_position_ambiguous=True);altered['payload']['card']['warnings']=['transcript_quote_position_ambiguous'];add('ambiguous_position_explicit',altered,True)
            altered=copy.deepcopy(p);card=altered['payload']['card'];card['text']='q'*600
            speech=copy.deepcopy(card['transcript_evidence'][0]);ref=copy.deepcopy(card['reference_evidence'][0]);card['transcript_evidence']=[];card['reference_evidence']=[]
            for n in range(4):
                row=copy.deepcopy(speech);row.update(source_id='speech-'+str(n),segment_id='segment-'+str(n),quote='s'*400,start_char=0,end_char=400,quote_position_ambiguous=False)
                card['transcript_evidence'].append(row)
                row=copy.deepcopy(ref);row.update(source_id='ref-'+str(n),document_id='doc-'+str(n),quote='r'*400,start_char=0,end_char=400)
                card['reference_evidence'].append(row)
            decode_review_card(json.dumps(altered['payload']).encode());add('maximum_presentation_evidence',altered,True)
            altered=copy.deepcopy(i);card=altered['payload']['card'];card['question_text']='q'*1000
            original=copy.deepcopy(card['experiences'][0]);card['experiences']=[]
            for n in range(4):
                group=copy.deepcopy(original);group['experience_id']='experience-'+str(n);group['missing_sections']=[];group['facts']=[]
                for k in range(8):
                    group['facts'].append(dict(fact_id='fact-'+str(k),section=('situation','task','action','result')[k%4],text='f'*400,
                        start_char=k*400,end_char=(k+1)*400,tags=['t'+str(t)+'a'*62 for t in range(8)],offset_unit='unicode_codepoint'))
                card['experiences'].append(group)
            decode_review_card(json.dumps(altered['payload']).encode());add('maximum_interview_groups_facts_tags',altered,True)
            # Malformed envelope fields, then original payload consistency defects.
            altered=copy.deepcopy(p);altered['synthetic']=False;add('envelope_synthetic_false_real_card',altered,True)
            for key,value in [('synthetic','false'),('synthetic',0),('synthetic',None),('protocol_version',True),('connection_id','x'*32),('publication_sequence',2**63),('policy_revision',0),('session_id','wrong'),('topic','interview.suggestion')]:
                altered=copy.deepcopy(p);altered[key]=value;add('envelope_'+key,altered,False)
            for key,value in [('render_mode','html'),('review_required',False),('review_notice','changed'),('text','\x85\xa0')]:
                altered=copy.deepcopy(p);altered['payload']['card'][key]=value;add('payload_'+key,altered,False,True)
            for key,value in [('start_char',-1),('end_char',999),('origin','invented'),('revision',True),('quote_position_ambiguous',True)]:
                altered=copy.deepcopy(p);altered['payload']['card']['transcript_evidence'][0][key]=value;add('speech_'+key,altered,False,True)
            for key,value in [('content_sha256','A'*64),('line_start',0),('offset_unit','utf16')]:
                altered=copy.deepcopy(p);altered['payload']['card']['reference_evidence'][0][key]=value;add('reference_'+key,altered,False,True)
            for key,value in [('section','invented'),('tags',['same','same']),('start_char',True),('text','\x00')]:
                altered=copy.deepcopy(i);altered['payload']['card']['experiences'][0]['facts'][0][key]=value;add('fact_'+key,altered,False,True)
            altered=copy.deepcopy(i);altered['payload']['card']['experiences'][0]['missing_sections']=['action'];add('missing_sections_mismatch',altered,False,True)
            altered=copy.deepcopy(i);altered['payload']['card']['experiences'][0]['missing_sections']=[];add('missing_sections_registered_subset',altered,True)
            add('duplicate_decoded_keys',b'{"\\u0074ype":"review.delivery",'+originals[0][1:],False)
            add('trailing_value',originals[0]+b'{}',False);add('bom',b'\xef\xbb\xbf'+originals[0],False)
            add('malformed_utf8',b'\xc0\xaf',False);add('deep_nesting',b'['*10+b'0'+b']'*10,False)
            altered=copy.deepcopy(p);altered['payload']['card']['text']='\ud800';add('unpaired_surrogate',json.dumps(altered,ensure_ascii=True).encode(),False,True)
            lines=b''.join(base64.b64encode(v)+b'\r\n' for _,v,_ in vectors)
            result=java([*runtime,'livecue.control.ReviewChecksKt','decode'],lines);diagnostics.append({'phase':'original_and_malformed_vectors','exit':result.returncode,'stderr':result.stderr.decode('utf-8','replace')[:5000]})
            check('bounded_native_batch_exit_zero',result.returncode==0);responses=[json.loads(v) for v in result.stdout.splitlines()];check('one_response_per_vector',len(responses)==len(vectors))
            for (name,wire,accepted),row in zip(vectors,responses):
                check(name+'_native_disposition',row['status']==('DECODED' if accepted else 'DENIED'))
                if accepted:
                    original=json.loads(wire);body=original['payload']['card'];mode=original['payload']['mode'];identity=original['payload']['identity']
                    texts=[body['review_notice'],body['text' if mode=='presentation' else 'question_text']]
                    texts+=[e['quote'] for e in body['transcript_evidence']+body['reference_evidence']] if mode=='presentation' else [f['text'] for e in body['experiences'] for f in e['facts']]
                    expected=hashlib.sha256('\x00'.join(texts).encode()).hexdigest()
                    check(name+'_exact_unicode_content_hash',row['text_sha256']==expected and row['text_entries']==len(texts))
                    check(name+'_correlation_and_revision',row['request']==original['request_id'] and row['generation_request']==identity['request_id'] and row['connection']==original['connection_id'] and row['session']==original['session_id'] and row['request_sequence']==original['request_sequence'] and row['policy']==original['policy_revision'] and row['config']==identity['config_revision'] and row['context']==identity['context_revision'] and row['epoch']==identity['epoch'] and row['publication']==original['publication_sequence'])
                    check(name+'_inert_contract',row['review_required'] is True and row['render_mode']=='plain_text')
                    max_size=max(max_size,len(wire));samples.append({'name':name,'wire_sha256':hashlib.sha256(wire).hexdigest(),'summary':row})
            check('no_network_other_process_install_or_download',not attempts)
    except Exception as e:failure=type(e).__name__+':'+str(e)[:180]
    result={'status':'KOTLIN_REVIEW_CODEC_INTEROP_PASSED' if failure is None else 'FAILED','recorded_at_utc':datetime.now(timezone.utc).isoformat(),
        'seconds':round(time.monotonic()-started,3),'passed':len(checks),'checks':checks,'failure':failure,'jvm_groups':groups,'diagnostics':diagnostics,
        'pending_v10_vectors':pending_v10,
        'pending_metric_v9_vectors':pending_metric_v9,
        'source_toolchain_sha256':hashes,'max_accepted_wire_bytes':max_size,'accepted_vector_summaries':samples,'python_network_other_process_attempts':attempts,
        'fixed_local_java_launches':len(launches),'actual_ai_or_microphone_calls':0,'listeners':0,'installs_or_downloads':0,'user_materials_or_keys_read':0,
        'limitations':['Pure inert card codec only; no request/Link/freshness/display admission or owned persistent JVM duplex yet','Local JVM target17 compilation, not Gradle/Compose/APK/Android device','Actual ASGI memory bodies only; no WSS/LAN transport']}
    with args.output.open('x',encoding='utf-8') as f:json.dump(result,f,ensure_ascii=True,indent=2)
    print(json.dumps({k:result[k] for k in ('status','passed','seconds','failure','max_accepted_wire_bytes','fixed_local_java_launches')}))
    if failure:raise SystemExit(1)
if __name__=='__main__':main()
