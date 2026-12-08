"""Phone-only local inference. Permission locks cover admission/commit, never SDK IO."""
import threading,time,uuid
from .mobile_link import MobileLink
from .synthetic_review_publication import SyntheticReviewPublisher
from .synthetic_session_publication import SyntheticSessionStatePublisher
from .local_auto_generation import LocalAutoGeneration
from .material_presentation import recent_speech_query
from ..security.device_audio import decode_device_audio
from ..security.device_json import ResultTopic
from ..security.pairing import DeviceScope
from ..providers.contracts import Cancellation

class MobileLocalPipeline:
    def __init__(self,runtime,interview,*,enabled=False,user_confirmed=False,input_source='phone',clock=time.monotonic):
        if enabled is not True or user_confirmed is not True or interview._session is not runtime.session or input_source not in ('pc','phone') or not callable(clock):
            raise ValueError('explicit_mobile_local_required')
        self.runtime=runtime;self.session=runtime.session;self.presentation=runtime.flow;self.interview=interview
        self.link=MobileLink(self.session,enabled=True,user_confirmed=True,session_audio_fence=True)
        self.bridge=self.link.stt_workflow(self.presentation,runtime.stt)
        self.frames=0;self.segments=0;self.cards=0;self.no_speech=0;self.held=0;self.error=None
        self._sequence=0;self._connection=None;self._closed=False
        self.on_stopped=None;self.on_failed=None
        self._lock=threading.Lock();self._wake=threading.Event();self._stop=threading.Event();self._gate=None;self._token=None
        self.input_source=input_source
        self._clock=clock
        self.auto=LocalAutoGeneration()
        if input_source=='phone':runtime.acquire_mobile(self.link.source)
        with self.presentation._lock:self.presentation._capture_mobile_cards=True
        self._thread=threading.Thread(target=self._run,name='LiveCuePhoneInference',daemon=True);self._thread.start()
    def publisher(self,registry):
        p=SyntheticReviewPublisher(self.presentation,self.interview,registry,local_mode=True)
        p.allow_bodies(frozenset({ResultTopic.QUESTION,ResultTopic.INTERVIEW}),user_confirmed=True,ttl=1800)
        return p
    def state_publisher(self,registry):
        p=SyntheticSessionStatePublisher(self.session,registry,local_mode=True);p.allow(user_confirmed=True,ttl=1800);return p
    def after_control(self):
        if self.input_source=='pc':
            s=self.session.snapshot()
            if s.paused or s.closed:self.runtime.pause()
            else:self.runtime.listen(user_started=True)
        if self.session.snapshot().paused or self.session.snapshot().closed:self.link.source.stop()
        else:self.link.source.status()
        if self.session.snapshot().closed and self.on_stopped is not None:self.on_stopped()
    def push(self,gate,wire,cancellation):
        with self._lock:return self._admit(gate,wire,cancellation)
    def _admit(self,gate,wire,cancellation):
        decoded=decode_device_audio(wire);frame=decoded.frame;s=self.session.snapshot()
        if self.input_source!='phone' or self._closed or s.paused or s.closed:raise ValueError('audio_not_running')
        if frame.connection_id==self._connection and frame.sequence<=self._sequence:raise ValueError('audio_replay')
        def admit(ack,decision,guard):
            def commit():
                if not guard():raise ValueError('audio_denied')
                if self.link.source.status().state=='off':self.link.source.start(user_started=True)
                if not self.link.source.feed(frame):raise ValueError('audio_discarded')
            if not self.session.commit_local_if_current(s,cancellation,commit):raise ValueError('stale_audio')
        try:gate.with_message_access(decoded.message,cancellation,admit)
        except Exception:
            if self.link.source.status().state=='gap':
                if self._token is not None:self._token.cancel()
                self.session.cancel_local_calls(s)
            raise
        self._sequence=frame.sequence;self._connection=frame.connection_id;self.frames+=1
        self._gate=gate;self._wake.set()
    def _run(self):
        while not self._stop.is_set():
            self._wake.wait(.05);self._wake.clear()
            while not self._stop.is_set():
                with self._lock:
                    gate=self._gate;segment=self.link.source.read(0)
                    if gate is None or segment is None:break
                    cancellation=Cancellation(time.monotonic()+15,time.monotonic);self._token=cancellation
                    expected=self.session.snapshot()
                try:self._consume(gate,segment,cancellation)
                except Exception:
                    permitted=False
                    try:permitted=gate.with_current_access(DeviceScope.AUDIO,Cancellation(time.monotonic()+.1,time.monotonic),lambda d,g:g())
                    except Exception:pass
                    if permitted and not self._stop.is_set() and self.session.snapshot()==expected and not expected.paused and not expected.closed:
                        self.error='mobile_inference_failed'
                        if self.on_failed is not None:self.on_failed()
                finally:
                    with self._lock:self._token=None
            if not self._stop.is_set():self._generate_pending()
    def _consume(self,gate,segment,cancellation):
        stopped=threading.Event()
        def permission_watch():
            while not stopped.wait(.02):
                try:
                    if cancellation.cancelled:raise ValueError()
                    gate.with_current_access(DeviceScope.AUDIO,Cancellation(time.monotonic()+.1,time.monotonic),lambda d,g:g() or (_ for _ in ()).throw(ValueError()))
                except Exception:
                    cancellation.cancel()
                    with self._lock:
                        if self._gate is gate:
                            self.session.cancel_local_calls(self.session.snapshot());self.link.source.stop()
        monitor=threading.Thread(target=permission_watch,name='mobile-audio-permission',daemon=True);monitor.start()
        def authorized_commit(commit):
            def fenced(decision,guard):
                if not guard():raise ValueError('audio_denied')
                return commit()
            return gate.with_current_access(DeviceScope.AUDIO,cancellation,fenced)
        try:
            self.runtime.mobile_busy(True)
            ended=self.link.source.last_segment_ended_at
            self.runtime.stt.term_hint=self.runtime._term_hint()
            ticket=self.bridge.begin('android-'+uuid.uuid4().hex,segment,self.session.snapshot(),user_confirmed=True)
            receipt=authorized_commit(lambda:self.bridge.consume(ticket,cancellation))
            self.runtime.mobile_receipt(receipt,segment,ended)
            if receipt.disposition!='confirmed':self.no_speech+=1;return
            self.segments+=1
            speech=self.runtime.read().speech
            if speech:
                last=speech[-1];self.auto.observe((last.segment_id,last.revision),last.text,self._clock())
        finally:
            stopped.set();monitor.join(.5);self.runtime.mobile_busy(False)
    def _generate_pending(self):
        mode,difficulty,enabled=self.runtime.generation_options();snapshot=self.session.snapshot()
        if snapshot.paused or snapshot.closed:self.auto.clear();return
        key=self.auto.poll(self._clock(),enabled=enabled,paused=snapshot.paused,mode=mode)
        if key is None:return
        with self._lock:
            gate=self._gate
            if gate is None:return
            token=Cancellation(time.monotonic()+15,time.monotonic);self._token=token
        options=(mode,difficulty,enabled);ended=threading.Event()
        def check(commit):
            def fenced(d,g):
                if not g() or self.runtime.generation_options()!=options:raise ValueError('generation_changed')
                return commit()
            return gate.with_current_access(DeviceScope.AUDIO,token,fenced)
        def watch():
            while not ended.wait(.02):
                try:check(lambda:None)
                except Exception:
                    token.cancel();self.session.cancel_local_calls(self.session.snapshot());return
        monitor=threading.Thread(target=watch,name='mobile-generation-permission',daemon=True);monitor.start()
        self.runtime.mobile_busy(True)
        try:
            check(lambda:None)
            with self.presentation._lock:query=recent_speech_query(self.presentation._speech.values())
            ticket=self.presentation.prepare('phone-card-'+uuid.uuid4().hex,query,difficulty=difficulty)
            result=self.presentation.run(ticket,token,commit_access=check)
            if result.status=='completed':self.cards+=1;self.auto.succeeded(self._clock())
            else:self.held+=1
        except Exception:self.held+=1
        finally:
            ended.set();monitor.join(.5);self.runtime.mobile_busy(False)
            with self._lock:self._token=None
    def close(self):
        self._closed=True;self._stop.set();self.disconnected();self._wake.set();self._thread.join(5)
        if self._thread.is_alive():raise ValueError('mobile_worker_cleanup_unconfirmed')
        with self.presentation._lock:
            self.presentation._capture_mobile_cards=False;self.presentation._completed_cards.clear()
        try:self.link.close()
        finally:
            if self.input_source=='phone':self.runtime.release_mobile(self.link.source)
    def disconnected(self):
        with self._lock:
            if self._token is not None:self._token.cancel()
            self._gate=None;self.link.source.stop()
            self.auto.clear()
        if self.input_source=='phone':self.session.cancel_local_calls(self.session.snapshot())
    def connection_closed(self,gate):
        # An old worker finishing after Wi-Fi reconnection cannot stop new audio.
        with self._lock:
            if self._gate is not None and self._gate is not gate:return
            if self._token is not None:self._token.cancel()
            self._gate=None;self.link.source.stop();self.auto.clear()
