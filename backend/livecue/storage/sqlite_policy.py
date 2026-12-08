"""Single-owner SQLite policy metadata snapshots, schema 1.

Explicit caller path only. DELETE+EXTRA avoids enabling WAL on the bundled
SQLite 3.50.4 affected by the upstream WAL-reset issue. No user-content tables.
"""

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import sqlite3
from threading import RLock

from ..security.policy import PolicySnapshot
from .policy_codec import MAX_BYTES, decode, encode

APPLICATION_ID = 0x4C435531
SCHEMA_VERSION = 1
CREATE_STATE = f'''CREATE TABLE policy_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),
    payload TEXT NOT NULL CHECK(length(CAST(payload AS BLOB))<={MAX_BYTES}),
    checksum TEXT NOT NULL CHECK(length(checksum)=64)
)'''


class StorageUnavailable(Exception):
    """Sanitized error: never expose SQL/data/path/exception bodies."""


class _OwnerLease:
    def __init__(self, path):
        self.fd = None
        self.windows = os.name == 'nt'
        try:
            self.fd = os.open(str(path), os.O_CREAT | os.O_RDWR | getattr(os, 'O_BINARY', 0), 0o600)
            os.set_inheritable(self.fd, False)
            os.lseek(self.fd, 0, os.SEEK_SET)
            if self.windows:
                import msvcrt
                # Byte-range locks may extend beyond EOF; do not rewrite a live lease.
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            if self.fd is not None:os.close(self.fd)
            self.fd = None
            raise StorageUnavailable('policy_store_owner_unavailable') from None

    def close(self):
        if self.fd is not None:
            try:
                if self.windows:
                    import msvcrt
                    os.lseek(self.fd, 0, os.SEEK_SET)
                    msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None
        # Keep the lease file: unlinking it could create two distinct lock identities.


class SQLitePolicyStore:
    def __init__(self, path):
        self._lock = RLock()
        self._lease = None
        self._conn = None
        self._closed = False
        self._failed = False
        self._claimed = False
        self.recovery = {'reserved_cancelled': 0, 'started_uncertain': 0, 'replayed_provider_calls': 0}
        try:
            path = Path(path).resolve(strict=False)
            if not path.parent.is_dir() or path.name == ':memory:' or str(path).startswith('\\\\'):
                raise ValueError('An explicit local file path is required')
            self._lease = _OwnerLease(path.with_name(path.name + '.owner.lock'))
            self._conn = sqlite3.connect(path, timeout=.15, check_same_thread=False, autocommit=True)
            self._conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BYTES + 4096)
            self._conn.execute('PRAGMA trusted_schema=OFF')
            self._conn.execute('PRAGMA foreign_keys=ON')
            app_id = self._conn.execute('PRAGMA application_id').fetchone()[0]
            version = self._conn.execute('PRAGMA user_version').fetchone()[0]
            objects = self._conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
            if not (app_id == 0 and version == 0 and not objects) and (app_id != APPLICATION_ID or version != SCHEMA_VERSION):
                raise ValueError('Foreign/unsupported database; no reset or downgrade')
            if self._conn.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'delete':
                raise ValueError('Only DELETE journaling is validated')
            self._conn.execute('PRAGMA synchronous=EXTRA')
            if self._conn.execute('PRAGMA synchronous').fetchone()[0] != 3:
                raise ValueError('EXTRA durability configuration unavailable')
            if version == 0:self._migrate_empty()
            objects = self._conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
            canonical = lambda text: ''.join(text.split()).casefold()
            if (len(objects) != 1 or objects[0][:2] != ('table', 'policy_state')
                    or canonical(objects[0][2]) != canonical(CREATE_STATE)):
                raise ValueError('Unexpected schema/trigger/view')
            if self._conn.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise ValueError('Database integrity failure')
            self._data_version = self._conn.execute('PRAGMA data_version').fetchone()[0]
            rows = self._conn.execute('SELECT singleton,generation,payload,checksum FROM policy_state').fetchall()
            if len(rows) != 1 or rows[0][0] != 1:raise ValueError('Missing singleton; never initialize empty history')
            _, self._generation, payload, checksum = rows[0]
            if type(self._generation) is not int or not 0 <= self._generation < 2**63 - 1:
                raise ValueError('Invalid state generation')
            if hashlib.sha256(payload.encode('utf-8')).hexdigest() != checksum:raise ValueError('Checksum mismatch')
            state = decode(payload)
            self._payload = payload
            recovered = []
            for request in state.requests:
                if request.state == 'reserved':
                    self.recovery['reserved_cancelled'] += 1
                    request = replace(request, state='cancelled')
                elif request.state == 'started':
                    self.recovery['started_uncertain'] += 1
                    request = replace(request, state='uncertain')
                recovered.append(request)
            self._state = state
            self.save(replace(state, requests=tuple(recovered)))
        except Exception:
            self.close()
            raise StorageUnavailable('policy_store_unavailable') from None

    def _commit(self):
        self._conn.execute('COMMIT')

    @contextmanager
    def _transaction(self):
        self._conn.execute('BEGIN IMMEDIATE')
        try:
            yield
            self._commit()
        except BaseException:
            if self._conn.in_transaction:self._conn.execute('ROLLBACK')
            raise

    def _migrate_empty(self):
        payload = encode(PolicySnapshot())
        checksum = hashlib.sha256(payload.encode('utf-8')).hexdigest()
        with self._transaction():
            self._conn.execute(CREATE_STATE)
            self._conn.execute('INSERT INTO policy_state VALUES(1,0,?,?)', (payload, checksum))
            self._conn.execute(f'PRAGMA application_id={APPLICATION_ID}')
            self._conn.execute(f'PRAGMA user_version={SCHEMA_VERSION}')

    def _ready(self):
        if self._closed or self._failed:raise StorageUnavailable('policy_store_unavailable')

    def attach(self):
        with self._lock:
            self._ready()
            if self._claimed:raise StorageUnavailable('policy_store_already_attached')
            self._claimed = True
            return self._state

    def save(self, state):
        with self._lock:
            self._ready()
            try:
                payload = encode(state)
                # A connection that ignores the owner lease must never silently
                # replace the in-memory gate's authoritative history.
                if self._conn.execute('PRAGMA data_version').fetchone()[0] != self._data_version:
                    raise ValueError('Unexpected external writer')
                if payload != self._payload:
                    checksum = hashlib.sha256(payload.encode('utf-8')).hexdigest()
                    with self._transaction():
                        row = self._conn.execute('UPDATE policy_state SET generation=generation+1,payload=?,checksum=? WHERE singleton=1 AND generation=?',
                                                 (payload, checksum, self._generation))
                        if row.rowcount != 1:raise ValueError('Stale state generation')
                    self._generation += 1
                    self._payload = payload
                self._state = state
            except Exception:
                self._failed = True
                raise StorageUnavailable('policy_store_unavailable') from None

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                try:
                    if self._conn is not None:self._conn.close()
                finally:
                    if self._lease is not None:self._lease.close()
