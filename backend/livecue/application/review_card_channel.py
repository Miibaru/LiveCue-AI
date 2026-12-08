"""Latest-one local review card cache; GUI reads no workflow/session backend.

Worker commits under workflow -> session -> cache locks. Cached cards are
snapshots, never a live result/export authorization or semantic quality proof.
"""
from dataclasses import dataclass,field
import math
from threading import Lock,current_thread
import time

from .desktop_status import DesktopStatusChannel,SessionPhase
from .engine_session import Snapshot
from .presentation_cards import PresentationCardProjector,PresentationQuestionCard
from .interview_cards import InterviewCardProjector,InterviewDirectionCard
from ..providers.contracts import Cancellation,Identity


class ReviewCardChannelDenied(ValueError):
    def __init__(self):super().__init__('review_card_channel_unavailable')


@dataclass(frozen=True)
class LocalReviewCardView:
    sequence:int
    fresh:bool
    reason:str
    mode:str
    card:PresentationQuestionCard|InterviewDirectionCard|None=field(default=None,repr=False)


class LocalReviewCardChannel:
    MAX_SEQUENCE=2**63-1

    def __init__(self,projector,status_channel,*,clock=time.monotonic,max_age=3.0):
        if (type(projector) not in (PresentationCardProjector,InterviewCardProjector) or type(status_channel) is not DesktopStatusChannel
                or status_channel._session is not projector._workflow._session or status_channel._ui_thread is not current_thread()
                or not callable(clock) or type(max_age) not in (int,float) or not math.isfinite(max_age) or not .05<=max_age<=30):
            raise ReviewCardChannelDenied()
        self._projector=projector;self._flow=projector._workflow;self._status=status_channel;self._clock=clock;self._max_age=float(max_age)
        self._card_type=PresentationQuestionCard if type(projector) is PresentationCardProjector else InterviewDirectionCard
        self._mode='presentation' if self._card_type is PresentationQuestionCard else 'interview'
        self._ui_thread=current_thread();self._worker=None;self._lock=Lock();self._publishing=False;self._closed=False
        self._entry=None;self._sequence=0;self._reason='not_published';self._last_publication=None

    def _now(self):
        value=self._clock()
        if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=1e12:raise ReviewCardChannelDenied()
        return value

    def _drop_locked(self,reason):
        self._entry=None;self._sequence=min(self._sequence+1,self.MAX_SEQUENCE);self._reason=reason
        if self._sequence>=self.MAX_SEQUENCE:self._closed=True

    def publish_review(self,draft,cancellation):
        worker=current_thread()
        with self._lock:
            if (worker is self._ui_thread or self._worker is not None and self._worker is not worker
                    or self._publishing or self._closed):raise ReviewCardChannelDenied()
            if self._sequence>=self.MAX_SEQUENCE:self._drop_locked('sequence_exhausted');raise ReviewCardChannelDenied()
            self._worker=worker;self._publishing=True;generation=self._sequence
        try:
            if type(cancellation) is not Cancellation:raise ReviewCardChannelDenied()
            def consume(ticket,owned):
                card=self._projector._project(ticket,owned);now=self._now();returned=[]
                if (type(card) is not self._card_type or type(card.identity) is not Identity or card.identity!=owned.identity
                        or card.review_required is not True or card.render_mode!='plain_text'):raise ReviewCardChannelDenied()
                def commit():
                    with self._lock:
                        if (self._closed or self._sequence!=generation or self._sequence>=self.MAX_SEQUENCE
                                or self._last_publication is not None and now<self._last_publication):raise ReviewCardChannelDenied()
                        self._sequence+=1;self._entry=(card,now);self._last_publication=now;self._reason='current'
                        returned.append(self._sequence)
                if not self._flow._session.commit_if_current(owned.identity,cancellation,commit):raise ReviewCardChannelDenied()
                return returned[0]
            return self._flow.with_current_review(draft,cancellation,consume)
        except BaseException:
            with self._lock:
                if self._sequence==generation and not self._closed:self._drop_locked('publication_rejected')
            raise ReviewCardChannelDenied() from None
        finally:
            with self._lock:self._publishing=False

    def read(self):
        with self._lock:entry=self._entry;sequence=self._sequence;closed=self._closed;reason=self._reason
        fresh=False
        if closed:reason='closed'
        elif entry is not None:
            try:
                card,published_at=entry;now=self._now();status=self._status.read();expected=status.expected
                if now<published_at:reason='clock_unavailable'
                elif now-published_at>self._max_age:reason='expired'
                elif status.stop_requested:reason='stop_requested'
                elif not status.fresh or type(expected) is not Snapshot:reason='session_status_unavailable'
                elif status.phase is not SessionPhase.RUNNING or expected.paused or expected.closed:reason='session_not_running'
                elif (card.identity.session_id,card.identity.config_revision,card.identity.context_revision,card.identity.epoch)!=\
                        (expected.session_id,expected.config_revision,expected.context_revision,expected.epoch):reason='revision_changed'
                else:fresh=True;reason='current'
            except Exception:reason='status_or_clock_unavailable'
        with self._lock:
            if self._sequence!=sequence or self._entry is not entry:fresh=False;reason='cache_changed'
        return LocalReviewCardView(sequence,fresh,reason,self._mode,entry[0] if fresh else None)

    def clear(self):
        """Fast local invalidation; also cancels an in-flight stale publication."""
        with self._lock:
            if not self._closed and (self._entry is not None or self._publishing):self._drop_locked('cleared')

    def close(self):
        with self._lock:
            if not self._closed:self._drop_locked('closed');self._closed=True
