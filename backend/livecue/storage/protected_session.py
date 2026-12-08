"""Schema 2: current-user DPAPI-protected record payload, plaintext routing IDs.

No fallback or in-place legacy upgrade. DPAPI is not whole-file encryption and
does not detect rollback to a previous valid database by a same-user attacker.
"""

import hashlib
import hmac
from pathlib import Path

from ..domain.engines import identifier
from ..security.windows_protection import CurrentUserProtection
from .session_content import SessionContentStore, decode, encode
from .sqlite_policy import StorageUnavailable

ROW_PURPOSE=b'LiveCueAI.session-row.v2'
ROW_MAGIC=b'LCUE-ROW-2\x00'
MAX_PAYLOAD=131072
CREATE_PROTECTED='''CREATE TABLE archive_entries (
    entry_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    request_id TEXT NOT NULL,
    payload BLOB NOT NULL CHECK(typeof(payload)='blob' AND length(payload) BETWEEN 1 AND 131072),
    UNIQUE(session_id,kind,request_id)
)'''


class ProtectedSessionStore(SessionContentStore):
    SCHEMA_VERSION=2
    SCHEMA_SQL=CREATE_PROTECTED

    def _prepare_protection(self):
        self._protection=CurrentUserProtection()
        probe=b'LiveCueAI protected-store preflight'
        blob=self._protection.protect(probe,purpose=ROW_PURPOSE)
        if self._protection.unprotect(blob,purpose=ROW_PURPOSE)!=probe:raise ValueError('Protection unavailable')

    def _encode_payload(self, record):
        data=encode(record).encode('utf-8')
        if len(data)>MAX_PAYLOAD-len(ROW_MAGIC)-32:raise ValueError('Record too large')
        blob=self._protection.protect(ROW_MAGIC+hashlib.sha256(data).digest()+data,purpose=ROW_PURPOSE)
        if type(blob) is not bytes or not 0<len(blob)<=MAX_PAYLOAD:raise ValueError('Invalid protection output')
        return blob

    def _decode_payload(self, payload):
        if type(payload) is not bytes or not 0<len(payload)<=MAX_PAYLOAD:raise ValueError('Protected blob required')
        plain=self._protection.unprotect(payload,purpose=ROW_PURPOSE)
        if not isinstance(plain,bytes) or not len(ROW_MAGIC)+32<len(plain)<=MAX_PAYLOAD or not plain.startswith(ROW_MAGIC):raise ValueError('Invalid protected record')
        digest=plain[len(ROW_MAGIC):len(ROW_MAGIC)+32];data=plain[len(ROW_MAGIC)+32:]
        if not hmac.compare_digest(digest,hashlib.sha256(data).digest()):raise ValueError('Protected record corruption')
        return decode(data.decode('utf-8'))


def migrate_legacy_session(source,destination,session_id,*,user_confirmed=False):
    """Explicit schema 1 -> NEW schema 2 file, one selected session only.

    Source plaintext is deliberately retained. Its later deletion is a distinct
    user choice; this function must not claim that historical copies are erased.
    """
    if user_confirmed is not True:raise StorageUnavailable('migration_requires_user_action')
    legacy=protected=None;path=None;created=False
    try:
        if not identifier(session_id,64):raise ValueError()
        raw=Path(destination)
        if raw.is_symlink():raise ValueError()
        path=raw.resolve()
        if not path.parent.is_dir() or str(path).startswith('\\\\') or path.suffix.lower() not in {'.db','.sqlite','.sqlite3'}:raise ValueError()
        legacy=SessionContentStore(source,create=False)
        records=legacy.read_session(session_id)
        if not records:raise ValueError('No selected records')
        # Check the native execution context before reserving an output file.
        protector=CurrentUserProtection();probe=b'LiveCueAI protected-migration preflight'
        if protector.unprotect(protector.protect(probe,purpose=ROW_PURPOSE),purpose=ROW_PURPOSE)!=probe:raise ValueError()
        with path.open('xb'):created=True
        protected=ProtectedSessionStore(path,create=True);protected.restore_empty(records)
        if protected.read_session(session_id)!=records:raise ValueError('Migration verification failed')
        protected.close();protected=None;legacy.close();legacy=None
        return {'records':len(records),'schema_version':2,'source_plaintext_retained':True,
                'policy_records_migrated':0,'saving_enabled':False}
    except Exception:
        if protected is not None:protected.close()
        if legacy is not None:legacy.close()
        if created:
            try:path.unlink()
            except OSError:raise StorageUnavailable('migration_failed_partial_target_may_remain') from None
        raise StorageUnavailable('protected_migration_failed') from None
