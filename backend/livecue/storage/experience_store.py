"""Explicit, single-owner experience log. CurrentUser DPAPI; no plaintext fallback.

Low-level storage only. The application must own current consent/revision fences.
Construct on a worker, under a verified PrivateDirectory path guard.
"""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import hmac
from pathlib import Path
import sqlite3
from threading import RLock

from ..domain.engines import identifier
from ..security.windows_protection import CurrentUserProtection
from .experience_codec import (encode_experience, decode_experience_history,
    encode_experience_history, ExperienceCodecError, MAX_HISTORY_BYTES)
from .sqlite_policy import _OwnerLease, StorageUnavailable

APPLICATION_ID = 0x4C435845
SCHEMA_VERSION = 1
PURPOSE = b'LiveCueAI.experience-history.v1'
MAGIC = b'LCUE-EXPERIENCE-1\x00'
MAX_PROTECTED_BYTES = MAX_HISTORY_BYTES + 8192
CREATE_STATE = f'''CREATE TABLE experience_history (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),
    payload BLOB NOT NULL CHECK(typeof(payload)='blob' AND length(payload) BETWEEN 1 AND {MAX_PROTECTED_BYTES})
)'''


class ExperienceHistoryDenied(ValueError):
    pass


class ProtectedExperienceStore:
    def __init__(self, path, *, user_confirmed=False, create=False, path_guard=None):
        if user_confirmed is not True:
            raise ExperienceHistoryDenied('experience_storage_requires_user_action')
        self._lock = RLock(); self._conn = None; self._lease = None
        self._closed = False; self._failed = False; self._records = ()
        try:
            if type(create) is not bool or not callable(path_guard): raise ValueError()
            raw = Path(path)
            if not raw.is_absolute() or raw.is_symlink() or str(raw).startswith('\\\\'): raise ValueError()
            self._path = raw.resolve(strict=False); self._guard = path_guard
            if not self._path.parent.is_dir() or self._path.suffix.lower() not in {'.db', '.sqlite', '.sqlite3'}: raise ValueError()
            self._check_path()
            self._protection = CurrentUserProtection()
            probe = b'LiveCueAI experience storage preflight'
            if self._protection.unprotect(self._protection.protect(probe, purpose=PURPOSE), purpose=PURPOSE) != probe: raise ValueError()
            if create:
                with self._path.open('xb'): pass
            elif not self._path.is_file(): raise ValueError()
            self._lease = _OwnerLease(self._path.with_name(self._path.name+'.owner.lock'))
            self._check_path()
            self._conn = sqlite3.connect(self._path, timeout=.15, check_same_thread=False, autocommit=True)
            self._data_version = self._conn.execute('PRAGMA data_version').fetchone()[0]
            self._conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_PROTECTED_BYTES+4096)
            self._conn.execute('PRAGMA trusted_schema=OFF')
            if self._conn.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'delete': raise ValueError()
            self._conn.execute('PRAGMA synchronous=EXTRA')
            self._conn.execute('PRAGMA secure_delete=ON')
            self._conn.execute('PRAGMA temp_store=MEMORY')
            if self._conn.execute('PRAGMA synchronous').fetchone()[0] != 3: raise ValueError()
            app = self._conn.execute('PRAGMA application_id').fetchone()[0]
            version = self._conn.execute('PRAGMA user_version').fetchone()[0]
            objects = self._objects()
            if create:
                if app != 0 or version != 0 or objects: raise ValueError()
                with self._transaction():
                    self._conn.execute(CREATE_STATE)
                    self._conn.execute('INSERT INTO experience_history VALUES(1,0,?)', (self._protect(b'', 0),))
                    self._conn.execute(f'PRAGMA application_id={APPLICATION_ID}')
                    self._conn.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
                    self._check_path()
            elif app != APPLICATION_ID or version != SCHEMA_VERSION: raise ValueError()
            objects = self._objects(); canonical = lambda s: ''.join(s.split()).casefold()
            if (len(objects) != 1 or objects[0][:2] != ('table', 'experience_history')
                    or canonical(objects[0][2]) != canonical(CREATE_STATE)): raise ValueError()
            if self._conn.execute('PRAGMA quick_check').fetchall() != [('ok',)]: raise ValueError()
            rows = self._conn.execute('SELECT singleton,generation,payload FROM experience_history').fetchall()
            if len(rows) != 1 or rows[0][0] != 1: raise ValueError()
            _, self._generation, payload = rows[0]
            if type(self._generation) is not int or not 0 <= self._generation < 2**63-1: raise ValueError()
            data = self._unprotect(payload, self._generation)
            if data:
                history = decode_experience_history(data)
                self._records = tuple(encode_experience(replace(h.snapshot, confirmed=h.historically_confirmed,
                    confirmation_revision=h.historical_confirmation_revision), event_sequence=h.event_sequence) for h in history)
            self._ready()
        except Exception:
            self.close()
            raise StorageUnavailable('experience_store_unavailable') from None

    def _objects(self):
        return self._conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()

    def _check_path(self):
        if Path(self._guard()).resolve(strict=False) != self._path: raise ValueError()

    def _protect(self, data, generation):
        plain = MAGIC + generation.to_bytes(8, 'big') + hashlib.sha256(data).digest() + data
        payload = self._protection.protect(plain, purpose=PURPOSE)
        if type(payload) is not bytes or not 0 < len(payload) <= MAX_PROTECTED_BYTES: raise ValueError()
        return payload

    def _unprotect(self, payload, generation):
        if type(payload) is not bytes or not 0 < len(payload) <= MAX_PROTECTED_BYTES: raise ValueError()
        plain = self._protection.unprotect(payload, purpose=PURPOSE)
        offset = len(MAGIC)+8+32
        if type(plain) is not bytes or not offset <= len(plain) <= offset+MAX_HISTORY_BYTES or not plain.startswith(MAGIC): raise ValueError()
        if int.from_bytes(plain[len(MAGIC):len(MAGIC)+8], 'big') != generation: raise ValueError()
        data = plain[offset:]
        if not hmac.compare_digest(plain[len(MAGIC)+8:offset], hashlib.sha256(data).digest()): raise ValueError()
        return data

    def _commit(self):
        self._conn.execute('COMMIT')

    @contextmanager
    def _transaction(self):
        self._conn.execute('BEGIN IMMEDIATE')
        try:
            yield
            self._commit()
        except BaseException:
            if self._conn.in_transaction: self._conn.execute('ROLLBACK')
            raise

    def _ready(self):
        if self._closed or self._failed: raise StorageUnavailable('experience_store_unavailable')
        try:
            self._check_path()
            if self._conn.execute('PRAGMA data_version').fetchone()[0] != self._data_version: raise ValueError()
        except Exception:
            self._failed = True
            raise StorageUnavailable('experience_store_unavailable') from None

    @property
    def generation(self):
        with self._lock:
            self._ready(); return self._generation

    def read_history(self):
        with self._lock:
            self._ready()
            history = decode_experience_history(encode_experience_history(self._records)) if self._records else ()
            self._ready()
            return history

    def _expected(self, generation, user_confirmed):
        self._ready()
        if user_confirmed is not True or type(generation) is not int or generation != self._generation:
            raise ExperienceHistoryDenied('experience_storage_confirmation_or_generation_required')

    def _write(self, records, *, before_commit=None):
        data = encode_experience_history(records) if records else b''
        next_generation = self._generation+1
        try:
            if next_generation >= 2**63-1: raise ValueError()
            with self._transaction():
                self._ready()
                payload = self._protect(data, next_generation)
                row = self._conn.execute('UPDATE experience_history SET generation=?,payload=? WHERE singleton=1 AND generation=?',
                    (next_generation, payload, self._generation))
                if row.rowcount != 1: raise ValueError()
                self._check_path()
                if before_commit is not None and before_commit() is not True: raise ValueError()
            self._generation = next_generation; self._records = records
        except Exception:
            self._failed = True
            raise StorageUnavailable('experience_store_unavailable') from None

    def append(self, snapshot, *, expected_generation, user_confirmed=False, before_commit=None):
        with self._lock:
            self._expected(expected_generation, user_confirmed)
            try:
                records = self._records+(encode_experience(snapshot, event_sequence=len(self._records)+1),)
                encode_experience_history(records)
            except ExperienceCodecError:
                raise ExperienceHistoryDenied('experience_history_not_accepted') from None
            self._write(records, before_commit=before_commit)
            return self._generation

    def delete_experience(self, experience_id, *, expected_generation, user_confirmed=False, before_commit=None):
        with self._lock:
            self._expected(expected_generation, user_confirmed)
            if not identifier(experience_id, 64): raise ExperienceHistoryDenied('invalid_experience_id')
            history = self.read_history()
            kept = tuple(h for h in history if h.snapshot.experience_id != experience_id)
            if len(kept) == len(history): raise ExperienceHistoryDenied('experience_not_archived')
            records = tuple(encode_experience(replace(h.snapshot, confirmed=h.historically_confirmed,
                confirmation_revision=h.historical_confirmation_revision), event_sequence=i) for i,h in enumerate(kept,1))
            self._write(records, before_commit=before_commit)
            return self._generation

    def clear(self, *, expected_generation, user_confirmed=False, before_commit=None):
        with self._lock:
            self._expected(expected_generation, user_confirmed)
            self._write((), before_commit=before_commit)
            return self._generation

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True; self._records = ()
                try:
                    if self._conn is not None: self._conn.close()
                finally:
                    if self._lease is not None: self._lease.close()
