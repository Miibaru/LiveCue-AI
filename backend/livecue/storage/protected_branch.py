"""Single-owner, append-only protected branch payload. No source/UI authority.

Separate DB application ID and DPAPI purpose; never migrates experience DBs.
Worker-only; caller must supply a verified private-directory path guard.
"""
from contextlib import contextmanager
import hashlib
import hmac
from pathlib import Path
import sqlite3
from threading import RLock

from ..security.windows_protection import CurrentUserProtection
from .experience_branch_codec import decode_branch,MAX_BRANCH_BYTES,BranchCodecError
from .sqlite_policy import _OwnerLease,StorageUnavailable

APPLICATION_ID=0x4C435842
PURPOSE=b'LiveCueAI.experience-branch-row.v1'
MAGIC=b'LCUE-BRANCH-ROW-1\x00'
MAX_PROTECTED_BYTES=MAX_BRANCH_BYTES+8192
CREATE_STATE=f'''CREATE TABLE branch_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),
    payload BLOB NOT NULL CHECK(typeof(payload)='blob' AND length(payload) BETWEEN 1 AND {MAX_PROTECTED_BYTES})
)'''


class BranchStoreDenied(ValueError):pass


class ProtectedBranchStore:
    def __init__(self,path,*,user_confirmed=False,create=False,initial_payload=None,path_guard=None,before_commit=None):
        if user_confirmed is not True:raise BranchStoreDenied('branch_storage_requires_user_action')
        self._lock=RLock();self._conn=None;self._lease=None;self._closed=False;self._failed=False;self._branch=None
        try:
            if (type(create) is not bool or not callable(path_guard)
                    or before_commit is not None and not callable(before_commit)):raise ValueError()
            if create:
                initial=decode_branch(initial_payload)
                if len(initial.history)!=initial.seed_event_count:raise ValueError()
            elif initial_payload is not None:raise ValueError()
            raw=Path(path)
            if not raw.is_absolute() or raw.is_symlink() or str(raw).startswith('\\\\'):raise ValueError()
            self._path=raw.resolve(strict=False);self._guard=path_guard
            if not self._path.parent.is_dir() or self._path.suffix.lower() not in {'.db','.sqlite','.sqlite3'}:raise ValueError()
            self._check_path();self._protection=CurrentUserProtection()
            probe=b'LiveCueAI branch store preflight'
            if self._protection.unprotect(self._protection.protect(probe,purpose=PURPOSE),purpose=PURPOSE)!=probe:raise ValueError()
            if create:
                cipher=self._seal(initial_payload,0)
                with self._path.open('xb'):pass
            elif not self._path.is_file():raise ValueError()
            self._lease=_OwnerLease(self._path.with_name(self._path.name+'.owner.lock'));self._check_path()
            self._conn=sqlite3.connect(self._path,timeout=.15,check_same_thread=False,autocommit=True)
            self._data_version=self._conn.execute('PRAGMA data_version').fetchone()[0]
            self._conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,MAX_PROTECTED_BYTES+4096)
            self._conn.execute('PRAGMA trusted_schema=OFF')
            app=self._conn.execute('PRAGMA application_id').fetchone()[0]
            version=self._conn.execute('PRAGMA user_version').fetchone()[0];objects=self._objects()
            if create:
                if app!=0 or version!=0 or objects:raise ValueError()
            elif app!=APPLICATION_ID or version!=1:raise ValueError()
            if self._conn.execute('PRAGMA journal_mode').fetchone()[0].lower()!='delete':raise ValueError()
            self._conn.execute('PRAGMA synchronous=EXTRA');self._conn.execute('PRAGMA secure_delete=ON')
            self._conn.execute('PRAGMA temp_store=MEMORY')
            if self._conn.execute('PRAGMA synchronous').fetchone()[0]!=3:raise ValueError()
            if create:
                with self._transaction():
                    self._conn.execute(CREATE_STATE)
                    self._conn.execute('INSERT INTO branch_state VALUES(1,0,?)',(cipher,))
                    self._conn.execute(f'PRAGMA application_id={APPLICATION_ID}');self._conn.execute('PRAGMA user_version=1')
                    self._check_path()
                    if before_commit is not None and before_commit() is not True:raise ValueError()
            objects=self._objects();canonical=lambda s:''.join(s.split()).casefold()
            if (len(objects)!=1 or objects[0][:2]!=('table','branch_state')
                    or canonical(objects[0][2])!=canonical(CREATE_STATE)):raise ValueError()
            if self._conn.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise ValueError()
            rows=self._conn.execute('SELECT singleton,generation,payload FROM branch_state').fetchall()
            if len(rows)!=1 or rows[0][0]!=1:raise ValueError()
            _,self._generation,cipher=rows[0]
            if type(self._generation) is not int or not 0<=self._generation<2**63-1:raise ValueError()
            data=self._unseal(cipher,self._generation)
            self._branch=decode_branch(data) if data else None
            self._ready()
        except Exception:
            self.close();raise StorageUnavailable('protected_branch_store_unavailable') from None

    def _objects(self):
        return self._conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()

    def _check_path(self):
        if Path(self._guard()).resolve(strict=False)!=self._path:raise ValueError()

    def _seal(self,data,generation):
        plain=MAGIC+generation.to_bytes(8,'big')+hashlib.sha256(data).digest()+data
        cipher=self._protection.protect(plain,purpose=PURPOSE)
        if type(cipher) is not bytes or not 0<len(cipher)<=MAX_PROTECTED_BYTES:raise ValueError()
        return cipher

    def _unseal(self,cipher,generation):
        if type(cipher) is not bytes or not 0<len(cipher)<=MAX_PROTECTED_BYTES:raise ValueError()
        plain=self._protection.unprotect(cipher,purpose=PURPOSE);offset=len(MAGIC)+8+32
        if type(plain) is not bytes or not offset<=len(plain)<=offset+MAX_BRANCH_BYTES or not plain.startswith(MAGIC):raise ValueError()
        if int.from_bytes(plain[len(MAGIC):len(MAGIC)+8],'big')!=generation:raise ValueError()
        data=plain[offset:]
        if not hmac.compare_digest(plain[len(MAGIC)+8:offset],hashlib.sha256(data).digest()):raise ValueError()
        return data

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
        if self._closed or self._failed:raise StorageUnavailable('protected_branch_store_unavailable')
        try:
            self._check_path()
            if self._conn.execute('PRAGMA data_version').fetchone()[0]!=self._data_version:raise ValueError()
        except Exception:
            self._failed=True;raise StorageUnavailable('protected_branch_store_unavailable') from None

    @property
    def generation(self):
        with self._lock:self._ready();return self._generation

    def read(self):
        with self._lock:self._ready();return self._branch

    def _expected(self,generation,user_confirmed):
        self._ready()
        if user_confirmed is not True or type(generation) is not int or generation!=self._generation:
            raise BranchStoreDenied('branch_confirmation_or_generation_required')

    def _write(self,payload,branch,before_commit):
        try:
            generation=self._generation+1
            if generation>=2**63-1:raise ValueError()
            with self._transaction():
                self._ready();cipher=self._seal(payload,generation)
                row=self._conn.execute('UPDATE branch_state SET generation=?,payload=? WHERE singleton=1 AND generation=?',
                    (generation,cipher,self._generation))
                if row.rowcount!=1:raise ValueError()
                self._check_path()
                if before_commit is not None and before_commit() is not True:raise ValueError()
            self._generation=generation;self._branch=branch
        except Exception:
            self._failed=True;raise StorageUnavailable('protected_branch_store_unavailable') from None

    def append_payload(self,payload,*,expected_generation,user_confirmed=False,before_commit=None):
        with self._lock:
            self._expected(expected_generation,user_confirmed)
            if self._branch is None:raise BranchStoreDenied('branch_cleared_new_archive_required')
            try:new=decode_branch(payload)
            except BranchCodecError:raise BranchStoreDenied('invalid_branch_append') from None
            old=self._branch
            metadata=lambda b:(b.writer_namespace,b.source_generation,b.source_history_sha256,b.seed_event_count,b.bindings,b.event_origins)
            if (metadata(new)!=metadata(old) or len(new.history)<=len(old.history)
                    or new.history[:len(old.history)]!=old.history):raise BranchStoreDenied('branch_history_is_append_only')
            self._write(payload,new,before_commit);return self._generation

    def clear(self,*,expected_generation,user_confirmed=False,before_commit=None):
        with self._lock:
            self._expected(expected_generation,user_confirmed)
            self._write(b'',None,before_commit);return self._generation

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed=True;self._branch=None
                try:
                    if self._conn is not None:self._conn.close()
                finally:
                    if self._lease is not None:self._lease.close()
