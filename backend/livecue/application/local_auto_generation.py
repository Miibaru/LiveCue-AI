"""Latest-only presentation scheduler: no inference, threads, queues or IO."""
from collections import deque
class LocalAutoGeneration:
    def __init__(self):self.pending=None;self.due=0.;self.last_requested=None;self.last_success=None;self.attempts=deque(maxlen=6);self.total=0;self.reason='waiting';self.counts={};self.admission_retries=0
    def _reason(self,reason):
        if self.reason!=reason:self.counts[reason]=self.counts.get(reason,0)+1
        self.reason=reason
    def observe(self,key,text,now):
        if len(text.strip())<8:self._reason('short_speech');return
        if key==self.last_requested or self.pending==key:return
        self.pending=key;self.due=now+1.5;self.admission_retries=0
    def clear(self):self.pending=None;self.admission_retries=0
    def admission_failed(self,key,now):
        if self.last_requested!=key:return
        if self.pending is None and self.admission_retries<1:
            self.admission_retries+=1;self.pending=key;self.last_requested=None;self.due=now+.25;self._reason('admission_deferred')
        else:self._reason('admission_failed')
    def poll(self,now,*,enabled,paused,mode='presentation',stt_busy=False,generation_busy=False):
        if not enabled or paused or mode!='presentation':self.reason='disabled_or_paused';return None
        if self.pending is None or now<self.due:return None
        if stt_busy or generation_busy:self._reason('engine_busy');return None
        while self.attempts and now-self.attempts[0]>=60:self.attempts.popleft()
        if len(self.attempts)>=6 or self.total>=4096 or self.last_success is not None and now-self.last_success<8:
            self._reason('rate_limited');return None
        key=self.pending;self.pending=None;self.last_requested=key;self.attempts.append(now);self.total+=1;self.reason='requested';return key
    def succeeded(self,now):self.last_success=now
