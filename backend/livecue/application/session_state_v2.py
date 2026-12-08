"""Explicit, connection-owned v2 selection and bounded state codec; default off."""
import json
from dataclasses import dataclass,field
from threading import RLock
from ..domain.engines import identifier
from ..providers.contracts import Cancellation
from ..security.policy import PolicyDenied


class CloudTransferChanged(PolicyDenied):
    """Trusted metadata changed while preparing a state; never a wire reason."""
    def __init__(self):super().__init__('cloud_state_changed')


@dataclass(frozen=True)
class CloudTransferSnapshot:
    value:bool
    revision:int
    lifetime:Cancellation=field(repr=False,compare=False)

    def __post_init__(self):
        if (type(self.value) is not bool or type(self.revision) is not int or not 0<=self.revision<=2**63-1
                or type(self.lifetime) is not Cancellation):raise ValueError('invalid_cloud_state')


class SessionStateVersion:
    """Only trusted gate consumers select; no wire/ASGI reference to this object."""
    def __init__(self,connection_id,session_id):
        if not identifier(connection_id,64) or not identifier(session_id,64):raise ValueError('invalid_state_version')
        self._connection_id=connection_id;self._session_id=session_id;self._lock=RLock();self._state='UNDECIDED'

    @property
    def state(self):
        with self._lock:return self._state

    @property
    def version(self):
        with self._lock:return 2 if self._state=='LOCKED_2' else 1

    def choose(self,message,preference):
        with self._lock:
            if message.connection_id!=self._connection_id or message.session_id!=self._session_id:raise ValueError('invalid_state_version')
            if self._state=='UNDECIDED':self._state='LOCKED_2' if type(preference) is int and preference==2 else 'LOCKED_1'
            return 2 if self._state=='LOCKED_2' else 1

    def close(self):
        with self._lock:self._state='CLOSED'

FIELDS=frozenset(('protocol_version','type','connection_id','session_id','request_id','request_sequence',
    'publication_sequence','policy_revision','config_revision','context_revision','epoch','paused','closed','synthetic'))


def encode(v1,*,cloud_transfer):
    if type(v1) is not bytes or not 0<len(v1)<=1024 or type(cloud_transfer) is not bool:raise ValueError('invalid_session_state')
    def pairs(items):
        row={}
        for k,v in items:
            if k in row:raise ValueError('invalid_session_state')
            row[k]=v
        return row
    try:
        row=json.loads(v1,object_pairs_hook=pairs)
        if (type(row) is not dict or set(row)!=FIELDS or type(row['protocol_version']) is not int or row['protocol_version']!=1
                or row['type']!='session.state' or any(not identifier(row[k],64) for k in ('connection_id','session_id','request_id'))
                or any(type(row[k]) is not int or not 1<=row[k]<=2**63-1 for k in
                    ('request_sequence','publication_sequence','policy_revision','config_revision','context_revision','epoch'))
                or any(type(row[k]) is not bool for k in ('paused','closed','synthetic'))):raise ValueError()
        row.update(protocol_version=2,cloud_transfer=cloud_transfer)
        encoded=json.dumps(row,separators=(',',':'),sort_keys=True,ensure_ascii=True).encode('utf-8')
        if len(encoded)>1024:raise ValueError()
        return encoded
    except (KeyError,TypeError,ValueError,UnicodeError,RecursionError):raise ValueError('invalid_session_state') from None
