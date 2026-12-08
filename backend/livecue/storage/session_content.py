"""Explicit-path, bounded synthetic-stage session archive. No automatic writes.

Plaintext content is opt-in at the application boundary; production protection
and backup/deletion are separate stages. Policy metadata uses a different DB.
"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import sqlite3
from threading import RLock

from ..domain.engines import identifier
from ..providers.contracts import Identity, bounded_text
from .sqlite_policy import _OwnerLease, StorageUnavailable

APP_ID = 0x4C435332
VERSION = 1
MAX_ROWS = 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
CREATE = '''CREATE TABLE archive_entries (
    entry_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    request_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE(session_id,kind,request_id)
)'''


@dataclass(frozen=True)
class EvidenceRef:
    source_id: str
    revision: int
    kind: str

    def __post_init__(self):
        if (not identifier(self.source_id, 64) or type(self.revision) is not int
                or not 1 <= self.revision <= 2**31 - 1
                or self.kind not in {'transcript', 'reference', 'experience'}):
            raise ValueError('Invalid evidence reference')


@dataclass(frozen=True)
class ArchiveRecord:
    entry_id: str
    identity: Identity
    kind: str
    event_revision: int
    source_id: str
    body: str = field(repr=False)
    evidence: tuple[EvidenceRef, ...] = ()

    def __post_init__(self):
        i = self.identity
        if (not identifier(self.entry_id, 64) or not identifier(self.source_id, 64) or type(i) is not Identity
                or not identifier(i.session_id, 64) or not identifier(i.request_id, 64)
                or any(type(v) is not int or not 1 <= v <= 2**31 - 1
                       for v in (i.config_revision, i.context_revision, i.epoch, self.event_revision))
                or self.kind not in {'final_transcript', 'review_draft'}
                or not bounded_text(self.body, 16384 if self.kind == 'review_draft' else 2000)
                or type(self.evidence) is not tuple or len(self.evidence) > 16
                or any(type(v) is not EvidenceRef for v in self.evidence)
                or len({v.source_id for v in self.evidence}) != len(self.evidence)
                or self.kind == 'final_transcript' and self.evidence):
            raise ValueError('Invalid bounded archive record')


def encode(record):
    if type(record) is not ArchiveRecord:raise ValueError('Invalid archive record')
    return json.dumps(asdict(record), ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))


def decode(raw):
    def pairs(items):
        d = {}
        for k, v in items:
            if k in d:raise ValueError('Duplicate archive field')
            d[k] = v
        return d
    d = json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    if set(d) != {'entry_id', 'identity', 'kind', 'event_revision', 'source_id', 'body', 'evidence'}:
        raise ValueError('Unexpected archive fields')
    d['identity'] = Identity(**d['identity'])
    d['evidence'] = tuple(EvidenceRef(**v) for v in d['evidence'])
    return ArchiveRecord(**d)


class SessionContentStore:
    """Legacy plaintext schema; app composition uses ProtectedSessionStore."""
    SCHEMA_VERSION = VERSION
    SCHEMA_SQL = CREATE

    def _prepare_protection(self):pass
    def _encode_payload(self, record):return encode(record)
    def _decode_payload(self, payload):return decode(payload)

    @staticmethod
    def _payload_size(payload):
        return len(payload.encode('utf-8')) if type(payload) is str else len(payload)

    def __init__(self, path, *, create=False):
        self._lock = RLock();self._conn = None;self._lease = None;self._failed = False
        try:
            self._prepare_protection()
            path = Path(path).resolve()
            if (not path.parent.is_dir() or str(path).startswith('\\\\')
                    or path.name == ':memory:' or not create and not path.is_file()):
                raise ValueError('Explicit local archive path required')
            self._lease = _OwnerLease(path.with_name(path.name + '.owner.lock'))
            self._conn = sqlite3.connect(path.as_uri() + ('?mode=rwc' if create else '?mode=rw'),
                                         uri=True, autocommit=True, check_same_thread=False, timeout=.15)
            self._conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 131072)
            self._conn.execute('PRAGMA trusted_schema=OFF')
            self._conn.execute('PRAGMA temp_store=MEMORY')
            self._conn.execute('PRAGMA secure_delete=ON')
            if self._conn.execute('PRAGMA secure_delete').fetchone()[0] != 1:raise ValueError()
            if self._conn.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'delete':raise ValueError()
            self._conn.execute('PRAGMA synchronous=EXTRA')
            if self._conn.execute('PRAGMA synchronous').fetchone()[0] != 3:raise ValueError()
            app = self._conn.execute('PRAGMA application_id').fetchone()[0]
            ver = self._conn.execute('PRAGMA user_version').fetchone()[0]
            objects = self._conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
            if create and app == ver == 0 and not objects:
                with self._transaction():
                    self._conn.execute(self.SCHEMA_SQL)
                    self._conn.execute(f'PRAGMA application_id={APP_ID}')
                    self._conn.execute(f'PRAGMA user_version={self.SCHEMA_VERSION}')
            elif app != APP_ID or ver != self.SCHEMA_VERSION:raise ValueError()
            objects = self._conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
            canon = lambda s: ''.join(s.split()).casefold()
            if (len(objects) != 1 or objects[0][:2] != ('table', 'archive_entries')
                    or canon(objects[0][2]) != canon(self.SCHEMA_SQL)
                    or self._conn.execute('PRAGMA quick_check').fetchall() != [('ok',)]):raise ValueError()
            self._data_version = self._conn.execute('PRAGMA data_version').fetchone()[0]
            self._read_all()
        except Exception:
            self.close();raise StorageUnavailable('archive_unavailable') from None

    def _commit(self):self._conn.execute('COMMIT')

    @contextmanager
    def _transaction(self):
        self._conn.execute('BEGIN IMMEDIATE')
        try:
            yield
            self._commit()
        except BaseException:
            if self._conn.in_transaction:self._conn.execute('ROLLBACK')
            raise

    def _ready(self):
        if self._failed or self._conn is None:raise StorageUnavailable('archive_unavailable')
        if self._conn.execute('PRAGMA data_version').fetchone()[0] != self._data_version:
            self._failed = True;raise StorageUnavailable('archive_unavailable')

    def _read_all(self):
        rows = self._conn.execute('SELECT entry_id,session_id,kind,request_id,payload FROM archive_entries ORDER BY entry_id LIMIT ?', (MAX_ROWS + 1,)).fetchall()
        if len(rows) > MAX_ROWS or sum(self._payload_size(v[4]) for v in rows) > MAX_TOTAL_BYTES:raise ValueError()
        result = []
        for entry_id, session_id, kind, request_id, payload in rows:
            record = self._decode_payload(payload)
            if (record.entry_id, record.identity.session_id, record.kind, record.identity.request_id) != (entry_id, session_id, kind, request_id):raise ValueError()
            result.append(record)
        return tuple(result)

    def append(self, record, *, before_commit=None):
        if before_commit is not None and not callable(before_commit):raise ValueError('Trusted commit guard required')
        with self._lock:
            try:
                self._ready()
                payload = self._encode_payload(record)
                with self._transaction():
                    count, total = self._conn.execute('SELECT count(*),coalesce(sum(length(CAST(payload AS BLOB))),0) FROM archive_entries').fetchone()
                    if count >= MAX_ROWS or total + self._payload_size(payload) > MAX_TOTAL_BYTES:
                        raise ValueError('Archive capacity reached')
                    self._conn.execute('INSERT INTO archive_entries VALUES(?,?,?,?,?)',
                                       (record.entry_id, record.identity.session_id, record.kind, record.identity.request_id, payload))
                    # Check after protection/INSERT, immediately before the
                    # transaction context commits. Failure rolls back the row.
                    if before_commit is not None and before_commit() is not True:
                        raise ValueError('Archive commit no longer allowed')
            except Exception:
                self._failed = True;raise StorageUnavailable('archive_write_failed') from None

    def read_session(self, session_id):
        with self._lock:
            if not identifier(session_id, 64):raise ValueError('Invalid session identifier')
            try:
                self._ready()
                return tuple(r for r in self._read_all() if r.identity.session_id == session_id)
            except Exception:
                self._failed = True;raise StorageUnavailable('archive_read_failed') from None

    def delete_session(self, session_id, kinds):
        if (not identifier(session_id, 64) or type(kinds) is not frozenset or not kinds
                or not kinds <= {'final_transcript', 'review_draft'}):
            raise ValueError('Explicit bounded deletion scope required')
        with self._lock:
            try:
                self._ready()
                with self._transaction():
                    rows = self._read_all()
                    selected = [r for r in rows if r.identity.session_id == session_id and (
                        r.kind in kinds or 'final_transcript' in kinds and r.kind == 'review_draft'
                        and any(ref.kind == 'transcript' for ref in r.evidence))]
                    self._conn.executemany('DELETE FROM archive_entries WHERE entry_id=?', ((r.entry_id,) for r in selected))
                return {'deleted_transcripts':sum(r.kind == 'final_transcript' for r in selected),
                        'deleted_drafts':sum(r.kind == 'review_draft' for r in selected),
                        'secure_delete':1,'physical_erase_guaranteed':False,'backups_affected':False}
            except Exception:
                self._failed = True;raise StorageUnavailable('archive_delete_failed') from None

    def restore_empty(self, records):
        # Trusted logical records only; never accept SQL, policies or filesystem paths.
        if type(records) is not tuple or not 0 < len(records) <= MAX_ROWS:raise ValueError('Invalid restore records')
        payloads = tuple((r, self._encode_payload(r)) for r in records)
        if sum(self._payload_size(p) for _, p in payloads) > MAX_TOTAL_BYTES:raise ValueError('Restore too large')
        with self._lock:
            try:
                self._ready()
                with self._transaction():
                    if self._conn.execute('SELECT count(*) FROM archive_entries').fetchone()[0] != 0:raise ValueError()
                    self._conn.executemany('INSERT INTO archive_entries VALUES(?,?,?,?,?)',
                        ((r.entry_id,r.identity.session_id,r.kind,r.identity.request_id,p) for r,p in payloads))
            except Exception:
                self._failed = True;raise StorageUnavailable('archive_restore_failed') from None

    def close(self):
        with self._lock:
            try:
                if self._conn is not None:self._conn.close()
            finally:
                self._conn = None
                if self._lease is not None:self._lease.close();self._lease = None
