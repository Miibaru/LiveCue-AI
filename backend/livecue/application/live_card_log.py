"""In-memory log of cards shown during one live session (P4).

Only what the window already displays is recorded: mode, the monotonic show time and the card
text the user saw. Nothing is written to disk here; the optional transcript save appends it, and
closing the window clears it. Bounded so a long session cannot grow without limit.
"""
import math
import threading
from dataclasses import dataclass,field

MODES=('presentation','interview')
LABELS={'presentation':'발표 카드','interview':'면접 카드'}


@dataclass(frozen=True)
class LiveCardEntry:
    number:int
    mode:str
    request_id:str
    shown_at:float
    body:str=field(repr=False)
    identity:object=field(repr=False)

    @property
    def key(self):return self.mode,self.request_id


class LiveCardLog:
    LIMIT=100
    MAX_TEXT=2000
    MAX_DISPLAY_TEXT=65536
    def __init__(self):
        self._lock=threading.RLock()
        self._rows=[]
        self._shown={}
        self._deleted={mode:[] for mode in MODES}
        self._number=0
    def observe(self,values,now):
        """Record each newly shown card once. `values` is the window's current card mapping."""
        if type(values) is not dict:raise ValueError('invalid_live_cards')
        if type(now) not in (int,float) or not math.isfinite(now) or now<0:raise ValueError('invalid_live_card_clock')
        with self._lock:
            for mode in MODES:
                card=values.get(mode)
                if card is None:continue
                identity=getattr(card,'dismiss_identity',None)
                key=getattr(identity,'request_id',None)
                if key is None:continue
                if self._shown.get(mode)==key or self.is_deleted((mode,key)):continue
                text=getattr(card,'body',None)
                if type(text) is not str or not text.strip():continue
                self._shown[mode]=key
                self._number+=1
                self._rows.append(LiveCardEntry(self._number,mode,key,float(now),text[:self.MAX_DISPLAY_TEXT],identity))
                if len(self._rows)>self.LIMIT:del self._rows[:len(self._rows)-self.LIMIT]
    def rows(self):
        with self._lock:return tuple((e.mode,e.shown_at,e.body[:self.MAX_TEXT]) for e in self._rows)
    def entries(self):
        with self._lock:return tuple(self._rows)
    def is_deleted(self,key):
        with self._lock:return key[1] in self._deleted.get(key[0],())
    def _remember_deleted(self,key):
        # Identity metadata only; each mode retains its own latest deletions so activity
        # in the other mode cannot revive its still-cached latest card.
        deleted=self._deleted[key[0]]
        if key[1] not in deleted:deleted.append(key[1])
        if len(deleted)>self.LIMIT:del deleted[:-self.LIMIT]
    def remove(self,key):
        """Delete a displayed entry without letting the current cache resurrect it."""
        with self._lock:
            before=len(self._rows)
            if any(e.key==key for e in self._rows):self._remember_deleted(key)
            self._rows[:]=[e for e in self._rows if e.key!=key]
            return len(self._rows)!=before
    def discard(self):
        """Empty displayed history, remembering deletions across temporary cache loss."""
        with self._lock:
            for entry in self._rows:self._remember_deleted(entry.key)
            # The other mode's latest card may have aged out of the shared history.
            for mode,key in self._shown.items():self._remember_deleted((mode,key))
            self._rows.clear()
    def clear(self):
        with self._lock:
            self._rows.clear();self._shown.clear();self._number=0
            for deleted in self._deleted.values():deleted.clear()
