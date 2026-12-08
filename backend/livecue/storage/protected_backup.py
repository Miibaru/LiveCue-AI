"""Explicit local, current-user protected logical session backup.

No automatic backups, raw DB copies, overwrite, merge or policy restoration.
The archive at rest remains plaintext until a separate protected schema stage.
"""

from dataclasses import asdict
import hashlib
import hmac
import json
import os
from pathlib import Path

from ..domain.engines import identifier
from ..security.windows_protection import CurrentUserProtection, MAX_BLOB
from .session_content import ArchiveRecord, MAX_ROWS, MAX_TOTAL_BYTES, decode, encode
from .protected_session import ProtectedSessionStore as SessionContentStore
from .sqlite_policy import StorageUnavailable

MAGIC = b'LCUEBK1\x00'
ENVELOPE = b'LCUE-SESSION-1\x00'
MAX_PLAIN = MAX_TOTAL_BYTES + 16384


class BackupUnavailable(Exception):pass


def _local_path(value, suffix=None):
    raw = Path(value)
    if raw.is_symlink():raise ValueError('Symlink not supported')
    path = raw.resolve()
    if not path.parent.is_dir() or str(path).startswith('\\\\') or suffix and path.suffix.lower() != suffix:
        raise ValueError('Explicit local path required')
    return path


def _encode(records, session_id):
    if (not identifier(session_id,64) or type(records) is not tuple or not 0 < len(records) <= MAX_ROWS
            or any(type(r) is not ArchiveRecord or r.identity.session_id != session_id for r in records)
            or len({r.entry_id for r in records}) != len(records)
            or len({(r.kind,r.identity.request_id) for r in records}) != len(records)
            or sum(len(encode(r).encode('utf-8')) for r in records) > MAX_TOTAL_BYTES):raise ValueError()
    payload = json.dumps({'format':1,'session_id':session_id,'records':[asdict(r) for r in records]},
                         ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':')).encode('utf-8')
    if len(payload) > MAX_PLAIN:raise ValueError()
    return ENVELOPE + hashlib.sha256(payload).digest() + payload


def _decode(plaintext, expected_session_id):
    if type(plaintext) is not bytes or not 0 < len(plaintext) <= MAX_PLAIN + len(ENVELOPE) + 32:raise ValueError()
    if not plaintext.startswith(ENVELOPE):raise ValueError()
    digest = plaintext[len(ENVELOPE):len(ENVELOPE)+32];payload = plaintext[len(ENVELOPE)+32:]
    if not hmac.compare_digest(digest,hashlib.sha256(payload).digest()):raise ValueError()
    def pairs(values):
        result = {}
        for k,v in values:
            if k in result:raise ValueError()
            result[k]=v
        return result
    value = json.loads(payload.decode('utf-8'),object_pairs_hook=pairs,parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    if (type(value) is not dict or set(value) != {'format','session_id','records'}
            or type(value['format']) is not int or value['format'] != 1 or value['session_id'] != expected_session_id
            or type(value['records']) is not list or not 0 < len(value['records']) <= MAX_ROWS):raise ValueError()
    records = tuple(decode(json.dumps(v,ensure_ascii=False,allow_nan=False)) for v in value['records'])
    _encode(records,expected_session_id)
    return records


def write_backup(records, session_id, destination, *, user_confirmed=False):
    if user_confirmed is not True:raise BackupUnavailable('backup_requires_user_action')
    path = None;created = False
    try:
        path = _local_path(destination,'.lcuebak')
        plaintext = _encode(records,session_id)
        blob = MAGIC + CurrentUserProtection().protect(plaintext)
        if len(blob) > MAX_BLOB:raise ValueError()
        # Only ciphertext reaches disk. Exclusive creation never replaces a file.
        with path.open('xb') as file:
            created = True
            file.write(blob);file.flush();os.fsync(file.fileno())
        return {'records':len(records),'protected':True,'format':1,'policy_records':0,'portable':False}
    except Exception:
        if created:
            try:path.unlink()
            except OSError:raise BackupUnavailable('backup_write_failed_partial_file_may_remain') from None
        raise BackupUnavailable('backup_write_failed') from None


def read_backup(source, expected_session_id, *, user_confirmed=False):
    if user_confirmed is not True:raise BackupUnavailable('restore_requires_user_action')
    try:
        if not identifier(expected_session_id,64):raise ValueError()
        path = _local_path(source,'.lcuebak')
        if not 0 < path.stat().st_size <= MAX_BLOB:raise ValueError()
        with path.open('rb') as file:blob=file.read(MAX_BLOB+1)
        if len(blob)>MAX_BLOB or not blob.startswith(MAGIC):raise ValueError()
        return _decode(CurrentUserProtection().unprotect(blob[len(MAGIC):]),expected_session_id)
    except Exception:raise BackupUnavailable('backup_read_failed') from None


def restore_new(source, destination, expected_session_id, *, user_confirmed=False):
    if user_confirmed is not True:raise BackupUnavailable('restore_requires_user_action')
    path = None;created = False;store = None
    try:
        records=read_backup(source,expected_session_id,user_confirmed=True)
        path=_local_path(destination)
        if path.suffix.lower() not in {'.db','.sqlite','.sqlite3'}:raise ValueError()
        # Reserve only an absent destination, including protection against links.
        with path.open('xb'):created=True
        store=SessionContentStore(path,create=True)
        store.restore_empty(records);store.close();store=None
        return {'records':len(records),'policy_records':0,'saving_enabled':False,'review_required':True}
    except Exception:
        if store is not None:store.close()
        if created:
            try:path.unlink()
            except OSError:raise BackupUnavailable('backup_restore_failed_partial_target_may_remain') from None
        raise BackupUnavailable('backup_restore_failed') from None


def delete_backup(source, *, user_confirmed=False):
    if user_confirmed is not True:raise BackupUnavailable('backup_delete_requires_user_action')
    try:
        path=_local_path(source,'.lcuebak')
        if not 0 < path.stat().st_size <= MAX_BLOB:raise ValueError()
        with path.open('rb') as file:
            if file.read(len(MAGIC)) != MAGIC:raise ValueError()
        path.unlink()
        return {'deleted':True,'physical_erase_guaranteed':False}
    except Exception:raise BackupUnavailable('backup_delete_failed') from None
