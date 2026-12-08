"""Headless simulation control worker; future Qt adapter owns this facade.

No model/microphone/file/network execution. A terminal control and thread exit
do not prove device/process shutdown. No automatic restart or failed-stop retry.
"""
from dataclasses import dataclass,field,replace
from collections import deque
from enum import StrEnum
import math
from threading import Event,Lock,Thread,current_thread
import time

from .engine_session import EngineSession,SessionControl,Snapshot
from .session_control_mailbox import SessionControlMailbox
from .desktop_status import DesktopStatusChannel,DesktopStatusView,SessionPhase
from .offline_audio_ingress import OfflineAudioIngress,OfflineAudioStatus
from .review_card_channel import LocalReviewCardChannel,LocalReviewCardView,ReviewCardChannelDenied
from .presentation_cards import PresentationCardProjector
from .interview_cards import InterviewCardProjector
from .material_presentation import PresentationDenied
from .experience_interview import InterviewDenied
from ..providers.contracts import Cancellation,Identity
from .material_editor import MaterialEditor, MaterialEditorSnapshot
from .material_edit_channel import MaterialEditChannel
from .material_reference import MaterialReferenceQuery
from .experience_editor import ExperienceEditor,ExperienceEditorSnapshot
from .experience_edit_channel import ExperienceEditChannel
from .manual_input_editor import ManualInputEditor,ManualInputSnapshot
from .manual_input_channel import ManualInputChannel
from .synthetic_generation import SyntheticGeneration
from .local_generation import LocalGeneration
from .groq_generation import GroqGeneration
from .synthetic_generation_worker import SyntheticGenerationWorker,GenerationWorkerView
from .stt_workflow import SyntheticSTTWorkflow
from .stt_demo_worker import SyntheticSTTDemoWorker,STTDemoView
from .runtime_catalog import SimulationComposition


class DesktopControllerDenied(ValueError):
    def __init__(self):super().__init__('desktop_control_unavailable')


class WorkerPhase(StrEnum):
    NEW='new'
    STARTING='starting'
    RUNNING='running'
    STOP_REQUESTED='stop_requested'
    EXITED='exited'
    FAILED='failed'


@dataclass(frozen=True)
class ReviewDismissTicket:
    sequence:int
    mode:str


@dataclass(frozen=True)
class ReviewDismissResult:
    ticket:ReviewDismissTicket
    status:str
    code:str


@dataclass(frozen=True)
class _ReviewDismissRequest:
    ticket:ReviewDismissTicket
    identity:Identity=field(repr=False)
    cancellation:Cancellation=field(repr=False)


@dataclass(frozen=True)
class DesktopControllerView:
    status:DesktopStatusView
    worker_phase:WorkerPhase
    worker_alive:bool
    session_closed_observed:bool
    error_code:str|None=None
    synthetic_audio:OfflineAudioStatus|None=None
    synthetic_audio_fresh:bool=False
    synthetic_audio_cleanup_confirmed:bool|None=None
    synthetic_audio_error:str|None=None
    review_cards:tuple[LocalReviewCardView,...]=field(default=(),repr=False)
    review_cleanup_confirmed:bool|None=None
    review_error:str|None=None
    materials:MaterialEditorSnapshot|None=field(default=None,repr=False)
    material_cleanup_confirmed:bool|None=None
    experiences:ExperienceEditorSnapshot|None=field(default=None,repr=False)
    experience_cleanup_confirmed:bool|None=None
    manual_input:ManualInputSnapshot|None=field(default=None,repr=False)
    manual_input_cleanup_confirmed:bool|None=None
    generation:GenerationWorkerView|None=field(default=None,repr=False)
    generation_cleanup_confirmed:bool|None=None
    material_reference:object=field(default=None,repr=False)
    stt_demo:STTDemoView|None=None
    stt_demo_cleanup_confirmed:bool|None=None


class DesktopController:
    MAX_REVIEW_DISMISS_PENDING=2
    MAX_REVIEW_DISMISS_RECORDS=8
    MAX_REVIEW_DISMISS_SEQUENCE=2**63-1
    MAX_REVIEW_SUPPRESSED_PER_SOURCE=16

    def __init__(self,session,*,publish_interval=.1,audio_ingress=None,review_projectors=(),material_editor=None,experience_editor=None,manual_input_editor=None,generation=None,stt_demo=None,runtime_composition=None):
        if (type(session) is not EngineSession or type(publish_interval) not in (int,float)
                or not math.isfinite(publish_interval) or not .05<=publish_interval<=1):raise DesktopControllerDenied()
        if runtime_composition is not None and (type(runtime_composition) is not SimulationComposition or runtime_composition.session is not session):
            raise DesktopControllerDenied()
        self._runtime_composition=runtime_composition
        if audio_ingress is not None and (type(audio_ingress) is not OfflineAudioIngress or audio_ingress._session is not session):
            raise DesktopControllerDenied()
        if (type(review_projectors) is not tuple or len(review_projectors)>2
                or any(type(p) not in (PresentationCardProjector,InterviewCardProjector)
                    or p._workflow._session is not session for p in review_projectors)
                or len({type(p) for p in review_projectors})!=len(review_projectors)):
            raise DesktopControllerDenied()
        self._commands=SessionControlMailbox(session);self._status=DesktopStatusChannel(session,self._commands)
        self._interval=float(publish_interval);self._ui_thread=current_thread();self._lock=Lock()
        self._wake=Event();self._done=Event();self._observed=Event();self._startup_abort=Event();self._thread=None
        self._started=False;self._thread_started=False;self._accepting=False;self._error=None;self._closed_observed=False
        self._audio=audio_ingress;self._audio_observed=None;self._audio_observed_snapshot=None;self._audio_error=None
        self._audio_cleanup_confirmed=None if audio_ingress is None else False
        self._reviews=tuple(LocalReviewCardChannel(p,self._status) for p in review_projectors)
        self._rejected_reviews=[None]*len(self._reviews)
        self._review_version=0;self._review_published_version=-1
        self._review_cleanup_confirmed=False if self._reviews else None;self._review_error=None
        self._dismiss_queue=deque();self._dismiss_results=deque();self._dismiss_active=None;self._dismiss_sequence=0
        self._review_suppressed=[[] for _ in self._reviews]
        if material_editor is not None and (type(material_editor) is not MaterialEditor or material_editor._session is not session):
            raise DesktopControllerDenied()
        self._materials=None if material_editor is None else MaterialEditChannel(material_editor)
        self._material_cleanup=None if material_editor is None else False
        if experience_editor is not None and (type(experience_editor) is not ExperienceEditor or experience_editor._session is not session):
            raise DesktopControllerDenied()
        self._experiences=None if experience_editor is None else ExperienceEditChannel(experience_editor)
        self._experience_cleanup=None if experience_editor is None else False
        if manual_input_editor is not None and (type(manual_input_editor) is not ManualInputEditor or
                manual_input_editor._session is not session or
                material_editor is not None and manual_input_editor._presentation is not material_editor._workflow or
                experience_editor is not None and manual_input_editor._interview is not experience_editor._workflow):
            raise DesktopControllerDenied()
        self._manual_input=None if manual_input_editor is None else ManualInputChannel(manual_input_editor)
        self._manual_input_cleanup=None if manual_input_editor is None else False
        if generation is not None and (type(generation) not in (SyntheticGeneration,LocalGeneration,GroqGeneration) or generation._session is not session
                or material_editor is not None and generation._presentation is not material_editor._workflow
                or experience_editor is not None and generation._interview is not experience_editor._workflow
                or manual_input_editor is not None and (generation._presentation is not manual_input_editor._presentation
                    or generation._interview is not manual_input_editor._interview)
                or any(p._workflow is not (generation._presentation if type(p) is PresentationCardProjector else generation._interview)
                    for p in review_projectors)):raise DesktopControllerDenied()
        self._generation=None if generation is None else SyntheticGenerationWorker(generation)
        self._generation_cleanup=None if generation is None else False
        self._generation_targets={};self._generation_interrupt=False
        if stt_demo is not None and (type(stt_demo) is not SyntheticSTTWorkflow or stt_demo._session is not session
                or material_editor is not None and stt_demo._flow is not material_editor._workflow
                or manual_input_editor is not None and stt_demo._flow is not manual_input_editor._presentation
                or generation is not None and stt_demo._flow is not generation._presentation
                or any(type(p) is PresentationCardProjector and p._workflow is not stt_demo._flow for p in review_projectors)):
            raise DesktopControllerDenied()
        self._stt_demo=None if stt_demo is None else SyntheticSTTDemoWorker(stt_demo,synthetic_confirmed=True)
        self._stt_demo_cleanup=None if stt_demo is None else False

    def start(self):
        if current_thread() is not self._ui_thread:raise DesktopControllerDenied()
        with self._lock:
            if self._started:raise DesktopControllerDenied()
            self._started=True;self._accepting=True
            self._thread=Thread(target=self._run,name='LiveCueDesktopControl',daemon=True)
            try:
                self._thread.start();self._thread_started=True
                if self._stt_demo is not None:self._stt_demo.start()
                if self._generation is not None:self._generation.start()
            except Exception:
                if self._generation is not None:self._generation.cancel(close=True)
                if self._stt_demo is not None:self._stt_demo.cancel(close=True)
                self._close_reviews()
                self._accepting=False;self._error='worker_start_failed'
                if self._thread_started:self._startup_abort.set();self._wake.set()
                else:self._done.set()
                raise DesktopControllerDenied() from None

    def post(self,action,*,settings=None,user_confirmed=False,expected=None):
        """Optional editor snapshot stays bound through cache admission and CAS."""
        if current_thread() is not self._ui_thread:raise DesktopControllerDenied()
        view=self._status.read()
        with self._lock:
            if not self._accepting or self._done.is_set() or self._error is not None:raise DesktopControllerDenied()
            current=view.stop_expected if action is SessionControl.STOP else view.expected
            if expected is not None and (type(expected) is not Snapshot or
                    (expected.session_id!=current.session_id if action is SessionControl.STOP else expected!=current)):
                raise DesktopControllerDenied()
            expected=current if expected is None else expected
            if action is not SessionControl.STOP and (not view.controls_enabled or self._generation_interrupt):raise DesktopControllerDenied()
            ticket=self._commands.submit(action,expected,settings=settings,user_confirmed=user_confirmed)
            if self._stt_demo is not None:self._stt_demo.cancel(close=action not in (SessionControl.RESUME,))
            if self._materials is not None:self._materials.cancel(close=action is SessionControl.STOP)
            if self._experiences is not None:self._experiences.cancel(close=action is SessionControl.STOP)
            if self._manual_input is not None:self._manual_input.cancel(close=action is SessionControl.STOP)
            if self._generation is not None:self._generation.cancel(close=action is SessionControl.STOP)
            self._discard_dismissals_locked('superseded_by_control')
            self._review_version+=1
            for channel in self._reviews:channel.clear()
            self._wake.set();return ticket

    def drain_results(self):return self._commands.drain_results()

    def post_material(self,command,expected,*,user_confirmed=False):
        if current_thread() is not self._ui_thread or user_confirmed is not True or self._materials is None:
            raise DesktopControllerDenied()
        view=self._status.read()
        with self._lock:
            if (not self._accepting or self._done.is_set() or self._error is not None or
                    not view.controls_enabled or expected!=view.expected or self._commands.pending_count
                    or self._stt_demo is not None and (self._stt_demo.read().busy or not self._stt_status_synced(view))):
                raise DesktopControllerDenied()
            if (self._experiences is not None and self._experiences.busy or
                    self._manual_input is not None and self._manual_input.busy):raise DesktopControllerDenied()
            ticket=self._materials.post(command,expected)
            if type(command) is not MaterialReferenceQuery:
                if self._generation is not None:self._generation.cancel()
                self._discard_dismissals_locked('superseded_by_material_edit')
                self._review_version+=1
                for channel in self._reviews:channel.clear()
            self._wake.set();return ticket

    def cancel_material_edits(self):
        if current_thread() is not self._ui_thread:raise DesktopControllerDenied()
        if self._materials is not None:self._materials.cancel()

    def drain_material_results(self):
        return () if self._materials is None else self._materials.drain_results()

    def cancel_reference_preview(self):
        if current_thread() is not self._ui_thread:raise DesktopControllerDenied()
        if self._materials is not None:self._materials.cancel_reference()

    def post_experience(self,command,expected,*,user_confirmed=False):
        if current_thread() is not self._ui_thread or user_confirmed is not True or self._experiences is None:
            raise DesktopControllerDenied()
        view=self._status.read()
        with self._lock:
            if (not self._accepting or self._done.is_set() or self._error is not None or not view.controls_enabled
                    or expected!=view.expected or self._commands.pending_count
                    or self._stt_demo is not None and (self._stt_demo.read().busy or not self._stt_status_synced(view))
                    or self._materials is not None and self._materials.busy
                    or self._manual_input is not None and self._manual_input.busy):raise DesktopControllerDenied()
            ticket=self._experiences.post(command,expected)
            if self._generation is not None:self._generation.cancel()
            self._discard_dismissals_locked('superseded_by_experience_edit');self._review_version+=1
            for channel in self._reviews:channel.clear()
            self._wake.set();return ticket

    def cancel_experience_edits(self):
        if current_thread() is not self._ui_thread:raise DesktopControllerDenied()
        if self._experiences is not None:self._experiences.cancel()

    def drain_experience_results(self):
        return () if self._experiences is None else self._experiences.drain_results()

    def post_manual_input(self,command,expected,*,user_confirmed=False):
        if current_thread() is not self._ui_thread or user_confirmed is not True or self._manual_input is None:
            raise DesktopControllerDenied()
        view=self._status.read()
        with self._lock:
            if (not self._accepting or self._done.is_set() or self._error is not None or not view.controls_enabled
                    or expected!=view.expected or self._commands.pending_count
                    or self._stt_demo is not None and (self._stt_demo.read().busy or not self._stt_status_synced(view))
                    or self._materials is not None and self._materials.busy
                    or self._experiences is not None and self._experiences.busy):raise DesktopControllerDenied()
            ticket=self._manual_input.post(command,expected)
            if self._generation is not None:self._generation.cancel()
            self._discard_dismissals_locked('superseded_by_manual_input');self._review_version+=1
            for channel in self._reviews:channel.clear()
            self._wake.set();return ticket

    def cancel_manual_input(self):
        if current_thread() is not self._ui_thread:raise DesktopControllerDenied()
        if self._manual_input is not None:self._manual_input.cancel()

    def drain_manual_input_results(self):
        return () if self._manual_input is None else self._manual_input.drain_results()

    def _stt_status_synced(self,status):
        # Cached metadata only. A newer committed STT epoch must be observed by
        # the control publisher before the UI can submit another CAS request.
        demo=None if self._stt_demo is None else self._stt_demo.read()
        committed=None if demo is None or demo.latest is None else demo.latest.snapshot
        return committed is None or status.expected is not None and status.expected.epoch>=committed.epoch

    def post_stt_demo(self,expected,*,user_confirmed=False):
        if current_thread() is not self._ui_thread or self._stt_demo is None or user_confirmed is not True:
            raise DesktopControllerDenied()
        view=self._status.read()
        with self._lock:
            if (not self._accepting or self._done.is_set() or self._error is not None or not view.controls_enabled
                    or view.phase is not SessionPhase.RUNNING or expected!=view.expected or self._commands.pending_count
                    or self._stt_demo.read().busy or not self._stt_status_synced(view)
                    or self._generation_interrupt or self._generation is not None and self._generation.read().busy
                    or any(c is not None and c.busy for c in (self._materials,self._experiences,self._manual_input))):raise DesktopControllerDenied()
            ticket=self._stt_demo.post(expected,user_confirmed=True)
            self._discard_dismissals_locked('superseded_by_stt');self._review_version+=1
            for channel in self._reviews:channel.clear()
            self._wake.set();return ticket

    def cancel_stt_demo(self,*,user_confirmed=False):
        if current_thread() is not self._ui_thread or user_confirmed is not True or self._stt_demo is None:
            raise DesktopControllerDenied()
        self._stt_demo.cancel(close=True);self._wake.set()

    def drain_stt_demo_results(self):
        return () if self._stt_demo is None else self._stt_demo.drain_results()

    def post_generation(self,command,expected,*,user_confirmed=False):
        if current_thread() is not self._ui_thread or user_confirmed is not True or self._generation is None:
            raise DesktopControllerDenied()
        view=self._status.read()
        with self._lock:
            if (not self._accepting or self._done.is_set() or self._error is not None or self._generation_interrupt
                    or not view.controls_enabled or view.phase is not SessionPhase.RUNNING or expected!=view.expected
                    or self._commands.pending_count or self._stt_demo is not None and (self._stt_demo.read().busy or not self._stt_status_synced(view)) or any(c is not None and c.busy for c in
                        (self._materials,self._experiences,self._manual_input))):raise DesktopControllerDenied()
            ticket=self._generation.post(command,expected);self._generation_targets[ticket.mode]=ticket
            self._discard_dismissals_locked('superseded_by_generation');self._review_version+=1
            for channel in self._reviews:channel.clear()
            self._wake.set();return ticket

    def cancel_generation(self,ticket,*,user_confirmed=False):
        if current_thread() is not self._ui_thread or user_confirmed is not True or self._generation is None:
            raise DesktopControllerDenied()
        with self._lock:
            if not self._accepting or self._done.is_set():raise DesktopControllerDenied()
            if not self._generation.cancel(ticket):return False
            # The control worker applies PAUSE; never call session backend here.
            self._generation_interrupt=True;self._review_version+=1
            for channel in self._reviews:channel.clear()
            self._wake.set();return True

    def drain_generation_results(self):
        return () if self._generation is None else self._generation.drain_results()

    def post_review_dismiss(self,mode,expected_identity,*,user_confirmed=False):
        """GUI metadata-only admission; actual ownership/removal is worker-only."""
        if (current_thread() is not self._ui_thread or user_confirmed is not True or type(mode) is not str
                or type(expected_identity) is not Identity):raise DesktopControllerDenied()
        index=next((i for i,c in enumerate(self._reviews) if c._mode==mode),None)
        if index is None:raise DesktopControllerDenied()
        with self._lock:
            channel=self._reviews[index];view=channel.read()
            records=len(self._dismiss_queue)+len(self._dismiss_results)+(self._dismiss_active is not None)
            if (not self._accepting or self._error is not None or self._done.is_set() or not self._observed.is_set()
                    or self._review_version!=self._review_published_version or self._commands.stop_requested
                    or not view.fresh or view.card is None or view.card.identity!=expected_identity
                    or expected_identity in self._review_suppressed[index]
                    or len(self._review_suppressed[index])>=self.MAX_REVIEW_SUPPRESSED_PER_SOURCE
                    or len(self._dismiss_queue)>=self.MAX_REVIEW_DISMISS_PENDING or records>=self.MAX_REVIEW_DISMISS_RECORDS
                    or self._dismiss_sequence>=self.MAX_REVIEW_DISMISS_SEQUENCE):raise DesktopControllerDenied()
            self._dismiss_sequence+=1;ticket=ReviewDismissTicket(self._dismiss_sequence,mode)
            request=_ReviewDismissRequest(ticket,expected_identity,Cancellation(time.monotonic()+3,time.monotonic))
            self._dismiss_queue.append(request);self._review_suppressed[index].append(expected_identity)
            channel.clear();self._wake.set();return ticket

    def drain_review_dismiss_results(self):
        if current_thread() is not self._ui_thread:raise DesktopControllerDenied()
        with self._lock:
            results=tuple(self._dismiss_results);self._dismiss_results.clear();return results

    def _discard_dismissals_locked(self,code):
        while self._dismiss_queue:
            request=self._dismiss_queue.popleft();request.cancellation.cancel()
            self._dismiss_results.append(ReviewDismissResult(request.ticket,'discarded',code))
        if self._dismiss_active is not None:self._dismiss_active.cancellation.cancel()

    def read(self):
        status=self._status.read()
        if not self._stt_status_synced(status):status=replace(status,controls_enabled=False,expected=None)
        with self._lock:
            thread=self._thread;started=self._started;error=self._error
            accepting=self._accepting;closed=self._closed_observed
            audio=self._audio_observed;audio_cleanup=self._audio_cleanup_confirmed;audio_error=self._audio_error
            audio_snapshot=self._audio_observed_snapshot
            review_current=self._review_version==self._review_published_version
            review_cleanup=self._review_cleanup_confirmed;review_error=self._review_error
            suppressed=tuple(tuple(values) for values in self._review_suppressed)
            generation_targets=self._generation_targets.copy();generation_interrupt=self._generation_interrupt
            generation_cleanup=self._generation_cleanup
        alive=thread is not None and thread.is_alive()
        if error is not None:phase=WorkerPhase.FAILED
        elif not started:phase=WorkerPhase.NEW
        elif self._done.is_set() and not alive:phase=WorkerPhase.EXITED
        elif status.stop_requested:phase=WorkerPhase.STOP_REQUESTED
        elif self._observed.is_set():phase=WorkerPhase.RUNNING
        else:phase=WorkerPhase.STARTING
        if not accepting or phase is not WorkerPhase.RUNNING:
            status=replace(status,controls_enabled=False,expected=None)
        reviews=tuple(channel.read() for channel in self._reviews)
        reviews=tuple(replace(v,fresh=False,card=None,reason='review_dismiss_requested')
            if v.card is not None and v.card.identity in suppressed[index] else v for index,v in enumerate(reviews))
        if (not accepting or phase is not WorkerPhase.RUNNING or not review_current
                or not status.fresh or status.stop_requested or status.phase is not SessionPhase.RUNNING or status.expected is None):
            reviews=tuple(replace(v,fresh=False,card=None,reason='worker_or_control_unavailable') for v in reviews)
        else:
            state=status.expected
            # A channel may have read a newer status publication than this view.
            # Do not combine its card with a different outer status revision.
            reviews=tuple(replace(v,fresh=False,card=None,reason='view_revision_changed')
                if v.card is not None and (v.card.identity.session_id,v.card.identity.config_revision,
                    v.card.identity.context_revision,v.card.identity.epoch)!=
                    (state.session_id,state.config_revision,state.context_revision,state.epoch) else v for v in reviews)
        generation=None if self._generation is None else self._generation.read()
        if generation is not None:
            latest={v.ticket.mode:v for v in generation.latest}
            reviews=tuple(replace(v,fresh=False,card=None,reason='generation_not_current')
                if generation.busy or generation_interrupt or generation.error_code is not None or
                    v.mode in generation_targets and (v.mode not in latest or latest[v.mode].ticket is not generation_targets[v.mode]
                        or latest[v.mode].status!='completed' or v.card is not None and v.card.identity.request_id!=latest[v.mode].request_id)
                else v for v in reviews)
        stt_demo=None if self._stt_demo is None else self._stt_demo.read()
        if stt_demo is not None and stt_demo.busy:
            reviews=tuple(replace(v,fresh=False,card=None,reason='stt_demo_busy') for v in reviews)
        edit_busy=(stt_demo is not None and stt_demo.busy or self._materials is not None and self._materials.busy or self._experiences is not None and self._experiences.busy
            or self._manual_input is not None and self._manual_input.busy)
        materials=(self._materials.read(status.expected) if not edit_busy and self._materials is not None and
            status.controls_enabled and accepting and phase is WorkerPhase.RUNNING else None)
        experiences=(self._experiences.read(status.expected) if not edit_busy and self._experiences is not None and
            status.controls_enabled and accepting and phase is WorkerPhase.RUNNING else None)
        manual_input=(self._manual_input.read(status.expected) if not edit_busy and self._manual_input is not None and
            status.controls_enabled and accepting and phase is WorkerPhase.RUNNING else None)
        reference=self._materials.read_reference(status.expected) if materials is not None else None
        if reference is not None and not any(v.fresh and v.card is not None and v.mode=='presentation'
                and v.card.identity==reference.preview.identity for v in reviews):reference=None
        return DesktopControllerView(status,phase,alive,closed,error,audio,
            audio is not None and status.fresh and phase is WorkerPhase.RUNNING and error is None
                and audio_snapshot is not None and audio_snapshot==status.expected,audio_cleanup,audio_error,
            reviews,review_cleanup,review_error,materials,self._material_cleanup,experiences,self._experience_cleanup,
            manual_input,self._manual_input_cleanup,generation,generation_cleanup,reference,stt_demo,self._stt_demo_cleanup)

    def wait_stopped(self,timeout=1.0):
        """Bounded joining for non-GUI cleanup/tests only; GUI polls read()."""
        if (current_thread() is self._ui_thread or type(timeout) not in (int,float)
                or not math.isfinite(timeout) or not 0<=timeout<=5):raise DesktopControllerDenied()
        with self._lock:thread=self._thread;started=self._thread_started
        if not started:return False
        if current_thread() is thread:raise DesktopControllerDenied()
        thread.join(timeout);return not thread.is_alive()

    def _fail(self,code):
        with self._lock:self._accepting=False;self._error=code

    def _poll_audio(self):
        if self._audio is None:return
        before=self._status._session.snapshot()
        observed=self._audio.poll_synthetic(Cancellation(time.monotonic()+1,time.monotonic))
        after=self._status._session.snapshot()
        if type(observed) is not OfflineAudioStatus:raise ValueError('Invalid synthetic audio status')
        with self._lock:
            self._audio_observed=observed;self._audio_observed_snapshot=after if before==after else None

    def _stop_audio(self):
        if self._audio is None:return
        self._audio.stop_synthetic();observed=self._audio.status()
        if (type(observed) is not OfflineAudioStatus or observed.active or observed.buffer.queued_frames!=0
                or observed.buffer.queued_samples!=0):raise ValueError('Synthetic audio cleanup not confirmed')
        with self._lock:self._audio_observed=observed;self._audio_cleanup_confirmed=True

    def _poll_reviews(self,processed_version):
        if not self._reviews:return
        with self._lock:
            targets=self._generation_targets.copy();interrupted=self._generation_interrupt
        generation=None if self._generation is None else self._generation.read()
        latest={} if generation is None else {v.ticket.mode:v for v in generation.latest}
        state=self._status._session.snapshot()
        for index,channel in enumerate(self._reviews):
            target=targets.get(channel._mode);outcome=latest.get(channel._mode)
            if (generation is not None and (generation.busy or interrupted or generation.error_code is not None)
                    or target is not None and (outcome is None or outcome.ticket is not target or outcome.status!='completed')):
                channel.clear();continue
            if state.closed or state.paused or self._commands.stop_requested:
                channel.clear();continue
            try:drafts=channel._flow.drafts()
            except (PresentationDenied,InterviewDenied):
                current=self._status._session.snapshot()
                if not current.closed and not current.paused:raise
                channel.clear();continue
            if not drafts:
                channel.clear();self._rejected_reviews[index]=None
                with self._lock:self._review_suppressed[index].clear()
                continue
            draft=drafts[-1]
            if target is not None and draft.identity.request_id!=outcome.request_id:
                channel.clear();continue
            identities=tuple(d.identity for d in drafts)
            with self._lock:
                self._review_suppressed[index][:]=[i for i in self._review_suppressed[index] if i in identities]
                hidden=draft.identity in self._review_suppressed[index]
            if hidden:channel.clear();continue
            if draft is self._rejected_reviews[index]:continue
            try:channel.publish_review(draft,Cancellation(time.monotonic()+1,time.monotonic))
            except ReviewCardChannelDenied:
                # One bounded pointer per mode, not an unbounded retry ledger.
                self._rejected_reviews[index]=draft
            else:self._rejected_reviews[index]=None
            # Admission may have happened after the check but before publication.
            with self._lock:
                if draft.identity in self._review_suppressed[index]:channel.clear()
        with self._lock:
            if processed_version==self._review_version:self._review_published_version=processed_version

    def _execute_review_dismissals(self):
        for _ in range(self.MAX_REVIEW_DISMISS_PENDING):
            with self._lock:
                if not self._dismiss_queue:return
                request=self._dismiss_queue.popleft();self._dismiss_active=request
            channel=next(c for c in self._reviews if c._mode==request.ticket.mode)
            status='rejected';code='review_dismiss_stale_or_cancelled'
            try:
                if request.cancellation.cancelled or self._commands.stop_requested:raise DesktopControllerDenied()
                flow=channel._flow;drafts=flow.drafts()
                if not drafts or drafts[-1].identity!=request.identity:raise DesktopControllerDenied()
                draft=drafts[-1]
                def remove(_ticket,owned):
                    # with_current_review keeps the workflow lock through this
                    # latest-target check and the final session removal fence.
                    current=flow.drafts()
                    if not current or current[-1] is not owned:raise DesktopControllerDenied()
                    confirmed=flow.dismiss_review(owned,request.cancellation,user_confirmed=True)
                    if confirmed is not True or any(d is owned for d in flow.drafts()):
                        raise RuntimeError('Review removal not confirmed')
                    return True
                removed=flow.with_current_review(draft,request.cancellation,remove)
                if removed is not True:raise RuntimeError('Review removal not confirmed')
                status='completed';code='review_dismiss_applied'
            except (DesktopControllerDenied,PresentationDenied,InterviewDenied):pass
            except BaseException:status='error';code='review_dismiss_failed'
            finally:
                try:channel.clear()
                except BaseException:status='error';code='review_dismiss_cache_failed'
                with self._lock:
                    self._dismiss_results.append(ReviewDismissResult(request.ticket,status,code));self._dismiss_active=None

    def _close_reviews(self):
        # Metadata only. Safe even when Thread.start fails on the GUI thread.
        failed=False
        for channel in self._reviews:
            try:
                channel.close()
                with channel._lock:
                    if not channel._closed or channel._entry is not None:raise ValueError('Card cleanup not confirmed')
            except BaseException:failed=True
        self._rejected_reviews=[None]*len(self._reviews)
        self._discard_dismissals_locked('worker_exited')
        for values in self._review_suppressed:values.clear()
        if self._reviews:
            self._review_cleanup_confirmed=not failed
            if failed:
                self._review_error='review_card_cleanup_failed'
                if self._error is None:self._error=self._review_error

    def _run(self):
        try:
            while True:
                if self._startup_abort.is_set():
                    self._status._session.stop();self._status.publish_current()
                    with self._lock:self._closed_observed=True;self._accepting=False
                    return
                self._wake.clear();stop_seen=False
                # Only this version is known to precede the command drain.
                # Commands admitted during later polling remain unsettled.
                with self._lock:processed_version=self._review_version
                for _ in range(self._commands.MAX_PENDING+1):
                    ticket=self._commands.execute_next()
                    if ticket is None:break
                    if ticket.action is SessionControl.STOP:stop_seen=True;break
                with self._lock:interrupt=self._generation_interrupt
                if interrupt:
                    self._status._session.pause()
                    with self._lock:self._generation_interrupt=False
                try:self._poll_audio()
                except BaseException:
                    self._fail('synthetic_audio_poll_failed');return
                if self._materials is not None and not stop_seen:
                    for _ in range(self._materials.MAX_PENDING):self._materials.execute_next()
                if self._experiences is not None and not stop_seen:
                    for _ in range(self._experiences.MAX_PENDING):self._experiences.execute_next()
                if self._manual_input is not None and not stop_seen:
                    for _ in range(self._manual_input.MAX_PENDING):self._manual_input.execute_next()
                self._execute_review_dismissals()
                try:self._poll_reviews(processed_version)
                except BaseException:
                    self._fail('review_card_poll_failed');return
                try:self._status.publish_current()
                except BaseException:
                    self._fail('status_publication_failed');return
                if self._materials is not None and not self._status.read().stop_requested and self._status.read().phase is not SessionPhase.CLOSED:
                    self._materials.publish()
                if self._experiences is not None and not self._status.read().stop_requested and self._status.read().phase is not SessionPhase.CLOSED:
                    self._experiences.publish()
                if self._manual_input is not None and not self._status.read().stop_requested and self._status.read().phase is not SessionPhase.CLOSED:
                    self._manual_input.publish()
                self._observed.set();closed=self._status.read().phase is SessionPhase.CLOSED
                if stop_seen or closed:
                    with self._lock:self._accepting=False;self._closed_observed=closed
                    if not closed:self._fail('stop_not_confirmed');return
                    # Finish any command admitted just before terminal observation.
                    # Admission is now closed, so this drain remains bounded.
                    for _ in range(self._commands.MAX_PENDING+1):
                        if self._commands.execute_next() is None:break
                    self._status.publish_current();return
                self._wake.wait(self._interval)
        except BaseException:
            self._fail('desktop_worker_failed')
        finally:
            if self._stt_demo is not None:
                self._stt_demo.cancel(close=True)
                stopped=self._stt_demo.wait_stopped(3)
                observed=self._stt_demo.read()
                self._stt_demo_cleanup=stopped and observed.cleanup_confirmed and not observed.alive
                if not self._stt_demo_cleanup:
                    with self._lock:
                        if self._error is None:self._error='stt_demo_shutdown_unconfirmed'
            if self._generation is not None:
                self._generation.cancel(close=True)
                stopped=self._generation.wait_stopped(3)
                observed=self._generation.read()
                self._generation_cleanup=stopped and observed.cleanup_confirmed and not observed.alive
                if not self._generation_cleanup:
                    with self._lock:
                        if self._error is None:self._error='generation_shutdown_unconfirmed'
            if self._materials is not None:
                self._materials.cancel(close=True);self._material_cleanup=True
            if self._experiences is not None:
                self._experiences.cancel(close=True);self._experience_cleanup=True
            if self._manual_input is not None:
                self._manual_input.cancel(close=True);self._manual_input_cleanup=True
            with self._lock:self._close_reviews()
            try:self._stop_audio()
            except BaseException:
                with self._lock:
                    self._audio_error='synthetic_audio_cleanup_failed';self._audio_cleanup_confirmed=False
                    if self._error is None:self._error=self._audio_error
            with self._lock:self._accepting=False
            if self._runtime_composition is not None:
                try:
                    self._runtime_composition.close()
                    signalled=self._runtime_composition.status()['close_signals_verified']
                except Exception:signalled=False
                if not signalled:
                    with self._lock:
                        if self._error is None:self._error='runtime_close_unconfirmed'
            self._done.set()
