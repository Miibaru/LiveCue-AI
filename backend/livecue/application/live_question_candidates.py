"""One in-memory final-STT suggestion; never confirms a question or invokes AI."""
from dataclasses import dataclass,field,replace
import hashlib,re,threading
from .question_candidates import detect_final_question,QuestionCandidate


@dataclass(frozen=True)
class LiveQuestionSuggestion:
    candidate:QuestionCandidate=field(repr=False)
    expected:object=field(repr=False)


class LiveQuestionCandidates:
    MAX_IGNORED=4096
    def __init__(self,session):
        self._session=session;self._lock=threading.RLock();self._enabled=False
        self._candidate=None;self._seen=();self._ignored=set()
    @staticmethod
    def _digest(text):
        return hashlib.sha256(re.sub(r'\s+',' ',text).strip().encode('utf-8')).digest()
    def set_mode(self,interview):
        if type(interview) is not bool:raise ValueError('explicit_interview_mode_required')
        with self._lock:
            if interview!=self._enabled:self._candidate=None
            self._enabled=interview
    def clear(self):
        with self._lock:self._candidate=None;self._seen=();self._ignored.clear();self._enabled=False
    def observe(self,events,expected):
        if threading.current_thread() is threading.main_thread():raise ValueError('question_detection_worker_required')
        # Caller supplies only the workflow's bounded, accepted final STT events.
        with self._lock:
            if expected.closed:self.clear();return
            keys=tuple((e.segment_id,e.revision) for e in events)
            old=self._seen;self._seen=keys
            if not self._enabled:return
            if self._candidate is not None:
                c=self._candidate.candidate
                if (c.segment_id,c.source_revision) not in keys:self._candidate=None
                else:self._candidate=replace(self._candidate,expected=expected)
            if len(self._ignored)>=self.MAX_IGNORED:return
            for event in events:
                if (event.segment_id,event.revision) in old:continue
                result=detect_final_question(event)
                if result.candidate is not None and self._digest(result.candidate.text) not in self._ignored:
                    self._candidate=LiveQuestionSuggestion(result.candidate,expected)
    def read(self):
        with self._lock:
            current=self._session.snapshot()
            if current.closed:self.clear();return None
            return self._candidate if self._enabled and self._candidate is not None and self._candidate.expected==current else None
    def take(self,suggestion,*,ignore=False):
        with self._lock:
            if suggestion is None or self.read()!=suggestion:raise ValueError('question_candidate_changed')
            if ignore and len(self._ignored)<self.MAX_IGNORED:self._ignored.add(self._digest(suggestion.candidate.text))
            self._candidate=None
            return suggestion.candidate.text
