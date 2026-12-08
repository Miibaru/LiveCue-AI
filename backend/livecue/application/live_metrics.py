"""Bounded numeric latency observations; no text, audio or automatic writes."""
import json,math,os,tempfile,threading,time
from pathlib import Path
from statistics import median

def _publish(temp,target,raw):
    """Hard link when the folder supports it; otherwise exclusive-create."""
    try:
        os.link(temp,target)
        return
    except FileExistsError:
        raise
    except (OSError,NotImplementedError):
        pass
    fd=None;created=False
    try:
        fd=os.open(target,os.O_CREAT|os.O_EXCL|os.O_WRONLY);created=True
        with os.fdopen(fd,'wb') as output:
            fd=None
            if output.write(raw)!=len(raw):raise OSError()
            output.flush();os.fsync(output.fileno())
    except FileExistsError:
        raise
    except BaseException:
        if fd is not None:
            try:os.close(fd)
            except Exception:pass
        if created:
            try:os.unlink(target)
            except Exception:pass
        raise


class LiveMetrics:
    LIMIT=1000
    NAMES=('전사','생성','발화 끝→카드','버튼→카드')
    def __init__(self,clock=time.monotonic):
        self.clock=clock;self._lock=threading.RLock();self._speech=None;self._pending=None
        self._stt=[];self._cards=[];self._seen=set()
    def transcript(self,ended,responded):
        if any(type(v) not in (int,float) or not math.isfinite(v) for v in (ended,responded)) or ended>responded:
            raise ValueError('invalid_metric_clock')
        with self._lock:
            self._speech=(ended,responded)
            self._stt.append((responded-ended)*1000);self._stt=self._stt[-self.LIMIT:]
    def begin(self,expected):
        with self._lock:self._pending=[expected,self.clock(),self._speech,None,None]
    def llm_started(self,identity):
        with self._lock:
            p=self._pending
            if p is None:return
            s=p[0]
            if (identity.session_id,identity.config_revision,identity.context_revision,identity.epoch)!=(s.session_id,s.config_revision,s.context_revision,s.epoch):return
            if p[3] is None:p[3]=self.clock();p[4]=identity
    def displayed(self,identity,*,automatic=False):
        if type(automatic) is not bool:raise ValueError('invalid_metric_origin')
        with self._lock:
            p=self._pending
            if p is None or p[4]!=identity or identity in self._seen:return None
            shown=self.clock()
            if shown<p[3] or shown<p[1]:return None
            self._pending=None
            ended,responded=p[2] if p[2] else (None,None)
            # Keep the four lifecycle timestamps in memory; IDs/text never export.
            # `automatic` decides which end-to-end column this card may fill.
            row=(ended,responded,p[3],shown,p[1],automatic)
            self._seen.add(identity);self._cards.append(row)
            if len(self._cards)>self.LIMIT:self._cards.pop(0)
            # Identity set is only needed while this card is displayed.
            self._seen={identity}
            return self.durations(row)
    @staticmethod
    def durations(row):
        """Automatic cards report 발화 끝→카드; manual cards report only 버튼→카드.

        The two end-to-end metrics never mix: a manual card includes the time the
        user spent deciding to press the button, so it is excluded from speech-to-card.
        """
        ended,responded,started,shown,clicked,automatic=row
        return (None if ended is None else (responded-ended)*1000,(shown-started)*1000,
                (shown-ended)*1000 if automatic and ended is not None else None,
                None if automatic else (shown-clicked)*1000)
    def interrupt(self):
        with self._lock:self._pending=None
    def clear(self):
        with self._lock:self._pending=None;self._speech=None;self._stt.clear();self._cards.clear();self._seen.clear()
    def summary(self):
        with self._lock:
            columns=[list(self._stt),[],[],[]]
            for row in self._cards:
                for index,value in enumerate(self.durations(row)):
                    if index and value is not None:columns[index].append(value)
            return [[index,len(values),round(median(values),3) if values else 0.,round(max(values),3) if values else 0.]
                    for index,values in enumerate(columns)]
    def export(self,directory,*,user_confirmed=False):
        if user_confirmed is not True:raise ValueError('metrics_save_denied')
        # Array of numeric rows only: metric code, count, median ms, max ms.
        raw=(json.dumps(self.summary(),allow_nan=False)+'\n').encode('ascii')
        folder=Path(directory).resolve(strict=True);temp=None
        try:
            fd,name=tempfile.mkstemp(prefix='.livecue-metrics-',dir=folder);temp=Path(name)
            with os.fdopen(fd,'wb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
            for i in range(1000):
                target=folder/f'LiveCue_metrics_{i:03d}.json'
                try:_publish(temp,target,raw);return target
                except FileExistsError:continue
            raise ValueError('metrics_save_limit')
        finally:
            if temp is not None:temp.unlink(missing_ok=True)
