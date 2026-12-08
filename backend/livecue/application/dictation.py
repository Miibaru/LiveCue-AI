"""PC STT-only worker and bounded, memory-only transcript ownership."""
from dataclasses import dataclass,field
import math,queue,threading,time,uuid
from .audio_source import AudioSourceStatus
from .transcript_export import export_transcript
from ..providers.contracts import AudioSegment,FileAudioSegment,Cancellation


class DictationDenied(ValueError):pass


class _SkippedSegment(Exception):
    """A live segment whose STT failed transiently; the worker skips it and keeps listening."""


class MicStartTiming:
    """Bounded numeric start timings plus the capture mode code; memory only, no text."""
    LIMIT=120000.
    KEYS=('button_to_ready_ms','import_ms','device_select_ms','stream_open_ms',
          'raw_open_ms','default_open_ms','raw_skipped')
    MODES=('raw','default')
    STAGES=('import','select','raw_open','default_open','prepare','read')
    def __init__(self):
        self._lock=threading.Lock();self._values={};self._mode=None;self._stage=None;self._failures={}
    def reset(self):
        with self._lock:self._values={};self._mode=None;self._stage=None;self._failures={}
    def set_stage(self,stage):
        if type(stage) is not str or stage not in self.STAGES:return
        with self._lock:self._stage=stage
    def stage(self):
        with self._lock:return self._stage
    def failed(self,error):
        # PortAudioError args[1] is the numeric PaErrorCode. Never retain the
        # exception, its message, device name or host error details.
        args=error.args if isinstance(error,Exception) else ()
        code=args[1] if len(args)>1 else None
        if type(code) is not int or not -10000<=code<0:code=None
        with self._lock:
            # A second report of the same failure from an outer layer never erases the code.
            if self._stage in self.STAGES and (code is not None or self._stage not in self._failures):
                self._failures[self._stage]=code
    def failures(self):
        with self._lock:return tuple(self._failures.items())
    def failure_notice(self):
        with self._lock:stage=self._stage;code=self._failures.get(stage)
        if stage in ('import','prepare'):return '마이크 입력을 준비하지 못해 전사를 멈췄어요 · 실행 환경을 확인해 주세요'
        message=('마이크 입력을 읽지 못해 전사를 멈췄어요' if stage=='read' else
                 '마이크를 열 수 없어요 · 전사를 멈췄어요')
        return message+' · Windows 마이크 설정, 다른 앱, 장치 상태를 확인해 주세요'+(f' (코드 {code})' if code is not None else '')
    def set(self,**values):
        with self._lock:
            for key,value in values.items():
                if key not in self.KEYS:continue
                if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=self.LIMIT:continue
                self._values[key]=float(value)
    def set_mode(self,mode):
        """Only the two capture mode codes; anything else is ignored."""
        if mode not in self.MODES:return
        with self._lock:self._mode=mode
    def mode(self):
        with self._lock:return self._mode
    def get(self,key):
        with self._lock:return self._values.get(key)
    def snapshot(self):
        with self._lock:return dict(self._values)


class GroqMicSource:
    """AudioSource without a model process; import/open only on explicit start.

    All native operations belong to the caller worker. Cancellation is a worker
    signal, not a cross-thread destruction of a live PortAudio stream.
    """
    source_kind='pc_mic'
    def __init__(self,*,device=None,loader=None,timing=None):
        self.device=device;self._loader=loader;self.timing=timing;self._context=None;self._stream=None
        self.cancelled=lambda:False
        self._state='off';self._level=0.;self._capture_mode='default'
    def start(self,*,user_started=False):
        if user_started is not True or self._state!='off':raise DictationDenied('microphone_not_started')
        timing=self.timing;t0=time.monotonic()
        if timing is not None:timing.set_stage('import')
        try:
            from ..workers.local_capture_mode import open_capture
            from ..workers.local_audio_clock import capture_positions
            from ..workers.local_vad import LocalVAD
            if self._loader is None:
                import sounddevice as sd
            else:sd=self._loader()
        except Exception as exc:
            if timing is not None:timing.failed(exc)
            raise
        if timing is not None:timing.set(import_ms=(time.monotonic()-t0)*1000)
        self._context=open_capture(sd,self.device,cancelled=self.cancelled,timing=timing)
        self._stream,rate,self._capture_mode=self._context.__enter__()
        if timing is not None:timing.set_stage('prepare')
        try:self._count=int(rate*.05);self._positions=capture_positions(rate);self._vad=LocalVAD()
        except Exception as exc:
            if timing is not None:timing.failed(exc)
            raise
        self._prefix='dict-'+uuid.uuid4().hex;self._sequence=0;self._end_sample=0;self._state='on'
    def read(self,timeout=.05):
        if not 0<=timeout<=.2:raise DictationDenied('invalid_audio_poll')
        if self._state!='on':return None
        if self.timing is not None:self.timing.set_stage('read')
        try:data,overflow=self._stream.read(self._count)
        except Exception as exc:
            if self.timing is not None:self.timing.failed(exc)
            raise
        if overflow:raise DictationDenied('microphone_gap')
        if len(data)!=self._count:raise DictationDenied('microphone_gap')
        mono=[sum(row)/len(row) for row in data]
        samples=[mono[int(p)]*(1-p%1)+mono[min(int(p)+1,len(mono)-1)]*(p%1) for p in self._positions]
        self._level,span=self._vad.feed(samples)
        if span is None:return None
        start,pcm=span
        # LocalVAD retains preroll across a forced split. Do not retranscribe
        # samples that were already emitted by this source.
        if start<self._end_sample:pcm=pcm[2*(self._end_sample-start):];start=self._end_sample
        if not pcm:return None
        self.last_segment_ended_at=time.monotonic()-self._vad.last_end_delay
        self._end_sample=start+len(pcm)//2;self._sequence+=1
        return AudioSegment(self._prefix+'-'+str(self._sequence),start,pcm)
    def stop(self):
        try:
            if self._stream is not None:self._context.__exit__(None,None,None)
        finally:
            if hasattr(self,'_vad'):self._vad.clear()
            self._stream=None;self._context=None;self._state='off';self._level=0.
    def status(self):return AudioSourceStatus('pc_mic',self._state,self._level,capture_mode=self._capture_mode)


@dataclass(frozen=True)
class DictationRow:
    start_seconds:float
    end_seconds:float
    text:str=field(repr=False)


@dataclass(frozen=True)
class DictationView:
    mode:str
    active:bool
    busy:bool
    saving:bool
    finished:bool
    rows:tuple=field(repr=False)
    notice:str=''
    saved_path:object=field(default=None,repr=False)
    microphone:str='off'


class DictationSession:
    MAX_ROWS=1000;MAX_CHARS=1_000_000
    LIVE_QUEUE_SEGMENTS=8
    # Audit ⑥: transient live STT failures skip one segment; this many in a row end the session.
    MAX_SKIPPED_SEGMENTS=3
    SKIP_NOTICE='음성 인식 요청이 실패한 구간을 건너뛰었어요 · 계속 듣고 있어요.'
    SKIP_LIMIT_NOTICE='음성 인식 요청이 연달아 실패해 전사를 멈췄어요 · 네트워크와 Groq 상태를 확인한 뒤 음성 인식을 다시 켜 주세요.'
    def __init__(self,access,*,source_factory=GroqMicSource):
        self.access=access;self.source_factory=source_factory
        self._lock=threading.RLock();self._stop=threading.Event();self._thread=None;self._save_thread=None
        self._rows=[];self._chars=0;self._mode='presentation';self._begun=False;self._closed=False
        self._busy=False;self._mic='off';self._notice='';self._saved=None;self._request=None
        self._cleanup_ok=True
        self._capture_dependency=None
        self.file_progress=(0,0);self.live_dropped=0
        access._cleanup.append(self.interrupt)
    def __repr__(self):return 'DictationSession(<redacted>)'
    @property
    def mode(self):
        with self._lock:return self._mode
    def capture_dependency_available(self):
        if self.source_factory is not GroqMicSource:return True
        import importlib.util
        if self._capture_dependency is None:
            try:self._capture_dependency=importlib.util.find_spec('sounddevice') is not None
            except Exception:self._capture_dependency=False
        return self._capture_dependency
    def can_select(self):
        state=self.access.session.snapshot()
        with self._lock:
            return not self._closed and self._cleanup_ok and not self._alive() and not self._saving() and (state.closed or not self._begun and state.paused)
    def select(self,mode):
        if mode not in ('presentation','interview','dictation') or not self.can_select():raise DictationDenied('session_mode_locked')
        with self._lock:self._mode=mode;self.access.dictation_only=mode=='dictation'
    def mark_started(self):
        with self._lock:self._begun=True
    def _alive(self):return self._thread is not None and self._thread.is_alive()
    def _saving(self):return self._save_thread is not None and self._save_thread.is_alive()
    def _mode_allowed(self):return self._mode=='dictation'
    def _metric_clock(self):return None
    def _source_created(self,source):pass
    def _finished(self):pass
    def _accept_final(self,result,row,ended,responded,expected):
        def append():
            with self._lock:
                if self._closed or self._stop.is_set():return
                if len(self._rows)>=self.MAX_ROWS or self._chars+len(row.text)>self.MAX_CHARS:
                    raise DictationDenied('dictation_capacity')
                self._rows.append(row);self._chars+=len(row.text)
        token=Cancellation(time.monotonic()+1,time.monotonic)
        return expected if self.access.session.commit_if_current(result.identity,token,append) else None
    def start(self,*,user_started=False):
        self.access.require_ready();state=self.access.session.snapshot()
        if not self.capture_dependency_available():raise DictationDenied('capture_dependency_missing')
        with self._lock:
            if (user_started is not True or not self._mode_allowed() or state.paused or state.closed or self._closed
                    or self._alive() or self._saving() or not self._cleanup_ok):raise DictationDenied('dictation_start_denied')
            self._begun=True;self._stop.clear();self._notice='';self._saved=None
            failed=False
            try:
                self._thread=threading.Thread(target=self._run,args=(state,),name='LiveCueDictation',daemon=True)
                self._thread.start()
            except Exception:self._thread=None;failed=True
            if failed:raise DictationDenied('dictation_worker_unavailable')
    def interrupt(self):
        with self._lock:self._stop.set();request=self._request
        if request is not None:self.access.session.cancel('stt',request)
    def _process_segment(self,source,segment,ended,expected,offset):
        """One STT request and its commit. Returns the next expected snapshot, or None to end."""
        request='dictation-'+uuid.uuid4().hex
        with self._lock:
            if self._stop.is_set():return None
            self._busy=True;self._request=request
        try:result=self.access.session.transcribe(request,segment,snapshot=expected,authorization=self.access.authorization('stt'))
        finally:
            with self._lock:self._busy=False;self._request=None
        responded=self._metric_clock()
        if self._stop.is_set():return None
        if result.status=='no_speech':
            if type(segment) is FileAudioSegment:
                source.confirmed('');self.file_progress=(source.index,source.plan.requests)
                if self.access.stt.file_rate_limited:self.access.session.stop();return None
            return expected
        if (result.status in ('error','discarded') and type(segment) is AudioSegment
                and self.access.session.snapshot()==expected):
            # Provider error or the request's own deadline, while the session itself is unchanged.
            raise _SkippedSegment()
        if result.status!='completed':raise DictationDenied('dictation_stt_failed')
        event=next((e for e in reversed(result.output.events) if e.is_final),None)
        if event is None:raise DictationDenied('dictation_final_required')
        row=DictationRow(offset+segment.start_sample/16000,offset+segment.end_sample/16000,event.text)
        expected=self._accept_final(result,row,ended,responded,expected)
        if expected is None:return None
        if type(segment) is FileAudioSegment:
            source.confirmed(event.text);self.file_progress=(source.index,source.plan.requests)
            if self.access.stt.file_rate_limited:
                with self._lock:self._notice='요청 한도로 파일 전사를 멈췄어요.'
                self.access.session.stop();return None
        return expected
    def _transcribe_live(self,pending,halt,failure,expected,offset):
        """STT worker for live capture: the capture thread keeps reading while a request is out."""
        skipped=0
        try:
            while not self._stop.is_set() and not halt.is_set():
                if self.access.session.snapshot()!=expected:return
                try:segment,ended=pending.get(timeout=.05)
                except queue.Empty:continue
                if self._stop.is_set() or halt.is_set():return
                try:expected=self._process_segment(None,segment,ended,expected,offset)
                except _SkippedSegment:
                    skipped+=1
                    with self._lock:
                        if skipped>=self.MAX_SKIPPED_SEGMENTS:
                            self._notice=self.SKIP_LIMIT_NOTICE;raise DictationDenied('dictation_stt_failed') from None
                        if not self._notice or self._notice==self.SKIP_NOTICE:self._notice=self.SKIP_NOTICE
                    continue
                if expected is None:return
                if skipped:
                    skipped=0
                    with self._lock:
                        if self._notice==self.SKIP_NOTICE:self._notice=''
        except Exception as exc:failure.append(exc)
        finally:halt.set()
    def _run(self,expected):
        source=None
        timing=getattr(self,'start_timing',None)
        capture_phase=True
        with self._lock:offset=self._rows[-1].end_seconds if self._rows else 0.
        last_end=0
        transcriber=None;halt=threading.Event();failure=[];pending=None
        try:
            if self._stop.is_set():return
            if timing is not None:timing.set_stage('import')
            source=self.source_factory()
            self._source_created(source)
            if isinstance(source,GroqMicSource):source.cancelled=self._stop.is_set
            if self._stop.is_set():return
            if timing is not None:timing.set_stage('default_open')
            source.start(user_started=True)
            capture_phase=False
            with self._lock:self._mic='on' if source.source_kind=='pc_mic' else 'off'
            if source.source_kind=='audio_file':
                # A file chunk's prompt uses the previous chunk's text, so files stay sequential.
                while not self._stop.is_set():
                    self.access.require_ready()
                    if self.access.session.snapshot()!=expected:break
                    capture_phase=True
                    if timing is not None:timing.set_stage('read')
                    segment=source.read(.05)
                    capture_phase=False
                    if segment is None:
                        if getattr(source,'finished',False):self.access.session.stop();break
                        continue
                    if type(segment) not in (AudioSegment,FileAudioSegment) or segment.start_sample<last_end:raise DictationDenied('invalid_audio_order')
                    if self._stop.is_set():break
                    ended=getattr(source,'last_segment_ended_at',None)
                    if ended is None:ended=self._metric_clock()
                    expected=self._process_segment(source,segment,ended,expected,offset)
                    if expected is None:break
                    last_end=segment.end_sample
            else:
                # Live capture: this thread owns the native stream and never waits for HTTP,
                # so the input buffer keeps draining while STT runs on its own worker.
                pending=queue.Queue(maxsize=self.LIVE_QUEUE_SEGMENTS)
                transcriber=threading.Thread(target=self._transcribe_live,args=(pending,halt,failure,expected,offset),
                    name='LiveCueTranscribe',daemon=True)
                transcriber.start()
                while not self._stop.is_set() and not halt.is_set():
                    self.access.require_ready()
                    state=self.access.session.snapshot()
                    if state.paused or state.closed:break
                    capture_phase=True
                    if timing is not None:timing.set_stage('read')
                    segment=source.read(.05)
                    capture_phase=False
                    if segment is None:
                        if getattr(source,'finished',False):self.access.session.stop();break
                        continue
                    if type(segment) is not AudioSegment or segment.start_sample<last_end:raise DictationDenied('invalid_audio_order')
                    ended=getattr(source,'last_segment_ended_at',None)
                    if ended is None:ended=self._metric_clock()
                    last_end=segment.end_sample
                    try:pending.put_nowait((segment,ended))
                    except queue.Full:
                        # Bounded: the oldest waiting segment gives way, like the capture queue.
                        try:pending.get_nowait()
                        except queue.Empty:pass
                        pending.put_nowait((segment,ended));self.live_dropped+=1
        except Exception as exc:
            with self._lock:
                if not self._stop.is_set() and not self._closed:
                    if timing is not None and capture_phase:
                        timing.failed(exc);self._notice=timing.failure_notice()
                    else:self._notice='마이크 전사를 멈췄어요 · 마이크와 전송 설정을 확인해 주세요.'
            if source is not None and source.source_kind=='audio_file':
                with self._lock:
                    if not self._stop.is_set() and not self._closed:self._notice='파일 전사를 멈췄어요 · 파일과 전송 한도를 확인해 주세요.'
                self.access.session.stop()
        finally:
            halt.set()
            if source is not None:
                try:source.stop()
                except Exception:
                    with self._lock:self._cleanup_ok=False;self._notice='마이크 종료를 확인하지 못했어요.'
            if transcriber is not None and transcriber.ident is not None:
                # Stop/interrupt already cancelled the in-flight request; its fence drops late results.
                transcriber.join()
                with self._lock:
                    if self._notice==self.SKIP_NOTICE:self._notice=''
                if failure:
                    with self._lock:
                        if not self._stop.is_set() and not self._closed and not self._notice:
                            self._notice='마이크 전사를 멈췄어요 · 마이크와 전송 설정을 확인해 주세요.'
            if pending is not None:
                while True:
                    try:pending.get_nowait()
                    except queue.Empty:break
            with self._lock:self._busy=False;self._request=None;self._mic='off' if self._cleanup_ok else 'error'
            self._finished()
    def read(self):
        state=self.access.session.snapshot()
        with self._lock:
            if not state.paused:self._begun=True
            return DictationView(self._mode,self._alive(),self._busy,self._saving(),state.closed and not self._alive()
                and self._cleanup_ok,tuple(self._rows),self._notice,self._saved,self._mic)
    def save(self,directory,*,format='txt',timestamps=True,user_confirmed=False,cards=None):
        """Any finished session that allows its mode may save; cards are optional and literal."""
        view=self.read()
        if cards is not None and type(cards) not in (tuple,list):raise DictationDenied('transcript_save_denied')
        with self._lock:
            if (user_confirmed is not True or self._closed or not self._mode_allowed() or not view.finished
                    or not self._rows or self._saving()):raise DictationDenied('transcript_save_denied')
            rows=tuple(self._rows);self._notice='';self._saved=None
            def work():
                def commit(publish):
                    with self._lock:
                        if self._closed:raise DictationDenied('transcript_export_cancelled')
                        publish()
                try:
                    path=export_transcript(rows,directory,format=format,timestamps=timestamps,user_confirmed=True,commit=commit,cards=cards)
                    with self._lock:
                        if not self._closed:self._saved=path;self._notice='전사 저장 완료 · 앱 밖의 파일은 직접 관리해 주세요.'
                except Exception:
                    with self._lock:
                        if not self._closed:self._notice='전사를 저장하지 못했어요 · 폴더(이동식 매체 포함)와 권한을 확인해 주세요.'
            failed=False
            try:
                self._save_thread=threading.Thread(target=work,name='LiveCueTranscriptExport',daemon=True)
                self._save_thread.start()
            except Exception:self._save_thread=None;failed=True
            if failed:raise DictationDenied('transcript_worker_unavailable')
    def close(self):
        self.interrupt()
        with self._lock:self._closed=True;self._rows.clear();self._chars=0;self._saved=None;self.source_factory=GroqMicSource
    def wait_closed(self,timeout=3):
        deadline=time.monotonic()+timeout
        for thread in (self._thread,self._save_thread):
            if thread is not None and thread is not threading.current_thread():thread.join(max(0,deadline-time.monotonic()))
        with self._lock:return not self._alive() and not self._saving() and self._cleanup_ok
